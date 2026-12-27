"""
A video whose copy from temp/ to the library was cut off because the app was killed.

yt-dlp accepts any file that is already in the library, so the cut-off file has to go
first. These tests are mostly about never removing any other file.
"""
import os
import threading
from unittest.mock import patch

import pytest

from app.models import Channel, Download
from app.video_download_service import VideoDownloadService

VIDEO_ID = 'cutoff00001'
NAME = f'Channel [UC1]/Season 2026/x [{VIDEO_ID}]/x [{VIDEO_ID}].mkv'
FINISHED = bytes(range(256)) * 8192  # 2 MB, more than one block of the comparison


@pytest.fixture
def make_service(tmp_path):
    def make(media='media', temp='temp'):
        with patch('app.video_download_service.get_settings') as settings:
            settings.return_value.media_dir = str(tmp_path / media)
            settings.return_value.temp_dir = str(tmp_path / temp)
            settings.return_value.cookies_file = str(tmp_path / 'cookies.txt')
            return VideoDownloadService()
    return make


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


@pytest.mark.parametrize('size', [0, 1000, 1024 * 1024, len(FINISHED) - 1])
def test_cut_off_copy_is_removed(make_service, tmp_path, size):
    copy = write(tmp_path / 'media' / NAME, FINISHED[:size])
    finished = write(tmp_path / 'temp' / NAME, FINISHED)
    make_service()._remove_cut_off_copy(VIDEO_ID)
    assert not copy.exists()
    assert finished.read_bytes() == FINISHED


@pytest.mark.parametrize('content', [
    FINISHED,                                  # Killed after the copy, before temp was cleared
    FINISHED + b'more',                        # temp has an old, shorter leftover
    b'another version',                        # temp has an old, longer leftover (other quality)
    FINISHED[:1500000] + b'x',                 # Differs only at the end
    FINISHED[:1000] + bytes(500000),           # Zeros after a power cut
])
def test_any_other_library_file_is_kept(make_service, tmp_path, content):
    library_file = write(tmp_path / 'media' / NAME, content)
    write(tmp_path / 'temp' / NAME, FINISHED)
    make_service()._remove_cut_off_copy(VIDEO_ID)
    assert library_file.read_bytes() == content


@pytest.mark.parametrize('temp_name', [
    NAME + '.part',                            # Download not finished
    NAME.replace('.mkv', '.f137.mp4'),         # Not merged yet
    NAME.replace('Channel [UC1]', 'Other [UC2]'),
    NAME.replace(VIDEO_ID, 'another0001'),
])
def test_only_the_same_path_in_temp_counts(make_service, tmp_path, temp_name):
    library_file = write(tmp_path / 'media' / NAME, FINISHED[:1000])
    write(tmp_path / 'temp' / temp_name, FINISHED)
    make_service()._remove_cut_off_copy(VIDEO_ID)
    assert library_file.exists()


@pytest.mark.parametrize('media, temp', [('same', 'same'), ('media', 'media/.temp'), ('temp/media', 'temp')])
def test_same_or_nested_folders(make_service, tmp_path, media, temp):
    library_file = write(tmp_path / media / NAME, FINISHED)
    if temp != media:
        write(tmp_path / temp / 'unrelated' / NAME, FINISHED + b'more')
    make_service(media, temp)._remove_cut_off_copy(VIDEO_ID)
    assert library_file.read_bytes() == FINISHED


def test_symlinks_are_left_alone(make_service, tmp_path):
    service = make_service()
    finished = write(tmp_path / 'temp' / NAME, FINISHED)
    elsewhere = write(tmp_path / 'elsewhere.mkv', FINISHED[:1000])
    link = tmp_path / 'media' / NAME
    link.parent.mkdir(parents=True)

    link.symlink_to(elsewhere)
    service._remove_cut_off_copy(VIDEO_ID)
    assert link.is_symlink() and elsewhere.exists()

    # Both names lead to the same file
    link.unlink()
    link.symlink_to(finished)
    service._remove_cut_off_copy(VIDEO_ID)
    assert link.is_symlink() and finished.exists()

    link.unlink()
    os.link(finished, link)
    service._remove_cut_off_copy(VIDEO_ID)
    assert link.exists() and finished.exists()


def test_file_that_another_run_is_copying_is_kept(make_service, tmp_path, db_session):
    """The half-copied file of a running download looks like one left by a kill."""
    service = make_service()
    channel = Channel(url='u', channel_id='UC1', name='Channel', limit=10, enabled=True)
    db_session.add(channel)
    db_session.commit()
    db_session.add(Download(channel_id=channel.id, video_id=VIDEO_ID, title='x', status='downloading'))
    db_session.commit()
    copying, checked = threading.Event(), threading.Event()
    calls = []

    def download_video(video_info, *args):
        calls.append(video_info['id'])
        write(tmp_path / 'temp' / NAME, FINISHED)
        write(tmp_path / 'media' / NAME, FINISHED[:1000])
        copying.set()
        assert checked.wait(10)
        return True, None

    video = {'id': VIDEO_ID, 'title': 'x'}
    with patch.object(service, 'download_video', download_video):
        run = threading.Thread(target=service._download_exclusively, args=(video, None, None))
        run.start()
        assert copying.wait(10)

        second = service.download_video_with_retry(video, channel, db_session)

        assert (tmp_path / 'media' / NAME).exists()
        checked.set()
        run.join()

    assert second == (False, service.HANDLED_ELSEWHERE)
    assert calls == [VIDEO_ID]
    assert db_session.query(Download).one().retry_count == 0  # Not counted as a failure

    # Once that run has ended (or was killed) the video can be repaired
    service._remove_cut_off_copy(VIDEO_ID)
    assert not (tmp_path / 'media' / NAME).exists()
    assert service._videos_in_progress == {}


def test_repaired_before_yt_dlp_looks(make_service, tmp_path, db_session):
    service = make_service()
    copy = write(tmp_path / 'media' / NAME, FINISHED[:1000])
    write(tmp_path / 'temp' / NAME, FINISHED)
    channel = Channel(url='u', channel_id='UC1', name='Channel', limit=10, enabled=True)
    db_session.add(channel)
    db_session.commit()
    seen = []

    def download_video(*args):
        seen.append(copy.exists())
        return True, None

    with patch.object(service, 'download_video', download_video):
        service.download_video_with_retry({'id': VIDEO_ID, 'title': 'x'}, channel, db_session)
    assert seen == [False]
