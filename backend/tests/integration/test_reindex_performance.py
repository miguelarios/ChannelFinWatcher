"""Reindex must not do per-file work (ffprobe spawn, SQL query) for sidecar files.

A video folder holds ~5 files (.mkv, .info.json, .webp, .en.vtt, .nfo). Probing
each one made reindexing a channel after losing the database take minutes.
These tests count spawns and queries instead of measuring time.
"""
import json
import os
import subprocess
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from app.models import Channel, Download

SIDECARS = ('.info.json', '.webp', '.en.vtt', '.nfo')


def _video_id(i):
    return f"vid{i:08d}"


def _add_video(channel_dir, i, title=True):
    base = f"S2024E0101000{i} - Video {i} [{_video_id(i)}]"
    folder = channel_dir / "Season 2024" / base
    folder.mkdir(parents=True)
    for ext in ('.mkv',) + SIDECARS:
        (folder / f"{base}{ext}").write_text("x")
    info = {"title": f"Video {i}", "upload_date": "20240101"} if title else {}
    (folder / f"{base}.info.json").write_text(json.dumps(info))
    return folder / f"{base}.mkv"


@pytest.fixture
def channel_dir(tmp_path):
    path = tmp_path / "Test [UC1]"
    path.mkdir()
    return path


@pytest.fixture
def channel(db_session, channel_dir):
    channel = Channel(url="https://www.youtube.com/@Test", channel_id="UC1",
                      name="Test", directory_path=str(channel_dir))
    db_session.add(channel)
    db_session.commit()
    return channel


@pytest.fixture
def probed(monkeypatch):
    """Record the files passed to ffprobe; every probe finds no title."""
    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(os.path.basename(cmd[-1]))
        return SimpleNamespace(returncode=0, stdout='{"format": {}}', stderr='')

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def _reindex(test_client, channel):
    response = test_client.post(f"/api/v1/channels/{channel.id}/reindex")
    assert response.status_code == 200, response.text
    return response.json()


def test_orphaned_videos_are_added_without_probing_sidecars(
    test_client, db_session, channel, channel_dir, probed
):
    paths = [_add_video(channel_dir, i) for i in range(3)]

    stats = _reindex(test_client, channel)

    assert probed == []
    assert stats["added"] == 3
    # Existing quirk, kept on purpose: each sidecar of a new video is "skipped"
    assert stats["skipped"] == 3 * len(SIDECARS)
    rows = db_session.query(Download).order_by(Download.video_id).all()
    assert [(r.title, r.upload_date, r.file_path) for r in rows] == [
        (f"Video {i}", "20240101", str(path)) for i, path in enumerate(paths)
    ]


def test_video_without_info_title_is_still_probed(
    test_client, channel, channel_dir, probed
):
    """The embedded-title fallback must keep working for the video file itself."""
    path = _add_video(channel_dir, 0, title=False)

    _reindex(test_client, channel)

    assert probed == [path.name]


def test_query_count_does_not_grow_with_known_videos(
    test_client, db_session, db_engine, channel, channel_dir, probed
):
    queries = []
    event.listen(db_engine, "before_cursor_execute", lambda *args: queries.append(args[2]))

    def count_after_adding(ids):
        for i in ids:
            path = _add_video(channel_dir, i)
            db_session.add(Download(channel_id=channel.id, video_id=_video_id(i), title="t",
                                    status="completed", file_exists=True, file_path=str(path)))
        db_session.commit()
        queries.clear()
        _reindex(test_client, channel)
        return len(queries)

    assert count_after_adding(range(1)) == count_after_adding(range(1, 6))


def test_row_created_by_a_download_during_reindex_is_not_added_twice(
    test_client, db_session, channel, channel_dir, probed, monkeypatch
):
    """Downloads use a different lock, so their rows can appear mid-reindex."""
    _add_video(channel_dir, 0)
    real_walk = os.walk

    def walk_with_concurrent_download(*args, **kwargs):
        db_session.add(Download(channel_id=channel.id, video_id=_video_id(0),
                                title="From download", status="completed", file_exists=True))
        db_session.commit()
        yield from real_walk(*args, **kwargs)

    monkeypatch.setattr("app.api.os.walk", walk_with_concurrent_download)

    stats = _reindex(test_client, channel)

    assert stats["added"] == 0
    assert [d.title for d in db_session.query(Download)] == ["From download"]
