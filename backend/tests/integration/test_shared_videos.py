"""
Videos that YouTube lists in several channels, and database errors within a run.

downloads.video_id is unique over all channels. A second channel that lists the same
video used to violate that, and because the whole scheduled run shares one session,
every later channel failed as well.
"""
import asyncio
import json
import os
import random
from datetime import datetime
from collections import Counter
from unittest.mock import patch

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker

import app.scheduled_download_job as job
from app.models import ApplicationSettings, Channel, Download, DownloadHistory
from app.utils import channel_dir_name
from app.video_download_service import VideoDownloadService


DELETED = datetime(2026, 1, 3)  # Set by the cleanup of the owner


class FakeYoutubeDL:
    """Writes the files that yt-dlp would write, into the folder of the video's host channel."""
    hosts = {}       # video_id -> folder name
    downloaded = []  # video IDs, in order
    dates = {}       # video_id -> upload date, or None if yt-dlp reports none
    before_download = None

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def download(self, urls):
        video_id = urls[0].split('v=')[1]
        if FakeYoutubeDL.before_download:
            FakeYoutubeDL.before_download(video_id)
        FakeYoutubeDL.downloaded.append(video_id)
        folder = os.path.join(self.opts['paths']['home'], self.hosts[video_id], '2026', f'x [{video_id}]')
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f'x [{video_id}].mkv')
        with open(path, 'wb') as f:
            f.write(b'complete')
        with open(path[:-4] + '.info.json', 'w') as f:
            json.dump({'title': video_id, 'upload_date': self.dates.get(video_id, '20260102')}, f)
        for hook in self.opts['post_hooks']:
            hook(path)


class Library:
    """Channels, their listings on YouTube, and the real scheduled job."""

    def __init__(self, session_factory, db, service):
        self.session_factory, self.db, self.service = session_factory, db, service
        self.listings = {}

    def add_channel(self, name, video_ids=(), **fields):
        channel = Channel(url=f'https://www.youtube.com/@{name}', channel_id=f'UC{name}', name=name,
                          **{'limit': 10, 'enabled': True, **fields})
        self.db.add(channel)
        self.db.commit()
        self.listings[f'UC{name}'] = list(video_ids)
        for video_id in video_ids:
            FakeYoutubeDL.hosts.setdefault(video_id, channel_dir_name(channel))
        return channel

    def add_download(self, channel, video_id, **fields):
        download = Download(channel_id=channel.id, video_id=video_id, title=video_id, **fields)
        self.db.add(download)
        self.db.commit()
        return download

    def run(self):
        """Run the scheduled job; returns {channel name: (status, downloaded, skipped)}."""
        last_id = max([h.id for h in self.db.query(DownloadHistory)], default=0)
        asyncio.run(job.scheduled_download_job())
        self.db.rollback()
        self.db.expire_all()
        names = {c.id: c.name for c in self.db.query(Channel)}
        return {
            names.get(h.channel_id): (h.status, h.videos_downloaded, h.videos_skipped)
            for h in self.db.query(DownloadHistory).filter(DownloadHistory.id > last_id).order_by(DownloadHistory.id)
        }

    def owners(self):
        self.db.expire_all()
        return {d.video_id: (d.channel.name, d.status) for d in self.db.query(Download)}

    def kept(self):
        self.db.expire_all()
        return {d.video_id for d in self.db.query(Download) if d.status == 'completed' and d.file_exists}


