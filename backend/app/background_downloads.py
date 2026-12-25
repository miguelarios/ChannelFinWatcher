"""Manual channel downloads that run after the HTTP response was sent.

Why: a download run takes minutes. Holding the request open that long uses up
the browser's six connections per host, so a few clicks on "Download recent
videos" froze the whole UI. Here the request only registers the channel and one
worker task does the work.

Design:
- One worker, one channel at a time: downloads are sequential on purpose, and a
  single task needs a single thread of asyncio's small default thread pool.
- State lives in memory and is only touched from the event loop, so it needs no
  lock. Waiting channels are also stored in the database, and a restart resumes
  them. If a crash cuts off the running one, the UI sees that this one is no
  longer pending and tells the user to click again.
- Clicks during a scheduled job wait here too, not in manual_trigger_queue: only
  their stored copy is there. The job lets them run between two channels.
"""
import asyncio
import contextlib
import logging
from typing import Dict, List, Optional, Set

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import overlap_prevention
from app.manual_trigger_queue import add_to_queue, get_queue, remove_from_queue
from app.database import SessionLocal
from app.models import ApplicationSettings, Channel, DownloadHistory
from app.scheduled_download_job import _create_failed_history_record, cleanup_old_videos
from app.schemas import DownloadTriggerResponse
from app.time_utils import utc_now
from app.video_download_service import video_download_service

logger = logging.getLogger(__name__)

SCHEDULER_CHECK_SECONDS = 5
JOB_CHECK_SECONDS = 1

# A scheduled job is paused between two channels until the waiting channels are done
_job_paused = False

# The worker is past its wait for the scheduled job, so it may be downloading
_downloading = False

# Lock held while a channel's files are being removed, in versions where the
# removal runs in a thread. Without such a lock the removal blocks the event
# loop, so nothing here can run in the middle of it.
_media_delete_lock = getattr(overlap_prevention, "media_delete_lock", None) or contextlib.nullcontext()

# Channel id -> newest history id when it was requested. Insertion order is the
# run order; the first entry is the one being processed.
_pending: Dict[int, Optional[int]] = {}

# Module-level reference: the event loop only keeps weak references to tasks
_worker: Optional[asyncio.Task] = None


def latest_history_id(db: Session, channel_id: int) -> Optional[int]:
    """Return the id of the channel's newest history record, if it has one."""
    return db.query(func.max(DownloadHistory.id)).filter(
        DownloadHistory.channel_id == channel_id
    ).scalar()


def pending_channel_ids() -> List[int]:
    """Return the channels whose background run is waiting or running."""
    return list(_pending)


def start(db: Session, channel_id: int, scheduler_running: bool) -> DownloadTriggerResponse:
    """
    Register a channel for a background download and return at once.

    A channel that is already waiting or running is not registered twice; the
    caller gets the state of the existing request. Must be called from the
    event loop.

    Args:
        db: Session of the request (only used here, never by the worker)
        channel_id: Channel to download
        scheduler_running: Whether a scheduled job has to finish first

    Returns:
        DownloadTriggerResponse with status 'started' or 'queued'
    """
    global _worker

    if channel_id not in _pending:
        add_to_queue(db, channel_id)
        _pending[channel_id] = latest_history_id(db, channel_id)
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_run_pending())

    ahead = list(_pending).index(channel_id)
    waiting = ahead > 0 or scheduler_running
    return DownloadTriggerResponse(
        status="queued" if waiting else "started",
        message="Waiting for other downloads to finish." if waiting else "Download started.",
        position=ahead or None,
        last_history_id=_pending[channel_id],
    )


async def _run_pending():
    """Process the registered channels one by one until none is left."""
    try:
        while _pending:
            channel_id = next(iter(_pending))
            try:
                await _wait_for_scheduled_job()
                with SessionLocal() as db:
                    remove_from_queue(db, channel_id)
                await _run_channel(channel_id)
            except asyncio.CancelledError:
                # The app is shutting down, so this channel has to start over
                with SessionLocal() as db:
                    add_to_queue(db, channel_id)
                raise
            except Exception as e:
                logger.error(f"Background download for channel {channel_id} failed: {e}")
            finally:
                _pending.pop(channel_id, None)
    finally:
        # Only non-empty here when the task was cancelled (shutdown)
        _pending.clear()


