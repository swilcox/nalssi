"""
Tests for weather collector service.
"""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from app.models.alert import Alert
from app.models.location import Location
from app.models.weather import WeatherData
from app.models.zone_shape import ZoneShape
from app.services.collectors.weather_collector import WeatherCollector, get_collector
from app.services.weather_apis.base import WeatherAlert
from app.services.weather_apis.base import WeatherData as APIWeatherData


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collector_initialization():
    """Test that collector initializes correctly."""
    collector = WeatherCollector()
    assert collector.noaa_client is not None
    assert collector.open_meteo_client is not None
    assert collector.openweather_client is not None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collect_for_location_us(db_session):
    """Test collecting weather for a US location."""
    # Create a test location
    location = Location(
        name="Test Location",
        latitude=37.7749,
        longitude=-122.4194,
        country_code="US",
        enabled=True,
    )
    db_session.add(location)
    db_session.commit()
    db_session.refresh(location)

    # Mock weather data
    mock_weather_data = APIWeatherData(
        temperature=20.0,
        temperature_fahrenheit=68.0,
        timestamp=datetime.now(UTC),
        condition_text="Sunny",
        humidity=65,
        pressure=1013.25,
        wind_speed=10.5,
        wind_direction=180,
    )

    # Create collector and mock the NOAA client
    collector = WeatherCollector()
    collector.noaa_client.get_current_weather = AsyncMock(
        return_value=mock_weather_data
    )

    # Collect weather data
    await collector._collect_for_location(db_session, location)

    # Commit the transaction (normally done by collect_all)
    db_session.commit()

    # Verify data was stored
    weather_records = (
        db_session.query(WeatherData)
        .filter(WeatherData.location_id == location.id)
        .all()
    )
    assert len(weather_records) == 1
    assert weather_records[0].temperature == 20.0
    assert weather_records[0].source_api == "noaa"
    assert weather_records[0].condition_text == "Sunny"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collect_for_location_non_us(db_session):
    """Test that non-US locations use open-meteo client."""
    # Create a non-US location
    location = Location(
        name="London, UK",
        latitude=51.5074,
        longitude=-0.1278,
        country_code="GB",
        enabled=True,
    )
    db_session.add(location)
    db_session.commit()
    db_session.refresh(location)

    # Mock weather data
    mock_weather_data = APIWeatherData(
        temperature=8.3,
        temperature_fahrenheit=46.94,
        timestamp=datetime.now(UTC),
        condition_text="Slight rain",
        humidity=78,
        pressure=1005.4,
        wind_speed=4.2,
        wind_direction=210,
    )

    collector = WeatherCollector()
    collector.open_meteo_client.get_current_weather = AsyncMock(
        return_value=mock_weather_data
    )

    # Collect weather data (should succeed via open-meteo)
    await collector._collect_for_location(db_session, location)

    # Commit the transaction
    db_session.commit()

    # Verify data was stored
    weather_records = (
        db_session.query(WeatherData)
        .filter(WeatherData.location_id == location.id)
        .all()
    )
    assert len(weather_records) == 1
    assert weather_records[0].temperature == 8.3
    assert weather_records[0].source_api == "open-meteo"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collect_all_success(db_session):
    """Test collecting weather for all enabled locations."""
    # Create multiple enabled locations
    location1 = Location(
        name="Location 1",
        latitude=37.7749,
        longitude=-122.4194,
        country_code="US",
        enabled=True,
    )
    location2 = Location(
        name="Location 2",
        latitude=40.7128,
        longitude=-74.0060,
        country_code="US",
        enabled=True,
    )
    location3 = Location(
        name="Location 3 (disabled)",
        latitude=34.0522,
        longitude=-118.2437,
        country_code="US",
        enabled=False,  # Should be skipped
    )
    db_session.add_all([location1, location2, location3])
    db_session.commit()

    # Mock weather data
    mock_weather_data = APIWeatherData(
        temperature=20.0,
        temperature_fahrenheit=68.0,
        timestamp=datetime.now(UTC),
        condition_text="Sunny",
    )

    # Patch SessionLocal to return our test db_session
    with patch("app.services.collectors.weather_collector.SessionLocal") as mock_sl:
        mock_sl.return_value = db_session

        # Create collector and mock the NOAA client
        collector = WeatherCollector()
        collector.noaa_client.get_current_weather = AsyncMock(
            return_value=mock_weather_data
        )

        # Collect all
        stats = await collector.collect_all()

        # Verify statistics
        assert stats["total_locations"] == 2  # Only enabled locations
        assert stats["success_count"] == 2
        assert stats["error_count"] == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collect_all_with_errors(db_session, capsys):
    """Test collect_all handles errors gracefully."""
    # Create locations
    location1 = Location(
        name="Location 1",
        latitude=37.7749,
        longitude=-122.4194,
        country_code="US",
        enabled=True,
    )
    location2 = Location(
        name="Location 2",
        latitude=40.7128,
        longitude=-74.0060,
        country_code="US",
        enabled=True,
    )
    db_session.add_all([location1, location2])
    db_session.commit()

    # Mock weather data for first location, error for second
    mock_weather_data = APIWeatherData(
        temperature=20.0,
        temperature_fahrenheit=68.0,
        timestamp=datetime.now(UTC),
        condition_text="Sunny",
    )

    # Patch SessionLocal
    with patch("app.services.collectors.weather_collector.SessionLocal") as mock_sl:
        mock_sl.return_value = db_session

        # Create collector
        collector = WeatherCollector()

        # First call succeeds, second fails
        collector.noaa_client.get_current_weather = AsyncMock(
            side_effect=[mock_weather_data, Exception("API Error")]
        )

        # Collect all
        stats = await collector.collect_all()

        # Verify statistics
        assert stats["total_locations"] == 2
        assert stats["success_count"] == 1
        assert stats["error_count"] == 1
        captured = capsys.readouterr()
        assert "Failed to collect weather" in captured.out


