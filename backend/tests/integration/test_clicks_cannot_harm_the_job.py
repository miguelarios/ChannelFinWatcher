"""Fault injection: a click must never harm the scheduled run it interrupts.

Everything but the downloads is real. The scenarios come from the question
"what if ... while the job waits for a click?".
"""
import asyncio
import json
import os
import random
import shutil
import time
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine

from app import background_downloads, scheduled_download_job as job_module
from app.models import ApplicationSettings, Channel, DownloadHistory
from app.scheduled_download_job import channel_download_job, scheduled_download_job
from app.time_utils import utc_now
from tests.integration.test_background_download import (  # noqa: F401 (env is a fixture)
    SERVICE, env, history, idle, post, queued, run, set_value, until,
)


@pytest.fixture(autouse=True)
def no_retry_pause(monkeypatch):
    """The job pauses 30 s before it retries a channel."""
    real_sleep = asyncio.sleep

    class FastAsyncio:
        sleep = staticmethod(lambda seconds: real_sleep(0))

        def __getattr__(self, name):
            return getattr(asyncio, name)
    monkeypatch.setattr(job_module, "asyncio", FastAsyncio())


def set_queue(Session, value):
    with Session() as db:
        db.query(ApplicationSettings).filter(ApplicationSettings.key == "manual_trigger_queue").delete()
        db.add(ApplicationSettings(key="manual_trigger_queue", value=value))
        db.commit()


def test_error_in_the_click_handling_fails_no_channel(env):
    Session, fake, _ = env
    fake.release.set()

    async def scenario(client):
        broken = AsyncMock(side_effect=RuntimeError("bug"))
        with patch("app.background_downloads.run_before_next_channel", broken):
            await scheduled_download_job()
            await channel_download_job(1)
        assert broken.call_count == 4

    run(scenario)
    assert fake.calls == [1, 2, 3, 1]
    assert [row[1] for i in (1, 2, 3) for row in history(Session, i)] == ["completed"] * 4


def test_job_goes_on_without_the_worker_but_not_next_to_its_download(env):
    """The worker is gone, its download thread is still busy."""
    Session, fake, _ = env

    async def scenario(client):
        await post(client, 3)
        await post(client, 2)
        await until(lambda: fake.calls)
        background_downloads._worker.cancel()
        job = asyncio.create_task(scheduled_download_job())
        await asyncio.sleep(0.1)
        assert background_downloads._worker.done()
        assert fake.calls == [3]
        fake.release.set()
        await job
        assert fake.calls == [3, 1, 2, 3]
        assert fake.max_running == 1

    run(scenario)
    assert sorted(queued(Session)) == [2, 3]  # not lost, resumed at the next start


def test_job_does_not_wait_for_requests_nobody_works_on(env):
    Session, fake, _ = env
    fake.release.set()

    async def scenario(client):
        with patch.dict(background_downloads._pending, {3: None}):
            for worker in (None, background_downloads._worker):
                with patch.object(background_downloads, "_worker", worker):
                    await asyncio.wait_for(scheduled_download_job(), 5)
        assert fake.calls == [1, 2, 3] * 2

    run(scenario)


def test_constant_clicking_cannot_hold_the_job_up(env):
    """A script that asks for the same channel again and again."""
    Session, fake, _ = env
    fake.release.set()

    async def scenario(client):
        job = asyncio.create_task(scheduled_download_job())

        async def script():
            while not job.done():
                await post(client, 1)
                await asyncio.sleep(0)
        await asyncio.gather(asyncio.wait_for(job, 10), script())
        assert {2, 3} <= set(fake.calls)
        # At most the click that was waiting before each of the three channels,
        # and the one after the job
        assert len(fake.calls) <= 3 + 3 + 1
        assert fake.max_running == 1

    run(scenario)


