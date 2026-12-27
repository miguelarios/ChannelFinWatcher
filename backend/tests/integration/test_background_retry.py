"""Tests for background retries of failed downloads.

Uses the setup of test_background_download: one event loop, a real file
database and a stand-in for the actual download.
"""
import asyncio
from datetime import datetime
from unittest.mock import patch

import pytest

from app import background_downloads
from app.models import Channel, Download
from tests.integration.test_background_download import (  # noqa: F401 (env is a fixture)
    env, post, run, set_scheduler, set_value, until,
)

SERVICE = "app.video_download_service.video_download_service.download_video_with_retry"


@pytest.fixture
def retries(env):
    """Failed video 1..4: two per channel, the higher id is the newer one."""
    Session, fake, _ = env
    calls, outcome = [], {}

    def download(video_info, channel, db):
        calls.append(video_info["id"])
        fake.release.wait(5)
        row = db.query(Download).filter(Download.video_id == video_info["id"]).one()
        row.status = "failed" if video_info["id"] in outcome else "completed"
        row.file_exists = row.status == "completed"
        row.upload_date = row.created_at.strftime("%Y%m%d")
        db.commit()
        return row.file_exists, outcome.get(video_info["id"])

    with Session() as db:
        for i in (1, 2, 3, 4):
            db.add(Download(id=i, channel_id=1 + i % 2, video_id=f"v{i}", title=f"V{i}", status="failed",
                            file_exists=False, retry_count=5, created_at=datetime(2026, 1, i, 12)))
        db.commit()
    with patch(SERVICE, side_effect=download):
        yield Session, fake, calls, outcome


async def retry_all(client, query=""):
    return (await client.post(f"/api/v1/downloads/retry-failed{query}")).json()["queued"]


async def state(client):
    return (await client.get("/api/v1/downloads/active")).json()["retries"]


async def drained():
    await until(lambda: not background_downloads._pending_retries)


def rows(Session):
    with Session() as db:
        return {d.id: (d.status, d.retry_count) for d in db.query(Download)}


def test_retries_all_one_at_a_time_newest_first(retries):
    Session, fake, calls, outcome = retries
    outcome["v2"] = "Video unavailable"

    async def scenario(client):
        assert await retry_all(client) == 4
        await until(lambda: calls)
        assert calls == ["v4"]
        assert await state(client) == {"pending": [4, 3, 2, 1], "downloaded": 0, "failed": 0, "skipped": 0}

        # A second click adds nothing
        assert await retry_all(client) == 0

        fake.release.set()
        await drained()
        assert calls == ["v4", "v3", "v2", "v1"]
        assert await state(client) == {"pending": [], "downloaded": 3, "failed": 1, "skipped": 0}

    run(scenario)
    assert rows(Session) == {1: ("completed", 0), 2: ("failed", 0), 3: ("completed", 0), 4: ("completed", 0)}


def test_channel_filter_and_disabled_channels(retries):
    Session, fake, calls, _ = retries
    fake.release.set()
    set_value(Session, Channel, Channel.id == 2, enabled=False)

    async def scenario(client):
        assert await retry_all(client, "?channel_id=2") == 0
        assert await retry_all(client) == 2
        await drained()
        assert calls == ["v4", "v2"]

    run(scenario)


def test_single_retry_answers_at_once_and_is_queued_once(retries):
    Session, fake, calls, _ = retries

    async def scenario(client):
        for i in (1, 2, 1):
            response = await client.post(f"/api/v1/downloads/{i}/retry?background=true")
            assert response.status_code == 200
            assert response.json()["success"] is None
        await until(lambda: calls)
        assert (await state(client))["pending"] == [1, 2]
        fake.release.set()
        await drained()
        assert calls == ["v1", "v2"]
        assert (await client.post("/api/v1/downloads/1/retry?background=true")).status_code == 400

    run(scenario)


def test_everything_is_checked_again_at_its_turn(retries):
    Session, fake, calls, _ = retries

    async def scenario(client):
        await retry_all(client)
        await until(lambda: calls)
        set_value(Session, Download, Download.id == 3, status="completed")  # e.g. by a scheduled run
        set_value(Session, Channel, Channel.id == 1, enabled=False)  # video 2
        with Session() as db:
            db.delete(db.get(Download, 1))
            db.commit()
        fake.release.set()
        await drained()
        assert calls == ["v4"]
        assert (await state(client))["skipped"] == 3

    run(scenario)


def test_waits_for_scheduled_job_and_lets_channels_go_first(retries):
    Session, fake, calls, _ = retries
    fake.calls = calls  # channel runs and retries in one list
    set_scheduler(Session, "true")

    async def scenario(client):
        await retry_all(client)
        await asyncio.sleep(0.1)
        assert calls == []
        set_scheduler(Session, "false")
        await until(lambda: calls)
        assert (await post(client, 3)).json()["status"] == "queued"
        await asyncio.sleep(0.1)
        assert calls == ["v4"]  # the channel does not run at the same time
        fake.release.set()
        await drained()
        assert calls == ["v4", 3, "v3", "v2", "v1"]

    run(scenario)


def test_does_not_download_what_the_next_cleanup_would_delete(retries):
    """With a limit of 1, only the newest failed video of a channel is kept."""
    Session, fake, calls, _ = retries
    fake.release.set()
    for channel_id in (1, 2):
        set_value(Session, Channel, Channel.id == channel_id, limit=1)

    async def scenario(client):
        await retry_all(client)
        await drained()
        assert calls == ["v4", "v3"]
        assert (await state(client))["skipped"] == 2
        with Session() as db:
            assert "already has 1 newer videos" in db.get(Download, 1).error_message

        # Asking for exactly this video still works, as before
        await client.post("/api/v1/downloads/1/retry?background=true")
        await drained()
        assert calls == ["v4", "v3", "v1"]

    run(scenario)


def test_unexpected_error_does_not_stop_the_queue(retries):
    async def scenario(client):
        with patch(SERVICE, side_effect=RuntimeError("disk full")) as service:
            await retry_all(client)
            await drained()
        assert service.call_count == 4
        assert (await state(client))["failed"] == 4

    run(scenario)