@pytest.fixture
def library(db_engine, db_session, tmp_path):
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=db_engine)
    FakeYoutubeDL.hosts, FakeYoutubeDL.downloaded, FakeYoutubeDL.before_download = {}, [], None
    FakeYoutubeDL.dates = {}

    async def no_wait(seconds):
        pass

    with patch('app.video_download_service.get_settings') as settings:
        settings.return_value.media_dir = str(tmp_path / 'media')
        settings.return_value.temp_dir = str(tmp_path / 'temp')
        settings.return_value.cookies_file = str(tmp_path / 'cookies.txt')
        service = VideoDownloadService()
        service._wait_for_info_json_ready = lambda *args, **kwargs: True  # Saves 0.2 s per video
        library = Library(session_factory, db_session, service)
        service.get_recent_videos = lambda url, limit=10, channel_id=None, **kw: (
            True, [{'id': v, 'title': v} for v in library.listings[channel_id]], None)
        with patch.object(job, 'video_download_service', service), \
                patch.object(job, 'SessionLocal', session_factory), \
                patch.object(job.asyncio, 'sleep', no_wait), \
                patch('app.video_download_service.yt_dlp.YoutubeDL', FakeYoutubeDL):
            yield library


def lock_value(library):
    return library.db.query(ApplicationSettings).filter_by(key='scheduled_downloads_running').one().value


