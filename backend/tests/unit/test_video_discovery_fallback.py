"""
Tests for how get_recent_videos picks between its extraction strategies.

A fake YoutubeDL answers per URL and records every extraction, so the tests can
check both the videos returned and how many strategies were burned to get them.
"""
from unittest.mock import patch

import pytest
from yt_dlp import DownloadError

from app.models import Channel, DownloadHistory
from app.video_download_service import VideoDownloadService

CHANNEL_ID = "UC1234567890123456789012"
CHANNEL_URL = "https://www.youtube.com/@TestChannel"
VIDEOS_TAB = f"https://www.youtube.com/channel/{CHANNEL_ID}/videos"
UPLOADS = f"https://www.youtube.com/playlist?list=UU{CHANNEL_ID[2:]}"

# yt-dlp lists the tabs themselves when a channel has more than a Videos tab
TABS = [{"_type": "playlist", "id": CHANNEL_ID, "title": f"Test - {tab}"} for tab in ("Videos", "Shorts")]
FAILED = None  # ignoreerrors=True makes yt-dlp return None instead of raising


def listing(count, prefix="vid"):
    """Flat yt-dlp entries for `count` videos."""
    return [{"id": f"{prefix}{i:08d}", "title": f"Video {i}", "duration": 300} for i in range(count)]


@pytest.fixture
def discover():
    """Run get_recent_videos against {url: entries | FAILED | exception}."""

    def run(answers, limit, channel_id=CHANNEL_ID):
        calls = []

        class FakeYoutubeDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download):
                calls.append((url, self.opts["extract_flat"]))
                answer = answers[url]
                if isinstance(answer, Exception):
                    raise answer
                if answer is FAILED:
                    return None
                return {"_type": "playlist", "entries": answer[:self.opts["playlistend"]]}

        with patch("app.video_download_service.yt_dlp.YoutubeDL", FakeYoutubeDL):
            result = VideoDownloadService().get_recent_videos(CHANNEL_URL, limit, channel_id)
        return result, calls

    return run


@pytest.mark.parametrize("limit", [1, 2, 3, 10])
def test_full_answer_is_accepted_at_once(discover, limit):
    (success, videos, error), calls = discover({VIDEOS_TAB: listing(50)}, limit)

    assert (success, len(videos), error) == (True, limit, None)
    assert calls == [(VIDEOS_TAB, True)]


@pytest.mark.parametrize("limit,available", [(30, 10), (100, 33)])
def test_a_third_of_the_limit_is_still_accepted_at_once(discover, limit, available):
    (_, videos, _), calls = discover({VIDEOS_TAB: listing(available)}, limit)

    assert len(videos) == available
    assert len(calls) == 1


@pytest.mark.parametrize("limit,available", [(2, 1), (10, 1), (10, 2), (30, 9), (100, 30)])
@pytest.mark.parametrize("channel_url_answer", [TABS, listing(1)], ids=["multi-tab", "single-tab"])
def test_channel_with_few_videos_returns_them(discover, limit, available, channel_url_answer):
    answers = {VIDEOS_TAB: listing(available), UPLOADS: listing(available), CHANNEL_URL: channel_url_answer}
    (success, videos, error), calls = discover(answers, limit)

    assert (success, len(videos), error) == (True, available, None)
    # Cross-checked once, without re-listing the channel URL or fetching every video
    assert calls == [(VIDEOS_TAB, True), (UPLOADS, True)]


def test_uploads_playlist_still_rescues_a_short_videos_tab(discover):
    answers = {VIDEOS_TAB: listing(2), UPLOADS: listing(50, "upl")}
    (_, videos, _), calls = discover(answers, 10)

    assert [v["id"] for v in videos] == [e["id"] for e in listing(10, "upl")]
    assert len(calls) == 2


