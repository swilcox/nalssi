"""
Tests for the scheduler's recovery from backward clock jumps.
"""

import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from app.services.scheduler import SchedulerService

pytestmark = pytest.mark.unit


@pytest.fixture
def service():
    """A running scheduler whose collectors do nothing."""
    with (
        patch("app.services.scheduler.get_collector", return_value=MagicMock()),
        patch("app.services.scheduler.get_radar_collector", return_value=MagicMock()),
    ):
        svc = SchedulerService()
    yield svc
    if svc.scheduler.running:
        svc.shutdown()


def test_healthy_jobs_are_left_alone(service):
    service.start()
    before = {j.id: j.next_run_time for j in service.scheduler.get_jobs()}

    assert service.recover_stalled_jobs() == []
    assert {j.id: j.next_run_time for j in service.scheduler.get_jobs()} == before


def test_only_jobs_beyond_their_interval_are_recovered(service):
    service.start()
    service.scheduler.pause()  # keep the recovered job from running mid-assert
    stalled_until = datetime.now(UTC) + timedelta(hours=6)
    service.scheduler.modify_job("weather_collection", next_run_time=stalled_until)

    assert service.recover_stalled_jobs() == ["weather_collection"]

    job = service.scheduler.get_job("weather_collection")
    assert job.next_run_time <= datetime.now(UTC)


def test_paused_job_is_not_resumed(service):
    service.start()
    service.scheduler.pause_job("weather_collection")

    assert service.recover_stalled_jobs() == []
    assert service.scheduler.get_job("weather_collection").next_run_time is None


def test_watchdog_runs_stalled_collection(service):
    service.WATCHDOG_INTERVAL_S = 0.05
    service.start()  # includes the synchronous initial collection
    collected = threading.Event()
    service.collector.collect_all_sync.side_effect = collected.set

    service.scheduler.modify_job(
        "weather_collection", next_run_time=datetime.now(UTC) + timedelta(hours=6)
    )

    assert collected.wait(5)


def test_watchdog_survives_an_error(service):
    service.WATCHDOG_INTERVAL_S = 0.01
    recovered = threading.Event()
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        recovered.set()
        return []

    with patch.object(service, "recover_stalled_jobs", side_effect=flaky):
        service.start()
        assert recovered.wait(5)


def test_shutdown_stops_watchdog(service):
    service.start()
    watchdog = service._watchdog
    assert watchdog.is_alive()

    service.shutdown()

    assert not watchdog.is_alive()