class TestSharedVideos:

    def test_every_channel_and_every_other_video_is_processed(self, library):
        """Both channels list the videos for the first time, in the same run."""
        library.add_channel('A', ['shared00001', 'shared00002', 'ownA0000001'])
        library.add_channel('B', ['shared00001', 'ownB0000001', 'shared00002'])
        library.add_channel('OnlyShared', ['shared00002', 'shared00001'])
        library.add_channel('Last', ['ownL0000001'])

        assert library.run() == {
            'A': ('completed', 3, 0), 'B': ('completed', 1, 2),
            'OnlyShared': ('completed', 0, 2), 'Last': ('completed', 1, 0),
        }
        assert library.run() == {
            'A': ('completed', 0, 3), 'B': ('completed', 0, 3),
            'OnlyShared': ('completed', 0, 2), 'Last': ('completed', 0, 1),
        }
        assert len(FakeYoutubeDL.downloaded) == len(set(FakeYoutubeDL.downloaded)) == 5
        assert lock_value(library) == 'false'

    @pytest.mark.parametrize('owner_enabled, record, taken_over', [
        (True, dict(status='completed', file_exists=True), False),
        (False, dict(status='completed', file_exists=True), False),
        (True, dict(status='failed', file_exists=False), False),    # The owner retries it
        (True, dict(status='failed', file_exists=False, retry_count=5), False),
        (False, dict(status='failed', file_exists=False), True),    # Nobody would retry it
        (True, dict(status='completed', file_exists=False), True),  # The file is gone
        (True, dict(status='completed', file_exists=False, upload_date='20260102', deleted_at=DELETED), True),
        (True, dict(status='completed', file_exists=False, deleted_at=DELETED), False),  # No date: might not stay
        (False, dict(status='downloading'), True),
    ])
    def test_video_is_taken_over_only_if_the_owner_does_not_keep_it(self, library, owner_enabled, record, taken_over):
        # The owner itself no longer lists the video
        owner = library.add_channel('Owner', enabled=owner_enabled)
        library.add_download(owner, 'shared00001', **record)
        library.add_channel('Other', ['shared00001'])

        for _ in range(2):
            assert library.run()['Other'][0] == 'completed'

        assert library.owners() == {
            'shared00001': ('Other', 'completed') if taken_over else ('Owner', record['status'])
        }
        assert FakeYoutubeDL.downloaded == (['shared00001'] if taken_over else [])

    def test_video_of_a_deleted_channel_is_downloaded(self, library, test_client):
        owner = library.add_channel('Owner', ['shared00001'])
        library.add_channel('Other', ['shared00001'])
        library.run()
        assert library.owners()['shared00001'][0] == 'Owner'

        with patch('app.api.remove_channel_from_yaml'), patch('app.api._remove_channel_schedule_safe'):
            assert test_client.delete(f'/api/v1/channels/{owner.id}').status_code == 200

        assert library.run() == {'Other': ('completed', 1, 0)}
        assert library.owners() == {'shared00001': ('Other', 'completed')}

    def test_video_recorded_by_a_concurrent_run_after_the_check(self, library):
        """The check cannot see it, so the unique constraint reports it."""
        manual = library.add_channel('Manual', enabled=False)
        manual_id = manual.id
        library.add_channel('B', ['shared00001', 'ownB0000001'])
        library.add_channel('Last', ['ownL0000001'])

        inserted = []

        def insert_first(session, flush_context, instances):
            if not inserted and any(getattr(o, 'video_id', None) == 'shared00001' for o in session.new):
                inserted.append(True)
                session.execute(text(
                    "INSERT INTO downloads (channel_id, video_id, title, status, retry_count, file_exists)"
                    f" VALUES ({manual_id}, 'shared00001', 't', 'downloading', 0, 1)"))
                session.connection().connection.commit()

        event.listen(library.session_factory, 'before_flush', insert_first)

        assert library.run() == {'B': ('completed', 1, 1), 'Last': ('completed', 1, 0)}
        assert library.owners()['shared00001'] == ('Manual', 'downloading')

    def test_collaboration_in_the_folder_of_an_unmonitored_host(self, library):
        """yt-dlp names the folder after the host; the record must still point to the file."""
        FakeYoutubeDL.hosts['shared00001'] = 'Host [UChost]'
        channel = library.add_channel('Guest', ['shared00001'], limit=1)
        assert library.run() == {'Guest': ('completed', 1, 0)}
        path = library.db.query(Download).one().file_path
        assert 'Host [UChost]' in path and os.path.exists(path)

        # So the channel limit applies to it
        FakeYoutubeDL.hosts['newer000001'] = channel_dir_name(channel)
        library.listings['UCGuest'] = ['newer000001']
        library.db.query(Download).update({'upload_date': '20200101'})
        library.db.commit()
        library.run()
        assert not os.path.exists(path)

    @pytest.mark.parametrize('path', [
        'outside/a/b/x [shared00001]/x [shared00001].mkv',      # Not in the library
        'media/../outside/a/x [shared00001]/x [shared00001].mkv',
        'media/x [shared00001].mkv',                            # Its folder is the library itself
        'media/Host/x [shared00001].mkv',                       # ... a channel
        'media/Host/2026/x [shared00001].mkv',                  # ... a season
        'media/Host/2026/other/x [shared00001].mkv',            # ... of another video
        'media/link/2026/x [shared00001]/x [shared00001].mkv',  # Outside through a symlink
    ])
    def test_a_path_that_cleanup_must_not_touch_is_not_recorded(self, library, tmp_path, path):
        """Cleanup deletes the folder that contains the recorded file."""
        (tmp_path / 'outside').mkdir()
        (tmp_path / 'media' / 'link').symlink_to(tmp_path / 'outside')
        library.add_channel('Guest', ['shared00001'])

        def download(self, urls):
            os.makedirs(os.path.dirname(tmp_path / path), exist_ok=True)
            (tmp_path / path).write_bytes(b'complete')
            self.opts['post_hooks'][0](str(tmp_path / path))

        with patch.object(FakeYoutubeDL, 'download', download):
            library.run()

        record = library.db.query(Download).one()
        assert (record.status, record.file_path) == ('failed', None)

    def test_take_over_never_loses_the_old_record(self, library, db_engine):
        """It is one UPDATE: if that fails, the old record is unchanged."""
        owner = library.add_channel('Owner')
        library.add_download(owner, 'shared00001', status='completed', file_exists=False,
                             upload_date='20260102', deleted_at=DELETED)
        library.add_channel('Other', ['shared00001'])
        before = library.db.execute(text('SELECT * FROM downloads')).one()
        failing, statements = [True], []

        @event.listens_for(db_engine, 'before_cursor_execute', retval=True)
        def fail(conn, cursor, sql, parameters, context, executemany):
            if 'downloads' in sql and not sql.startswith('SELECT'):
                statements.append(sql.split()[0])
                if failing:
                    return 'INSERT INTO channels (name) VALUES (NULL)', ()  # A real IntegrityError
            return sql, parameters

        library.run()
        assert statements == ['UPDATE']
        assert library.db.execute(text('SELECT * FROM downloads')).one() == before

        failing.clear()
        library.run()
        after = library.db.query(Download).one()
        assert set(statements) == {'UPDATE'}
        assert (after.id, after.channel.name, after.status) == (before.id, 'Other', 'completed')
        assert after.deleted_at is None

    def test_reindex_ignores_a_video_of_another_channel(self, library, test_client):
        FakeYoutubeDL.hosts['shared00001'] = 'B [UCB]'
        library.add_channel('A', ['shared00001'])
        host = library.add_channel('B', ['ownB0000001'])
        library.run()
        assert library.owners()['shared00001'][0] == 'A'

        with patch('app.api.get_settings') as settings:
            settings.return_value.media_dir = library.service.media_path
            response = test_client.post(f'/api/v1/channels/{host.id}/reindex')

        assert response.status_code == 200, response.text
        assert response.json()['added'] == 0


