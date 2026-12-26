"""Main FastAPI application."""
import logging

# Configure logging FIRST, before any app imports
# This ensures service initialization logging is captured
# force=True is required because uvicorn configures logging before this module loads
# Without force=True, basicConfig silently does nothing and logs are suppressed
logging.basicConfig(level=logging.INFO, force=True)

# Explicitly set INFO level for all app loggers to ensure they're not filtered
# This is necessary because some loggers may inherit WARNING level from other configurations
logging.getLogger('app').setLevel(logging.INFO)

# Capture recent log records in memory for the /api/v1/logs/recent endpoint
# (US-014). Attached to the root logger so all module logs are captured.
from app.log_buffer import log_buffer_handler  # noqa: E402 (needs logging configured first)
logging.getLogger().addHandler(log_buffer_handler)

# Now import app modules (services will be instantiated with logging configured)
import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import (
    CHECKPOINT_SECONDS,
    SessionLocal,
    checkpoint_database,
    close_database,
    get_db,
    open_database
)
from app.utils import (
    ensure_directories,
    get_directory_info,
    initialize_default_settings,
    sync_all_settings_to_yaml
)
from app.api import router as api_router
from app.scheduler_service import scheduler_service
from app.time_utils import utc_now


class AccessLogFilter(logging.Filter):
    """
    Filter out repetitive polling endpoint logs from Uvicorn access logs.

    Suppresses:
    - /health - Health check endpoint (Docker, load balancers)
    - /api/v1/scheduler/status - Frontend scheduler status polling
    - /api/v1/channels - Frontend channel list polling

    These endpoints are polled frequently (every few seconds) and clutter
    logs with repetitive INFO messages that provide no value for monitoring.

    Only filters successful (200 OK) GET requests. Failed requests remain visible.
    """

    # Endpoints to suppress (only when returning 200 OK)
    FILTERED_ENDPOINTS = [
        '/health',
        '/api/v1/scheduler/status',
        '/api/v1/channels'
    ]

    def filter(self, record: logging.LogRecord) -> bool:
        """Filter out logs for specific polling endpoints."""
        message = record.getMessage()

        # Check if this is a filtered endpoint with 200 response
        # Note: uvicorn's getMessage() returns format without "OK":
        # '192.168.65.1:43351 - "GET /health HTTP/1.1" 200'
        # The " OK" is added by formatter after filter runs
        for endpoint in self.FILTERED_ENDPOINTS:
            if f'"GET {endpoint}' in message and '" 200' in message:
                return False  # Suppress this log

        return True  # Allow all other logs


logger = logging.getLogger(__name__)

# Get settings
settings = get_settings()


