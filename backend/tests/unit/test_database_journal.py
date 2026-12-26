"""Tests for the database's journal mode, which decides how often a commit waits for the disk."""
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import NullPool

from app import database

BACKEND = Path(__file__).parents[2]


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    """Point the module at an existing database, with the pool that closes every session."""
    path = tmp_path / "app.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE t (n INTEGER)")
    engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)
    event.listen(engine, "connect", database._set_synchronous)
    monkeypatch.setattr(database, "engine", engine)
    yield path
    database.close_database()


@pytest.fixture
def on_filesystem(monkeypatch):
    """Pretend that the database is stored on another kind of file system."""
    def pretend(name):
        monkeypatch.setattr(
            database.subprocess, "run", lambda args, **_: subprocess.CompletedProcess(args, 0, stdout=f"{name}\n")
        )
    return pretend


def pragmas():
    with database.engine.connect() as connection:
        return tuple(connection.execute(text(f"PRAGMA {name}")).scalar() for name in ("journal_mode", "synchronous"))


def insert():
    with database.engine.begin() as connection:
        connection.execute(text("INSERT INTO t VALUES (1)"))


def leave_wal_as_after_a_crash(path):
    """Commit one row to a WAL that is not merged, like in a copy of a running app's folder."""
    original = path.with_name("original.db")
    connection = sqlite3.connect(original)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE t (n INTEGER)")
    connection.execute("INSERT INTO t VALUES (1)")
    connection.commit()
    path.write_bytes(original.read_bytes())
    path.with_name("app.db-wal").write_bytes(original.with_name("original.db-wal").read_bytes())
    connection.close()


def test_running_app_uses_wal_and_leaves_a_single_file(tmp_path):
    """The real startup and shutdown, in a process of their own."""
    script = """
from fastapi.testclient import TestClient
from sqlalchemy import text
from app.database import SessionLocal
from main import app
with TestClient(app), SessionLocal() as db:
    print(*(db.execute(text(f"PRAGMA {name}")).scalar() for name in ("journal_mode", "synchronous")))
"""
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{tmp_path}/app.db",
        "SCHEDULER_DATABASE_URL": f"sqlite:///{tmp_path}/scheduler_jobs.db",
        "MEDIA_DIR": f"{tmp_path}/media",
        "TEMP_DIR": f"{tmp_path}/temp",
        "CONFIG_FILE": f"{tmp_path}/config.yaml",
        "COOKIES_FILE": f"{tmp_path}/cookies.txt",
    }
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=60
    )

    # The migrations print as well
    assert result.stdout.splitlines()[-1:] == ["wal 1"], result.stderr[-2000:]
    assert [path.name for path in tmp_path.glob("app.db*")] == ["app.db"]


def test_log_is_kept_when_the_last_session_closes(db_path):
    """Merging it each time would wait for the disk as often as the default journal."""
    database.open_database()

    insert()

    assert pragmas() == ("wal", 1)
    assert db_path.with_name("app.db-wal").stat().st_size > 0


@pytest.mark.parametrize("filesystem", ["nfs", "smb2", "fuseblk", "v9fs", "UNKNOWN (0x1234)"])
def test_default_journal_stays_where_wal_is_unsafe(db_path, on_filesystem, filesystem):
    on_filesystem(filesystem)

    database.open_database()

    assert pragmas() == ("delete", 2)


def test_default_journal_stays_when_filesystem_is_unknown(db_path, monkeypatch):
    """Not every system has GNU stat."""
    def no_stat(*_args, **_kwargs):
        raise FileNotFoundError("stat")
    monkeypatch.setattr(database.subprocess, "run", no_stat)

    database.open_database()

    assert pragmas() == ("delete", 2)


def test_database_with_wal_moved_to_unsafe_filesystem(db_path, on_filesystem):
    """The commits in the log survive, and the default journal is back."""
    leave_wal_as_after_a_crash(db_path)
    on_filesystem("nfs")

    database.open_database()

    assert pragmas() == ("delete", 2)
    assert not db_path.with_name("app.db-wal").exists()
    with database.engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM t")).scalar() == 1


def test_database_in_use_keeps_the_default_journal(db_path):
    """Changing the mode needs the database for itself; startup goes on without it."""
    other = sqlite3.connect(db_path)
    other.execute("BEGIN")
    other.execute("SELECT * FROM t").fetchall()

    database.open_database()
    other.close()

    assert pragmas() == ("delete", 2)


def test_close_while_another_process_uses_the_database(db_path):
    """The log stays for the other user, and no commit is lost."""
    database.open_database()
    insert()
    other = sqlite3.connect(db_path)
    other.execute("SELECT * FROM t").fetchall()

    database.close_database()

    assert other.execute("SELECT count(*) FROM t").fetchone()[0] == 1
    other.close()
    assert sqlite3.connect(db_path).execute("SELECT count(*) FROM t").fetchone()[0] == 1
