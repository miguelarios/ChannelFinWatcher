"""Fragmented (HLS) downloads: real yt-dlp against a small local server.

Only YouTube's metadata extraction is replaced. The fragments are plain bytes in
a single format, so no ffmpeg is needed and any missing fragment is visible.
"""
import json
import threading
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest
import yt_dlp
from yt_dlp.extractor.common import InfoExtractor

from app.models import Channel, Download
from app.video_download_service import VideoDownloadService

VIDEO = {'id': 'abc-ef_hijk', 'title': 'Network timeout explained'}
FRAGMENTS = [bytes([65 + i]) * 2000 for i in range(12)]


class HLSServer(ThreadingHTTPServer):
    """Serves FRAGMENTS. failures[i] is how many times fragment i answers 503."""
    daemon_threads = True

    def __init__(self):
        super().__init__(('127.0.0.1', 0), Handler)
        self.failures = Counter()
        self.parallel_status = None  # Answer to any request beyond the first at once
        self.requests = Counter()
        self.active = self.peak = 0
        self.cond = threading.Condition()
        self.base_url = f'http://127.0.0.1:{self.server_address[1]}'


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=b''):
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.endswith('.m3u8'):
            segments = ''.join(f'#EXTINF:1,\n{i}.ts\n' for i in range(len(FRAGMENTS)))
            return self.reply(200, f'#EXTM3U\n#EXT-X-TARGETDURATION:1\n{segments}#EXT-X-ENDLIST\n'.encode())
        index, srv = int(self.path[1:-3]), self.server
        with srv.cond:
            srv.requests[index] += 1
            fail = srv.requests[index] <= srv.failures[index]
            srv.active += 1
            blocked = srv.parallel_status is not None and srv.active > 1
            srv.peak = max(srv.peak, srv.active)
            srv.cond.notify_all()
            # Hold the request until parallel ones had a chance to arrive
            if not blocked:
                srv.cond.wait_for(lambda: srv.peak >= 4 and srv.parallel_status is None,
                                  timeout=0.2 if srv.parallel_status is None else 0.05)
                srv.active -= 1
        if blocked:
            if srv.parallel_status:
                self.reply(srv.parallel_status)
            else:
                self.close_connection = True  # Drop it without an answer
            with srv.cond:
                srv.active -= 1
            return
        self.reply(503) if fail else self.reply(200, FRAGMENTS[index])


@pytest.fixture
def server():
    srv = HLSServer()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def channel(db_session):
    ch = Channel(url='https://www.youtube.com/@Test', channel_id='UC12345678901234567890',
                 name='Test', limit=5, enabled=True)
    db_session.add(ch)
    db_session.commit()
    return ch


@pytest.fixture
def service(server, tmp_path):
    class YoutubeIE(InfoExtractor):
        IE_NAME = 'youtube'
        _VALID_URL = r'https://www\.youtube\.com/watch\?v=(?P<id>.{11})'

        def _real_extract(self, url):
            return {
                **VIDEO, 'id': self._match_id(url), 'channel': 'Test', 'channel_id': 'UC12345678901234567890',
                'upload_date': '20260102', 'timestamp': 1767355200, 'duration': 12,
                'formats': [{'format_id': '95', 'ext': 'mp4', 'protocol': 'm3u8_native',
                             'url': f'{server.base_url}/v.m3u8', 'vcodec': 'avc1', 'acodec': 'mp4a'}],
            }

    class LocalYoutubeDL(yt_dlp.YoutubeDL):
        def add_default_info_extractors(self):
            self.add_info_extractor(YoutubeIE())

    with patch('app.video_download_service.get_settings') as settings, \
            patch('app.video_download_service.yt_dlp.YoutubeDL', LocalYoutubeDL), \
            patch.object(VideoDownloadService, '_download_retry_delay', staticmethod(lambda n: 0), create=True), \
            patch.object(VideoDownloadService, 'RETRY_BACKOFF_SECONDS', 0):
        settings.return_value.media_dir = str(tmp_path / 'media')
        settings.return_value.temp_dir = str(tmp_path / 'temp')
        settings.return_value.cookies_file = str(tmp_path / 'no-cookies.txt')
        svc = VideoDownloadService()
        # No politeness sleeps, system proxy or ffmpeg fixups for fake local data
        svc.download_opts.update(sleep_interval=0, max_sleep_interval=0, proxy='', fixup='never')
        yield svc


def saved_bytes(db_session):
    return Path(db_session.query(Download).one().file_path).read_bytes()


def test_fragments_download_four_at_a_time(service, server, channel, db_session):
    assert service.download_video(VIDEO, channel, db_session) == (True, None)
    assert server.peak == 4
    assert saved_bytes(db_session) == b''.join(FRAGMENTS)


