"""Tests for downloading videos again whose files were deleted (cleanup, reindex).

Each test repeats whole channel runs (discovery list, download, cleanup), because
the risk is a video that is downloaded and deleted again on every run. Only
yt-dlp itself is replaced.
"""
import asyncio
import json
import shutil
from collections import namedtuple
from unittest.mock import patch

import pytest

from app import api
from app.config import get_settings
from app.models import Channel, Download, DownloadHistory
from app.scheduled_download_job import cleanup_old_videos
from app.video_download_service import VideoDownloadService


GB = 1024 ** 3
DiskUsage = namedtuple("DiskUsage", "total used free")


class FakeYouTube:
    """A channel on YouTube, plus the app's side of it."""

    def __init__(self, db, root, monkeypatch):
        self.db, self.media = db, root / "media"
        self.listed = []     # Video ids, newest first
        self.dates = {}      # Video id -> upload date (or None)
        self.broken = set()  # Videos whose download fails
        self.fetched = []    # Every video yt-dlp was asked for
        self.disk = DiskUsage(1000 * GB, 0, 1000 * GB)  # Or an exception
        youtube = self

        class YoutubeDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def download(self, urls):
                video_id = urls[0].split("=")[1]
                youtube.fetched.append(video_id)
                if video_id not in youtube.broken:
                    folder = youtube.folder(video_id)
                    folder.mkdir(parents=True)
                    (folder / f"T [{video_id}].mkv").write_text("video")
                    info = {"id": video_id, "title": "T", "upload_date": youtube.dates[video_id]}
                    (folder / f"T [{video_id}].info.json").write_text(json.dumps(info))

        monkeypatch.setattr("yt_dlp.YoutubeDL", YoutubeDL)
        self.disk_usage = patch("app.video_download_service.shutil.disk_usage", side_effect=lambda path: self.read_disk())
        self.service = VideoDownloadService()
        self.service.media_path = str(self.media)
        self.service._wait_for_info_json_ready = lambda path: True
        self.service.get_recent_videos = lambda url, limit, channel_id: (
            True, [{"id": v, "title": "T"} for v in self.listed[:limit]], None)
        self.channel = Channel(url="u", channel_id="UC1", name="C", limit=10, directory_path=str(self.media / "C [UC1]"))
        db.add(self.channel)
        db.commit()

    def read_disk(self):
        if isinstance(self.disk, Exception):
            raise self.disk
        return self.disk

    def folder(self, video_id):
        return self.media / "C [UC1]" / "2026" / video_id

    def publish(self, *dates):
        """Publish one video per upload date, oldest first."""
        for date in dates:
            video_id = f"video{len(self.dates):06d}"
            self.dates[video_id] = date
            self.listed.insert(0, video_id)

    def set_limit(self, limit):
        self.channel.limit = limit
        self.db.commit()

    def run(self):
        """Run the channel once. Returns (fetched, reported as downloaded, skipped, files on disk)."""
        before = len(self.fetched)
        with self.disk_usage:
            success, count, _ = self.service.process_channel_downloads(self.channel, self.db)
        assert success
        asyncio.run(cleanup_old_videos(self.channel, self.db))
        run = self.db.query(DownloadHistory).order_by(DownloadHistory.id.desc()).first()
        assert run.videos_downloaded == count
        return len(self.fetched) - before, count, run.videos_skipped, len(list(self.media.rglob("*.mkv")))

    def reindex(self):
        return api._reindex_channel_media(self.channel, get_settings(), self.db)


@pytest.fixture
def youtube(db_session, tmp_path, monkeypatch):
    return FakeYouTube(db_session, tmp_path, monkeypatch)


def days(count):
    return [f"202601{day:02d}" for day in range(1, count + 1)]


def test_raising_the_limit_downloads_cleaned_up_videos_again(youtube):
    youtube.publish(*days(12))
    assert youtube.run() == (10, 10, 0, 10)
    youtube.set_limit(3)
    assert youtube.run() == (0, 0, 3, 3)

    youtube.set_limit(10)
    assert youtube.run() == (7, 7, 3, 10)
    assert youtube.run() == (0, 0, 10, 10)
    assert youtube.db.query(Download).filter(Download.deleted_at.isnot(None)).count() == 0

    # Cleanup counts the videos that came back
    youtube.publish("20260201")
    assert youtube.run() == (1, 1, 9, 10)


def test_files_missing_after_a_reindex_are_downloaded_again(youtube):
    youtube.publish(*days(12))
    youtube.run()
    for video_id in youtube.listed[2:5]:
        shutil.rmtree(youtube.folder(video_id))
    assert youtube.reindex()["missing"] == 3

    assert youtube.run() == (3, 3, 7, 10)
    assert youtube.run() == (0, 0, 10, 10)


def test_files_that_are_back_on_disk_are_not_downloaded_again(youtube, tmp_path):
    """For example a reindex while the media volume was not mounted."""
    youtube.publish(*days(12))
    youtube.run()
    youtube.media.rename(tmp_path / "unmounted")
    assert youtube.reindex()["missing"] == 10
    (tmp_path / "unmounted").rename(youtube.media)

    assert youtube.run() == (0, 0, 10, 10)
    assert youtube.db.query(Download).filter(Download.file_exists == False).count() == 0  # noqa: E712


