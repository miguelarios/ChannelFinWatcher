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
        self.requests = Counter()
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
        srv.requests[index] += 1
        fail = srv.requests[index] <= srv.failures[index]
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
                **VIDEO, 'channel': 'Test', 'channel_id': 'UC12345678901234567890',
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


def test_fragment_that_fails_once_is_retried(service, server, channel, db_session):
    server.failures.update({0: 1, 5: 1, 11: 1})
    assert service.download_video(VIDEO, channel, db_session) == (True, None)
    assert server.requests[5] == 2
    assert saved_bytes(db_session) == b''.join(FRAGMENTS)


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
    # First try + 5 retries, in each of the within-run attempts
    assert server.requests[5] == 6 * (1 + service.WITHIN_RUN_RETRIES)
    # Finished fragments don't pile up in the temp folder
    assert not [p for p in Path(service.temp_path).rglob('*') if p.is_file() and 'mp4' in p.name]


def test_next_attempt_resumes_without_losing_fragments(service, server, channel, db_session):
    server.failures[5] = 6
    assert not service.download_video(VIDEO, channel, db_session)[0]
    assert service.download_video(VIDEO, channel, db_session) == (True, None)
    assert server.requests[4] == 1  # Resumed, not restarted
    assert saved_bytes(db_session) == b''.join(FRAGMENTS)


def test_cleanup_only_deletes_fragments_of_this_video(service):
    folder = Path(service.temp_path) / 'Test [UC1]'
    folder.mkdir()
    delete = ['a [abc-ef_hijk].f1.mp4.part', 'a [abc-ef_hijk].f1.mp4.ytdl',
              'a [abc-ef_hijk].f1.mp4.part-Frag7.part']
    keep = ['a [abc-ef_hijk].f2.mp4.part', 'b [other_video].f1.mp4.part',
            'b [other_video].f1.mp4.part-Frag7', 'b [other_video].f1.mp4.ytdl']
    for name in delete + keep:
        (folder / name).touch()
    service._discard_partial_fragments(VIDEO['id'])
    assert sorted(p.name for p in folder.iterdir()) == sorted(keep)


def test_retry_wait_is_bounded():
    assert sum(VideoDownloadService._download_retry_delay(n=n) for n in range(5)) == 7.5


def test_fragment_and_retry_options_are_known_to_ytdlp(service):
    """yt-dlp ignores unknown option names without any warning."""
    known = yt_dlp.parse_options([]).ydl_opts
    ours = {key for key in service.download_opts if 'fragment' in key or 'retr' in key}
    assert ours and ours <= set(known)