@pytest.mark.unit
def test_get_collector_singleton():
    """Test that get_collector returns the same instance."""
    collector1 = get_collector()
    collector2 = get_collector()
    assert collector1 is collector2


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collect_all_sync_no_event_loop():
    """Test collect_all_sync when no event loop exists."""
    collector = WeatherCollector()

    # Mock the collect_all method
    expected_stats = {"success_count": 1, "error_count": 0, "total_locations": 1}

    with patch.object(collector, "collect_all", AsyncMock(return_value=expected_stats)):
        # This should use asyncio.run() in the except block
        stats = collector.collect_all_sync()
        assert stats == expected_stats


@pytest.mark.unit
@pytest.mark.asyncio
async def test_collect_for_location_preferred_api_override(db_session):
    """Test that preferred_api overrides country-based client selection."""
    # Create a US location with preferred_api="open-meteo"
    location = Location(
        name="San Francisco, CA",
        latitude=37.7749,
        longitude=-122.4194,
        country_code="US",
        preferred_api="open-meteo",
        enabled=True,
    )
    db_session.add(location)
    db_session.commit()
    db_session.refresh(location)

    mock_weather_data = APIWeatherData(
        temperature=18.5,
        temperature_fahrenheit=65.3,
        timestamp=datetime.now(UTC),
        condition_text="Partly cloudy",
        humidity=65,
    )

    collector = WeatherCollector()
    collector.open_meteo_client.get_current_weather = AsyncMock(
        return_value=mock_weather_data
    )

    await collector._collect_for_location(db_session, location)
    db_session.commit()

    weather_records = (
        db_session.query(WeatherData)
        .filter(WeatherData.location_id == location.id)
        .all()
    )
    assert len(weather_records) == 1
    assert weather_records[0].source_api == "open-meteo"

    # Verify NOAA was NOT called (open-meteo was used instead)
    collector.open_meteo_client.get_current_weather.assert_called_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_alert_upsert_inserts_new_alert(db_session):
    """Test that a new alert is inserted into the database."""
    location = Location(
        name="Test Location",
        latitude=37.7749,
        longitude=-122.4194,
        country_code="US",
        enabled=True,
    )
    db_session.add(location)
    db_session.commit()
    db_session.refresh(location)

    now = datetime.now(UTC)
    mock_weather = APIWeatherData(
        temperature=20.0,
        temperature_fahrenheit=68.0,
        timestamp=now,
        condition_text="Sunny",
    )
    mock_alert = WeatherAlert(
        alert_id="urn:oid:2.49.0.1.840.0.abc123",
        event="Tornado Warning",
        headline="Tornado Warning issued for Test County",
        description="A tornado has been sighted.",
        severity="Extreme",
        urgency="Immediate",
        effective=now,
        expires=now + timedelta(hours=1),
        areas=["Test County"],
    )

    collector = WeatherCollector()
    collector.noaa_client.get_current_weather = AsyncMock(return_value=mock_weather)
    collector.noaa_client.get_alerts = AsyncMock(return_value=[mock_alert])

    await collector._collect_for_location(db_session, location)
    db_session.commit()

    alerts = db_session.query(Alert).filter(Alert.location_id == location.id).all()
    assert len(alerts) == 1
    assert alerts[0].alert_id == "urn:oid:2.49.0.1.840.0.abc123"
    assert alerts[0].event == "Tornado Warning"
    # SQLite strips tzinfo, so compare naive datetimes
    expected_expires = (now + timedelta(hours=1)).replace(tzinfo=None)
    assert alerts[0].expires.replace(tzinfo=None) == expected_expires