class TestNoRepeatedDownloads:
    """A video that no cleanup keeps must not be passed from channel to channel forever."""

    @pytest.mark.parametrize('date', ['20260101', '20260105', None])  # Older, equal, unknown
    @pytest.mark.parametrize('limits', [(1, 1), (3, 3), (1, 3), (3, 1), (2, 2, 2), (1, 2, 3)])
    def test_video_that_every_cleanup_deletes_is_downloaded_once(self, library, limits, date):
        FakeYoutubeDL.dates['shared00001'] = date
        for n, limit in enumerate(limits):
            channel = library.add_channel(f'C{n}', ['shared00001'], limit=limit)
            for i in range(limit):  # Videos we keep, but YouTube no longer lists
                library.add_download(channel, f'hidden{n}{i:04}', status='completed', upload_date='20260105')

        for _ in range(6):
            library.run()

        # With an equal date it may stay, but then no other channel needs it
        assert FakeYoutubeDL.downloaded == ['shared00001']

    def test_larger_limit_still_gets_what_a_smaller_one_deleted(self, library):
        videos = [f'video00000{i}' for i in range(5)]  # Newest first
        FakeYoutubeDL.dates = {v: f'2026010{9 - i}' for i, v in enumerate(videos)}
        small = library.add_channel('Small', videos[:4], limit=4)
        large = library.add_channel('Large', limit=5)
        FakeYoutubeDL.hosts[videos[4]] = channel_dir_name(large)
        library.run()

        small.limit = 2
        library.db.commit()
        library.listings.update(UCSmall=videos[:2], UCLarge=videos)
        for _ in range(3):
            library.run()

        assert Counter(FakeYoutubeDL.downloaded) == {
            videos[0]: 1, videos[1]: 1, videos[2]: 2, videos[3]: 2, videos[4]: 1}
        assert library.kept() == set(videos)

    @pytest.mark.parametrize('seed', range(60))
    def test_unchanged_runs_settle(self, library, seed):
        rng = random.Random(seed)
        channels = [library.add_channel(f'C{n}', limit=rng.randint(1, 4)) for n in range(rng.choice([2, 3]))]
        videos = []  # (video_id, sort position on YouTube, youtube IDs of the channels that list it)

        def upload(count):
            for _ in range(count):
                video_id, day = f'video{len(videos):06}', rng.randint(1, 9)
                FakeYoutubeDL.dates[video_id] = rng.choice([f'2026010{day}'] * 5 + [None])
                listed_by = rng.sample(channels, rng.randint(1, len(channels)))
                FakeYoutubeDL.hosts[video_id] = channel_dir_name(listed_by[0])
                videos.append((video_id, day, {c.channel_id for c in listed_by}))

        def publish(hidden):
            for channel in channels:
                visible = [v for v in videos if channel.channel_id in v[2] and v[0] not in hidden]
                visible.sort(key=lambda v: v[1], reverse=True)
                library.listings[channel.channel_id] = [v[0] for v in visible[:channel.limit]]

        upload(12)
        publish(hidden=())
        library.run()

        # Creators hide and upload videos, and the user changes limits
        upload(3)
        for channel in channels:
            channel.limit = rng.randint(1, 4)
        library.db.commit()
        publish(hidden=rng.sample([v[0] for v in videos], 5))

        FakeYoutubeDL.downloaded.clear()
        for _ in range(3):
            library.run()
        settled = list(FakeYoutubeDL.downloaded)
        for _ in range(3):
            library.run()

        assert FakeYoutubeDL.downloaded == settled
        # A second download is only worth it if another channel then keeps the video
        repeated = {v for v, count in Counter(settled).items() if count > 1}
        assert max(Counter(settled).values(), default=0) <= 2
        assert repeated <= library.kept()