@pytest.mark.parametrize("change", ["deleted", "disabled"])
def test_clicked_channel_changes_while_the_job_waits(env, monkeypatch, change):
    """Covers the delete lock too: the worker waits for it while the job waits for the worker."""
    Session, fake, _ = env
    fake.release.set()

    async def scenario(client):
        lock = asyncio.Lock()
        monkeypatch.setattr(background_downloads, "_media_delete_lock", lock)
        async with lock:
            await post(client, 1)
            job = asyncio.create_task(scheduled_download_job())
            await asyncio.sleep(0.1)
            assert fake.calls == []
            if change == "deleted":
                with Session() as db:
                    db.delete(db.get(Channel, 1))
                    db.commit()
            else:
                set_value(Session, Channel, Channel.id == 1, enabled=False)
        await job

    run(scenario)
    # The fake does not look at "enabled", the real service does
    assert fake.calls == ([2, 3] if change == "deleted" else [1, 2, 3])
    assert [row[1] for i in (2, 3) for row in history(Session, i)] == ["completed"] * 2


def test_job_and_worker_wait_for_a_request_that_downloads_itself(env):
    """An API client without background=true, with nothing else running at first."""
    Session, fake, _ = env

    async def scenario(client):
        request = asyncio.create_task(post(client, 3, query=""))
        await until(lambda: fake.calls)
        job = asyncio.create_task(scheduled_download_job())
        for channel_id in (1, 2):
            assert (await post(client, channel_id, query="")).json()["status"] == "queued"
        await asyncio.sleep(0.1)
        assert fake.calls == [3]
        fake.release.set()
        assert (await request).json()["status"] == "completed"
        await job
        await idle()
        assert fake.max_running == 1
        assert set(fake.calls) == {1, 2, 3}

    run(scenario)


def test_locked_database_does_not_lose_the_click(env):
    Session, fake, _ = env
    fake.release.set()

    async def scenario(client):
        failures = [RuntimeError("database is locked")] * 3
        with patch.object(background_downloads, "SessionLocal", side_effect=lambda: raise_or(failures, Session)):
            await post(client, 1)
            await idle()
        assert fake.calls == [1]

    def raise_or(failures, Session):
        if failures:
            raise failures.pop()
        return Session()
    run(scenario)


def test_job_cancelled_while_it_waits_for_a_click(env):
    Session, fake, _ = env

    async def scenario(client):
        await post(client, 1)
        await until(lambda: fake.calls)
        job = asyncio.create_task(scheduled_download_job())
        await asyncio.sleep(0.05)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert background_downloads._go_first == set()
        await post(client, 2)
        fake.release.set()
        await idle()
        assert fake.calls == [1, 2]
        await scheduled_download_job()  # its lock was released
        assert fake.calls == [1, 2, 1, 2, 3]

    run(scenario)


@pytest.mark.parametrize("stored, served", [
    ("not json", []),
    ("", []),
    ("null", []),
    ('{"channel_id": 1}', []),
    ('[1, "x", null, [], {}, {"channel_id": null}, {"channel_id": [2]}, {"channel_id": "2"}, {"channel_id": 2}]', [2]),
    (json.dumps([{"channel_id": 10 ** 30}, {"channel_id": 999}, {"channel_id": -1}, {"channel_id": 3}]), [3]),
    ('[{"channel_id": 1, "timestamp": "2001-01-01T00:00:00Z"}, {"channel_id": 1}]', [1]),
])
def test_damaged_or_old_stored_queue(env, stored, served):
    """It must not stop the app from starting, nor any later click."""
    Session, fake, _ = env
    fake.release.set()
    set_queue(Session, stored)

    async def scenario(client):
        background_downloads.resume()
        await idle()
        assert fake.calls == served
        assert (await post(client, 2)).status_code == 200
        await idle()
        assert fake.calls == served + [2]

    run(scenario)
    assert queued(Session) == []


def test_resume_survives_a_broken_database(env):
    with patch.object(background_downloads, "SessionLocal", side_effect=RuntimeError("disk I/O error")):
        background_downloads.resume()


