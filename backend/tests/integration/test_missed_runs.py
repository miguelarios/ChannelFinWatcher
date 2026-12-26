"""Tests for making up for scheduled runs that were due while the app was off or suspended.

They use the real SchedulerService with a real job store. Each `life` is one
run of the app; between two of them the stored due time is moved into the past
instead of changing the clock.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import scheduled_download_job, scheduler_service
from app.database import Base
from app.models import ApplicationSettings, Channel

MAIN = "main_download_job"
# Half a day away, so that no regular run comes due while a test runs
HOUR = (datetime.now(timezone.utc).hour + 12) % 24
CRON = f"0 {HOUR} * * *"


@pytest.fixture
def app_state(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/app.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        db.add(ApplicationSettings(key="cron_schedule", value=CRON))
        db.add(ApplicationSettings(key="scheduler_enabled", value="true"))
        db.commit()
    monkeypatch.setattr(scheduler_service, "SessionLocal", Session)
    monkeypatch.setattr(scheduler_service.settings, "scheduler_database_url", f"sqlite:///{tmp_path}/jobs.db")
    monkeypatch.setattr(scheduler_service.settings, "scheduler_timezone", "UTC")
    monkeypatch.setattr(scheduler_service, "CATCH_UP_DELAY", timedelta(seconds=0.2))
    monkeypatch.setattr(scheduler_service, "CATCH_UP_SPACING", timedelta(seconds=0.2))
    yield Session
    engine.dispose()


@pytest.fixture
def runs(monkeypatch):
    """Record the runs instead of downloading."""
    started = []

    async def global_run():
        started.append(MAIN)

    async def channel_run(channel_id):
        started.append(channel_id)

    # The job store refers to jobs by name, so they need the names of the real ones
    for name, job in (("scheduled_download_job", global_run), ("channel_download_job", channel_run)):
        job.__module__, job.__qualname__ = scheduled_download_job.__name__, name
        monkeypatch.setattr(scheduled_download_job, name, job)
    return started


def life(duration=0.6, action=None):
    """Run the scheduler for a while and return the due time of each job at the end."""
    async def main():
        service = scheduler_service.SchedulerService()
        await service.start()
        if action:
            action(service)
        await asyncio.sleep(duration)
        due = {job.id: job.next_run_time for job in service.scheduler.get_jobs()}
        await service.shutdown()
        await asyncio.sleep(0)
        return due
    return asyncio.run(main())


def set_due(job_id, due):
    """Change the due time in the job store, as if the time since then had passed."""
    async def main():
        service = scheduler_service.SchedulerService()
        service.scheduler.start(paused=True)
        service.scheduler.modify_job(job_id, next_run_time=due)
        service.scheduler.shutdown()
        await asyncio.sleep(0)
    asyncio.run(main())


def ago(**kwargs):
    return datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(**kwargs)


def change(Session, key, value):
    with Session() as db:
        db.query(ApplicationSettings).filter(ApplicationSettings.key == key).update({"value": value})
        db.commit()


@pytest.mark.parametrize("off_for", [{"minutes": 1}, {"hours": 3}, {"days": 15}])
def test_missed_run_is_made_up_for_once(app_state, runs, off_for):
    assert life(0.1)[MAIN] > ago()
    set_due(MAIN, ago(**off_for))

    due = life()
    assert runs == [MAIN]
    assert (due[MAIN].hour, due[MAIN].minute) == (HOUR, 0)  # back on the normal schedule

    life()
    life()
    assert runs == [MAIN]


def test_no_run_on_first_start_or_plain_restart(app_state, runs):
    life()
    life()
    assert runs == []


def test_catch_up_survives_restarts_before_it_started(app_state, runs, monkeypatch):
    """Also in a crash loop: nothing runs until the app stays up for the delay."""
    life(0.1)
    set_due(MAIN, ago(hours=3))
    monkeypatch.setattr(scheduler_service, "CATCH_UP_DELAY", timedelta(seconds=30))
    life(0.1)
    life(0.1)
    assert runs == []
    monkeypatch.setattr(scheduler_service, "CATCH_UP_DELAY", timedelta(seconds=0.2))
    life()
    assert runs == [MAIN]


@pytest.mark.parametrize("key, value", [("cron_schedule", f"0 {(HOUR + 2) % 24} * * *"), ("scheduler_enabled", "false")])
def test_no_catch_up_after_a_change(app_state, runs, key, value):
    life(0.1)
    set_due(MAIN, ago(hours=3))
    change(app_state, key, value)
    life()
    assert runs == []
    change(app_state, "scheduler_enabled", "true")
    life()
    assert runs == []


def test_no_catch_up_after_a_timezone_change(app_state, runs, monkeypatch):
    life(0.1)
    set_due(MAIN, ago(hours=3))
    monkeypatch.setattr(scheduler_service.settings, "scheduler_timezone", "America/Chicago")
    life()
    assert runs == []


def test_missed_channel_jobs_start_one_after_the_other(app_state, runs):
    with app_state() as db:
        for i in (1, 2, 3, 4):
            db.add(Channel(id=i, url=f"u{i}", channel_id=f"UC{i}", name=f"C{i}", schedule_override=CRON))
        db.commit()
    life(0.1)
    for i, hours in ((1, 2), (2, 5), (3, 3)):  # 4 was not missed
        set_due(f"channel_download_job_{i}", ago(hours=hours))
    with app_state() as db:
        db.query(Channel).filter(Channel.id == 3).update({"enabled": False})
        db.commit()

    due = life(0.05)
    times = [due[f"channel_download_job_{i}"] for i in (2, 1)]  # longest overdue first
    assert times[1] - times[0] >= timedelta(seconds=0.2)
    assert due["channel_download_job_4"].hour == HOUR
    life(1)
    assert runs == [2, 1]


def test_run_missed_while_suspended(app_state, runs, monkeypatch):
    """The timer of the scheduler stands still meanwhile, only the clock moves on."""
    monkeypatch.setattr(scheduler_service, "CLOCK_CHECK_SECONDS", 0.1)
    clock_offset = [0]
    real_time = scheduler_service.time.time

    class Clock:
        time = staticmethod(lambda: real_time() + clock_offset[0])
    monkeypatch.setattr(scheduler_service, "time", Clock)

    def suspend(service):
        # Past the scheduler, which would notice a change made with modify_job
        job = service.scheduler.get_job(MAIN)
        job._modify(next_run_time=ago(hours=3))
        service.scheduler._lookup_jobstore("default").update_job(job)
        clock_offset[0] = 3 * 3600

    due = life(1, suspend)
    assert runs == [MAIN]
    assert (due[MAIN].hour, due[MAIN].minute) == (HOUR, 0)