class TestInterruptedMove:

    def test_unfinished_record_with_a_file_on_disk(self, library):
        """The app was killed while a video was copied from temp/ to media/."""
        channel = library.add_channel('A', ['killed00001', 'ownA0000001'])
        library.add_channel('Last', ['ownL0000001'])
        library.add_download(channel, 'killed00001', status='downloading')
        folder = os.path.join(library.service.media_path, channel_dir_name(channel), '2026', 'x [killed00001]')
        os.makedirs(folder)
        with open(os.path.join(folder, 'x [killed00001].mkv'), 'wb') as f:
            f.write(b'comp')
        with open(os.path.join(folder, 'x [killed00001].info.json'), 'w') as f:
            json.dump({'title': 't', 'upload_date': '20260101'}, f)

        assert library.run() == {'A': ('completed', 2, 0), 'Last': ('completed', 1, 0)}
        assert library.owners()['killed00001'] == ('A', 'completed')


class TestDatabaseErrorIsolation:

    @pytest.mark.parametrize('statement', [
        'INSERT INTO download_history', 'UPDATE download_history', 'INSERT INTO downloads',
        'UPDATE downloads', 'SELECT downloads',
    ])
    def test_error_in_one_channel_does_not_reach_the_next(self, library, db_engine, statement):
        """The statement keeps failing while the second channel is processed."""
        library.add_channel('First', ['first000001'])
        bad = library.add_channel('Bad', ['bad00000001'])
        library.add_channel('Third', ['third000001'])
        library.add_channel('Last', ['last0000001'])
        bad_youtube_id, active = bad.channel_id, []
        process = library.service.process_channel_downloads

        def process_with_errors(channel, db):
            active[:] = [1] if channel.channel_id == bad_youtube_id else []
            try:
                return process(channel, db)
            finally:
                active.clear()

        @event.listens_for(db_engine, 'before_cursor_execute', retval=True)
        def fail(conn, cursor, sql, parameters, context, executemany):
            if active and sql.startswith(statement):
                sql = 'INSERT INTO channels (name) VALUES (NULL)'  # A real IntegrityError
                parameters = ()
            return sql, parameters

        library.service.process_channel_downloads = process_with_errors
        results = library.run()

        assert [results[n] for n in ('First', 'Third', 'Last')] == [('completed', 1, 0)] * 3
        assert lock_value(library) == 'false'

    def test_channel_deleted_during_the_run(self, library):
        library.add_channel('First', ['first000001'])
        gone = library.add_channel('Gone', ['gone0000001'])
        library.add_channel('Last', ['last0000001'])
        gone_id = gone.id

        def delete_channel(video_id):
            with library.session_factory() as other:
                other.query(Channel).filter(Channel.id == gone_id).delete()
                other.commit()

        FakeYoutubeDL.before_download = lambda video_id: video_id == 'first000001' and delete_channel(video_id)

        results = library.run()

        assert results['First'] == results['Last'] == ('completed', 1, 0)
        assert lock_value(library) == 'false'
