"""
Weather data collection service.

Periodically fetches weather data for all enabled locations and stores in database.
"""

import asyncio
import json
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

import structlog
from sqlalchemy.orm import Session

from app.config import settings
from app.database import SessionLocal
from app.models.alert import Alert
from app.models.forecast import Forecast
from app.models.location import Location
from app.models.weather import WeatherData
from app.models.zone_shape import ZoneShape
from app.services.broadcast import manager as broadcast_manager
from app.services.imagery.radar import get_radar_client, source_for
from app.services.outputs.manager import OutputManager
from app.services.weather_apis.noaa import NOAAWeatherClient
from app.services.weather_apis.open_meteo import OpenMeteoClient
from app.services.weather_apis.openweather import OpenWeatherClient

logger = structlog.get_logger()

T = TypeVar("T")

# NWS serves zone shapes with roughly a week of cache lifetime; refreshing on
# the same schedule picks up boundary changes without refetching every cycle.
ZONE_SHAPE_MAX_AGE = timedelta(days=7)
# Politeness cap on concurrent zone fetches. A single advisory can name ~50.
ZONE_FETCH_CONCURRENCY = 4


def _run_coro_sync(coro: Coroutine[Any, Any, T]) -> T:
    """
    Run an async coroutine from a synchronous context (e.g. APScheduler thread).

    Uses asyncio.run when the current thread has no running loop. If a loop
    is already running in this thread, offloads to a worker thread so we
    don't try to nest event loops.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor() as executor:
        return executor.submit(asyncio.run, coro).result()


class WeatherCollector:
    """
    Collects weather data for enabled locations and stores in database.
    """

    def __init__(self):
        """Initialize the weather collector."""
        self.noaa_client = NOAAWeatherClient()
        self.open_meteo_client = OpenMeteoClient()
        self.openweather_client = OpenWeatherClient()
        self.output_manager = OutputManager()
        logger.info("Weather collector initialized")

    async def collect_all(self) -> dict[str, int]:
        """
        Collect weather data for all enabled locations.

        Returns:
            Dictionary with collection statistics (success_count, error_count)
        """
        logger.info("Starting weather collection cycle")
        stats = {"success_count": 0, "error_count": 0, "total_locations": 0}

        db = SessionLocal()
        try:
            # Get all enabled locations
            locations = db.query(Location).filter(Location.enabled.is_(True)).all()
            stats["total_locations"] = len(locations)

            logger.info(
                "Found enabled locations for collection",
                location_count=len(locations),
            )

            # Collect weather for each location, accumulating distribution work
            pending_distributions = []
            for location in locations:
                try:
                    dist_item = await self._collect_for_location(db, location)
                    stats["success_count"] += 1
                    if dist_item:
                        pending_distributions.append(dist_item)
                except Exception:
                    stats["error_count"] += 1
                    logger.exception(
                        "Failed to collect weather for location",
                        location_id=str(location.id),
                        location_name=location.name,
                    )

            # Commit all changes
            db.commit()

            logger.info(
                "Weather collection cycle completed",
                total=stats["total_locations"],
                success=stats["success_count"],
                errors=stats["error_count"],
            )

            # Distribute to output backends concurrently (non-blocking to collection)
            if pending_distributions:
                dist_tasks = [
                    self.output_manager.distribute(db, loc, wd, al, precip)
                    for loc, wd, al, precip in pending_distributions
                ]
                dist_results = await asyncio.gather(*dist_tasks, return_exceptions=True)
                for result in dist_results:
                    if isinstance(result, Exception):
                        logger.warning("Output distribution failed: %s", result)

            # Broadcast live updates to WebSocket clients
            await self._broadcast_updates(db)

        except Exception:
            logger.exception("Critical error during weather collection")
            db.rollback()
        finally:
            db.close()

        return stats

    async def _collect_for_location(
        self, db: Session, location: Location
    ) -> tuple | None:
        """
        Collect weather data for a specific location.

        Args:
            db: Database session
            location: Location to collect weather for

        Returns:
            Tuple of (location, weather_data, alerts, precipitation) for output
            distribution, or None if there's nothing to distribute.

        Raises:
            Exception: If weather collection fails
        """
        logger.info(
            "Collecting weather",
            location_id=str(location.id),
            location_name=location.name,
            latitude=location.latitude,
            longitude=location.longitude,
        )

        # Get appropriate weather client based on preferred_api and country
        client = self._get_client_for_location(location)

        # Fetch current weather
        weather_data = await client.get_current_weather(
            location.latitude, location.longitude
        )

        # Serialize raw_data to JSON string for storage
        raw_data_str = None
        if weather_data.raw_data is not None:
            raw_data_str = json.dumps(weather_data.raw_data)

        # Store in database
        db_weather = WeatherData(
            location_id=location.id,
            timestamp=weather_data.timestamp,
            source_api=client.name,
            temperature=weather_data.temperature,
            temperature_fahrenheit=weather_data.temperature_fahrenheit,
            condition_text=weather_data.condition_text,
            humidity=weather_data.humidity,
            pressure=weather_data.pressure,
            wind_speed=weather_data.wind_speed,
            wind_direction=weather_data.wind_direction,
            wind_gust=weather_data.wind_gust,
            visibility=weather_data.visibility,
            cloud_cover=weather_data.cloud_cover,
            feels_like=weather_data.feels_like,
            uv_index=weather_data.uv_index,
            precipitation=weather_data.precipitation,
            raw_data=raw_data_str,
        )

        db.add(db_weather)

        # Fetch and store weather alerts. `alerts_for_distribution` stays None
        # if the upstream fetch fails so backends know to leave existing alert
        # state alone instead of treating "we don't know" as "no alerts".
        alerts: list = []
        alerts_for_distribution: list | None = None
        try:
            alerts = await client.get_alerts(location.latitude, location.longitude)
            new_count = 0
            updated_count = 0

            for alert in alerts:
                # Upsert: look up existing alert by dedup key, update or insert
                existing = (
                    db.query(Alert)
                    .filter(
                        Alert.location_id == location.id,
                        Alert.alert_id == alert.alert_id,
                        Alert.source_api == client.name,
                    )
                    .first()
                )

                if existing:
                    # Track what changed for logging
                    changes = []
                    if existing.severity != alert.severity:
                        changes.append(
                            f"severity: {existing.severity} -> {alert.severity}"
                        )
                    if existing.urgency != alert.urgency:
                        changes.append(
                            f"urgency: {existing.urgency} -> {alert.urgency}"
                        )
                    if existing.expires != alert.expires:
                        changes.append(
                            f"expires: {existing.expires} -> {alert.expires}"
                        )
                    if existing.event != alert.event:
                        changes.append(f"event: {existing.event} -> {alert.event}")

                    # Update mutable fields on the existing alert
                    existing.event = alert.event
                    existing.headline = alert.headline
                    existing.severity = alert.severity
                    existing.urgency = alert.urgency
                    existing.certainty = alert.certainty
                    existing.category = alert.category
                    existing.response_type = alert.response_type
                    existing.sender_name = alert.sender_name
                    existing.status = alert.status
                    existing.message_type = alert.message_type
                    existing.effective = alert.effective
                    existing.expires = alert.expires
                    existing.onset = alert.onset
                    existing.ends = alert.ends
                    existing.areas = json.dumps(alert.areas) if alert.areas else None
                    existing.geometry = (
                        json.dumps(alert.geometry) if alert.geometry else None
                    )
                    existing.affected_zones = (
                        json.dumps(alert.affected_zones)
                        if alert.affected_zones
                        else None
                    )
                    existing.description = alert.description
                    existing.instruction = alert.instruction
                    existing.fetched_at = datetime.now(UTC)
                    updated_count += 1

                    if changes:
                        logger.info(
                            "Alert updated",
                            location_name=location.name,
                            location_id=str(location.id),
                            alert_id=alert.alert_id,
                            alert_event=alert.event,
                            severity=alert.severity,
                            changes=changes,
                        )
                    else:
                        logger.debug(
                            "Alert unchanged",
                            location_name=location.name,
                            location_id=str(location.id),
                            alert_id=alert.alert_id,
                            alert_event=alert.event,
                        )
                else:
                    db_alert = Alert(
                        location_id=location.id,
                        alert_id=alert.alert_id,
                        source_api=client.name,
                        event=alert.event,
                        headline=alert.headline,
                        severity=alert.severity,
                        urgency=alert.urgency,
                        certainty=alert.certainty,
                        category=alert.category,
                        response_type=alert.response_type,
                        sender_name=alert.sender_name,
                        status=alert.status,
                        message_type=alert.message_type,
                        effective=alert.effective,
                        expires=alert.expires,
                        onset=alert.onset,
                        ends=alert.ends,
                        areas=(json.dumps(alert.areas) if alert.areas else None),
                        geometry=(
                            json.dumps(alert.geometry) if alert.geometry else None
                        ),
                        affected_zones=(
                            json.dumps(alert.affected_zones)
                            if alert.affected_zones
                            else None
                        ),
                        description=alert.description,
                        instruction=alert.instruction,
                    )
                    db.add(db_alert)
                    new_count += 1
                    logger.info(
                        "New alert",
                        location_name=location.name,
                        location_id=str(location.id),
                        alert_id=alert.alert_id,
                        alert_event=alert.event,
                        severity=alert.severity,
                        urgency=alert.urgency,
                        expires=str(alert.expires) if alert.expires else None,
                        headline=alert.headline,
                    )

            # Soft-expire any DB alerts that didn't come back from upstream:
            # NOAA cancellations / supersedures drop alerts from the active
            # feed before their original expires time. Setting expires=now()
            # makes the UI's "active alerts" filter agree with upstream and
            # preserves the row for history.
            fetched_ids = {a.alert_id for a in alerts}
            now_utc = datetime.now(UTC)
            stale_query = db.query(Alert).filter(
                Alert.location_id == location.id,
                Alert.source_api == client.name,
                Alert.expires > now_utc,
            )
            if fetched_ids:
                stale_query = stale_query.filter(Alert.alert_id.notin_(fetched_ids))
            stale_count = 0
            for stale in stale_query.all():
                stale.expires = now_utc
                stale_count += 1

            alerts_for_distribution = alerts

            logger.info(
                "Alert check complete",
                location_name=location.name,
                location_id=str(location.id),
                new_alerts=new_count,
                updated_alerts=updated_count,
                stale_expired=stale_count,
                total_fetched=len(alerts),
            )
        except Exception:
            logger.warning(
                "Failed to fetch/store alerts",
                location_name=location.name,
                location_id=str(location.id),
                exc_info=True,
            )
            # Don't fail the whole collection if alerts fail. alerts_for_distribution
            # stays None so backends preserve their existing alert state.

        if alerts_for_distribution and client is self.noaa_client:
            await self._refresh_zone_shapes(db, alerts_for_distribution)

        logger.info(
            "Weather data stored",
            location_name=location.name,
            location_id=str(location.id),
            temperature=weather_data.temperature,
            source_api=client.name,
        )

        precipitation = await self._get_precipitation(location)

        # Return distribution work item for batched concurrent execution.
        # alerts_for_distribution is None when the upstream fetch failed; backends
        # interpret that as "leave existing alert state alone". precipitation is
        # None on the same principle when radar can't answer.
        return (location, weather_data, alerts_for_distribution, precipitation)

    async def _refresh_zone_shapes(self, db: Session, alerts: list) -> None:
        """
        Fetch boundaries for the zones of alerts that have no polygon.

        Only the radar viewer draws zone outlines, so nothing is fetched while
        radar is disabled. Zones already cached and fresh are skipped; each
        remaining one is fetched independently, and a failure leaves that zone
        as it was (a stale shape stays usable) without affecting the others
        or the alerts themselves.
        """
        if not settings.RADAR_ENABLED:
            return

        wanted = {
            key
            for alert in alerts
            if not alert.geometry
            for key in alert.affected_zones
        }
        if not wanted:
            return

        cutoff = datetime.now(UTC) - ZONE_SHAPE_MAX_AGE
        cached = {
            shape.zone_key: shape
            for shape in db.query(ZoneShape)
            .filter(ZoneShape.zone_key.in_(wanted))
            .all()
        }
        due = sorted(
            key
            for key in wanted
            if key not in cached or cached[key].fetched_at_utc < cutoff
        )
        if not due:
            return

        semaphore = asyncio.Semaphore(ZONE_FETCH_CONCURRENCY)

        async def fetch(key: str) -> dict | None:
            async with semaphore:
                geometry: dict | None = await self.noaa_client.get_zone_geometry(key)
                return geometry

        results = await asyncio.gather(
            *(fetch(key) for key in due), return_exceptions=True
        )

        now = datetime.now(UTC)
        fetched = 0
        for key, result in zip(due, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning(
                    "Zone shape fetch failed", zone_key=key, error=str(result)
                )
                continue
            geometry = json.dumps(result) if result else None
            shape = cached.get(key)
            if shape is None:
                db.add(ZoneShape(zone_key=key, geometry=geometry, fetched_at=now))
            else:
                shape.geometry = geometry
                shape.fetched_at = now
            fetched += 1

        # Flush so a later location in this cycle sharing a zone sees it as
        # cached (the session doesn't autoflush).
        db.flush()
        logger.info("Zone shapes refreshed", requested=len(due), fetched=fetched)

    async def _get_precipitation(self, location: Location) -> bool | None:
        """
        Check whether radar shows precipitation over a location.

        Returns:
            True/False from radar, or None when the answer is unknown: radar
            collection is disabled, the location is outside NWS coverage, or
            the lookup failed. Backends treat None as "leave existing state
            alone" rather than as "dry".
        """
        if not settings.RADAR_ENABLED:
            return None

        source = source_for(
            location.latitude, location.longitude, location.country_code
        )
        if source is None:
            return None

        try:
            precipitation = await get_radar_client().precip_at(
                location.latitude, location.longitude, source
            )
        except Exception:
            logger.warning(
                "Radar precipitation lookup failed",
                location_name=location.name,
                location_id=str(location.id),
                exc_info=True,
            )
            return None

        logger.debug(
            "Radar precipitation checked",
            location_name=location.name,
            precipitation=precipitation,
        )
        return precipitation

    async def _broadcast_updates(self, db: Session) -> None:
        """Broadcast updated dashboard cards and alerts to WebSocket clients."""
        if not broadcast_manager.active_connections:
            return

        try:
            from app.api.routes.pages.alerts import build_alert_items
            from app.api.routes.pages.dashboard import (
                build_dashboard_items,
                get_active_alert_count,
            )
            from app.api.routes.pages.system import (
                build_last_collections,
                build_system_stats,
            )
            from app.templating import templates

            items = build_dashboard_items(db)
            alert_count = get_active_alert_count(db)
            alert_items = build_alert_items(db)
            system_stats = build_system_stats(db)
            last_collections = build_last_collections(db)

            # Render each weather card as an OOB swap fragment
            fragments = []
            for item in items:
                html = templates.get_template("dashboard/_card.html").render(
                    slug=item["slug"],
                    name=item["name"],
                    weather=item["weather"],
                    alert_count=item["alert_count"],
                    enabled=item["enabled"],
                    oob=True,
                )
                fragments.append(html)

            # Add nav alert badge OOB update
            badge_html = templates.get_template("_alert_badge.html").render(
                alert_count=alert_count,
            )
            fragments.append(badge_html)

            # Add alerts list OOB update (for clients on the alerts page)
            alerts_html = templates.get_template("alerts/_list_content.html").render(
                alerts=alert_items,
                alert_count=len(alert_items),
            )
            fragments.append(alerts_html)

            # Add system stats OOB update
            stats_html = templates.get_template("system/_stats.html").render(
                oob=True,
                **system_stats,
            )
            fragments.append(stats_html)

            # Add last collections OOB update
            collections_html = templates.get_template(
                "system/_collections.html"
            ).render(
                oob=True,
                last_collections=last_collections,
            )
            fragments.append(collections_html)

            message = "\n".join(fragments)
            await broadcast_manager.broadcast(message)

            logger.debug(
                "Broadcast weather, alert, and system updates to WebSocket clients",
                card_count=len(items),
                alert_count=len(alert_items),
            )
        except Exception:
            logger.warning(
                "Failed to broadcast WebSocket updates",
                exc_info=True,
            )

    def _get_client_for_location(self, location: Location):
        """Get the appropriate weather client for a location."""
        if location.preferred_api == "open-meteo":
            return self.open_meteo_client
        elif location.preferred_api == "openweather":
            return self.openweather_client
        elif location.preferred_api == "noaa" or location.country_code == "US":
            return self.noaa_client
        else:
            return self.open_meteo_client

    async def collect_all_forecasts(self) -> dict[str, int]:
        """
        Collect forecast data for all enabled locations.
        Runs on a separate (longer) interval from current weather collection.

        Returns:
            Dictionary with collection statistics
        """
        logger.info("Starting forecast collection cycle")
        stats = {"success_count": 0, "error_count": 0, "total_locations": 0}

        db = SessionLocal()
        try:
            locations = db.query(Location).filter(Location.enabled.is_(True)).all()
            stats["total_locations"] = len(locations)

            for location in locations:
                try:
                    await self._collect_forecasts_for_location(db, location)
                    stats["success_count"] += 1
                except Exception:
                    stats["error_count"] += 1
                    logger.exception(
                        "Failed to collect forecast",
                        location_name=location.name,
                        location_id=str(location.id),
                    )

            db.commit()

            logger.info(
                "Forecast collection cycle completed",
                total=stats["total_locations"],
                success=stats["success_count"],
                errors=stats["error_count"],
            )

        except Exception:
            logger.exception("Critical error during forecast collection")
            db.rollback()
        finally:
            db.close()

        return stats

    async def _collect_forecasts_for_location(
        self, db: Session, location: Location
    ) -> None:
        """Fetch and store forecast periods for a location."""
        client = self._get_client_for_location(location)

        forecast_periods = await client.get_forecast(
            location.latitude, location.longitude
        )
        new_forecasts = 0
        updated_forecasts = 0

        for period in forecast_periods:
            # Upsert by (location_id, source_api, start_time)
            existing = (
                db.query(Forecast)
                .filter(
                    Forecast.location_id == location.id,
                    Forecast.source_api == client.name,
                    Forecast.start_time == period.start_time,
                )
                .first()
            )

            if existing:
                existing.end_time = period.end_time
                existing.temperature = period.temperature
                existing.temperature_fahrenheit = period.temperature_fahrenheit
                existing.temp_low = period.temp_low
                existing.temp_low_fahrenheit = period.temp_low_fahrenheit
                existing.feels_like = period.feels_like
                existing.humidity = period.humidity
                existing.pressure = period.pressure
                existing.wind_speed = period.wind_speed
                existing.wind_direction = period.wind_direction
                existing.wind_gust = period.wind_gust
                existing.precipitation_probability = period.precipitation_probability
                existing.precipitation_amount = period.precipitation_amount
                existing.cloud_cover = period.cloud_cover
                existing.visibility = period.visibility
                existing.uv_index = period.uv_index
                existing.condition_text = period.condition_text
                existing.condition_code = period.condition_code
                existing.is_daytime = period.is_daytime
                existing.detailed_forecast = period.detailed_forecast
                existing.fetched_at = datetime.now(UTC)
                updated_forecasts += 1
            else:
                db_forecast = Forecast(
                    location_id=location.id,
                    source_api=client.name,
                    start_time=period.start_time,
                    end_time=period.end_time,
                    temperature=period.temperature,
                    temperature_fahrenheit=period.temperature_fahrenheit,
                    temp_low=period.temp_low,
                    temp_low_fahrenheit=period.temp_low_fahrenheit,
                    feels_like=period.feels_like,
                    humidity=period.humidity,
                    pressure=period.pressure,
                    wind_speed=period.wind_speed,
                    wind_direction=period.wind_direction,
                    wind_gust=period.wind_gust,
                    precipitation_probability=period.precipitation_probability,
                    precipitation_amount=period.precipitation_amount,
                    cloud_cover=period.cloud_cover,
                    visibility=period.visibility,
                    uv_index=period.uv_index,
                    condition_text=period.condition_text,
                    condition_code=period.condition_code,
                    is_daytime=period.is_daytime,
                    detailed_forecast=period.detailed_forecast,
                )
                db.add(db_forecast)
                new_forecasts += 1

        logger.info(
            "Forecast collection complete",
            location_name=location.name,
            location_id=str(location.id),
            total_periods=len(forecast_periods),
            new_forecasts=new_forecasts,
            updated_forecasts=updated_forecasts,
        )

    def collect_all_forecasts_sync(self) -> dict[str, int]:
        """Synchronous wrapper for collect_all_forecasts() for use with APScheduler."""
        return _run_coro_sync(self.collect_all_forecasts())

    def collect_all_sync(self) -> dict[str, int]:
        """
        Synchronous wrapper for collect_all() for use with APScheduler.

        Returns:
            Dictionary with collection statistics
        """
        return _run_coro_sync(self.collect_all())


# Global collector instance
_collector: WeatherCollector | None = None


def get_collector() -> WeatherCollector:
    """
    Get or create the global weather collector instance.

    Returns:
        WeatherCollector instance
    """
    global _collector
    if _collector is None:
        _collector = WeatherCollector()
    return _collector
