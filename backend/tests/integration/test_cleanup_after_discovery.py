"""
Channel runs whose discovery used to fail never reached cleanup. These run the
real process_channel_downloads and cleanup_old_videos on a real media tree and
check that only videos beyond the limit go, never the ones YouTube just listed.
"""
import asyncio
from unittest.mock import patch

import pytest

from app.models import Channel, Download
from app.scheduled_download_job import cleanup_old_videos
from app.video_download_service import VideoDownloadService

CHANNEL_ID = "UC1234567890123456789012"


def vid(n):
    return f"vid{n:08d}"


@pytest.fixture
def run_channel(db_session, tmp_path):
    """
    Put videos 1 (oldest) to N on disk, then run a channel against a listing.

    Rows are created newest first, the order in which the app downloads them.
    Returns the numbers of the videos still on disk.
    """

    def run(on_disk, listed, limit, undated=()):
        channel = Channel(url="https://www.youtube.com/@Test", channel_id=CHANNEL_ID, name="Test",
                          limit=limit, enabled=True)
        db_session.add(channel)
        db_session.commit()

        def store(n):
            folder = tmp_path / "2025" / vid(n)
            folder.mkdir(parents=True)
            (folder / f"{vid(n)}.mkv").write_bytes(b"x")
            db_session.add(Download(
                channel_id=channel.id, video_id=vid(n), title=f"Video {n}", status="completed",
                file_exists=True, file_path=str(folder / f"{vid(n)}.mkv"),
                upload_date=None if n in undated else f"202501{n:02d}"))
            db_session.commit()

        for n in sorted(on_disk, reverse=True):
            store(n)
        orphan = tmp_path / "2025" / "no database row"
        orphan.mkdir()

        def download(info, _channel, _db):
            store(int(info["id"][3:]))
            return True, None

        service = VideoDownloadService()
        entries = [{"id": vid(n), "title": f"Video {n}", "duration": 300} for n in listed]
        with patch("app.video_download_service.yt_dlp.YoutubeDL") as ydl, \
                patch.object(service, "download_video_with_retry", side_effect=download):
            ydl.return_value.__enter__.return_value.extract_info.side_effect = \
                lambda url, download: {"entries": list(entries)}
            success, _, _ = service.process_channel_downloads(channel, db_session)
        assert success
        asyncio.run(cleanup_old_videos(channel, db_session))

        assert orphan.exists()  # Files the database doesn't know are never touched
        return sorted(int(d.name[3:]) for d in orphan.parent.iterdir() if d != orphan)

    return run


ALL = range(1, 11)


def test_lowered_limit_keeps_the_newest(run_channel):
    assert run_channel(ALL, listed=[10, 9], limit=2) == [9, 10]


@pytest.mark.parametrize("undated", [ALL, [9, 10], [1, 2, 10]], ids=["all", "listed", "mixed"])
def test_listed_videos_without_upload_date_are_kept(run_channel, undated):
    assert run_channel(ALL, listed=[10, 9], limit=2, undated=undated) == [9, 10]


def test_new_download_without_upload_date_is_kept(run_channel):
    assert run_channel([8, 9], listed=[10, 9], limit=2, undated=[10]) == [9, 10]


@pytest.mark.parametrize("on_disk", [ALL, range(4, 11)], ids=["at limit", "below limit"])
def test_short_list_removes_nothing_within_the_limit(run_channel, on_disk):
    assert run_channel(on_disk, listed=[10, 9], limit=10) == list(on_disk)


def test_short_list_with_a_new_video_removes_only_the_oldest(run_channel):
    assert run_channel(ALL, listed=[11, 10], limit=10) == list(range(2, 12))


def test_short_list_of_old_videos_does_not_push_out_newer_ones(run_channel):
    """The channel took its newer videos offline: the saved copies stay."""
    assert run_channel(range(3, 13), listed=[2, 1], limit=10) == list(range(3, 13))