@pytest.mark.unit
@pytest.mark.asyncio
async def test_alert_upsert_updates_existing_alert(db_session):
    """Test that an existing alert is updated when NOAA returns it with changed fields."""
    location = Location(
        name="Test Location",
        latitude=37.7749,
        longitude=-122.4194,
        country_code="US",
        enabled=True,
    )
    db_session.add(location)
    db_session.commit()
    db_session.refresh(location)

    now = datetime.now(UTC)
    mock_weather = APIWeatherData(
        temperature=20.0,
        temperature_fahrenheit=68.0,
        timestamp=now,
        condition_text="Sunny",
    )

    # First collection: original alert
    original_alert = WeatherAlert(
        alert_id="urn:oid:2.49.0.1.840.0.abc123",
        event="Tornado Warning",
        headline="Tornado Warning issued for Test County",
        description="A tornado has been sighted.",
        severity="Extreme",
        urgency="Immediate",
        effective=now,
        expires=now + timedelta(hours=1),
        areas=["Test County"],
    )

    collector = WeatherCollector()
    collector.noaa_client.get_current_weather = AsyncMock(return_value=mock_weather)
    collector.noaa_client.get_alerts = AsyncMock(return_value=[original_alert])

    await collector._collect_for_location(db_session, location)
    db_session.commit()

    # Second collection: same alert_id but extended expiry and updated description
    updated_alert = WeatherAlert(
        alert_id="urn:oid:2.49.0.1.840.0.abc123",  # Same ID
        event="Tornado Warning",
        headline="Tornado Warning EXTENDED for Test County",
        description="A tornado has been sighted. Warning extended.",
        severity="Extreme",
        urgency="Immediate",
        effective=now,
        expires=now + timedelta(hours=3),  # Extended from 1h to 3h
        areas=["Test County", "Nearby County"],  # Expanded area
    )

    collector.noaa_client.get_alerts = AsyncMock(return_value=[updated_alert])

    await collector._collect_for_location(db_session, location)
    db_session.commit()

    # Should still be one alert row, not two
    alerts = db_session.query(Alert).filter(Alert.location_id == location.id).all()
    assert len(alerts) == 1

    # Fields should reflect the updated version
    alert = alerts[0]
    assert alert.headline == "Tornado Warning EXTENDED for Test County"
    assert alert.description == "A tornado has been sighted. Warning extended."
    expected_expires = (now + timedelta(hours=3)).replace(tzinfo=None)
    assert alert.expires.replace(tzinfo=None) == expected_expires
    assert "Nearby County" in alert.areas


