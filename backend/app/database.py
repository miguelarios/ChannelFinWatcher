"""Database configuration and session management."""
import logging
import os
import sqlite3
import subprocess
from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool
from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


def _pool_options(database_url: str) -> dict:
    """
    Choose the connection pool for a database URL.

    SQLAlchemy's default pool stops at 15 connections and makes the next caller
    wait up to 30 seconds. Async handlers check connections out on the event
    loop, so that wait freezes the whole app, including the requests that would
    have given a connection back. A long download holds its connection
    throughout, so a few of them are enough to use up the pool.

    Opening a SQLite file is cheap, so each session gets its own connection
    instead. An in-memory database exists only as long as its connection does,
    so it keeps the default pool, as do other database servers.
    """
    url = make_url(database_url)
    is_sqlite_file = (
        url.get_backend_name() == "sqlite"
        and url.database
        and ":memory:" not in url.database
        and url.query.get("mode") != "memory"
    )
    return {"poolclass": NullPool} if is_sqlite_file else {}

# File systems (as named by `stat -f`) on which SQLite's write-ahead log is safe. It
# needs memory shared by all users of the file, which network shares do not have. FUSE
# (Unraid's /mnt/user, Docker Desktop folders) is left out as well: the same file can
# be reachable by a second path that does not share it.
WAL_FILESYSTEMS = {"ext2/ext3", "xfs", "btrfs", "zfs", "f2fs", "bcachefs", "overlayfs", "tmpfs"}

# Held open while the app uses a write-ahead log. Without it, SQLite would merge and
# delete the log whenever the last session closes, and wait for the disk to do so.
_wal_connection = None

# Create SQLAlchemy engine
# timeout: how long a connection waits on a locked database before raising
# "database is locked". Matters now that request handlers run blocking work
# in threadpool threads and can genuinely overlap as concurrent writers.
# check_same_thread=False: request-scoped sessions legally cross threads
# (async handlers hand them to asyncio.to_thread workers), but each session
# is only ever used by one thread at a time — sequential, never concurrent.
engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False, "timeout": 15} if "sqlite" in settings.database_url else {},
    **_pool_options(settings.database_url)
)

# Create SessionLocal class
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Create Base class for models
Base = declarative_base()


def get_db():
    """Dependency to get database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def create_tables():
    """Create all database tables."""
    Base.metadata.create_all(bind=engine)


def _commit_without_waiting(connection, _record):
    """Set up a new connection. This is only safe with a write-ahead log."""
    connection.execute("PRAGMA synchronous=NORMAL")


def _supports_wal(path: str) -> bool:
    """Tell whether a write-ahead log is safe where the database is stored."""
    try:
        filesystem = subprocess.run(
            ["stat", "-f", "-c", "%T", os.path.dirname(path)],
            capture_output=True, text=True, timeout=10, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    # The log of a database mounted as a single file would stay in the container
    return filesystem in WAL_FILESYSTEMS and not os.path.ismount(path)


def open_database():
    """
    Use a write-ahead log (WAL) for the database, if that is safe where it is stored.

    SQLite's default journal waits for the disk about four times per commit. That takes
    over 100 ms on a hard disk or SD card, much longer while a video is written to it,
    and freezes the app when it happens on the event loop. With a WAL, commits do not
    wait. A power cut can undo the last ones, but cannot damage the database.

    Elsewhere the default stays. The mode is stored in the database file, so one that
    was moved from a place with a WAL is changed back.
    """
    global _wal_connection
    if engine.url.get_backend_name() != "sqlite" or engine.url.database in (None, "", ":memory:"):
        return

    path = os.path.realpath(engine.url.database)
    use_wal = _supports_wal(path)
    connection = None
    try:
        connection = sqlite3.connect(path, timeout=1, check_same_thread=False)
        if not use_wal:
            # Makes an existing WAL readable without shared memory
            connection.execute("PRAGMA locking_mode=EXCLUSIVE")
        mode = connection.execute(f"PRAGMA journal_mode={'WAL' if use_wal else 'DELETE'}").fetchone()[0]
        logger.info(f"Database journal mode: {mode}")
        if use_wal and mode == "wal":
            # Only a connection that has read something counts as a user of the log
            connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
            _wal_connection = connection
            event.listen(engine, "connect", _commit_without_waiting)
            return
    except sqlite3.Error as e:
        logger.warning(f"Could not set the database journal mode, leaving it as it is: {e}")
    if connection:
        connection.close()


def close_database():
    """Merge the write-ahead log, so that a stopped app leaves a single database file."""
    global _wal_connection
    if _wal_connection:
        engine.dispose()
        _wal_connection.close()
        _wal_connection = None
