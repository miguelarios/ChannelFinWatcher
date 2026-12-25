"""Scheduled jobs due at the same time must all run, one after another.

Jobs run through a real APScheduler, so max_instances and the way it cancels
jobs on shutdown are part of what is tested.
"""
import asyncio
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from apscheduler.events import EVENT_JOB_MAX_INSTANCES
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from apscheduler.util import obj_to_ref, ref_to_obj
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import scheduled_download_job as jobs
from app.database import Base
from app.models import ApplicationSettings, Channel


class Downloads:
    """Stand-in for process_channel_downloads that records what ran."""

    def __init__(self):
        self.runs = []
        self.active = 0
        self.max_active = 0
        self.release = threading.Event()
        self.release.set()

    def __call__(self, channel, db):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.runs.append(channel.id)
        self.release.wait(10)
        self.active -= 1
        return True, 0, None


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Five channels with a custom schedule (1-5) and two on the global one (6, 7)."""
    engine = create_engine(f"sqlite:///{tmp_path}/app.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        for i in range(1, 8):
            db.add(Channel(url=f"u{i}", channel_id=f"UC{i}", name=f"C{i}", limit=10, enabled=True,
                           schedule_override="0 6 * * *" if i <= 5 else None))
        db.commit()

    downloads = Downloads()
    monkeypatch.setattr(jobs, "SessionLocal", Session)
    # raising=False: lets the tests fail for the right reason without the fix
    monkeypatch.setattr(jobs, "_scheduled_job_turn", asyncio.Lock(), raising=False)
    monkeypatch.setattr(jobs.video_download_service, "process_channel_downloads", downloads)
    downloads.Session = Session
    downloads.engine = engine
    yield downloads
    downloads.release.set()
    engine.dispose()


def make_scheduler():
    return AsyncIOScheduler(timezone="UTC", job_defaults={"max_instances": 1, "coalesce": True})


def add_jobs(scheduler, channel_ids, with_global=False):
    """Add one-off jobs that are all due now. Ids decide the order in which they start."""
    now = datetime.now(timezone.utc)
    if with_global:
        scheduler.add_job(jobs.scheduled_download_job, DateTrigger(now), id="global")
    for channel_id in channel_ids:
        scheduler.add_job(jobs.channel_download_job, DateTrigger(now), args=[channel_id], id=f"channel_{channel_id}")


async def until(condition):
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


async def run_all(scheduler):
    scheduler.start()
    executor = scheduler._executors["default"]
    await until(lambda: not scheduler.get_jobs() and not executor._pending_futures)


def lock_flag(env):
    with env.Session() as db:
        return db.query(ApplicationSettings).filter_by(key="scheduled_downloads_running").one().value


@pytest.mark.parametrize("with_global", [False, True])
def test_all_jobs_due_at_the_same_time_run_one_at_a_time(env, with_global):
    async def main():
        scheduler = make_scheduler()
        add_jobs(scheduler, range(1, 6), with_global)
        await run_all(scheduler)

    asyncio.run(main())

    assert Counter(env.runs) == Counter(range(1, 8 if with_global else 6))
    assert env.max_active == 1
    assert lock_flag(env) == "false"


def test_global_job_waits_for_a_channel_job(env):
    async def main():
        scheduler = make_scheduler()
        add_jobs(scheduler, [1], with_global=True)
        await run_all(scheduler)

    asyncio.run(main())

    assert env.runs == [1, 6, 7]


def test_waiting_jobs_hold_no_connection_and_see_changed_channels(env):
    env.release.clear()

    async def main():
        scheduler = make_scheduler()
        add_jobs(scheduler, [1, 2, 3, 4])
        done = asyncio.create_task(run_all(scheduler))
        await until(lambda: env.runs == [1])
        await asyncio.sleep(0.05)
        assert env.engine.pool.checkedout() <= 1  # Only the running job may have one
        with env.Session() as db:
            db.get(Channel, 2).enabled = False
            db.delete(db.get(Channel, 3))
            db.commit()
        env.release.set()
        await done

    asyncio.run(main())

    assert env.runs == [1, 4]


def test_waiting_job_is_not_queued_twice(env):
    """A run longer than the schedule's period must not pile up runs."""
    env.release.clear()
    refused = []

    async def main():
        scheduler = make_scheduler()
        scheduler.add_listener(refused.append, EVENT_JOB_MAX_INSTANCES)
        add_jobs(scheduler, [1])
        scheduler.start()
        await until(lambda: env.runs == [1])
        scheduler.add_job(jobs.channel_download_job, "interval", seconds=0.05, args=[2],
                          next_run_time=datetime.now(timezone.utc) + timedelta(seconds=0.01))
        await until(lambda: len(refused) >= 3)
        scheduler.pause()
        env.release.set()
        await until(lambda: not scheduler._executors["default"]._pending_futures)

    asyncio.run(main())

    assert env.runs == [1, 2]


def test_shutdown_drops_waiting_jobs_and_releases_the_flag(env):
    env.release.clear()

    async def main():
        scheduler = make_scheduler()
        add_jobs(scheduler, [1, 2, 3])
        scheduler.start()
        await until(lambda: env.runs == [1])
        scheduler.shutdown(wait=True)
        await asyncio.sleep(0.1)
        assert lock_flag(env) == "false"
        env.release.set()

    asyncio.run(main())

    assert env.runs == [1]


def test_persisted_job_references_stay_valid():
    """Existing scheduler databases store the jobs under these names."""
    for name in ("scheduled_download_job", "channel_download_job"):
        ref = f"app.scheduled_download_job:{name}"
        assert obj_to_ref(getattr(jobs, name)) == ref
        assert ref_to_obj(ref) is getattr(jobs, name)
