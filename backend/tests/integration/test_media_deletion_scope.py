"""Deleting media must only ever remove what was asked for.

Downloads get a folder per video, but reindexed or hand-placed files can lie
loose in a season or channel folder. Real files in tmp_path, real functions.
"""
import json
from types import SimpleNamespace

import pytest

from app import api, metadata_service as metadata_module, scheduled_download_job
from app.api import _reindex_channel_media
from app.models import Channel, Download
from app.scheduled_download_job import cleanup_old_videos


@pytest.fixture
def media(tmp_path, monkeypatch):
    root = tmp_path / "media"
    root.mkdir()
    settings = SimpleNamespace(media_dir=str(root))
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    # raising=False: lets this file run on older code
    monkeypatch.setattr(scheduled_download_job, "get_settings", lambda: settings, raising=False)
    monkeypatch.setattr(api, "remove_channel_from_yaml", lambda url: None)
    monkeypatch.setattr(api, "_remove_channel_schedule_safe", lambda channel_id: None)
    return root


def video_id(n):
    return f"loosevid{n:03d}"


def put_video(folder, n, name=None):
    """Write a video with the sidecars yt-dlp and the app create."""
    folder.mkdir(parents=True, exist_ok=True)
    stem = name or f"Video {n} [{video_id(n)}]"
    for ext in ("mkv", "nfo", "webp", "en.vtt"):
        (folder / f"{stem}.{ext}").write_text("x")
    (folder / f"{stem}.info.json").write_text(json.dumps({"title": f"v{n}", "upload_date": f"202401{n + 1:02d}"}))


def reindexed_channel(db, media, directory, limit):
    channel = Channel(id=1, url="https://www.youtube.com/@c", channel_id="UC1", name="C",
                      limit=limit, directory_path=str(directory))
    db.add(channel)
    db.commit()
    _reindex_channel_media(channel, SimpleNamespace(media_dir=str(media)), db)
    return channel


def ids_on_disk(root):
    return {p.name.split("[")[1][:11] for p in root.rglob("*.mkv")}


def assert_db_matches_disk(db, root):
    rows = db.query(Download).filter(Download.file_exists == True).all()  # noqa: E712
    assert {r.video_id for r in rows} == ids_on_disk(root)


@pytest.mark.asyncio
class TestCleanupScope:
    @pytest.mark.parametrize("folder", ["Season 2024", "2024", "", "My favourites"])
    async def test_loose_videos_next_to_the_deleted_one_survive(self, db_session, media, folder):
        root = media / "C [UC1]"
        for n in range(3):
            put_video(root / folder, n)
        (root / folder / "season.nfo").write_text("x")
        channel = reindexed_channel(db_session, media, root, limit=2)

        assert await cleanup_old_videos(channel, db_session) == 1

        assert ids_on_disk(root) == {video_id(1), video_id(2)}
        assert not list(root.rglob(f"*{video_id(0)}*")), "sidecars of the deleted video must go"
        assert len(list(root.rglob("*.info.json"))) == 2
        assert (root / folder / "season.nfo").exists()
        assert_db_matches_disk(db_session, root)

    async def test_loose_video_next_to_normal_video_folders(self, db_session, media):
        season = media / "C [UC1]" / "Season 2024"
        put_video(season, 0)
        for n in (1, 2):
            put_video(season / f"Video {n} [{video_id(n)}]", n)
        channel = reindexed_channel(db_session, media, season.parent, limit=2)

        assert await cleanup_old_videos(channel, db_session) == 1

        assert ids_on_disk(season) == {video_id(1), video_id(2)}
        assert_db_matches_disk(db_session, season)

    async def test_own_folder_is_removed_completely(self, db_session, media):
        season = media / "C [UC1]" / "Season 2024"
        for n in range(2):
            folder = season / f"Video {n} [{video_id(n)}]"
            put_video(folder, n)
            (folder / "poster.jpg").write_text("x")
        channel = reindexed_channel(db_session, media, season.parent, limit=1)

        assert await cleanup_old_videos(channel, db_session) == 1

        assert [p.name for p in season.iterdir()] == [f"Video 1 [{video_id(1)}]"]

    async def test_other_video_inside_an_own_folder_survives(self, db_session, media):
        folder = media / "C [UC1]" / "Season 2024" / f"Video 0 [{video_id(0)}]"
        put_video(folder, 0)
        put_video(folder, 1)
        channel = reindexed_channel(db_session, media, media / "C [UC1]", limit=1)

        assert await cleanup_old_videos(channel, db_session) == 1

        assert ids_on_disk(media) == {video_id(1)}

    async def test_only_loose_video_leaves_the_season_and_channel_folder(self, db_session, media):
        root = media / "C [UC1]"
        put_video(root / "Season 2024", 0)
        put_video(root / "Season 2025", 1)
        channel = reindexed_channel(db_session, media, root, limit=1)

        assert await cleanup_old_videos(channel, db_session) == 1

        assert list((root / "Season 2024").iterdir()) == []
        assert ids_on_disk(root) == {video_id(1)}

    async def test_symlink_out_of_the_media_folder_is_not_followed(self, db_session, media, tmp_path):
        outside = tmp_path / "outside"
        for n in range(2):
            put_video(outside / f"Video {n} [{video_id(n)}]", n)
        (media / "C [UC1]").symlink_to(outside, target_is_directory=True)
        channel = reindexed_channel(db_session, media, media / "C [UC1]", limit=1)

        await cleanup_old_videos(channel, db_session)

        assert ids_on_disk(outside) == {video_id(0), video_id(1)}


