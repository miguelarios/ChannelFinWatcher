"""Running live streams and upcoming premieres are skipped until they are finished videos.

A running stream would be recorded until it ends (never, for a 24/7 stream) while
no other channel can update. A premiere would use up its automatic retries.
"""
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.models import Channel, Download
from app.video_download_service import VideoDownloadService

VIDEO_ID = "video000001"


@pytest.fixture
def service(tmp_path):
    settings = SimpleNamespace(
        media_dir=str(tmp_path / "media"), temp_dir=str(tmp_path / "temp"),
        cookies_file=str(tmp_path / "none.txt"),
    )
    with patch("app.video_download_service.get_settings", return_value=settings):
        yield VideoDownloadService()


@pytest.fixture
def channel(db_session):
    channel = Channel(
        url="https://youtube.com/@live", name="Live", channel_id="UCliveaaaaaaaaaaaaaaaaaa", limit=5, enabled=True
    )
    db_session.add(channel)
    db_session.commit()
    return channel


def entry(video_id, live_status=None):
    """A video as yt-dlp's flat listing returns it."""
    return {
        "_type": "url", "id": video_id, "url": f"https://www.youtube.com/watch?v={video_id}",
        "title": f"Title {video_id}", "live_status": live_status,
    }


def run(service, channel, db, entries):
    """One channel run with the given listing. Returns the listings made and the ids sent to download."""
    listings, downloads = [], []

    def extract_info(self, url, download=True):
        listings.append(url)
        return {"_type": "playlist", "entries": entries}

    def download_video(video_info, channel, db):
        downloads.append(video_info["id"])
        return True, None

    with patch("app.video_download_service.yt_dlp.YoutubeDL.extract_info", extract_info), \
            patch.object(service, "download_video", side_effect=download_video):
        success, _, error = service.process_channel_downloads(channel, db)
    assert (success, error) == (True, None)
    return listings, downloads


@pytest.mark.parametrize("live_status", ["is_live", "is_upcoming"])
def test_unfinished_video_is_skipped_until_it_is_finished(service, channel, db_session, live_status):
    others = [entry(f"video00001{n}") for n in range(2)]
    other_ids = [e["id"] for e in others]

    # More runs than the automatic retry limit: none of them may count as a failure
    for _ in range(VideoDownloadService.MAX_AUTO_RETRIES + 1):
        listings, downloads = run(service, channel, db_session, [entry(VIDEO_ID, live_status)] + others)
        assert downloads == other_ids
        # The skipped video must not make the listing look too short (2 of 5) and start the fallbacks
        assert len(listings) == 1
    assert db_session.query(Download).count() == 0

    _, downloads = run(service, channel, db_session, [entry(VIDEO_ID, "was_live")] + others)
    assert downloads == [VIDEO_ID] + other_ids


def download(service, channel, db, live_status):
    """Real yt-dlp download; only the YouTube page extraction is replaced."""
    extracted = {
        "id": VIDEO_ID, "title": "Stream", "channel": "Live", "channel_id": channel.channel_id,
        "upload_date": "20250101", "live_status": live_status,
        "formats": [{"format_id": "1", "url": "http://127.0.0.1:9/video.mp4", "ext": "mp4"}],
    }
    fetched = []

    def dl(self, filename, info, *args, **kwargs):
        fetched.append(info["id"])
        os.makedirs(os.path.dirname(filename), exist_ok=True)
        with open(filename, "wb") as f:
            f.write(b"video")
        return True, True

    with patch("yt_dlp.extractor.youtube.YoutubeIE._real_extract", return_value=extracted), \
            patch("app.video_download_service.yt_dlp.YoutubeDL.dl", dl):
        success, error = service.download_video_with_retry({"id": VIDEO_ID, "title": "Stream"}, channel, db)
    return success, error, fetched


@pytest.mark.parametrize("live_status", ["is_live", "is_upcoming"])
def test_download_step_refuses_unfinished_video_the_listing_missed(service, channel, db_session, live_status):
    success, error, fetched = download(service, channel, db_session, live_status)

    assert fetched == []
    assert db_session.query(Download).count() == 0
    assert (success, error) == (False, service.UNFINISHED_LIVE_MESSAGE)


@pytest.mark.parametrize("live_status", ["was_live", "not_live", None])
def test_finished_streams_and_videos_download(service, channel, db_session, live_status):
    success, error, fetched = download(service, channel, db_session, live_status)

    assert (success, error, fetched) == (True, None, [VIDEO_ID])
    assert db_session.query(Download).one().status == "completed"


def test_skip_keeps_an_earlier_failed_record_and_its_retry_count(service, channel, db_session):
    db_session.add(Download(
        channel_id=channel.id, video_id=VIDEO_ID, title="Stream", status="failed",
        error_message="Earlier error", retry_count=2, file_exists=False,
    ))
    db_session.commit()

    download(service, channel, db_session, "is_live")

    record = db_session.query(Download).one()
    assert (record.status, record.error_message, record.retry_count) == ("failed", "Earlier error", 2)