async def _wait_for_scheduled_job():
    """
    Wait until no scheduled download job is running, or it lets this worker go first.

    The job's lock is not taken for the manual run, because a scheduled run that
    finds it taken is skipped entirely.
    """
    global _downloading
    _downloading = False
    while True:
        # Only waiting channels may interrupt the job, nothing else this worker does
        if _job_paused and _pending:
            break
        # New session per check, so no pooled connection is held while waiting
        with SessionLocal() as db:
            flag = db.query(ApplicationSettings).filter(
                ApplicationSettings.key == "scheduled_downloads_running"
            ).first()
            if not flag or flag.value != "true":
                break
        await asyncio.sleep(SCHEDULER_CHECK_SECONDS)
    _downloading = True


async def run_before_next_channel() -> Set[int]:
    """
    Let the waiting channels download now; called by a scheduled job between channels.

    A job over many channels can take hours, too long for a click to wait. The
    job pauses meanwhile, so there is still only one download at a time. That
    also holds if this worker was already downloading when the job started.

    Returns:
        Ids of the channels that were downloaded successfully during the pause
    """
    global _job_paused
    pause_start = utc_now()
    paused = False
    try:
        while _pending or (_downloading and _worker and not _worker.done()):
            paused = _job_paused = True
            await asyncio.sleep(JOB_CHECK_SECONDS)
    finally:
        _job_paused = False
    if not paused:
        return set()

    with SessionLocal() as db:
        rows = db.query(DownloadHistory.channel_id).filter(
            DownloadHistory.status == "completed", DownloadHistory.completed_at >= pause_start
        )
        return {row.channel_id for row in rows}


def resume():
    """Continue with the channels that were still waiting when the app stopped."""
    with SessionLocal() as db:
        for entry in get_queue(db):
            _pending.setdefault(entry["channel_id"], latest_history_id(db, entry["channel_id"]))
        if _pending:
            logger.info(f"Resuming {len(_pending)} manual download(s) from before the restart")
            start(db, next(iter(_pending)), scheduler_running=False)


async def _run_channel(channel_id: int):
    """Download and clean up one channel with a session of its own."""
    db = SessionLocal()
    try:
        # Minutes may have passed since the click, so look at the channel again
        async with _media_delete_lock:
            channel = db.query(Channel).filter(Channel.id == channel_id).first()
        if not channel:
            logger.info(f"Channel {channel_id} was deleted before its download started, skipping")
            return
        if not channel.enabled:
            # Recorded so that whoever waits for the result gets one
            logger.info(f"Channel '{channel.name}' was disabled before its download started, skipping")
            _create_failed_history_record(channel_id, "Channel is disabled", db)
            return

        success, videos_downloaded, error_message = await asyncio.to_thread(
            video_download_service.process_channel_downloads, channel, db
        )
        if not success:
            # process_channel_downloads has already recorded this in the history
            logger.error(f"Background download for '{channel.name}' failed: {error_message}")
            return
        logger.info(f"Background download for '{channel.name}' completed: {videos_downloaded} videos downloaded")

        try:
            await cleanup_old_videos(channel, db)
        except Exception as e:
            # Cleanup errors shouldn't turn a finished download into a failed one
            logger.error(f"Cleanup failed for channel {channel_id}: {e}")

    except Exception as e:
        logger.error(f"Unexpected error during background download for channel {channel_id}: {e}")
        db.rollback()
        # The error may be that the channel was deleted while downloading
        if db.query(Channel.id).filter(Channel.id == channel_id).first():
            _create_failed_history_record(channel_id, str(e), db)
    finally:
        db.close()
