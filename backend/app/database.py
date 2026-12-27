"""Database configuration and session management."""
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool
from app.config import get_settings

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