@pytest.mark.unit
@pytest.mark.asyncio
async def test_alert_upsert_mixed_new_and_existing(db_session):
    """Test that a mix of new and existing alerts is handled correctly."""
    location = Location(
        name="Test Location",
        latitude=37.7749,
        longitude=-122.4194,
        country_code="US",
        enabled=True,
    )
    db_session.add(location)
    db_session.commit()
    db_session.refresh(location)

    now = datetime.now(UTC)
    mock_weather = APIWeatherData(
        temperature=20.0,
        temperature_fahrenheit=68.0,
        timestamp=now,
        condition_text="Sunny",
    )

    # First collection: one alert
    alert1 = WeatherAlert(
        alert_id="alert-1",
        event="Flood Watch",
        headline="Flood Watch for Test County",
        description="Flooding possible.",
        severity="Moderate",
        urgency="Expected",
        effective=now,
        expires=now + timedelta(hours=6),
        areas=["Test County"],
    )

    collector = WeatherCollector()
    collector.noaa_client.get_current_weather = AsyncMock(return_value=mock_weather)
    collector.noaa_client.get_alerts = AsyncMock(return_value=[alert1])

    await collector._collect_for_location(db_session, location)
    db_session.commit()

    # Second collection: first alert updated + a brand new alert
    alert1_updated = WeatherAlert(
        alert_id="alert-1",
        event="Flood Warning",  # Upgraded from Watch to Warning
        headline="Flood Warning for Test County",
        description="Flooding imminent.",
        severity="Severe",  # Upgraded
        urgency="Immediate",  # Upgraded
        effective=now,
        expires=now + timedelta(hours=6),
        areas=["Test County"],
    )
    alert2 = WeatherAlert(
        alert_id="alert-2",
        event="Wind Advisory",
        headline="Wind Advisory for Test County",
        description="High winds expected.",
        severity="Minor",
        urgency="Expected",
        effective=now,
        expires=now + timedelta(hours=12),
        areas=["Test County"],
    )

    collector.noaa_client.get_alerts = AsyncMock(return_value=[alert1_updated, alert2])

    await collector._collect_for_location(db_session, location)
    db_session.commit()

    alerts = (
        db_session.query(Alert)
        .filter(Alert.location_id == location.id)
        .order_by(Alert.alert_id)
        .all()
    )
    assert len(alerts) == 2

    # alert-1 should be updated (Watch -> Warning)
    assert alerts[0].alert_id == "alert-1"
    assert alerts[0].event == "Flood Warning"
    assert alerts[0].severity == "Severe"

    # alert-2 should be newly inserted
    assert alerts[1].alert_id == "alert-2"
    assert alerts[1].event == "Wind Advisory"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_alert_disappearing_upstream_is_soft_expired(db_session):
    """Alerts that drop out of the upstream feed (cancellation/supersedure)
    should have expires=now() so the UI's active-alerts filter agrees with
    upstream, while the row stays in the DB for history."""
    location = Location(
        name="Test Location",
        latitude=37.7749,
        longitude=-122.4194,
        country_code="US",
        enabled=True,
    )
    db_session.add(location)
    db_session.commit()
    db_session.refresh(location)

    now = datetime.now(UTC)
    mock_weather = APIWeatherData(
        temperature=20.0,
        temperature_fahrenheit=68.0,
        timestamp=now,
        condition_text="Sunny",
    )
    cancelled = WeatherAlert(
        alert_id="urn:test:cancelled",
        event="Severe Thunderstorm Warning",
        headline="Severe Thunderstorm Warning",
        description="Storms incoming.",
        severity="Severe",
        urgency="Immediate",
        effective=now,
        expires=now + timedelta(hours=2),
        areas=["Test County"],
    )

    collector = WeatherCollector()
    collector.noaa_client.get_current_weather = AsyncMock(return_value=mock_weather)
    collector.noaa_client.get_alerts = AsyncMock(return_value=[cancelled])

    await collector._collect_for_location(db_session, location)
    db_session.commit()

    stored = (
        db_session.query(Alert).filter(Alert.alert_id == "urn:test:cancelled").one()
    )
    original_expires = stored.expires

    # Next collection cycle: NOAA no longer returns the alert.
    collector.noaa_client.get_alerts = AsyncMock(return_value=[])
    before_soft_expire = datetime.now(UTC).replace(tzinfo=None)
    await collector._collect_for_location(db_session, location)
    db_session.commit()
    after_soft_expire = datetime.now(UTC).replace(tzinfo=None)

    db_session.refresh(stored)
    # expires should be roughly "now" (UTC), well below the original 2h window.
    assert before_soft_expire <= stored.expires <= after_soft_expire
    assert stored.expires < original_expires