def test_fragment_that_fails_once_is_retried(service, server, channel, db_session):
    server.failures.update({0: 1, 5: 1, 11: 1})
    assert service.download_video(VIDEO, channel, db_session) == (True, None)
    assert server.requests[5] == 2
    assert saved_bytes(db_session) == b''.join(FRAGMENTS)


@pytest.mark.parametrize('status', [403, 429, 0], ids=['403', '429', 'connection dropped'])
def test_server_that_blocks_parallel_requests(service, server, channel, db_session, status):
    """Every video still completes in the same run, and only two pay for the discovery."""
    server.parallel_status = status
    peaks = []
    for n in range(4):
        video = {**VIDEO, 'id': f'video-{n}_abc'}
        server.peak = 0
        assert service.download_video_with_retry(video, channel, db_session) == (True, None)
        peaks.append(server.peak)
        download = db_session.query(Download).filter_by(video_id=video['id']).one()
        assert download.retry_count == 0
        assert Path(download.file_path).read_bytes() == b''.join(FRAGMENTS)
    assert min(peaks[:2]) > 1 and peaks[2:] == [1, 1]


def test_failures_without_fragments_do_not_turn_parallel_off(service, channel, db_session):
    with patch.object(yt_dlp.YoutubeDL, 'download'):  # Fails before any fragment
        assert not service.download_video_with_retry(VIDEO, channel, db_session)[0]
    assert service._parallel_failures == 0 and not service._parallel_failed_videos


def test_missing_fragment_is_a_failed_download(service, server, channel, db_session):
    """It must not end as 'completed': completed videos are never fetched again."""
    server.failures[5] = 10 ** 6
    success, error = service.download_video_with_retry(VIDEO, channel, db_session)

    download = db_session.query(Download).one()
    assert not success
    assert (download.status, download.file_exists, download.retry_count) == ('failed', False, 1)
    # The cause, not yt-dlp's follow-up errors (which contain the video title)
    assert download.error_message == error
    assert 'HTTP Error 503' in error and 'Frag' not in error
    # First try + 5 retries, in the parallel and each of the within-run attempts
    assert server.requests[5] == 6 * (1 + 1 + service.WITHIN_RUN_RETRIES)
    # Finished fragments don't pile up in the temp folder
    assert not [p for p in Path(service.temp_path).rglob('*') if p.is_file() and 'mp4' in p.name]


def test_retry_after_failure_downloads_one_fragment_at_a_time(service, server, channel, db_session):
    """If parallel requests got us rate-limited, a retry must be as gentle as before."""
    server.failures[5] = 6
    assert not service.download_video(VIDEO, channel, db_session)[0]
    server.peak = 0
    assert service.download_video(VIDEO, channel, db_session) == (True, None)
    assert server.peak == 1
    assert saved_bytes(db_session) == b''.join(FRAGMENTS)


def test_next_attempt_does_not_trust_saved_fragment_index(service, server, channel, db_session):
    """yt-dlp can save a too high index while fragments download in parallel."""
    server.failures[5] = 6
    assert not service.download_video(VIDEO, channel, db_session)[0]
    ytdl_file, = Path(service.temp_path).rglob('*.ytdl')
    ytdl_file.write_text(json.dumps({'downloader': {'current_fragment': {'index': 8}}}))

    assert service.download_video(VIDEO, channel, db_session) == (True, None)
    assert saved_bytes(db_session) == b''.join(FRAGMENTS)


def test_only_unsafe_leftovers_of_this_video_are_discarded(service):
    folder = Path(service.temp_path) / 'Test [UC1]'
    folder.mkdir()
    unsafe = ['a [abc-ef_hijk].f1.mp4.part', 'a [abc-ef_hijk].f1.mp4.ytdl']
    keep = ['a [abc-ef_hijk].f1.mp4.part-Frag7', 'a [abc-ef_hijk].f2.mp4.part',
            'b [other_video].f1.mp4.part-Frag7',
            'b [other_video].f1.mp4.part', 'b [other_video].f1.mp4.ytdl']
    for name in unsafe + keep:
        (folder / name).touch()
    service._discard_fragment_resume_state(VIDEO['id'])
    assert sorted(p.name for p in folder.iterdir()) == sorted(keep)

    service._discard_fragment_resume_state(VIDEO['id'], include_finished=True)
    assert sorted(p.name for p in folder.iterdir()) == sorted(keep[1:])


def test_retry_wait_is_bounded():
    assert sum(VideoDownloadService._download_retry_delay(n=n) for n in range(5)) == 7.5


def test_fragment_and_retry_options_are_known_to_ytdlp(service):
    """yt-dlp ignores unknown option names without any warning."""
    known = yt_dlp.parse_options([]).ydl_opts
    ours = {key for key in service.download_opts if 'fragment' in key or 'retr' in key}
    assert ours and ours <= set(known)