@pytest.mark.parametrize("dates", [
    days(12),
    ["20260101"] * 12,
    [None] * 12,
    [None] * 6 + days(6),
], ids=["different-dates", "equal-dates", "no-dates", "old-ones-without-date"])
def test_video_that_cleanup_would_delete_again_is_not_downloaded_again(youtube, dates):
    """The creator hid two videos that we keep, so YouTube lists two older ones instead."""
    youtube.set_limit(5)
    youtube.publish(*dates)
    youtube.run()
    del youtube.listed[1:3]

    # Their dates are not known before the first download
    assert youtube.run() == (2, 2, 3, 5)
    for _ in range(4):
        assert youtube.run() == (0, 0, 5, 5)

    # Once there is room for them, they come back
    youtube.set_limit(7)
    assert youtube.run()[3] == 7
    assert youtube.run() == (0, 0, 7, 7)


def test_kept_video_without_date_is_not_replaced_by_an_older_one(youtube):
    """It may be new. Fetching the older one could go wrong on every run."""
    youtube.set_limit(3)
    youtube.publish("20260101", None, "20260103")
    youtube.run()
    shutil.rmtree(youtube.folder(youtube.listed[2]))
    youtube.reindex()
    youtube.set_limit(2)
    del youtube.listed[0]

    assert youtube.run() == (0, 0, 2, 2)
    assert youtube.folder(youtube.listed[0]).exists()


def test_only_as_many_old_videos_as_fit_are_downloaded(youtube):
    """Several deleted videos compete for one free place: only the newest is fetched."""
    youtube.set_limit(5)
    youtube.publish(*days(12))
    youtube.run()
    youtube.set_limit(2)
    youtube.run()
    del youtube.listed[0:2]

    youtube.set_limit(3)
    assert youtube.run() == (1, 1, 2, 3)
    assert youtube.fetched[-1] == youtube.listed[0]
    assert youtube.run() == (0, 0, 3, 3)


def test_failed_download_of_a_deleted_video_is_retried_on_the_next_run(youtube):
    youtube.publish(*days(12))
    youtube.run()
    youtube.set_limit(9)
    youtube.run()
    youtube.set_limit(10)
    video_id = youtube.listed[9]
    youtube.broken.add(video_id)

    assert youtube.run() == (1, 0, 9, 9)
    video = youtube.db.query(Download).filter(Download.video_id == video_id).one()
    assert (video.status, video.retry_count, video.deleted_at is None) == ("failed", 1, False)

    youtube.broken.clear()
    assert youtube.run() == (1, 1, 9, 10)
    assert youtube.run() == (0, 0, 10, 10)
    assert (video.status, video.retry_count, video.deleted_at) == ("completed", 0, None)


def test_new_video_that_failed_is_retried_in_a_full_channel(youtube):
    """Its date is unknown, but unlike a deleted video it may be the newest one."""
    youtube.publish(*days(12))
    youtube.run()
    youtube.publish("20260201")
    youtube.broken.add(youtube.listed[0])
    assert youtube.run() == (1, 0, 9, 10)

    youtube.broken.clear()
    assert youtube.run() == (1, 1, 9, 10)
    assert youtube.folder(youtube.listed[0]).exists()


def lower_and_raise_limit(youtube, low, high):
    youtube.set_limit(low)
    youtube.run()
    youtube.set_limit(high)
    youtube.fetched.clear()


def test_new_videos_come_before_deleted_ones(youtube):
    youtube.publish(*days(12))
    youtube.run()
    youtube.publish("20260201")
    failed = youtube.listed[0]
    youtube.broken.add(failed)
    youtube.run()
    lower_and_raise_limit(youtube, 3, 10)
    youtube.broken.clear()
    # A video that YouTube lists last, but that the app has never seen
    youtube.dates["unseen00000"] = "20260104"
    youtube.listed.insert(9, "unseen00000")

    youtube.run()
    assert youtube.fetched[:2] == [failed, "unseen00000"]
    assert len(youtube.fetched) == 7


def test_deleted_videos_come_back_in_portions(youtube):
    youtube.set_limit(28)
    youtube.publish(*days(28))
    youtube.run()
    lower_and_raise_limit(youtube, 3, 28)

    assert youtube.run() == (10, 10, 18, 13)
    assert youtube.fetched == youtube.listed[3:13]  # Newest first
    youtube.publish("20260201")                     # New videos do not count
    youtube.set_limit(29)
    assert youtube.run() == (11, 11, 18, 24)
    assert youtube.fetched[10] == youtube.listed[0]
    assert youtube.run() == (5, 5, 24, 29)
    assert youtube.run() == (0, 0, 29, 29)


def test_deleted_videos_stay_away_while_space_is_short(youtube, caplog):
    youtube.publish(*days(12))
    youtube.run()
    lower_and_raise_limit(youtube, 3, 10)
    youtube.publish("20260201")

    youtube.disk = DiskUsage(1000 * GB, 991 * GB, 9 * GB)
    assert youtube.run() == (1, 1, 9, 4)  # The new video still comes
    assert "Not downloading 6 deleted video(s) of 'C' again: the media volume is short of space" in caplog.text

    # Room for the reserve, but not for this video as well
    youtube.db.query(Download).update({Download.file_size: 2 * GB})
    youtube.db.commit()
    youtube.disk = DiskUsage(1000 * GB, 987 * GB, 13 * GB)
    assert youtube.run() == (0, 0, 10, 4)

    youtube.disk = DiskUsage(1000 * GB, 985 * GB, 15 * GB)
    assert youtube.run() == (6, 6, 4, 10)


@pytest.mark.parametrize("disk", [OSError("not supported"), DiskUsage(0, 0, 0)], ids=["error", "no-sizes"])
def test_unknown_free_space_does_not_block_downloads(youtube, disk):
    youtube.publish(*days(12))
    youtube.run()
    lower_and_raise_limit(youtube, 3, 10)
    youtube.disk = disk
    assert youtube.run() == (7, 7, 3, 10)