class TestFailedAddRollback:
    def fail_metadata(self, monkeypatch, db, during=lambda path: None):
        def extract(url, path, *args):
            during(path)
            return False, None, "YouTube said no"

        youtube = metadata_module.youtube_service
        monkeypatch.setattr(youtube, "extract_channel_info",
                            lambda url, *a: (True, {"name": "C", "channel_id": "UC1"}, None))
        monkeypatch.setattr(youtube, "extract_channel_metadata_full", extract)
        channel = Channel(id=1, url="https://www.youtube.com/@c", channel_id="UC1", name="C", limit=5)
        db.add(channel)
        db.commit()
        success, _ = metadata_module.metadata_service.process_channel_metadata(db, channel, channel.url)
        assert success is False

    @pytest.fixture(autouse=True)
    def media_root(self, media, monkeypatch):
        monkeypatch.setattr(metadata_module.metadata_service, "media_root", str(media))

    def test_videos_of_a_channel_added_again_survive(self, db_session, media, monkeypatch):
        put_video(media / "C [UC1]" / "Season 2024", 0)
        self.fail_metadata(monkeypatch, db_session)
        assert ids_on_disk(media) == {video_id(0)}

    def test_video_downloaded_meanwhile_survives(self, db_session, media, monkeypatch):
        self.fail_metadata(monkeypatch, db_session,
                           lambda path: put_video(media / "C [UC1]" / "Season 2024", 0))
        assert ids_on_disk(media) == {video_id(0)}

    def test_new_folder_is_still_removed(self, db_session, media, monkeypatch):
        def half_done(path):
            (media / "C [UC1]" / "C [UC1].info.json").write_text("{}")

        self.fail_metadata(monkeypatch, db_session, half_done)
        assert not (media / "C [UC1]").exists()


def test_channel_delete_refuses_the_media_folder_itself(test_client, db_session, media):
    put_video(media / "Other [UC2]", 0)
    db_session.add(Channel(id=1, url="https://www.youtube.com/@c", channel_id="UC1", name="C",
                           limit=5, directory_path=str(media)))
    db_session.commit()

    response = test_client.delete("/api/v1/channels/1?delete_media=true")

    assert response.json()["media_deleted"] is False
    assert ids_on_disk(media) == {video_id(0)}
