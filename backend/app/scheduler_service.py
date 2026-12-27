"""Production scheduler service with SQLite persistence and Docker integration.

This module provides the core scheduler infrastructure using APScheduler with
SQLite job storage for persistence across Docker container restarts.

Key Features:
- SQLite job persistence (survives container restarts)
- Async execution with FastAPI integration
- Event-based job monitoring
- Automatic schedule loading from database
- Stale lock recovery on startup
- Graceful shutdown with job completion

Architecture:
- Uses APScheduler's AsyncIOScheduler for async job execution
- Stores jobs in SQLite database (data/scheduler_jobs.db)
- Loads cron schedule from ApplicationSettings on startup
- Integrates with overlap prevention mechanism
- Provides status monitoring for API endpoints

Usage:
    from app.scheduler_service import scheduler_service

    # In FastAPI lifespan
    async def lifespan(app: FastAPI):
        await scheduler_service.start()
        yield
        await scheduler_service.shutdown()
"""

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.executors.asyncio import AsyncIOExecutor
from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_ERROR, EVENT_JOB_MISSED
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import ApplicationSettings
from app.overlap_prevention import clear_stale_locks
from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# A missed run is made up for this long after startup or wake-up, so that the app
# is up and the network is back. Several missed jobs follow each other.
CATCH_UP_DELAY = timedelta(seconds=60)
CATCH_UP_SPACING = timedelta(seconds=10)

CLOCK_CHECK_SECONDS = 60


