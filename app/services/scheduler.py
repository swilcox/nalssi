"""
Scheduled task management using APScheduler.

Manages periodic weather data collection for all enabled locations.
"""

import threading
from datetime import UTC, datetime, timedelta

import structlog
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.config import settings
from app.services.collectors import get_collector
from app.services.collectors.radar_collector import get_radar_collector

logger = structlog.get_logger()


class SchedulerService:
    """
    Manages scheduled weather collection tasks.

    APScheduler plans runs by wall-clock time, so if the system clock jumps
    backwards (e.g. NTP correcting a wrong clock after boot) the next run can
    end up hours away and collection silently stops. A watchdog thread, which
    waits on the monotonic clock and so isn't affected, detects and fixes that.
    """

    WATCHDOG_INTERVAL_S: float = 30
    # A healthy job is never due later than one interval from now; the margin
    # ignores small clock adjustments.
    STALL_MARGIN = timedelta(seconds=10)

    def __init__(self):
        """Initialize the scheduler service."""
        self.scheduler = BackgroundScheduler(
            timezone="UTC",
            job_defaults={
                "coalesce": True,  # Combine missed runs into one
                "max_instances": 1,  # Only one instance of job at a time
                "misfire_grace_time": 60,  # Grace period for delayed jobs
            },
        )
        self.collector = get_collector()
        self.radar_collector = get_radar_collector()
        self._watchdog: threading.Thread | None = None
        self._watchdog_stop = threading.Event()
        logger.info("Scheduler service initialized")

    def start(self) -> None:
        """
        Start the scheduler and add collection jobs.
        """
        if self.scheduler.running:
            logger.warning("Scheduler is already running")
            return

        # Add weather collection job (current weather + alerts)
        self.scheduler.add_job(
            func=self.collector.collect_all_sync,
            trigger=IntervalTrigger(seconds=settings.DEFAULT_COLLECTION_INTERVAL),
            id="weather_collection",
            name="Collect weather data for all locations",
            replace_existing=True,
        )

        # Add forecast collection job (separate, longer interval)
        self.scheduler.add_job(
            func=self.collector.collect_all_forecasts_sync,
            trigger=IntervalTrigger(seconds=settings.FORECAST_COLLECTION_INTERVAL),
            id="forecast_collection",
            name="Collect forecast data for all locations",
            replace_existing=True,
        )

        # Add radar collection job (separate interval, optional)
        if settings.RADAR_ENABLED:
            self.scheduler.add_job(
                func=self.radar_collector.collect_all_sync,
                trigger=IntervalTrigger(seconds=settings.RADAR_COLLECTION_INTERVAL),
                id="radar_collection",
                name="Collect radar imagery for all locations",
                replace_existing=True,
            )

        self.scheduler.start()
        self._watchdog_stop.clear()
        self._watchdog = threading.Thread(
            target=self._run_watchdog, name="scheduler-watchdog", daemon=True
        )
        self._watchdog.start()
        logger.info(
            "Scheduler started",
            weather_interval_seconds=settings.DEFAULT_COLLECTION_INTERVAL,
            forecast_interval_seconds=settings.FORECAST_COLLECTION_INTERVAL,
            radar_enabled=settings.RADAR_ENABLED,
            radar_interval_seconds=settings.RADAR_COLLECTION_INTERVAL,
        )

        # Run first collection immediately
        logger.info("Running initial weather collection")
        try:
            self.collector.collect_all_sync()
        except Exception:
            logger.exception("Initial weather collection failed")

        logger.info("Running initial forecast collection")
        try:
            self.collector.collect_all_forecasts_sync()
        except Exception:
            logger.exception("Initial forecast collection failed")

        if settings.RADAR_ENABLED:
            logger.info("Running initial radar collection")
            try:
                self.radar_collector.collect_all_sync()
            except Exception:
                logger.exception("Initial radar collection failed")

    def _run_watchdog(self) -> None:
        """Check for stalled jobs periodically until shutdown."""
        while not self._watchdog_stop.wait(self.WATCHDOG_INTERVAL_S):
            try:
                self.recover_stalled_jobs()
            except Exception:
                logger.exception("Scheduler watchdog check failed")

    def recover_stalled_jobs(self) -> list[str]:
        """
        Run now any job scheduled further ahead than its interval allows.

        Returns:
            IDs of the jobs that were rescheduled
        """
        recovered = []
        for job in self.scheduler.get_jobs():
            if job.next_run_time is None:  # paused
                continue
            now = datetime.now(UTC)
            if job.next_run_time <= now + job.trigger.interval + self.STALL_MARGIN:
                continue
            logger.warning(
                "System clock moved backwards; running stalled job now",
                job_id=job.id,
                was_scheduled_for=job.next_run_time.isoformat(),
            )
            job.modify(next_run_time=now)
            recovered.append(job.id)
        return recovered

    def shutdown(self) -> None:
        """
        Shutdown the scheduler gracefully.
        """
        if not self.scheduler.running:
            logger.warning("Scheduler is not running")
            return

        logger.info("Shutting down scheduler")
        self._watchdog_stop.set()
        if self._watchdog:
            self._watchdog.join(timeout=5)
        self.scheduler.shutdown(wait=True)
        logger.info("Scheduler shut down successfully")

    def get_jobs(self) -> list:
        """
        Get list of scheduled jobs.

        Returns:
            List of job information
        """
        return [
            {
                "id": job.id,
                "name": job.name,
                "next_run_time": job.next_run_time.isoformat()
                if job.next_run_time
                else None,
            }
            for job in self.scheduler.get_jobs()
        ]


# Global scheduler instance
_scheduler: SchedulerService | None = None


def get_scheduler() -> SchedulerService:
    """
    Get or create the global scheduler instance.

    Returns:
        SchedulerService instance
    """
    global _scheduler
    if _scheduler is None:
        _scheduler = SchedulerService()
    return _scheduler
