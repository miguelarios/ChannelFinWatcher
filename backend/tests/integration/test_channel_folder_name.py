"""Downloads must be found in the folder yt-dlp really wrote to.

yt-dlp names the channel folder itself, so it can differ from channel_dir_name():
other character replacements, or a channel that was renamed on YouTube.
"""
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yt_dlp

from app.api import _reindex_channel_media
from app.models import Channel, Download
from app.scheduled_download_job import cleanup_old_videos
from app.utils import channel_dir_name
from app.video_download_service import VideoDownloadService

CHANNEL_ID = "UCfolderaaaaaaaaaaaaaaaa"
RealYoutubeDL = yt_dlp.YoutubeDL


class FakeYoutube:
    """Stands in for yt_dlp.YoutubeDL: real file naming, no network."""

    def __init__(self, channel_name):
        self.channel_name = channel_name
        self.downloaded = []

    def __call__(self, opts):
        self.ydl = RealYoutubeDL({"quiet": True, "outtmpl": opts["outtmpl"], "paths": opts["paths"]})
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def download(self, urls):
        video_id = urls[0][-11:]
        self.downloaded.append(video_id)
        info = {
            "id": video_id, "title": f"Title {video_id}", "ext": "mkv",
            "channel": self.channel_name, "channel_id": CHANNEL_ID,
            "upload_date": f"202501{video_id[-2:]}",
        }
        path = self.ydl.prepare_filename(info)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"video")
        with open(path[:-len(".mkv")] + ".info.json", "w") as f:
            json.dump(info, f)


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
        url="https://youtube.com/@folder", name="Plain", channel_id=CHANNEL_ID, limit=2, enabled=True
    )
    db_session.add(channel)
    db_session.commit()
    return channel


def video(day):
    return {"id": f"video0000{day:02d}", "title": f"Video {day}"}


def run(service, youtube, channel, db, days):
    """One download run in which YouTube lists the given videos."""
    with patch("app.video_download_service.yt_dlp.YoutubeDL", youtube), \
            patch.object(service, "get_recent_videos", return_value=(True, [video(d) for d in days], None)):
        return service.process_channel_downloads(channel, db)


def files_on_disk(service):
    return sorted(f[-16:-5] for _, _, files in os.walk(service.media_path) for f in files if f.endswith(".mkv"))


@pytest.mark.parametrize("name", ["AC/DC", "What? Kids: Songs", 'A*B "C" <D>|E', "Acme Inc.", "[!x] Kids [UC]"])
@pytest.mark.asyncio
async def test_special_channel_names_download_once_and_are_cleaned_up(service, channel, db_session, name):
    channel.name = name
    youtube = FakeYoutube(name)

    assert run(service, youtube, channel, db_session, [2, 1]) == (True, 2, None)
    assert run(service, youtube, channel, db_session, [3, 2]) == (True, 1, None)
    assert youtube.downloaded == ["video000002", "video000001", "video000003"]

    assert await cleanup_old_videos(channel, db_session) == 1
    assert files_on_disk(service) == ["video000002", "video000003"]


@pytest.mark.asyncio
async def test_channel_renamed_on_youtube(service, channel, db_session):
    """The database keeps the old name; new videos go to a second folder."""
    run(service, FakeYoutube("Plain"), channel, db_session, [2, 1])

    assert run(service, FakeYoutube("New Name"), channel, db_session, [3, 2]) == (True, 1, None)
    assert len(os.listdir(service.media_path)) == 2

    # Reindex scans one folder only. It must not call the video in the other one missing.
    channel.directory_path = os.path.join(service.media_path, channel_dir_name(channel))
    stats = _reindex_channel_media(channel, SimpleNamespace(media_dir=service.media_path), db_session)
    assert stats["missing"] == 0

    assert await cleanup_old_videos(channel, db_session) == 1
    assert files_on_disk(service) == ["video000002", "video000003"]


def test_reindex_still_reports_deleted_files(service, channel, db_session):
    run(service, FakeYoutube("Plain"), channel, db_session, [1])
    os.remove(db_session.query(Download).one().file_path)
    channel.directory_path = os.path.join(service.media_path, channel_dir_name(channel))
    for name in os.listdir(channel.directory_path):
        os.rename(os.path.join(channel.directory_path, name), os.path.join(service.temp_path, name))

    stats = _reindex_channel_media(channel, SimpleNamespace(media_dir=service.media_path), db_session)
    assert stats["missing"] == 1


@pytest.mark.parametrize("retry_count", [1, VideoDownloadService.MAX_AUTO_RETRIES])
@pytest.mark.parametrize("file_exists", [False, True])  # True after a reindex
def test_wrongly_failed_videos_recover_without_download(
    service, channel, db_session, retry_count, file_exists
):
    channel.name = "AC/DC"
    youtube = FakeYoutube("AC/DC")
    youtube(service.download_opts).download(["https://www.youtube.com/watch?v=video000001"])
    youtube.downloaded.clear()
    db_session.add(Download(
        channel_id=channel.id, video_id="video000001", title="Video 1", status="failed",
        retry_count=retry_count, file_exists=file_exists,
    ))
    db_session.commit()

    assert run(service, youtube, channel, db_session, [1]) == (True, 1, None)

    download = db_session.query(Download).one()
    assert youtube.downloaded == []
    assert (download.status, download.file_exists, download.retry_count) == ("completed", True, 0)
    assert download.upload_date == "20250101"
    assert os.path.exists(download.file_path)


def test_media_root_is_not_listed_when_the_expected_folder_has_the_video(service, channel, db_session):
    """Listing the media root can be slow on a NAS, so normal channels must not pay for it."""
    run(service, FakeYoutube("Plain"), channel, db_session, [1])

    with patch("app.video_download_service.os.listdir") as listdir:
        assert service._find_channel_video("video000001", channel, service.media_path)
    listdir.assert_not_called()


def test_other_channels_folders_are_ignored(service, channel):
    other = os.path.join(service.media_path, "Plain [UCotheraaaaaaaaaaaaaaaaa]")
    os.makedirs(other)
    open(os.path.join(other, "x [video000001].mkv"), "w").close()

    assert service._find_channel_video("video000001", channel, service.media_path) is None