class SchedulerService:
    """Production scheduler service with SQLite persistence and Docker integration.

    This service manages all scheduled jobs for the application, including:
    - Automatic video downloads based on cron schedules
    - Job persistence across container restarts
    - Overlap prevention for concurrent executions
    - Event-based monitoring and logging

    The scheduler is initialized once at application startup and runs continuously
    until shutdown. Jobs are stored in SQLite and automatically recovered after
    container restarts.
    """

    # Job id prefix for per-channel schedule override jobs (US-016)
    CHANNEL_JOB_PREFIX = 'channel_download_job_'

    def __init__(self):
        """Initialize scheduler with production-ready configuration.

        Configuration:
        - Job Store: SQLite database at data/scheduler_jobs.db
        - Executor: AsyncIO for async job execution
        - Timezone: UTC for consistency
        - Job Defaults: Prevent overlaps, 5-minute grace period for misfires
        """

        # SQLite job store configuration for Docker persistence
        # Use scheduler_database_url from settings for consistency
        jobstores = {
            'default': SQLAlchemyJobStore(
                url=settings.scheduler_database_url,
                tablename='apscheduler_jobs'
            )
        }

        # Async executor configuration
        executors = {
            'default': AsyncIOExecutor(),
        }

        # Production job defaults for reliability
        job_defaults = {
            'coalesce': True,          # Combine multiple pending instances into one
            'max_instances': 1,        # Prevent overlapping executions
            'misfire_grace_time': 300, # 5-minute grace period for delayed starts
            'replace_existing': True   # Update existing jobs on restart
        }

        # Create scheduler with configured timezone (defaults to UTC, respects TZ env var)
        self.scheduler = AsyncIOScheduler(
            jobstores=jobstores,
            executors=executors,
            job_defaults=job_defaults,
            timezone=settings.scheduler_timezone
        )

        # Add event listeners for monitoring
        self.scheduler.add_listener(self._job_executed, EVENT_JOB_EXECUTED)
        self.scheduler.add_listener(self._job_error, EVENT_JOB_ERROR)
        self.scheduler.add_listener(self._job_missed, EVENT_JOB_MISSED)

        self._last_catch_up = datetime.min.replace(tzinfo=timezone.utc)
        self._clock_timer: Optional[asyncio.TimerHandle] = None

        logger.info("SchedulerService initialized with SQLite persistence")

    async def start(self):
        """Start scheduler and restore persisted jobs.

        Startup sequence:
        1. Clear any locks left behind by a crash
        2. Start the APScheduler
        3. Load cron schedule from database
        4. Make up for runs that were due while the app was not running
        5. Log recovered jobs for monitoring

        Raises:
            Exception: If scheduler fails to start
        """
        try:
            # Clear locks from previous runs (crash recovery). The app is a single
            # process and has not started any job yet, so whoever set them is gone.
            # Keeping recent ones would block every run until the next restart,
            # because this is the only place that clears them. (The one other lock
            # holder, `cfw migrate-layout`, only loses its lock if the backend
            # restarts during a migration.)
            db = SessionLocal()
            try:
                cleared_locks = clear_stale_locks(db, max_age_hours=None)
                if cleared_locks > 0:
                    logger.info(f"Startup: Cleared {cleared_locks} stale lock(s)")
            finally:
                db.close()

            # Start the scheduler
            self.scheduler.start()

            # Before the jobs are replaced below, which forgets their due time
            missed_jobs = self._find_missed_jobs()

            # Load and configure cron schedule from database
            await self._load_cron_schedule()

            # Reconcile per-channel schedule overrides (US-016)
            self.sync_all_channel_schedules()

            for job_id, schedule in missed_jobs:
                job = self.scheduler.get_job(job_id)
                if job and self._schedule_of(job) == schedule:
                    self._catch_up(job)
            self._watch_clock()

            # Log recovered jobs
            jobs = self.scheduler.get_jobs()
            if jobs:
                logger.info(f"Scheduler started - recovered {len(jobs)} jobs:")
                for job in jobs:
                    logger.info(f"  - {job.id}: {job.name}")
                    if job.next_run_time:
                        logger.info(f"    Next run: {job.next_run_time}")
            else:
                logger.info("Scheduler started - no existing jobs found")

        except Exception as e:
            logger.error(f"Failed to start scheduler: {e}")
            raise

    async def shutdown(self):
        """Gracefully shutdown scheduler with job completion.

        Waits for currently running jobs to complete before shutting down.
        This ensures no jobs are interrupted during application shutdown.
        """
        if self._clock_timer:
            self._clock_timer.cancel()
        try:
            self.scheduler.shutdown(wait=True)
            logger.info("Scheduler shutdown completed")
        except Exception as e:
            logger.error(f"Error during scheduler shutdown: {e}")

    @staticmethod
    def _schedule_of(job) -> tuple:
        """Return a comparable form of a job's cron schedule (triggers have no equality)."""
        return str(job.trigger), str(job.trigger.timezone)

    def _find_missed_jobs(self) -> List[tuple]:
        """
        Find the persisted jobs whose run was due while the app was not running.

        The due time in the job store is the proof: it is moved on as soon as a run
        starts, and set anew when a schedule is created or changed. So a restart, a
        run that crashed the app or a fresh install never look like a missed run.

        Returns:
            (job id, schedule) of each missed job, the longest overdue first
        """
        now = datetime.now(timezone.utc)
        return [
            (job.id, self._schedule_of(job))
            for job in self.scheduler.get_jobs()  # sorted by due time
            # Cron runs are due on a full minute. Another time is a catch-up run
            # that was planned before a restart and has not started yet.
            if job.next_run_time and (
                job.next_run_time < now or job.next_run_time.second or job.next_run_time.microsecond
            )
        ]

    def _catch_up(self, job):
        """
        Plan one run of a job shortly from now, for all the runs it missed.

        It is planned as the job's next due time, so it survives another restart,
        and the job follows its normal schedule once it has started.
        """
        if not self._is_enabled():
            return

        run_at = max(datetime.now(timezone.utc) + CATCH_UP_DELAY, self._last_catch_up + CATCH_UP_SPACING)
        if not job.next_run_time or job.next_run_time <= run_at:
            return  # the next regular run comes first

        self.scheduler.modify_job(job.id, next_run_time=run_at)
        self._last_catch_up = run_at
        logger.info(f"Job '{job.id}' missed its last run, making up for it at {run_at}")

    def _is_enabled(self) -> bool:
        """Return the master switch for automatic downloads."""
        with SessionLocal() as db:
            setting = db.query(ApplicationSettings).filter(
                ApplicationSettings.key == "scheduler_enabled"
            ).first()
            return bool(setting and setting.value == "true")

    def _watch_clock(self, expected_time: Optional[float] = None):
        """
        Make the scheduler look at its jobs again after the clock jumped.

        APScheduler sleeps until the next due time on a timer that stands still while
        the system is suspended. After waking up it would be late by the time slept.

        Args:
            expected_time: What the clock shows now unless it jumped (None to begin)
        """
        if expected_time and abs(time.time() - expected_time) > 5:
            logger.info("The system was suspended or its clock was changed, checking for due jobs")
            self.scheduler.wakeup()
        self._clock_timer = asyncio.get_running_loop().call_later(
            CLOCK_CHECK_SECONDS, self._watch_clock, time.time() + CLOCK_CHECK_SECONDS
        )

    async def _load_cron_schedule(self):
        """Load cron schedule from database and configure main download job.

        Checks ApplicationSettings for:
        - cron_schedule: The cron expression to use
        - scheduler_enabled: Whether scheduler should be active

        Only creates the download job if both settings are present and enabled.
        """
        db = SessionLocal()
        try:
            cron_setting = db.query(ApplicationSettings).filter(
                ApplicationSettings.key == "cron_schedule"
            ).first()

            enabled_setting = db.query(ApplicationSettings).filter(
                ApplicationSettings.key == "scheduler_enabled"
            ).first()

            if (cron_setting and cron_setting.value and
                enabled_setting and enabled_setting.value == "true"):

                # Add/update the main download job
                self.update_download_schedule(cron_setting.value)
                logger.info(f"Loaded cron schedule: {cron_setting.value}")
            else:
                logger.info("No active cron schedule found in database")

        except Exception as e:
            logger.error(f"Failed to load cron schedule: {e}")
        finally:
            db.close()

    def update_download_schedule(self, cron_expression: str):
        """Update or create the main download job with new cron schedule.

        Args:
            cron_expression: 5-field cron expression (e.g., "0 */6 * * *")

        Raises:
            ValueError: If cron expression is invalid

        Note:
            This method is called both during startup (from _load_cron_schedule)
            and when users update the schedule via API.
        """
        try:
            # Import here to avoid circular dependency
            from app.scheduled_download_job import scheduled_download_job

            # Parse cron expression into trigger with configured timezone
            trigger = CronTrigger.from_crontab(cron_expression, timezone=settings.scheduler_timezone)

            # Add/update the download job
            self.scheduler.add_job(
                func=scheduled_download_job,
                trigger=trigger,
                id='main_download_job',
                name='Scheduled Channel Downloads',
                replace_existing=True
            )

            logger.info(f"Updated download schedule: {cron_expression}")

        except ImportError:
            # scheduled_download_job not yet implemented, skip for now
            logger.warning("scheduled_download_job not yet implemented, skipping job creation")
        except Exception as e:
            logger.error(f"Failed to update download schedule: {e}")
            raise

    def sync_channel_schedule(self, channel_id: int, cron_expression: Optional[str], enabled: bool):
        """Create, update, or remove the per-channel download job (US-016).

        Channels with a schedule_override run on their own cron job instead
        of the global schedule. This method keeps the APScheduler job in sync
        with the channel's current configuration.

        Args:
            channel_id: Database ID of the channel
            cron_expression: The channel's schedule_override (None/empty removes the job)
            enabled: Whether the channel is enabled (disabled channels get no job)

        Raises:
            ValueError: If cron_expression is invalid (callers should validate first)
        """
        from app.scheduled_download_job import channel_download_job

        job_id = f"{self.CHANNEL_JOB_PREFIX}{channel_id}"

        if not cron_expression or not enabled:
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
                logger.info(f"Removed per-channel schedule job for channel {channel_id}")
            return

        trigger = CronTrigger.from_crontab(cron_expression, timezone=settings.scheduler_timezone)
        self.scheduler.add_job(
            func=channel_download_job,
            trigger=trigger,
            args=[channel_id],
            id=job_id,
            name=f'Channel {channel_id} Downloads',
            replace_existing=True
        )
        logger.info(f"Scheduled per-channel downloads for channel {channel_id}: {cron_expression}")

    def sync_all_channel_schedules(self):
        """Reconcile all per-channel jobs with the database on startup.

        Ensures every enabled channel with a valid schedule_override has a
        job, and removes persisted jobs for channels that were deleted,
        disabled, or reverted to the global schedule while the app was down.
        """
        from app.models import Channel

        db = SessionLocal()
        try:
            channels = db.query(Channel).all()
            expected_jobs = {}
            for channel in channels:
                if channel.enabled and channel.schedule_override:
                    expected_jobs[f"{self.CHANNEL_JOB_PREFIX}{channel.id}"] = channel

            # Remove stale per-channel jobs (channel deleted/disabled/reverted)
            for job in self.scheduler.get_jobs():
                if job.id.startswith(self.CHANNEL_JOB_PREFIX) and job.id not in expected_jobs:
                    self.scheduler.remove_job(job.id)
                    logger.info(f"Removed stale per-channel job: {job.id}")

            # Create/update jobs for current overrides
            for job_id, channel in expected_jobs.items():
                try:
                    self.sync_channel_schedule(channel.id, channel.schedule_override, channel.enabled)
                except Exception as e:
                    # An invalid persisted override shouldn't block startup
                    logger.error(
                        f"Skipping invalid schedule_override for channel '{channel.name}' "
                        f"({channel.schedule_override!r}): {e}"
                    )

            if expected_jobs:
                logger.info(f"Synced {len(expected_jobs)} per-channel schedule(s)")

        except Exception as e:
            logger.error(f"Failed to sync per-channel schedules: {e}")
        finally:
            db.close()

    def get_schedule_status(self) -> Dict:
        """Get current schedule status for monitoring.

        Returns:
            Dictionary containing:
            - scheduler_running: bool - Is a job currently executing (not just if APScheduler is active)
            - total_jobs: int - Number of scheduled jobs
            - download_job_active: bool - Is main download job scheduled
            - next_run_time: str or None - ISO timestamp of next run
            - job_details: List[Dict] - Details of all scheduled jobs

        Example:
            >>> status = scheduler_service.get_schedule_status()
            >>> print(status['next_run_time'])
            "2025-10-02T00:00:00+00:00"
        """
        try:
            jobs = self.scheduler.get_jobs()
            download_job = self.scheduler.get_job('main_download_job')

            # Check if a job is ACTUALLY running by looking at the database flag
            # (not just whether APScheduler service is started)
            db = SessionLocal()
            try:
                running_flag = db.query(ApplicationSettings).filter(
                    ApplicationSettings.key == "scheduled_downloads_running"
                ).first()
                # Ensure boolean conversion: None → False, missing setting → False
                job_currently_executing = bool(running_flag and running_flag.value == "true")
            finally:
                db.close()

            return {
                "scheduler_running": job_currently_executing,  # Fixed: Now checks actual job execution state
                "total_jobs": len(jobs),
                "download_job_active": download_job is not None,
                "next_run_time": download_job.next_run_time.isoformat() if download_job and download_job.next_run_time else None,
                "job_details": [
                    {
                        "id": job.id,
                        "name": job.name,
                        "next_run": job.next_run_time.isoformat() if job.next_run_time else None
                    }
                    for job in jobs
                ]
            }
        except Exception as e:
            logger.error(f"Error getting schedule status: {e}")
            return {"error": str(e)}

    def _job_executed(self, event):
        """Log successful job execution.

        Args:
            event: APScheduler job execution event
        """
        logger.info(f"Job '{event.job_id}' executed successfully")

    def _job_error(self, event):
        """Log job execution errors.

        Args:
            event: APScheduler job error event
        """
        logger.error(f"Job '{event.job_id}' failed: {event.exception}")

    def _job_missed(self, event):
        """Make up for a run that was more than misfire_grace_time late.

        This happens when the system was suspended at the due time.

        Args:
            event: APScheduler job execution event
        """
        job = self.scheduler.get_job(event.job_id)
        if job:
            self._catch_up(job)


# Global scheduler instance
# This single instance is used throughout the application
scheduler_service = SchedulerService()
