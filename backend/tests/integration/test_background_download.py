"""Tests for POST /channels/{id}/download?background=true and the initial download of a new channel.

The requests run on one event loop (httpx + ASGITransport) because TestClient
starts a new loop per request, which would cancel the background worker.
"""
import asyncio
import threading
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import background_downloads
from app.database import Base, get_db
from app.models import ApplicationSettings, Channel, DownloadHistory
from app.manual_trigger_queue import get_queue
from app.scheduled_download_job import channel_download_job, scheduled_download_job
from app.time_utils import utc_now
from main import app

SERVICE = "app.video_download_service.video_download_service.process_channel_downloads"


class FakeDownloads:
    """Stands in for process_channel_downloads; blocks until released."""

    def __init__(self):
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.calls, self.sessions = [], []
        self.running = self.max_running = 0
        self.error = None

    def __call__(self, channel, db):
        with self.lock:
            self.calls.append(channel.id)
            self.sessions.append(db)
            self.running += 1
            self.max_running = max(self.max_running, self.running)
        self.release.wait(5)
        with self.lock:
            self.running -= 1
        if self.error:
            raise self.error
        db.add(DownloadHistory(channel_id=channel.id, status="completed", videos_downloaded=2, completed_at=utc_now()))
        db.commit()
        return True, 2, None


