"""Tests for the connection pool behind SessionLocal."""
import importlib.util
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import text

import app.database


def load_database_module(database_url):
    """Run app/database.py against another URL, without touching the app's own engine."""
    spec = importlib.util.spec_from_file_location("database_under_test", app.database.__file__)
    module = importlib.util.module_from_spec(spec)
    with patch("app.config.get_settings", return_value=SimpleNamespace(database_url=database_url)):
        spec.loader.exec_module(module)
    return module


def test_many_open_sessions_never_wait_for_a_connection(tmp_path, monkeypatch):
    """
    Long downloads keep their session open. With a capped pool the 16th session
    waits 30 seconds, on the event loop, and the whole app freezes.
    """
    database = load_database_module(f"sqlite:///{tmp_path}/app.db")
    # A capped pool should fail here at once instead of after its 30 s wait
    monkeypatch.setattr(database.engine.pool, "_timeout", 0, raising=False)

    sessions = [database.SessionLocal() for _ in range(40)]
    try:
        for session in sessions:
            assert session.execute(text("SELECT 1")).scalar() == 1
    finally:
        for session in sessions:
            session.close()


@pytest.mark.parametrize("database_url", [
    "sqlite://",
    "sqlite:///:memory:",
    "sqlite:///file:pool_test?mode=memory&cache=shared&uri=true",
    "sqlite:///file::memory:?cache=shared&uri=true",
])
def test_in_memory_database_survives_between_sessions(database_url):
    """An in-memory database is lost if its connection closes with the session."""
    database = load_database_module(database_url)
    try:
        with database.SessionLocal() as session:
            session.execute(text("CREATE TABLE kept (id INTEGER)"))
            session.commit()
        with database.SessionLocal() as session:
            assert session.execute(text("SELECT count(*) FROM kept")).scalar() == 0
    finally:
        database.engine.dispose()


def test_other_databases_keep_the_default_pool():
    """Opening a connection to a database server is slow, so those stay pooled."""
    with patch("sqlalchemy.create_engine") as create_engine:
        load_database_module("postgresql://user@db/channelfinwatcher")
    assert "poolclass" not in create_engine.call_args.kwargs