@pytest.mark.unit
@pytest.mark.asyncio
async def test_failed_alert_fetch_does_not_soft_expire(db_session):
    """When the upstream alert fetch raises, we know nothing about state, so
    existing alerts must be left alone (not soft-expired)."""
    location = Location(
        name="Test Location",
        latitude=37.7749,
        longitude=-122.4194,
        country_code="US",
        enabled=True,
    )
    db_session.add(location)
    db_session.commit()
    db_session.refresh(location)

    now = datetime.now(UTC)
    mock_weather = APIWeatherData(
        temperature=20.0,
        temperature_fahrenheit=68.0,
        timestamp=now,
        condition_text="Sunny",
    )
    existing = WeatherAlert(
        alert_id="urn:test:keepalive",
        event="Flood Warning",
        headline="Flood Warning",
        description="Flooding ongoing.",
        severity="Severe",
        urgency="Immediate",
        effective=now,
        expires=now + timedelta(hours=2),
        areas=["Test County"],
    )

    collector = WeatherCollector()
    collector.noaa_client.get_current_weather = AsyncMock(return_value=mock_weather)
    collector.noaa_client.get_alerts = AsyncMock(return_value=[existing])

    await collector._collect_for_location(db_session, location)
    db_session.commit()

    stored = (
        db_session.query(Alert).filter(Alert.alert_id == "urn:test:keepalive").one()
    )
    expires_before = stored.expires

    # Upstream fetch fails on the next cycle.
    collector.noaa_client.get_alerts = AsyncMock(
        side_effect=ConnectionError("upstream unreachable")
    )
    dist_item = await collector._collect_for_location(db_session, location)
    db_session.commit()

    db_session.refresh(stored)
    assert stored.expires == expires_before  # untouched
    # Distribution payload should have alerts=None so backends preserve state.
    assert dist_item is not None
    _loc, _wd, alerts_for_dist, _precip = dist_item
    assert alerts_for_dist is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_alert_geometry_is_stored_and_updated(db_session):
    """The warning polygon is persisted as GeoJSON and follows upstream changes."""
    location = Location(
        name="Polygon Location",
        latitude=44.98,
        longitude=-93.27,
        country_code="US",
        enabled=True,
    )
    db_session.add(location)
    db_session.commit()
    db_session.refresh(location)

    now = datetime.now(UTC)
    original = {
        "type": "Polygon",
        "coordinates": [[[-93.4, 44.9], [-93.1, 44.9], [-93.1, 45.1], [-93.4, 44.9]]],
    }
    revised = {
        "type": "Polygon",
        "coordinates": [[[-93.2, 44.9], [-92.9, 44.9], [-92.9, 45.1], [-93.2, 44.9]]],
    }

    def warning(geometry):
        return WeatherAlert(
            alert_id="urn:oid:2.49.0.1.840.0.poly",
            event="Severe Thunderstorm Warning",
            headline="Severe Thunderstorm Warning",
            description="",
            severity="Severe",
            urgency="Immediate",
            effective=now,
            expires=now + timedelta(minutes=45),
            areas=["Hennepin"],
            geometry=geometry,
        )

    collector = WeatherCollector()
    collector.noaa_client.get_current_weather = AsyncMock(
        return_value=APIWeatherData(
            temperature=20.0,
            temperature_fahrenheit=68.0,
            timestamp=now,
            condition_text="Sunny",
        )
    )

    collector.noaa_client.get_alerts = AsyncMock(return_value=[warning(original)])
    await collector._collect_for_location(db_session, location)
    db_session.commit()
    alert = db_session.query(Alert).filter(Alert.location_id == location.id).one()
    assert json.loads(alert.geometry) == original

    collector.noaa_client.get_alerts = AsyncMock(return_value=[warning(revised)])
    await collector._collect_for_location(db_session, location)
    db_session.commit()
    db_session.refresh(alert)
    assert json.loads(alert.geometry) == revised

    collector.noaa_client.get_alerts = AsyncMock(return_value=[warning(None)])
    await collector._collect_for_location(db_session, location)
    db_session.commit()
    db_session.refresh(alert)
    assert alert.geometry is None