@pytest.mark.parametrize("seed", range(20))
def test_soak(env, tmp_path, seed):
    """
    Random clicks, failures, deletions and restarts around scheduled runs.

    Always: one download at a time, each job covers all its channels, and each
    accepted click is followed by a run of its channel.
    """
    Session, _, _ = env
    database = Session.kw["bind"].url.database
    rng = random.Random(seed)
    starts = []  # channel ids in the order of their downloads
    clicks = []  # (number of starts before the click, channel id)
    running, max_running = [], []
    channel_ids = list(range(1, 11))
    deleted = set()
    with Session() as db:
        for i in range(4, 11):
            db.add(Channel(id=i, url=f"https://www.youtube.com/@c{i}", channel_id=f"UC{i}", name=f"C{i}", limit=5))
        db.commit()

    def download(channel, db):
        channel_id = channel.id
        running.append(channel_id)
        max_running.append(len(running))
        starts.append(channel_id)
        time.sleep(rng.choice((0, 0.002, 0.01)))
        outcome = rng.random()
        running.remove(channel_id)
        if outcome < 0.15:
            raise RuntimeError("connection reset")
        success = outcome > 0.3
        db.add(DownloadHistory(channel_id=channel_id, status="completed" if success else "failed", completed_at=utc_now()))
        db.commit()
        return success, 0, None if success else "Connection reset by peer"

    async def click(client):
        channel_id = rng.choice(channel_ids)
        # A click on the channel whose clicked download is running joins that one
        joins = background_downloads._pending and next(iter(background_downloads._pending)) == channel_id \
            and channel_id not in queued(Session)
        begin = len(starts)
        response = await post(client, channel_id, rng.choice(("?background=true", "")))
        if response.status_code == 200 and not joins:
            clicks.append((begin, channel_id))

    async def user(client, stop):
        while not stop.is_set():
            await asyncio.sleep(rng.random() * 0.02)
            if rng.random() < 0.05 and len(deleted) < 3:
                # Not the running one: that case aborts the job in process_channel_downloads itself
                victim = rng.choice([i for i in channel_ids if i not in running])
                with Session() as db:
                    db.query(Channel).filter(Channel.id == victim).delete()
                    db.commit()
                channel_ids.remove(victim)
                deleted.add(victim)
            else:
                await click(client)

    async def life(client, restart):
        # Startup clears the lock that a job killed by the restart may leave behind
        set_value(Session, ApplicationSettings, ApplicationSettings.key == "scheduled_downloads_running", value="false")
        background_downloads.resume()
        stop = asyncio.Event()
        clicking = asyncio.create_task(user(client, stop))
        for _ in range(2):
            begin = len(starts)
            job = asyncio.create_task(scheduled_download_job())
            if restart:
                await asyncio.sleep(rng.random() * 0.2)
                return  # everything is cancelled in the middle
            await asyncio.wait_for(job, 15)
            assert set(channel_ids) <= set(starts[begin:])
        stop.set()
        await clicking
        await idle()

    with patch(SERVICE, side_effect=download):
        for number, restart in enumerate((True, True, False)):
            run(lambda client: life(client, restart))
            # A cancelled job can leave a transaction open. The end of the process
            # would drop it, so go on with a copy of the files as after a crash
            copy = tmp_path / f"copy{number}.db"
            for suffix in ("", "-journal"):
                if os.path.exists(f"{database}{suffix}"):
                    shutil.copy(f"{database}{suffix}", f"{copy}{suffix}")
            database = copy
            Session.configure(bind=create_engine(f"sqlite:///{copy}", connect_args={"check_same_thread": False}))

    assert max(max_running) == 1
    assert clicks
    for begin, channel_id in clicks:
        assert channel_id in deleted or channel_id in starts[begin:], f"a click on {channel_id} was lost"
    assert queued(Session) == []