@pytest.mark.parametrize("tab,uploads,expected", [
    (1, 2, "upl"),  # longest list wins
    (2, 1, "vid"),
    (2, 2, "vid"),  # tie: the Videos tab excludes Shorts and live streams
])
def test_longest_short_list_is_returned(discover, tab, uploads, expected):
    (_, videos, _), _ = discover({VIDEOS_TAB: listing(tab), UPLOADS: listing(uploads, "upl")}, 10)

    assert len(videos) == 2
    assert all(v["id"].startswith(expected) for v in videos)


@pytest.mark.parametrize("uploads", [
    DownloadError("This playlist is private"),
    DownloadError("The playlist does not exist"),
    DownloadError("Video unavailable"),
    DownloadError("HTTP Error 500"),
    RuntimeError("boom"),
    FAILED,
    [],
    [None],
    TABS,
], ids=str)
def test_failed_cross_check_never_loses_the_videos_found(discover, uploads):
    (success, videos, error), calls = discover({VIDEOS_TAB: listing(2), UPLOADS: uploads}, 10)

    assert (success, len(videos), error) == (True, 2, None)
    assert len(calls) == 2


def test_short_list_without_channel_id_skips_the_non_flat_repeat(discover):
    (success, videos, _), calls = discover({CHANNEL_URL: listing(2)}, 10, channel_id=None)

    assert (success, len(videos)) == (True, 2)
    assert calls == [(CHANNEL_URL, True)]


@pytest.mark.parametrize("answers,channel_id", [
    ({VIDEOS_TAB: FAILED, UPLOADS: [], CHANNEL_URL: TABS}, CHANNEL_ID),      # only Shorts and streams
    ({VIDEOS_TAB: FAILED, UPLOADS: FAILED, CHANNEL_URL: TABS}, CHANNEL_ID),
    ({CHANNEL_URL: TABS}, None),
])
def test_tabs_without_any_list_are_still_an_empty_success(discover, answers, channel_id):
    (success, videos, error), calls = discover(answers, 10, channel_id)

    assert (success, videos, error) == (True, [], None)
    assert len(calls) == len(answers)


@pytest.mark.parametrize("channel_url_answer,expected", [(listing(50), 10), (TABS, 2), (listing(1), 2)],
                         ids=["full", "tabs", "shorter"])
def test_channel_url_is_tried_when_the_videos_tab_gave_no_list(discover, channel_url_answer, expected):
    answers = {VIDEOS_TAB: FAILED, UPLOADS: listing(2, "upl"), CHANNEL_URL: channel_url_answer}
    (success, videos, _), calls = discover(answers, 10)

    assert (success, len(videos)) == (True, expected)
    assert calls == [(VIDEOS_TAB, True), (UPLOADS, True), (CHANNEL_URL, True)]


def test_permanent_error_without_videos_still_fails_at_once(discover):
    (success, videos, error), calls = discover({VIDEOS_TAB: DownloadError("This channel is private")}, 10)

    assert (success, videos) == (False, [])
    assert error.startswith("Channel error:")
    assert len(calls) == 1


def test_channel_with_limit_two_is_downloaded(db_session):
    """Whole channel run on a real database; only yt-dlp and the media download are faked."""
    channel = Channel(url=CHANNEL_URL, channel_id=CHANNEL_ID, name="Test", limit=2, enabled=True)
    db_session.add(channel)
    db_session.commit()
    service = VideoDownloadService()

    with patch("app.video_download_service.yt_dlp.YoutubeDL") as ydl, \
            patch.object(service, "download_video_with_retry", return_value=(True, None)):
        extract = ydl.return_value.__enter__.return_value.extract_info
        extract.side_effect = lambda url, download: {"entries": TABS if url == CHANNEL_URL else listing(2)}
        result = service.process_channel_downloads(channel, db_session)

    assert result == (True, 2, None)
    assert extract.call_count == 1
    history = db_session.query(DownloadHistory).one()
    assert (history.status, history.videos_found, history.videos_downloaded) == ("completed", 2, 2)
