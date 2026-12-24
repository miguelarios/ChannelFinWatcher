"""Deleting media must not freeze the API, and must stay as careful as before.

The app runs one event loop, so a delete that touches slow storage inside a
handler stops every other request. These tests check the cause (which thread
does the disk work, and whether other requests are answered meanwhile) rather
than wall-clock time. All media lives in tmp_path.
"""
import asyncio
import shutil
import threading
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import api, scheduled_download_job
from app.database import Base, get_db
from app.models import Channel, Download
from main import app

pytestmark = pytest.mark.asyncio

real_rmtree = shutil.rmtree


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Scratch media dir plus a file database with one session per request."""
    media = tmp_path / "media"
    media.mkdir()
    engine = create_engine(
        f"sqlite:///{tmp_path}/test.db", connect_args={"check_same_thread": False, "timeout": 15}
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(api, "get_settings", lambda: SimpleNamespace(media_dir=str(media)))
    monkeypatch.setattr(api, "remove_channel_from_yaml", lambda url: None)
    monkeypatch.setattr(api, "_remove_channel_schedule_safe", lambda channel_id: None)
    # An asyncio.Lock belongs to the loop it was first contended on, and every
    # test has its own loop. (raising=False: lets this file run on older code.)
    lock = asyncio.Lock()
    monkeypatch.setattr(api, "media_delete_lock", lock, raising=False)
    monkeypatch.setattr(scheduled_download_job, "media_delete_lock", lock, raising=False)

    yield SimpleNamespace(media=media, tmp=tmp_path, Session=Session)
    app.dependency_overrides.clear()
    engine.dispose()


def add_channel(env, n=1, videos=3, directory=None, limit=10):
    """Create a channel, its media tree (3 files per video) and its rows."""
    root = directory or env.media / f"Channel {n} [UC{n}]"
    with env.Session() as db:
        db.add(Channel(id=n, url=f"https://www.youtube.com/@c{n}", channel_id=f"UC{n}",
                       name=f"Channel {n}", limit=limit, enabled=True, directory_path=str(root)))
        for v in range(videos):
            folder = root / "Season 2025" / f"video {v}"
            folder.mkdir(parents=True)
            for ext in ("mkv", "info.json", "webp"):
                (folder / f"video.{ext}").write_text("x")
            db.add(Download(channel_id=n, video_id=f"c{n}v{v}", title=f"video {v}",
                            upload_date=f"202501{v + 1:02d}", status="completed",
                            file_exists=True, file_path=str(folder / "video.mkv")))
        db.commit()
    return root


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


class PausedRmtree:
    """shutil.rmtree that stops at the start until released, like a slow disk."""

    def __init__(self, monkeypatch):
        self.started = threading.Event()
        self.release = threading.Event()
        self.threads = []
        self.released_in_time = []
        monkeypatch.setattr(shutil, "rmtree", self)

    def __call__(self, path, *args, **kwargs):
        self.threads.append(threading.get_ident())
        self.started.set()
        # The timeout only matters when this blocks the event loop itself
        self.released_in_time.append(self.release.wait(3))
        return real_rmtree(path, *args, **kwargs)

    async def wait_started(self):
        while not self.started.is_set():
            await asyncio.sleep(0.01)


class TestApiStaysResponsive:
    async def test_other_requests_are_answered_during_delete(self, env, monkeypatch):
        root = add_channel(env)
        add_channel(env, 2)
        disk = PausedRmtree(monkeypatch)
        async with client() as c:
            delete = asyncio.create_task(c.delete("/api/v1/channels/1?delete_media=true"))
            await disk.wait_started()
            probe = await c.get("/api/v1/downloads/active")
            # Writes work too: the paused delete holds no database lock
            put = await c.put("/api/v1/channels/2", json={"limit": 7})
            # Media goes first, so the row is still there until the disk is done
            row_during_delete = (await c.get("/api/v1/channels/1")).status_code
            disk.release.set()
            response = await delete

        assert disk.released_in_time == [True], "event loop was blocked during rmtree"
        assert threading.get_ident() not in disk.threads
        assert (probe.status_code, put.status_code, row_during_delete) == (200, 200, 200)
        assert response.status_code == 200
        assert response.json() == {
            "message": "Channel 'Channel 1' deleted successfully",
            "channel_id": 1,
            "channel_name": "Channel 1",
            "media_deleted": True,
            "files_deleted": 9,
        }
        assert not root.exists()

    async def test_other_requests_are_answered_during_cleanup(self, env, monkeypatch):
        add_channel(env, videos=3, limit=1)
        disk = PausedRmtree(monkeypatch)
        with env.Session() as db:
            async with client() as c:
                cleanup = asyncio.create_task(
                    scheduled_download_job.cleanup_old_videos(db.get(Channel, 1), db))
                await disk.wait_started()
                probe = await c.get("/api/v1/downloads/active")
                disk.release.set()
                assert await cleanup == 2
        assert disk.released_in_time == [True, True], "event loop was blocked during rmtree"
        assert threading.get_ident() not in disk.threads
        assert probe.status_code == 200


class TestRequestsArrivingDuringDelete:
    async def _during_delete(self, env, monkeypatch, send):
        """Start a delete, issue send(client) while files are being removed."""
        disk = PausedRmtree(monkeypatch)
        async with client() as c:
            first = asyncio.create_task(c.delete("/api/v1/channels/1?delete_media=true"))
            await disk.wait_started()
            second = asyncio.create_task(send(c))
            await asyncio.sleep(0.2)
            assert not second.done()
            disk.release.set()
            return await first, await second, disk

    async def test_second_delete_of_same_channel_gets_404(self, env, monkeypatch):
        root = add_channel(env)
        first, second, disk = await self._during_delete(
            env, monkeypatch, lambda c: c.delete("/api/v1/channels/1?delete_media=true"))
        assert (first.status_code, second.status_code) == (200, 404)
        assert first.json()["media_deleted"] is True
        assert len(disk.threads) == 1, "only one request may remove the files"
        assert not root.exists()

    async def test_manual_download_waits_and_gets_404(self, env, monkeypatch):
        root = add_channel(env)
        started = []
        monkeypatch.setattr(api.video_download_service, "process_channel_downloads",
                            lambda channel, db: started.append(1) or (True, 0, None))
        first, second, _ = await self._during_delete(
            env, monkeypatch, lambda c: c.post("/api/v1/channels/1/download"))
        assert (first.status_code, second.status_code) == (200, 404)
        assert started == []
        assert not root.exists()

    async def test_parallel_cleanups_count_each_video_once(self, env):
        add_channel(env, videos=5, limit=2)
        with env.Session() as a, env.Session() as b:
            counts = await asyncio.gather(
                scheduled_download_job.cleanup_old_videos(a.get(Channel, 1), a),
                scheduled_download_job.cleanup_old_videos(b.get(Channel, 1), b))
        assert sorted(counts) == [0, 3]


class TestDeleteSafety:
    async def _delete(self, query="?delete_media=true"):
        async with client() as c:
            response = await c.delete(f"/api/v1/channels/1{query}")
        assert response.status_code == 200
        body = response.json()
        return body["media_deleted"], body["files_deleted"]

    @pytest.mark.parametrize("where", ["elsewhere", "media-backup", "media/../elsewhere"])
    async def test_path_outside_media_dir_is_refused(self, env, where):
        # "media-backup" shares a string prefix with "media" but is not inside it
        outside = add_channel(env, directory=env.tmp / where)
        assert await self._delete() == (False, 0)
        assert len([p for p in outside.rglob("*") if p.is_file()]) == 9
        with env.Session() as db:
            assert db.get(Channel, 1) is None

    async def test_symlinked_channel_dir_is_not_followed(self, env):
        outside = add_channel(env, directory=env.tmp / "elsewhere")
        link = env.media / "Channel 1 [UC1]"
        link.symlink_to(outside, target_is_directory=True)
        with env.Session() as db:
            db.get(Channel, 1).directory_path = str(link)
            db.commit()
        assert await self._delete() == (False, 0)
        assert link.is_symlink()
        assert len([p for p in outside.rglob("*") if p.is_file()]) == 9

    async def test_symlink_inside_channel_dir_removes_only_the_link(self, env):
        root = add_channel(env)
        keep = env.tmp / "keep"
        keep.mkdir()
        (keep / "precious.mkv").write_text("x")
        (root / "link").symlink_to(keep, target_is_directory=True)
        assert await self._delete() == (True, 9)
        assert not root.exists()
        assert (keep / "precious.mkv").exists()

    async def test_disk_error_still_deletes_the_channel(self, env, monkeypatch):
        root = add_channel(env)

        def fail(path, *args, **kwargs):
            raise PermissionError("read-only share")

        monkeypatch.setattr(shutil, "rmtree", fail)
        assert await self._delete() == (False, 0)
        assert root.exists()
        with env.Session() as db:
            assert db.get(Channel, 1) is None

    async def test_media_kept_unless_requested(self, env):
        root = add_channel(env)
        assert await self._delete("") == (False, 0)
        assert root.exists()

    async def test_directory_found_by_channel_id_when_path_not_stored(self, env):
        root = add_channel(env)
        with env.Session() as db:
            db.get(Channel, 1).directory_path = None
            db.commit()
        assert await self._delete() == (True, 9)
        assert not root.exists()
