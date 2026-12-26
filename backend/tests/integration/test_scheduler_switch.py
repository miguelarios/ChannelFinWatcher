"""Turning the scheduler off must stop the scheduled runs, not only change the setting.

Real SchedulerService with a real job store, real jobs and the real endpoints;
only the YouTube download is replaced. Each `life` is one run of the app.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import scheduled_download_job, scheduler_service
from app.database import Base, get_db
from app.models import ApplicationSettings, Channel
from app.scheduled_download_job import video_download_service
from main import app

MAIN, OWN = "main_download_job", "channel_download_job_2"


@pytest.fixture
def state(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/app.db", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        db.add(ApplicationSettings(key="cron_schedule", value="0 6 * * *"))
        db.add(ApplicationSettings(key="scheduler_enabled", value="true"))
        db.add(Channel(id=1, url="https://www.youtube.com/@one", channel_id="UC1", name="Global", limit=5))
        db.add(Channel(id=2, url="https://www.youtube.com/@two", channel_id="UC2", name="Own", limit=5, schedule_override="0 7 * * *"))
        db.commit()
    monkeypatch.setattr(scheduler_service, "SessionLocal", Session)
    monkeypatch.setattr(scheduled_download_job, "SessionLocal", Session)
    monkeypatch.setattr(scheduler_service.settings, "scheduler_database_url", f"sqlite:///{tmp_path}/jobs.db")
    monkeypatch.setattr(scheduler_service.settings, "scheduler_timezone", "UTC")

    def override_get_db():
        with Session() as db:
            yield db
    app.dependency_overrides[get_db] = override_get_db
    yield Session
    app.dependency_overrides.clear()
    engine.dispose()


@pytest.fixture
def downloads(monkeypatch):
    done = []

    def process(channel, db):
        done.append(channel.name)
        return True, 0, None
    monkeypatch.setattr(video_download_service, "process_channel_downloads", process)
    return done


def life(monkeypatch, *steps):
    """Start the app's scheduler, do the steps, stop it."""
    async def main():
        service = scheduler_service.SchedulerService()
        monkeypatch.setattr(scheduler_service, "scheduler_service", service)
        await service.start()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for step in steps:
                result = await step(service, client)
        await service.shutdown()
        await asyncio.sleep(0)
        return result
    return asyncio.run(main())


async def due_time_arrives(service, client):
    """Let the time come at which both jobs are due, and wait for them."""
    for i, job_id in enumerate((MAIN, OWN)):
        service.scheduler.modify_job(job_id, next_run_time=datetime.now(timezone.utc) + timedelta(seconds=0.1 + i / 2))
    await asyncio.sleep(1.2)


def switch(enabled):
    async def step(service, client):
        response = await client.put("/api/v1/scheduler/enable", json={"enabled": enabled})
        assert response.status_code == 200
    return step


async def status(service, client):
    return (await client.get("/api/v1/scheduler/status")).json()


async def wait_a_moment(service, client):
    await asyncio.sleep(0.5)


def test_scheduled_runs_happen_when_on(state, downloads, monkeypatch):
    life(monkeypatch, due_time_arrives)
    assert downloads == ["Global", "Own"]


def test_off_stops_all_scheduled_runs_at_once(state, downloads, monkeypatch):
    life(monkeypatch, switch(False), due_time_arrives)
    assert downloads == []


def test_off_survives_a_restart(state, downloads, monkeypatch):
    life(monkeypatch, switch(False))
    life(monkeypatch, due_time_arrives)
    assert downloads == []


def test_schedule_changed_while_off_does_not_run(state, downloads, monkeypatch):
    async def change_schedules(service, client):
        await client.post("/api/v1/scheduler/schedule", json={"cron_expression": "0 8 * * *"})
        await client.put("/api/v1/channels/2", json={"schedule_override": "0 9 * * *"})
    life(monkeypatch, switch(False), change_schedules, due_time_arrives)
    assert downloads == []


def test_on_again_continues_at_the_next_due_time(state, downloads, monkeypatch):
    life(monkeypatch, switch(False), due_time_arrives)
    life(monkeypatch, switch(True), wait_a_moment)
    assert downloads == [], "turning it on must not start an extra run"
    life(monkeypatch, due_time_arrives)
    assert downloads == ["Global", "Own"]


def test_skipped_run_does_not_count_as_a_run(state, downloads, monkeypatch):
    result = life(monkeypatch, switch(False), due_time_arrives, status)
    assert (result["last_run"], result["next_run"], result["scheduler_enabled"]) == (None, None, False)


def test_status_shows_the_last_run(state, downloads, monkeypatch):
    result = life(monkeypatch, due_time_arrives, status)
    last_run = datetime.fromisoformat(result["last_run"].replace("Z", "+00:00"))
    assert abs(datetime.now(timezone.utc) - last_run) < timedelta(minutes=1)
    assert result["next_run"] is not None


def test_manual_download_works_when_off(state, downloads, monkeypatch):
    async def click(service, client):
        response = await client.post("/api/v1/channels/1/download")
        assert response.status_code == 200
    life(monkeypatch, switch(False), click)
    assert downloads == ["Global"]
