"""Database configuration and session management."""
import logging
import os
import sqlite3
import subprocess
from sqlalchemy import create_engine, event
from sqlalchemy.orm import declarative_base, sessionmaker
from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# File systems (as named by `stat -f`) on which SQLite's write-ahead log is safe.
# It needs memory shared between all users of the file, which network shares do not
# have. FUSE (Unraid's /mnt/user, Docker Desktop bind mounts) is left out as well:
# there the same file can be reachable by a second path that does not share it.
WAL_FILESYSTEMS = {"ext2/ext3", "xfs", "btrfs", "zfs", "f2fs", "bcachefs", "overlayfs", "tmpfs"}

CHECKPOINT_SECONDS = 60

# Open while the app runs with a write-ahead log. Without it, SQLite would merge and
# delete the log each time the last session closes, which is as slow as no log.
_wal_connection = None
_last_checkpoint = None

# Create SQLAlchemy engine
# timeout: how long a connection waits on a locked database before raising
# "database is locked". Matters now that request handlers run blocking work
# in threadpool threads and can genuinely overlap as concurrent writers.
# check_same_thread=False: request-scoped sessions legally cross threads
# (async handlers hand them to asyncio.to_thread workers), but each session
# is only ever used by one thread at a time — sequential, never concurrent.
engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False, "timeout": 15} if "sqlite" in settings.database_url else {}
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


@event.listens_for(engine, "connect")
def _set_synchronous(connection, _record):
    """Commit without waiting for the disk, which is only safe with a write-ahead log."""
    if _wal_connection:
        connection.execute("PRAGMA synchronous=NORMAL")


def _supports_wal(path: str) -> bool:
    """Tell whether a write-ahead log is safe where the database is stored."""
    # A database mounted as a single file would leave its log in the container
    if os.path.ismount(path):
        return False
    try:
        filesystem = subprocess.run(
            ["stat", "-f", "-c", "%T", os.path.dirname(path)],
            capture_output=True, text=True, timeout=10, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    if filesystem not in WAL_FILESYSTEMS:
        logger.info(f"Database is on '{filesystem}', keeping SQLite's default journal")
        return False
    return True


def open_database():
    """
    Use a write-ahead log (WAL) for the database while the app runs, if that is safe.

    SQLite's default journal waits for the disk about four times per commit. That
    takes over 100 ms on a hard disk or SD card, longer while a video is written to
    it, and freezes the app when it happens on the event loop. With a WAL, commits
    do not wait. A power cut can undo the last ones, at most those since the last
    `checkpoint_database()`, but cannot damage the database.

    Where a WAL is not safe or cannot be used, the default journal stays. A database
    that comes with a WAL, because the app crashed before the folder was moved to
    such a place, is changed back.
    """
    global _wal_connection
    if engine.url.get_backend_name() != "sqlite" or engine.url.database in (None, "", ":memory:"):
        return
    path = os.path.realpath(engine.url.database)

    if _supports_wal(path):
        connection = None
        try:
            # Used by one thread at a time: startup, checkpoints, shutdown
            connection = sqlite3.connect(path, timeout=1, check_same_thread=False)
            if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal":
                connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
                _wal_connection = connection
                logger.info("Database uses a write-ahead log")
                return
        except sqlite3.Error as e:
            logger.warning(f"Cannot use a write-ahead log, keeping SQLite's default journal: {e}")
        if connection:
            connection.close()

    connection = None
    try:
        connection = sqlite3.connect(path, timeout=1)
        # An exclusive connection can read an existing WAL without shared memory
        connection.execute("PRAGMA locking_mode=EXCLUSIVE")
        connection.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.Error as e:
        logger.warning(f"Could not check the database journal: {e}")
    finally:
        if connection:
            connection.close()


def checkpoint_database():
    """
    Move new commits from the write-ahead log to the database file and the disk.

    SQLite does this by itself only after 4 MB of changes, which can take weeks. Until
    then a power cut could undo them, and a copy of app.db alone would not have them.
    """
    global _last_checkpoint
    if not _wal_connection:
        return
    version = _wal_connection.execute("PRAGMA data_version").fetchone()[0]
    if version != _last_checkpoint:
        busy, pages, moved = _wal_connection.execute("PRAGMA wal_checkpoint").fetchone()
        if not busy and pages == moved:
            _last_checkpoint = version


def close_database():
    """
    Leave a single database file in the default journal mode.

    So a stopped app's data folder can be copied, moved to a network share, or used by
    an older version. If something still uses the database, SQLite keeps the log and
    reads it at the next start.
    """
    global _wal_connection, _last_checkpoint
    if not _wal_connection:
        return
    connection, _wal_connection, _last_checkpoint = _wal_connection, None, None
    engine.dispose()
    try:
        connection.execute("PRAGMA journal_mode=DELETE")
    except sqlite3.Error as e:
        logger.info(f"Database still in use, keeping its write-ahead log: {e}")
    finally:
        connection.close()