@pytest.fixture
def env(tmp_path, monkeypatch):
    """File database with three channels, so sessions are really separate."""
    engine = create_engine(f"sqlite:///{tmp_path}/t.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    request_sessions = []

    def override_get_db():
        db = Session()
        request_sessions.append(db)
        try:
            yield db
        finally:
            db.close()

    with Session() as db:
        for i in (1, 2, 3):
            db.add(Channel(id=i, url=f"https://www.youtube.com/@c{i}", channel_id=f"UC{i}", name=f"C{i}", limit=5))
        db.add(ApplicationSettings(key="scheduled_downloads_running", value="false"))
        db.commit()

    monkeypatch.setattr(background_downloads, "SessionLocal", Session)
    monkeypatch.setattr("app.scheduled_download_job.SessionLocal", Session)
    monkeypatch.setattr(background_downloads, "SCHEDULER_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(background_downloads, "JOB_CHECK_SECONDS", 0.01)
    app.dependency_overrides[get_db] = override_get_db
    fake = FakeDownloads()
    with patch(SERVICE, side_effect=fake):
        yield Session, fake, request_sessions
    fake.release.set()
    app.dependency_overrides.clear()
    engine.dispose()


def run(scenario):
    async def main():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            await asyncio.wait_for(scenario(client), 20)
    asyncio.run(main())


async def post(client, channel_id, query="?background=true"):
    return await client.post(f"/api/v1/channels/{channel_id}/download{query}")


async def pending(client):
    return (await client.get("/api/v1/downloads/active")).json()["manual_pending"]


async def until(condition):
    while not condition():
        await asyncio.sleep(0.01)


async def idle():
    await until(lambda: not background_downloads._pending)


def set_value(Session, model, key, **values):
    with Session() as db:
        row = db.query(model).filter(key).first()
        for name, value in values.items():
            setattr(row, name, value)
        db.commit()


def set_scheduler(Session, running):
    set_value(Session, ApplicationSettings, ApplicationSettings.key == "scheduled_downloads_running", value=running)


def history(Session, channel_id):
    with Session() as db:
        rows = db.query(DownloadHistory).filter(DownloadHistory.channel_id == channel_id).order_by(DownloadHistory.id)
        return [(row.id, row.status, row.error_message) for row in rows]


def test_answers_while_download_is_running_and_uses_own_session(env):
    Session, fake, request_sessions = env
    with Session() as db:
        db.add(DownloadHistory(channel_id=1, status="completed"))
        db.commit()

    async def scenario(client):
        response = await post(client, 1)
        assert response.status_code == 200
        data = response.json()
        assert (data["status"], data["success"], data["last_history_id"]) == ("started", None, 1)

        await until(lambda: fake.calls)
        assert fake.running == 1  # still blocked although the response is here
        assert await pending(client) == [1]
        fake.release.set()
        await idle()
        assert await pending(client) == []
        assert fake.sessions[0] not in request_sessions
        assert history(Session, 1)[-1] == (2, "completed", None)

    run(scenario)


def test_runs_one_at_a_time_in_order_without_duplicates(env):
    Session, fake, _ = env

    async def scenario(client):
        answers = [(await post(client, i)).json() for i in (1, 2, 3, 2, 1)]
        assert [(a["status"], a["position"]) for a in answers] == [
            ("started", None), ("queued", 1), ("queued", 2), ("queued", 1), ("started", None)
        ]
        fake.release.set()
        await idle()
        assert fake.calls == [1, 2, 3]
        assert fake.max_running == 1

        # Finished channels can be requested again
        assert (await post(client, 2)).json()["status"] == "started"
        await idle()
        assert fake.calls == [1, 2, 3, 2]

    run(scenario)


def test_channel_deleted_or_disabled_before_its_turn(env):
    Session, fake, _ = env

    async def scenario(client):
        for i in (1, 2, 3):
            await post(client, i)
        await until(lambda: fake.calls)
        with Session() as db:
            db.delete(db.get(Channel, 2))
            db.commit()
        set_value(Session, Channel, Channel.id == 3, enabled=False)
        fake.release.set()
        await idle()

    run(scenario)
    assert fake.calls == [1]
    assert history(Session, 2) == []
    assert [row[1:] for row in history(Session, 3)] == [("failed", "Channel is disabled")]


def test_unexpected_error_is_recorded_and_next_channel_still_runs(env):
    Session, fake, _ = env
    fake.error = RuntimeError("disk full")
    fake.release.set()

    async def scenario(client):
        await post(client, 1)
        await post(client, 2)
        await idle()

    run(scenario)
    assert fake.calls == [1, 2]
    for channel_id in (1, 2):
        assert [row[1:] for row in history(Session, channel_id)] == [("failed", "disk full")]


def test_cleanup_runs_after_success_and_its_error_does_not_fail_the_run(env):
    Session, fake, _ = env
    fake.release.set()

    async def scenario(client):
        with patch("app.background_downloads.cleanup_old_videos", side_effect=OSError("busy")) as cleanup:
            await post(client, 1)
            await idle()
        assert cleanup.call_args[0][0].id == 1

    run(scenario)
    assert [row[1] for row in history(Session, 1)] == ["completed"]


def test_waits_while_a_scheduled_job_runs(env):
    """Covers a click during the job and a job that starts before a channel's turn."""
    Session, fake, _ = env
    set_scheduler(Session, "true")
    fake.release.set()

    async def scenario(client):
        answers = [(await post(client, i)).json()["status"] for i in (1, 2, 1)]
        assert answers == ["queued"] * 3
        await asyncio.sleep(0.1)
        assert fake.calls == []
        assert await pending(client) == [1, 2]
        with Session() as db:
            assert [entry["channel_id"] for entry in get_queue(db)] == [1, 2]  # survives a restart
        set_scheduler(Session, "false")
        await idle()
        assert fake.calls == [1, 2]

    run(scenario)


def queued(Session):
    with Session() as db:
        return [entry["channel_id"] for entry in get_queue(db)]


def test_scheduled_job_starting_second_is_not_skipped_and_waits(env):
    Session, fake, _ = env

    async def scenario(client):
        for i in (1, 2):
            await post(client, i)
        await until(lambda: fake.calls)
        job = asyncio.create_task(scheduled_download_job())
        await asyncio.sleep(0.1)
        assert fake.calls == [1]
        fake.release.set()
        await job
        # 1 may have looked for videos long before the job was due, 2 has not
        assert fake.calls == [1, 2, 1, 3]
        assert fake.max_running == 1

    run(scenario)


def job_blocked_in_first_channel(fake):
    """Start the global job; the next call blocks again until released."""
    job = asyncio.create_task(scheduled_download_job())
    return job, until(lambda: fake.calls == [1])


@pytest.mark.parametrize("query, answer", [("?background=true", None), ("", 1)])
def test_click_during_scheduled_job_runs_after_the_current_channel(env, query, answer):
    """Without waiting for all channels, once, and never next to the job."""
    Session, fake, _ = env

    async def scenario(client):
        job, in_first_channel = job_blocked_in_first_channel(fake)
        await in_first_channel
        for _ in range(2):  # the second click must not add a run
            data = (await post(client, 3, query)).json()
            assert (data["status"], data["position"], data["success"]) == ("queued", answer, None)
        assert (await post(client, 1, query)).json()["status"] == "queued"
        fake.release.set()
        await job
        await idle()
        # 3 was due later in this job and is not downloaded again; 1 had begun
        # before the click, so it runs once more
        assert fake.calls == [1, 3, 1, 2]
        assert fake.max_running == 1
        assert queued(Session) == []

    run(scenario)


def test_default_request_is_queued_behind_a_background_download(env):
    Session, fake, _ = env

    async def scenario(client):
        await post(client, 1)
        await until(lambda: fake.calls)
        for channel_id, position in ((2, 2), (1, 1)):
            data = (await post(client, channel_id, query="")).json()
            assert (data["status"], data["position"]) == ("queued", position)
        fake.release.set()
        await idle()
        assert fake.calls == [1, 2]
        assert fake.max_running == 1

    run(scenario)


def test_failed_click_is_tried_again_by_the_job(env):
    Session, fake, _ = env

    async def scenario(client):
        job, in_first_channel = job_blocked_in_first_channel(fake)
        await in_first_channel
        await post(client, 3)
        fake.error = RuntimeError("connection reset")
        fake.release.set()
        await until(lambda: 3 in fake.calls)
        fake.error = None
        await job
        assert fake.calls.count(3) == 2

    # Without the retry inside the job, because that waits 30 s
    async def once(channel, db):
        try:
            return await asyncio.to_thread(fake, channel, db)
        except RuntimeError as e:
            return False, 0, str(e)
    with patch("app.scheduled_download_job._process_channel_with_recovery", once):
        run(scenario)


def test_click_runs_between_per_channel_jobs_that_follow_each_other(env):
    Session, fake, _ = env

    async def scenario(client):
        async def jobs():
            for i in (1, 2):
                await channel_download_job(i)
        task = asyncio.create_task(jobs())
        await until(lambda: fake.calls)
        await post(client, 3)
        fake.release.set()
        await task
        assert fake.calls == [1, 3, 2]

    run(scenario)


def test_waiting_clicks_survive_a_restart(env):
    """The running one is started over after a clean stop, but not after a crash."""
    Session, fake, _ = env

    async def before(client):
        for i in (3, 2):
            await post(client, i)
        await until(lambda: fake.calls)
        assert queued(Session) == [2]  # state after a crash; cannot loop on a channel that crashes the app

    run(before)  # ends with the cancellation of the worker, like a shutdown
    assert queued(Session) == [2, 3]
    assert background_downloads.pending_channel_ids() == []
    fake.release.set()

    async def after(client):
        background_downloads.resume()
        assert await pending(client) == [2, 3]
        await idle()

    run(after)
    assert fake.calls == [3, 2, 3]
    assert queued(Session) == []


def test_does_not_start_while_the_channel_is_being_deleted(env, monkeypatch):
    """With threaded deletes, the row still exists while files are removed."""
    Session, fake, _ = env
    fake.release.set()

    async def scenario(client):
        lock = asyncio.Lock()
        monkeypatch.setattr(background_downloads, "_media_delete_lock", lock)
        async with lock:
            await post(client, 1)
            await asyncio.sleep(0.1)
            assert fake.calls == []
            with Session() as db:
                db.delete(db.get(Channel, 1))
                db.commit()
        await idle()
        assert fake.calls == []

    run(scenario)


def test_channel_deleted_during_its_download(env):
    Session, fake, _ = env

    async def scenario(client):
        await post(client, 1)
        await post(client, 2)
        await until(lambda: fake.calls)
        with patch("app.api.remove_channel_from_yaml"):
            assert (await client.delete("/api/v1/channels/1")).status_code == 200
        fake.error = RuntimeError("row is gone")
        fake.release.set()
        await idle()
        assert fake.calls == [1, 2]  # the next channel is not affected

    run(scenario)
    assert history(Session, 1) == []  # no record for a channel that is gone


def test_unknown_and_disabled_channels_are_rejected(env):
    Session, fake, _ = env
    set_value(Session, Channel, Channel.id == 3, enabled=False)

    async def scenario(client):
        assert (await post(client, 99)).status_code == 404
        assert (await post(client, 3)).status_code == 400

    run(scenario)
    assert fake.calls == []


def test_default_still_waits_for_the_result(env):
    Session, fake, _ = env

    async def scenario(client):
        request = asyncio.create_task(post(client, 1, query=""))
        await until(lambda: fake.calls)
        await asyncio.sleep(0.1)
        assert not request.done()
        fake.release.set()
        data = (await request).json()
        assert (data["status"], data["success"], data["videos_downloaded"]) == ("completed", True, 2)
        assert data["download_history_id"] == 1

    run(scenario)


# --- Adding a channel -------------------------------------------------------

@pytest.fixture
def add(env, monkeypatch):
    """Add channel `name` with YouTube, the YAML file and the scheduler stubbed."""
    calls = {"yaml": [], "schedule": [], "metadata_ok": True}

    def metadata(db, channel, *args):
        channel.metadata_status = "completed" if calls["metadata_ok"] else "failed"
        db.commit()
        return calls["metadata_ok"], []

    monkeypatch.setattr(
        "app.api.youtube_service.extract_channel_info",
        lambda url: (True, {"channel_id": "UC" + url.split("@")[1], "name": url.split("@")[1]}, None),
    )
    monkeypatch.setattr("app.api.metadata_service.process_channel_metadata", metadata)
    monkeypatch.setattr("app.api.update_channel_in_yaml", lambda channel: calls["yaml"].append(channel["name"]))
    monkeypatch.setattr("app.api._sync_channel_schedule_safe", lambda channel: calls["schedule"].append(channel.name))

    async def add(client, name, **body):
        return await client.post("/api/v1/channels", json={"url": f"https://www.youtube.com/@{name}", **body})

    add.calls = calls
    return add


def test_adding_a_channel_does_not_wait_for_its_videos(env, add):
    Session, fake, request_sessions = env

    async def scenario(client):
        response = await asyncio.wait_for(add(client, "new", schedule_override="0 6 * * *"), 3)
        assert response.status_code == 200 and response.json()["metadata_status"] == "completed"
        channel_id = response.json()["id"]

        # Everything but the videos is done
        assert add.calls["yaml"] == ["new"] and add.calls["schedule"] == ["new"]
        assert await pending(client) == [channel_id]
        await until(lambda: fake.running)
        assert history(Session, channel_id) == []
        assert fake.sessions[0] not in request_sessions

        # A second attempt finds the channel instead of adding it again
        again = await add(client, "new")
        assert again.status_code == 400 and "already being monitored" in again.json()["detail"]

        fake.release.set()
        await idle()
        assert [status for _, status, _ in history(Session, channel_id)] == ["completed"]
        assert fake.calls == [channel_id]

    run(scenario)


def test_channels_added_in_a_row_are_downloaded_one_after_the_other(env, add):
    _, fake, _ = env

    async def scenario(client):
        ids = [(await asyncio.wait_for(add(client, name), 3)).json()["id"] for name in ("a", "b", "c")]
        assert await pending(client) == ids
        fake.release.set()
        await idle()
        assert fake.calls == ids and fake.max_running == 1

    run(scenario)


def test_initial_download_waits_for_a_scheduled_run(env, add):
    Session, fake, _ = env
    set_scheduler(Session, "true")

    async def scenario(client):
        channel_id = (await add(client, "new")).json()["id"]
        await asyncio.sleep(0.1)
        assert fake.calls == [] and await pending(client) == [channel_id]
        set_scheduler(Session, "false")
        fake.release.set()
        await idle()
        assert fake.calls == [channel_id]

    run(scenario)


@pytest.mark.parametrize("metadata_ok, enabled", [(False, True), (True, False)])
def test_nothing_is_downloaded_without_metadata_or_for_a_disabled_channel(env, add, metadata_ok, enabled):
    Session, fake, _ = env
    add.calls["metadata_ok"] = metadata_ok

    async def scenario(client):
        response = await add(client, "new", enabled=enabled)
        assert response.status_code == 200
        assert await pending(client) == [] and fake.calls == []
        assert history(Session, response.json()["id"]) == []
        assert add.calls["yaml"] == ["new"]

    run(scenario)


def test_channel_added_after_deleting_one_that_is_downloading_gets_its_own_run(env, add):
    """SQLite reuses the id of a deleted newest channel; the running download would then count for the new one."""
    Session, fake, _ = env

    async def scenario(client):
        wrong = (await add(client, "wrong")).json()["id"]
        await until(lambda: fake.running)
        with Session() as db:  # written by the real run when it starts
            db.add(DownloadHistory(channel_id=wrong, status="running"))
            db.commit()
        assert (await client.delete(f"/api/v1/channels/{wrong}")).status_code == 200

        right = (await add(client, "right")).json()["id"]
        assert right != wrong and await pending(client) == [wrong, right]
        fake.release.set()
        await idle()
        assert fake.calls == [wrong, right]
        assert [status for _, status, _ in history(Session, right)] == ["completed"]

    run(scenario)