def _zone_alert(now, alert_id="urn:oid:zone", zones=None, geometry=None):
    return WeatherAlert(
        alert_id=alert_id,
        event="Winter Storm Warning",
        headline="Winter Storm Warning",
        description="",
        severity="Moderate",
        urgency="Expected",
        effective=now,
        expires=now + timedelta(hours=12),
        areas=["Hennepin"],
        geometry=geometry,
        affected_zones=zones if zones is not None else ["forecast/MNZ060"],
    )


ZONE_POLYGON = {
    "type": "Polygon",
    "coordinates": [[[-93.5, 44.8], [-93.0, 44.8], [-93.0, 45.2], [-93.5, 44.8]]],
}


@pytest.mark.unit
class TestZoneShapes:
    """Zone outlines are fetched for geometry-less alerts and cached by zone."""

    @pytest.fixture
    def location(self, db_session):
        location = Location(
            name="Zone Location",
            latitude=44.98,
            longitude=-93.27,
            country_code="US",
            enabled=True,
        )
        db_session.add(location)
        db_session.commit()
        db_session.refresh(location)
        return location

    @pytest.fixture
    def collector(self):
        collector = WeatherCollector()
        collector.noaa_client.get_current_weather = AsyncMock(
            return_value=APIWeatherData(
                temperature=0.0,
                temperature_fahrenheit=32.0,
                timestamp=datetime.now(UTC),
                condition_text="Snow",
            )
        )
        collector.noaa_client.get_zone_geometry = AsyncMock(return_value=ZONE_POLYGON)
        # Radar is switched on for these tests; keep its precip lookup offline.
        collector._get_precipitation = AsyncMock(return_value=None)
        return collector

    @staticmethod
    def _radar(enabled=True):
        from types import SimpleNamespace

        from app.services.collectors import weather_collector as wc

        return patch.object(wc, "settings", SimpleNamespace(RADAR_ENABLED=enabled))

    async def _collect(self, collector, db_session, location, alerts):
        collector.noaa_client.get_alerts = AsyncMock(return_value=alerts)
        with self._radar():
            await collector._collect_for_location(db_session, location)
        db_session.commit()

    @pytest.mark.asyncio
    async def test_affected_zones_are_stored(self, db_session, location, collector):
        now = datetime.now(UTC)
        await self._collect(collector, db_session, location, [_zone_alert(now)])
        alert = db_session.query(Alert).filter(Alert.location_id == location.id).one()
        assert json.loads(alert.affected_zones) == ["forecast/MNZ060"]

        await self._collect(
            collector,
            db_session,
            location,
            [_zone_alert(now, zones=["forecast/MNZ060", "forecast/MNZ061"])],
        )
        db_session.refresh(alert)
        assert json.loads(alert.affected_zones) == [
            "forecast/MNZ060",
            "forecast/MNZ061",
        ]

    @pytest.mark.asyncio
    async def test_missing_zone_shape_is_fetched_and_cached(
        self, db_session, location, collector
    ):
        now = datetime.now(UTC)
        await self._collect(collector, db_session, location, [_zone_alert(now)])

        shape = db_session.get(ZoneShape, "forecast/MNZ060")
        assert json.loads(shape.geometry) == ZONE_POLYGON
        collector.noaa_client.get_zone_geometry.assert_awaited_once_with(
            "forecast/MNZ060"
        )

    @pytest.mark.asyncio
    async def test_fresh_cached_shape_is_not_refetched(
        self, db_session, location, collector
    ):
        now = datetime.now(UTC)
        await self._collect(collector, db_session, location, [_zone_alert(now)])
        await self._collect(collector, db_session, location, [_zone_alert(now)])
        assert collector.noaa_client.get_zone_geometry.await_count == 1

    @pytest.mark.asyncio
    async def test_stale_cached_shape_is_refetched(
        self, db_session, location, collector
    ):
        db_session.add(
            ZoneShape(
                zone_key="forecast/MNZ060",
                geometry=None,
                fetched_at=datetime.now(UTC) - timedelta(days=30),
            )
        )
        db_session.commit()

        await self._collect(
            collector, db_session, location, [_zone_alert(datetime.now(UTC))]
        )
        shape = db_session.get(ZoneShape, "forecast/MNZ060")
        assert json.loads(shape.geometry) == ZONE_POLYGON

    @pytest.mark.asyncio
    async def test_alert_with_its_own_polygon_needs_no_zones(
        self, db_session, location, collector
    ):
        now = datetime.now(UTC)
        await self._collect(
            collector, db_session, location, [_zone_alert(now, geometry=ZONE_POLYGON)]
        )
        collector.noaa_client.get_zone_geometry.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_zone_shared_by_two_alerts_is_fetched_once(
        self, db_session, location, collector
    ):
        now = datetime.now(UTC)
        await self._collect(
            collector,
            db_session,
            location,
            [_zone_alert(now, "urn:a"), _zone_alert(now, "urn:b")],
        )
        assert collector.noaa_client.get_zone_geometry.await_count == 1

    @pytest.mark.asyncio
    async def test_one_failing_zone_does_not_block_the_rest(
        self, db_session, location, collector
    ):
        async def flaky(key):
            if key == "forecast/MNZ061":
                raise RuntimeError("upstream down")
            return ZONE_POLYGON

        collector.noaa_client.get_zone_geometry = AsyncMock(side_effect=flaky)
        now = datetime.now(UTC)
        await self._collect(
            collector,
            db_session,
            location,
            [_zone_alert(now, zones=["forecast/MNZ060", "forecast/MNZ061"])],
        )
        assert db_session.get(ZoneShape, "forecast/MNZ060") is not None
        assert db_session.get(ZoneShape, "forecast/MNZ061") is None
        # The alert itself is unaffected by the zone failure.
        assert db_session.query(Alert).filter(Alert.location_id == location.id).count()

    @pytest.mark.asyncio
    async def test_failed_refetch_keeps_the_stale_shape(
        self, db_session, location, collector
    ):
        old = datetime.now(UTC) - timedelta(days=30)
        db_session.add(
            ZoneShape(
                zone_key="forecast/MNZ060",
                geometry=json.dumps(ZONE_POLYGON),
                fetched_at=old,
            )
        )
        db_session.commit()
        collector.noaa_client.get_zone_geometry = AsyncMock(
            side_effect=RuntimeError("upstream down")
        )
        await self._collect(
            collector, db_session, location, [_zone_alert(datetime.now(UTC))]
        )
        shape = db_session.get(ZoneShape, "forecast/MNZ060")
        assert json.loads(shape.geometry) == ZONE_POLYGON

    @pytest.mark.asyncio
    async def test_nothing_is_fetched_with_radar_disabled(
        self, db_session, location, collector
    ):
        collector.noaa_client.get_alerts = AsyncMock(
            return_value=[_zone_alert(datetime.now(UTC))]
        )
        with self._radar(enabled=False):
            await collector._collect_for_location(db_session, location)
        collector.noaa_client.get_zone_geometry.assert_not_awaited()
