"""Tests for ending downloads when the app stops (container stop or restart).

yt-dlp itself is real, apart from the YouTube extractor: it downloads from a
local server that sends data endlessly slowly, so only the shutdown ends it.
"""
import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
import yt_dlp
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from yt_dlp.extractor.common import InfoExtractor

from app import scheduled_download_job as job_module
from app.database import Base
from app.models import ApplicationSettings, Channel, Download, DownloadHistory
from app.video_download_service import (
    INTERRUPTED_ERROR, VideoDownloadService, mark_interrupted_downloads,
)


class SlowFile(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "100000000")
        self.end_headers()
        try:
            for _ in range(200):  # 20 seconds at most
                self.wfile.write(b"x" * 4096)
                time.sleep(0.1)
        except OSError:
            pass  # the client went away

    def log_message(self, *args):
        pass


@pytest.fixture
def file_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowFile)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/v.mp4"
    server.shutdown()


@pytest.fixture
def env(tmp_path, file_url, monkeypatch):
    """Two channels with two new videos each, and a service of its own."""
    class LocalIE(InfoExtractor):
        IE_NAME = "youtube"
        _VALID_URL = r"https://www\.youtube\.com/watch\?v=(?P<id>.+)"

        def _real_extract(self, url):
            return {"id": self._match_id(url), "title": "T", "upload_date": "20260101",
                    "url": file_url, "ext": "mp4"}

    class LocalYoutubeDL(yt_dlp.YoutubeDL):
        def __init__(self, params=None, auto_init=True):
            super().__init__(params, auto_init=False)
            self.add_info_extractor(LocalIE(self))

    engine = create_engine(f"sqlite:///{tmp_path}/t.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with Session() as db:
        for i in (1, 2):
            db.add(Channel(id=i, url=f"https://www.youtube.com/@c{i}", channel_id=f"UC{i}", name=f"C{i}", limit=5))
        db.commit()

    service = VideoDownloadService()
    service.media_path = str(tmp_path / "media")
    service.download_opts["paths"] = {"home": service.media_path, "temp": str(tmp_path / "temp")}
    service.get_recent_videos = lambda url, limit, channel_id: (
        True, [{"id": f"{channel_id}-{i}", "title": "T"} for i in (1, 2)], None)
    monkeypatch.setattr(yt_dlp, "YoutubeDL", LocalYoutubeDL)
    monkeypatch.setattr(job_module, "SessionLocal", Session)
    monkeypatch.setattr(job_module, "video_download_service", service)
    yield Session, service, tmp_path
    engine.dispose()


async def until(condition):
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


def rows(Session, model):
    with Session() as db:
        return db.query(model).order_by(model.id).all()


def test_scheduled_run_ends_during_a_download_and_records_it(env):
    Session, service, tmp_path = env

    async def scenario():
        job = asyncio.create_task(job_module.scheduled_download_job())
        await until(lambda: list(tmp_path.glob("temp/**/*.part")))
        with patch("app.notification_service.send_notification") as notify:
            started = time.monotonic()
            await service.stop()
            await asyncio.wait([job], timeout=1)
        assert time.monotonic() - started < 3  # the transfer would take 20 s
        assert job.cancelled()
        assert notify.call_count == 0  # a restart is not a failure to report

    asyncio.run(scenario())  # returns only when the download thread has ended

    # Only the video that was being downloaded is recorded, and it can be retried
    [video] = rows(Session, Download)
    assert (video.video_id, video.status, video.file_exists) == ("UC1-1", "failed", False)
    assert (video.error_message, video.retry_count) == (INTERRUPTED_ERROR, 0)
    [run] = rows(Session, DownloadHistory)
    assert (run.channel_id, run.status, run.error_message) == (1, "failed", INTERRUPTED_ERROR)
    assert run.completed_at is not None
    with Session() as db:
        flag = db.query(ApplicationSettings).filter_by(key="scheduled_downloads_running").one()
        assert flag.value == "false"
    assert list(tmp_path.glob("temp/**/*.part"))  # the next run continues from here


def test_finished_transfer_is_still_merged_and_recorded(env):
    """Only the transfer is cut off, never the work on the finished file."""
    Session, service, _ = env
    downloading, stopping = threading.Event(), threading.Event()

    class PostProcessing:
        def __init__(self, params):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def download(self, urls):
            downloading.set()
            stopping.wait(5)
            time.sleep(0.3)  # merging: no progress reports any more

    async def scenario():
        with patch("yt_dlp.YoutubeDL", PostProcessing), \
                patch.object(service, "_find_video_file_path", return_value=__file__), \
                patch.object(service, "_wait_for_info_json_ready", return_value=False), \
                patch("app.video_download_service.get_nfo_service"):
            job = asyncio.create_task(job_module.scheduled_download_job())
            await until(downloading.is_set)
            asyncio.get_running_loop().call_later(0.1, stopping.set)
            await service.stop()
            await asyncio.wait([job], timeout=1)

    asyncio.run(scenario())
    assert [(v.video_id, v.status) for v in rows(Session, Download)] == [("UC1-1", "completed")]
    [run] = rows(Session, DownloadHistory)
    assert (run.status, run.videos_downloaded) == ("failed", 1)


def test_no_new_run_starts_while_stopping(env):
    Session, service, _ = env

    async def scenario():
        await service.stop()
        await asyncio.wait([asyncio.create_task(job_module.scheduled_download_job())], timeout=5)

    asyncio.run(scenario())
    assert rows(Session, DownloadHistory) == rows(Session, Download) == []


def test_startup_marks_what_a_killed_process_left_behind(db_session):
    db_session.add(Channel(id=1, url="u", channel_id="UC1", name="C1", limit=5))
    for i, status in enumerate(("downloading", "completed", "failed")):
        db_session.add(Download(channel_id=1, video_id=status, title="T", status=status, retry_count=i))
        db_session.add(DownloadHistory(channel_id=1, status="running" if i == 0 else status))
    db_session.commit()

    assert mark_interrupted_downloads(db_session) == 1

    videos = {v.video_id: (v.status, v.error_message) for v in db_session.query(Download)}
    assert videos["downloading"] == ("failed", INTERRUPTED_ERROR)
    assert videos["completed"] == ("completed", None)
    assert videos["failed"] == ("failed", None)
    runs = db_session.query(DownloadHistory).order_by(DownloadHistory.id).all()
    assert [r.status for r in runs] == ["failed", "completed", "failed"]