async def checkpoint_regularly():
    """Bound what a power cut can undo (see app/database.py)."""
    while True:
        await asyncio.sleep(CHECKPOINT_SECONDS)
        try:
            await asyncio.to_thread(checkpoint_database)
        except Exception as e:
            logger.warning(f"Database checkpoint failed, will retry: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    FastAPI lifespan context manager for application startup and shutdown.

    This handles:
    - Application initialization (directories, database, settings)
    - Scheduler startup and job recovery
    - Graceful shutdown of scheduler

    The lifespan context manager is the modern FastAPI pattern for managing
    startup and shutdown events, replacing the deprecated @app.on_event decorators.
    """
    # Startup
    logger.info(f"Starting {settings.app_name} v{settings.app_version}")

    try:
        # Ensure directories exist
        ensure_directories()
        logger.info("Directory structure verified")

        # Before the migrations, which must not find a journal mode that the
        # file system cannot handle
        open_database()

        # Run pending database migrations automatically
        # This ensures schema changes from Alembic migrations are applied
        # NOTE: We do NOT call create_tables() - migrations handle schema
        from alembic.config import Config
        from alembic import command
        import traceback

        try:
            logger.info("Creating Alembic config...")
            alembic_cfg = Config("alembic.ini")
            logger.info("Running database migrations...")
            command.upgrade(alembic_cfg, "head")
            logger.info("Alembic upgrade command completed")
            logger.info("Database migrations applied successfully")
        except SystemExit as sys_exit:
            logger.error(f"Alembic called sys.exit({sys_exit.code})")
            logger.error(
                f"Migration SystemExit: {traceback.format_exc()}"
            )
            # Re-raise - migrations are critical
            raise
        except Exception as migration_error:
            logger.error(
                f"Failed to apply database migrations: {migration_error}"
            )
            logger.error(f"Migration traceback: {traceback.format_exc()}")
            # Re-raise - migrations are critical for proper database schema
            raise

        # Initialize default application settings
        db = SessionLocal()
        try:
            logger.info("Initializing default settings...")
            initialize_default_settings(db)
            logger.info("Default application settings initialized")

            # Sync all settings from database to YAML configuration
            logger.info("Syncing settings to YAML...")
            sync_all_settings_to_yaml(db)
            logger.info("Application settings synced to YAML configuration")
        except Exception as settings_error:
            logger.error(f"Settings initialization failed: {settings_error}")
            import traceback
            logger.error(f"Settings traceback: {traceback.format_exc()}")
            raise
        finally:
            db.close()

        # Start scheduler service (Story 007)
        logger.info("Starting scheduler service...")
        await scheduler_service.start()
        logger.info("Scheduler service started successfully")

        # Configure access log filter (after Uvicorn logging setup completes)
        logger.info("Configuring access log filter...")
        uvicorn_access_logger = logging.getLogger("uvicorn.access")
        uvicorn_access_logger.addFilter(AccessLogFilter())
        logger.info(
            f"Access log filter registered - suppressing "
            f"{len(AccessLogFilter.FILTERED_ENDPOINTS)} endpoints"
        )

    except Exception as e:
        logger.error(f"Startup failed: {e}")
        import traceback
        logger.error(f"Startup traceback: {traceback.format_exc()}")
        raise

    # Application is ready, yield control
    checkpoints = asyncio.create_task(checkpoint_regularly())
    yield

    # Shutdown
    logger.info("Shutting down application")
    try:
        await scheduler_service.shutdown()
        logger.info("Scheduler service stopped successfully")
    except Exception as e:
        logger.error(f"Error during scheduler shutdown: {e}")
    checkpoints.cancel()
    close_database()


# Create FastAPI app with lifespan management and comprehensive OpenAPI documentation
app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="""
    **ChannelFinWatcher** is a YouTube channel monitoring system that automatically downloads
    the latest videos from configured channels for offline viewing.

    ## Features

    * **Channel Management**: Add, configure, and monitor YouTube channels
    * **Automated Downloads**: Scheduled downloads with configurable limits
    * **Real-time Status**: Monitor download progress and system health
    * **File Organization**: Jellyfin-compatible media organization

    ## API Documentation

    This API provides endpoints for:
    - Channel CRUD operations
    - Download status and history
    - System configuration and health monitoring

    ## Getting Started

    1. Use the `/health` endpoint to verify system status
    2. Add channels via the channels API
    3. Monitor downloads through the status endpoints
    """,
    lifespan=lifespan,  # Register lifespan context manager
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/api/v1/openapi.json",
    contact={
        "name": "ChannelFinWatcher",
        "url": "https://github.com/yourusername/channelfinwatcher",
    },
    license_info={
        "name": "MIT License",
        "url": "https://opensource.org/licenses/MIT",
    },
)

# Include API routes
app.include_router(api_router, prefix="/api/v1", tags=["channels", "settings"])


@app.get("/", tags=["System"])
async def root():
    """
    Welcome endpoint providing basic API information.
    
    Returns system information and links to documentation.
    """
    return {
        "message": f"{settings.app_name} API",
        "version": settings.app_version,
        "description": "YouTube channel monitoring and video downloading system",
        "documentation": {
            "swagger_ui": "/docs",
            "redoc": "/redoc",
            "openapi_spec": "/api/v1/openapi.json"
        },
        "health_check": "/health"
    }


# How late a scheduled run may be before /health calls the scheduler stale.
# Covers misfire handling and a slow previous run holding the overlap lock.
SCHEDULER_MISSED_RUN_GRACE_HOURS = 12
# Used when no valid cron is stored, matching the original daily assumption.
SCHEDULER_FALLBACK_STALE_HOURS = 48


def _scheduled_run_missed_by(cron_expr, last_run):
    """
    Return how overdue the scheduler is (a timedelta), or None if on time.

    last_run is a naive UTC datetime (storage convention). The expected next
    run is the cron's first fire time after last_run; the scheduler is stale
    once that time plus the grace period passes without a newer run.
    """
    from datetime import timedelta, timezone
    from app.cron_validation import validate_cron_expression

    now = utc_now()
    trigger = None
    if cron_expr:
        is_valid, _, trigger = validate_cron_expression(cron_expr)
        if not is_valid:
            trigger = None

    if trigger is None:
        overdue = now - last_run - timedelta(hours=SCHEDULER_FALLBACK_STALE_HOURS)
        return overdue if overdue > timedelta(0) else None

    after = last_run.replace(tzinfo=timezone.utc) + timedelta(seconds=1)
    expected = trigger.get_next_fire_time(None, after)
    if expected is None:
        return None
    expected_utc = expected.astimezone(timezone.utc).replace(tzinfo=None)
    overdue = now - expected_utc - timedelta(hours=SCHEDULER_MISSED_RUN_GRACE_HOURS)
    return overdue if overdue > timedelta(0) else None


@app.get("/health", tags=["System"])
async def health_check(db: Session = Depends(get_db)):
    """
    System health check endpoint.

    Verifies database connectivity, directory structure, external tool
    availability (yt-dlp, ffmpeg/ffprobe), disk capacity, and scheduler
    liveness. Status is 'healthy' or 'degraded' (with reasons listed) —
    the endpoint always returns 200 so container healthchecks measure
    reachability, while the payload carries the diagnosis.
    """
    import shutil as _shutil
    problems = []

    try:
        # Test database connection
        from sqlalchemy import text
        db.execute(text("SELECT 1"))
        db_status = "connected"
    except Exception as e:
        logger.error(f"Database health check failed: {e}")
        db_status = f"error: {str(e)}"
        problems.append("database unreachable")

    # Get directory information
    directories = get_directory_info()

    # External tools the download pipeline depends on
    try:
        import yt_dlp
        ytdlp_version = getattr(yt_dlp.version, "__version__", "unknown")
    except Exception:
        ytdlp_version = None
        problems.append("yt-dlp not importable")
    tools = {
        "yt_dlp_version": ytdlp_version,
        "ffmpeg": _shutil.which("ffmpeg") is not None,
        "ffprobe": _shutil.which("ffprobe") is not None,
    }
    if not tools["ffmpeg"]:
        problems.append("ffmpeg not found (merging/embedding will fail)")

    # Disk capacity for the media volume
    disk = None
    try:
        usage = _shutil.disk_usage(settings.media_dir)
        percent = round(usage.used / usage.total * 100, 1) if usage.total else 0.0
        disk = {
            "total_bytes": usage.total,
            "free_bytes": usage.free,
            "usage_percent": percent,
        }
        # Deliberately stricter than the dashboard's 80% heads-up banner
        # (US-012): 80% is a UI nudge to lower limits, 90% is an operational
        # problem worth flagging in healthchecks/monitors.
        if percent >= 90:
            problems.append(f"disk {percent}% full")
    except OSError as e:
        problems.append(f"media volume unreadable: {e}")

    # Scheduler liveness: stale means a scheduled run was missed, measured
    # against the configured cron so a weekly schedule is not flagged five
    # days out of seven (see _scheduled_run_missed_by)
    scheduler = {"enabled": None, "last_run": None, "stale": False}
    try:
        from app.models import ApplicationSettings
        from datetime import datetime, timedelta
        enabled_row = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == "scheduler_enabled").first()
        last_run_row = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == "scheduled_downloads_last_run").first()
        cron_row = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == "cron_schedule").first()
        scheduler["enabled"] = bool(enabled_row and enabled_row.value == "true")
        if last_run_row and last_run_row.value:
            scheduler["last_run"] = last_run_row.value
            last_run = datetime.fromisoformat(last_run_row.value.replace("Z", "+00:00"))
            missed_by = _scheduled_run_missed_by(
                cron_row.value if cron_row else None, last_run
            )
            if scheduler["enabled"] and missed_by is not None:
                scheduler["stale"] = True
                problems.append(
                    "scheduler enabled but missed a scheduled run "
                    f"({int(missed_by.total_seconds() // 3600)}h overdue)"
                )
    except Exception as e:
        logger.warning(f"Scheduler health probe failed: {e}")

    return {
        "status": "degraded" if problems else "healthy",
        "problems": problems,
        "service": settings.app_name,
        "version": settings.app_version,
        "database": db_status,
        "directories": directories,
        "tools": tools,
        "disk": disk,
        "scheduler": scheduler,
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        app, 
        host=settings.api_host, 
        port=settings.api_port,
        log_level="info"
    )