"""
Tests for the NFO backfill/regenerate jobs running next to the web server.

The jobs do blocking file work. These tests check that the event loop stays
free while they run, and that everything which can now happen during a job
(pause, resume, a second start, a channel deletion) behaves correctly.

The tests hold a job at a known point with threading events instead of
measuring time, so they do not depend on machine speed.
"""
import asyncio
import json
import sqlite3
import threading

import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import app.nfo_backfill_service as backfill_module
from app.database import Base, get_db
from app.models import Channel, Download
from app.nfo_backfill_service import NFOBackfillService
from app.nfo_service import NFOService
from app.scheduled_download_job import cleanup_old_videos
from app.time_utils import utc_now
from main import app

WAIT = 5  # Upper bound in seconds; only reached when a test fails


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    """File-based database, because each worker thread opens its own connection."""
    engine = create_engine(
        f"sqlite:///{tmp_path}/test.db", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(backfill_module, "SessionLocal", maker)
    yield maker
    engine.dispose()


@pytest.fixture
def channels(tmp_path, sessions):
    """Three channels with one video each; returns {id: directory}."""
    dirs = {}
    db = sessions()
    for n in (1, 2, 3):
        channel_dir = tmp_path / "media" / f"Channel {n} [UC{n}]"
        video_dir = channel_dir / "Season 2024" / f"video{n}"
        video_dir.mkdir(parents=True)
        metadata = channel_dir / "channel.info.json"
        metadata.write_text(json.dumps({"channel": f"Channel {n}", "id": f"UC{n}"}))
        (video_dir / f"video{n}.mkv").write_bytes(b"x")
        (video_dir / f"video{n}.info.json").write_text(
            json.dumps({"id": f"v{n}", "title": "T", "channel": f"Channel {n}"})
        )
        db.add(Channel(
            id=n, url=f"https://youtube.com/@c{n}", channel_id=f"UC{n}", name=f"Channel {n}",
            directory_path=str(channel_dir), metadata_path=str(metadata),
        ))
        dirs[n] = channel_dir
    db.commit()
    db.close()
    return dirs


@pytest.fixture
def service(monkeypatch):
    """Fresh service, also used by the API endpoints."""
    fresh = NFOBackfillService()
    monkeypatch.setattr(backfill_module, "nfo_backfill_service", fresh)
    return fresh


class Gate:
    """Holds the job inside its first tvshow.nfo until released."""

    def __init__(self, monkeypatch):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.threads = []
        self.dirs = []
        self.active = 0
        self.max_active = 0
        real = NFOService.generate_tvshow_nfo

        def held(service, metadata_path, channel_dir):
            self.threads.append(threading.current_thread())
            self.dirs.append(channel_dir)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.entered.set()
            # On the main thread waiting would hang the test instead of failing it
            if threading.current_thread() is not threading.main_thread():
                assert self.release.wait(WAIT)
            self.active -= 1
            return real(service, metadata_path, channel_dir)

        monkeypatch.setattr(NFOService, "generate_tvshow_nfo", held)

    async def wait_entered(self):
        assert await asyncio.to_thread(self.entered.wait, WAIT)


@pytest.fixture
def gate(monkeypatch):
    gate = Gate(monkeypatch)
    yield gate
    gate.release.set()


@pytest.fixture
def client(sessions):
    def override_get_db():
        db = sessions()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    yield httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    app.dependency_overrides.clear()


async def wait_stopped(service):
    async def poll():
        while service.running:
            await asyncio.sleep(0.01)
    await asyncio.wait_for(poll(), WAIT)


def generated_ids(sessions):
    db = sessions()
    try:
        rows = db.query(Channel.id).filter(Channel.nfo_last_generated != None)
        return {row.id for row in rows}
    finally:
        db.close()


@pytest.mark.asyncio
class TestEventLoopStaysFree:

    async def test_other_requests_are_answered_during_backfill(
            self, channels, sessions, service, gate, client):
        assert (await client.post("/api/v1/nfo/backfill/start")).status_code == 200
        await gate.wait_entered()

        # The job is stuck in file work, and the API still answers
        status = (await client.get("/api/v1/nfo/backfill/status")).json()
        assert status["running"] is True
        assert status["current_channel_name"] == "Channel 1"

        gate.release.set()
        await wait_stopped(service)
        assert generated_ids(sessions) == {1, 2, 3}
        assert service.get_status()["files_created"] == 9
        assert threading.main_thread() not in gate.threads

    async def test_other_requests_are_answered_during_regenerate(
            self, channels, service, gate, client):
        job = asyncio.create_task(client.post("/api/v1/channels/1/nfo/regenerate"))
        await gate.wait_entered()

        assert (await client.get("/api/v1/nfo/backfill/status")).status_code == 200
        assert not job.done()

        gate.release.set()
        response = await asyncio.wait_for(job, WAIT)
        assert response.json()["files_created"] == 3
        assert threading.main_thread() not in gate.threads


@pytest.mark.asyncio
class TestPauseAndResume:

    async def test_resume_after_pause_finishes_remaining_channels(
            self, channels, sessions, service, gate, client):
        await client.post("/api/v1/nfo/backfill/start")
        await gate.wait_entered()
        assert (await client.post("/api/v1/nfo/backfill/pause")).json()["status"] == "pausing"
        gate.release.set()
        await wait_stopped(service)
        assert service.paused is True
        assert generated_ids(sessions) == {1}

        assert (await client.post("/api/v1/nfo/backfill/resume")).json()["status"] == "resumed"
        await wait_stopped(service)

        assert service.paused is False
        assert generated_ids(sessions) == {1, 2, 3}
        assert len(gate.dirs) == 3  # No channel was processed twice
        status = service.get_status()  # Progress covers the whole job, not just the rest
        assert (status["channels_processed"], status["total_channels"]) == (3, 3)
        assert status["files_created"] == 9

    async def test_resume_does_not_leave_job_stuck_running(self, channels, sessions, service):
        """resume() used to set running=True and then fail with "already running"."""
        service.paused = True
        service.started_at = utc_now()
        result = await service.resume()
        assert result["status"] == "completed"
        assert (service.running, service.paused) == (False, False)
        assert generated_ids(sessions) == {1, 2, 3}

    async def test_resume_before_pause_took_effect_keeps_job_going(
            self, channels, sessions, service, gate, client):
        await client.post("/api/v1/nfo/backfill/start")
        await gate.wait_entered()
        await client.post("/api/v1/nfo/backfill/pause")
        assert (await client.post("/api/v1/nfo/backfill/resume")).json()["status"] == "resumed"
        gate.release.set()
        await wait_stopped(service)
        assert generated_ids(sessions) == {1, 2, 3}
        assert len(gate.dirs) == 3

    async def test_pause_during_last_channel_does_not_stay_paused(
            self, channels, sessions, service, gate):
        db = sessions()
        db.query(Channel).filter(Channel.id != 3).delete()
        db.commit()
        db.close()
        service.start_in_background()
        await gate.wait_entered()
        service.pause()
        gate.release.set()
        await wait_stopped(service)
        assert service.paused is False


@pytest.mark.asyncio
class TestOverlap:

    async def test_two_quick_starts_run_one_job(self, channels, service, gate, client):
        responses = await asyncio.gather(
            *(client.post("/api/v1/nfo/backfill/start") for _ in range(2)))
        assert sorted(r.status_code for r in responses) == [200, 409]

        gate.release.set()
        await wait_stopped(service)
        assert len(gate.dirs) == 3

    async def test_job_is_claimed_before_the_task_runs(self, channels, service):
        service.start_in_background()
        with pytest.raises(RuntimeError):
            service.start_in_background()
        await wait_stopped(service)

    async def test_same_channel_is_never_written_by_two_jobs(
            self, channels, service, gate, client):
        service.start_in_background()
        await gate.wait_entered()
        jobs = [asyncio.create_task(client.post("/api/v1/channels/1/nfo/regenerate"))
                for _ in range(2)]
        await asyncio.sleep(0.1)
        gate.release.set()
        for response in await asyncio.gather(*jobs):
            assert response.status_code == 200
        await wait_stopped(service)
        assert gate.max_active == 1


@pytest.mark.asyncio
class TestDeleteDuringJob:

    async def test_deleted_channels_stay_deleted(
            self, channels, sessions, service, gate, client, tmp_path, monkeypatch):
        from app import api
        monkeypatch.setattr(
            api, "get_settings", lambda: type("S", (), {"media_dir": str(tmp_path / "media")}))
        monkeypatch.setattr(api, "remove_channel_from_yaml", lambda url: None)
        monkeypatch.setattr(api, "_remove_channel_schedule_safe", lambda channel_id: None)

        service.start_in_background()
        await gate.wait_entered()
        # Channel 1 is being written right now, channel 2 is still in the queue
        deletes = [asyncio.create_task(client.delete(f"/api/v1/channels/{n}?delete_media=true"))
                   for n in (1, 2)]
        await asyncio.sleep(0.1)
        assert channels[1].exists()  # Deletion waits for the writer
        gate.release.set()

        for response in await asyncio.gather(*deletes):
            assert response.json()["media_deleted"] is True
        await wait_stopped(service)

        assert not channels[1].exists()
        assert not channels[2].exists()
        assert generated_ids(sessions) == {3}
        assert service.get_status()["channels_remaining"] == 0


    async def test_cleanup_waits_for_nfo_writes(self, channels, sessions, service, gate):
        """Cleanup removing a folder that is being written would leave the .nfo behind."""
        video_dir = channels[1] / "Season 2024" / "video1"
        db = sessions()
        channel = db.get(Channel, 1)
        channel.limit = 0
        db.add(Download(channel_id=1, video_id="v1", title="T", status="completed",
                        file_exists=True, file_path=str(video_dir / "video1.mkv")))
        db.commit()

        job = asyncio.create_task(service.regenerate_channel_nfo(1))
        await gate.wait_entered()
        cleanup = asyncio.create_task(cleanup_old_videos(channel, db))
        await asyncio.sleep(0.1)
        assert video_dir.exists()
        gate.release.set()

        assert (await job)["files_created"] == 3
        assert await asyncio.wait_for(cleanup, WAIT) == 1
        assert not video_dir.exists()
        db.close()

    async def test_cancelled_request_keeps_lock_until_thread_is_done(
            self, channels, service, gate):
        """Cancelling cannot stop the thread, so a deletion must still wait for it."""
        job = asyncio.create_task(service.regenerate_channel_nfo(1))
        await gate.wait_entered()
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert gate.active == 1  # The thread is still writing
        assert service.channel_lock.locked()

        gate.release.set()
        async with asyncio.timeout(WAIT), service.channel_lock:
            assert gate.active == 0
            assert (channels[1] / "Season 2024" / "video1" / "video1.nfo").exists()


@pytest.mark.asyncio
async def test_failed_commit_does_not_affect_next_channels(
        channels, sessions, service):
    """A failed commit used to leave the shared session unusable without a rollback."""
    failures = []

    def fail_first_update(conn, cursor, statement, *args):
        if statement.startswith("UPDATE channels") and not failures:
            failures.append(statement)
            raise sqlite3.OperationalError("database is locked")

    event.listen(sessions.kw["bind"], "before_cursor_execute", fail_first_update)
    result = await service.start_backfill()

    assert result["status"] == "completed"
    assert generated_ids(sessions) == {2, 3}
