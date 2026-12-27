"""Manual channel downloads and video retries that run after the HTTP response was sent.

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
- Retries of failed videos use the same worker. A waiting channel goes first, so
  a click on it does not wait behind hundreds of retries.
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
from app.models import ApplicationSettings, Channel, Download, DownloadHistory
from app.scheduled_download_job import _create_failed_history_record, cleanup_old_videos
from app.schemas import DownloadTriggerResponse
from app.time_utils import utc_now
from app.video_download_service import video_download_service

logger = logging.getLogger(__name__)

SCHEDULER_CHECK_SECONDS = 5
JOB_CHECK_SECONDS = 1

# Channels that a scheduled job is letting go first at the moment, each once
_go_first: Set[int] = set()

# The worker is past its wait for the scheduled job, so it may be downloading
_downloading = False

# The running manual download itself: its thread goes on if the worker is cancelled
_transfer: Optional[asyncio.Task] = None

# Channels downloaded successfully while a scheduled job let them go first
_downloaded: Set[int] = set()

# Lock held while a channel's files are being removed, in versions where the
# removal runs in a thread. Without such a lock the removal blocks the event
# loop, so nothing here can run in the middle of it.
_media_delete_lock = getattr(overlap_prevention, "media_delete_lock", None) or contextlib.nullcontext()

# Channel id -> newest history id when it was requested. Insertion order is the
# run order; the first entry is the one being processed.
_pending: Dict[int, Optional[int]] = {}

# Download id -> whether the user asked for exactly this video. If not, a video
# that the next cleanup would remove again is not downloaded.
_pending_retries: Dict[int, bool] = {}

# Outcomes since the retry queue was last empty, for the summary in the UI. All
# zero with nothing pending also tells the UI that a restart lost the queue.
_retry_results = {"downloaded": 0, "failed": 0, "skipped": 0}

# Module-level reference: the event loop only keeps weak references to tasks
_worker: Optional[asyncio.Task] = None


def is_downloading() -> bool:
    """Whether a manual download is running, started here or by a waiting request."""
    return _transfer is not None and not _transfer.done()


async def download(channel: Channel, db: Session):
    """
    Download one channel in a thread, visible to the worker and to scheduled jobs.

    Only call it when nothing else is downloading. The thread cannot be stopped,
    so it stays visible until it ends, also when the caller is cancelled.

    Returns:
        Tuple of (success, videos_downloaded, error_message)
    """
    global _transfer
    _transfer = asyncio.create_task(asyncio.to_thread(
        video_download_service.process_channel_downloads, channel, db
    ))
    return await asyncio.shield(_transfer)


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
    # While retries are waiting, one of them is running: the channel is next
    waiting = scheduler_running or bool(_pending_retries)
    if channel_id not in _pending:
        add_to_queue(db, channel_id)
        _pending[channel_id] = latest_history_id(db, channel_id)
    _ensure_worker()

    ahead = list(_pending).index(channel_id)
    waiting = waiting or ahead > 0
    return DownloadTriggerResponse(
        status="queued" if waiting else "started",
        message="Waiting for other downloads to finish." if waiting else "Download started.",
        position=ahead or None,
        last_history_id=_pending[channel_id],
    )


def retry_state() -> dict:
    """Return the waiting and running retries, and the outcomes so far."""
    return {"pending": list(_pending_retries), **_retry_results}


def failed_download_ids(db: Session, channel_id: Optional[int] = None) -> List[int]:
    """
    Return the failed videos of enabled channels that are not pending yet.

    Newest first: older ones are then skipped once their channel is full again.
    """
    query = db.query(Download.id, Download.upload_date, Download.created_at).join(Channel).filter(
        Download.status == "failed", Channel.enabled == True
    )
    if channel_id is not None:
        query = query.filter(Download.channel_id == channel_id)
    rows = sorted(query.order_by(Download.id), key=_latest_upload_day, reverse=True)
    return [row.id for row in rows if row.id not in _pending_retries]


def start_retries(download_ids: List[int], explicit: bool = False):
    """
    Register failed videos for a retry and return at once.

    Videos that are already pending are not registered twice. Must be called
    from the event loop.

    Args:
        download_ids: Videos to retry, in this order
        explicit: The user picked this video, so download it even if the
            channel limit is reached
    """
    if not _pending_retries:
        _retry_results.update(downloaded=0, failed=0, skipped=0)
    for download_id in download_ids:
        _pending_retries[download_id] = explicit or _pending_retries.get(download_id, False)
    _ensure_worker()


def _ensure_worker():
    global _worker
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_run_pending())


async def _run_pending():
    """Process the registered channels and retries one by one until none is left."""
    try:
        while _pending or _pending_retries:
            if not _pending:
                await _run_next_retry()
                continue
            channel_id = next(iter(_pending))
            try:
                await _wait_for_scheduled_job()
                with SessionLocal() as db:
                    remove_from_queue(db, channel_id)
                await _run_channel(channel_id)
            except (Exception, asyncio.CancelledError) as e:
                if isinstance(e, asyncio.CancelledError) or asyncio.current_task().cancelling():
                    # The app is shutting down, so this channel has to start over
                    with SessionLocal() as db:
                        add_to_queue(db, channel_id)
                    raise asyncio.CancelledError() from e
                logger.error(f"Background download for channel {channel_id} failed: {e}")
            finally:
                _pending.pop(channel_id, None)
    finally:
        # Only non-empty here when the task was cancelled (shutdown)
        _pending.clear()
        _pending_retries.clear()


async def _wait_for_scheduled_job():
    """
    Wait until no scheduled download job is running, or it lets this worker go first.

    The job's lock is not taken for the manual run, because a scheduled run that
    finds it taken is skipped entirely.
    """
    global _downloading
    _downloading = False
    if asyncio.current_task().cancelling():
        # Caught by whatever ran before. Waiting now would block the shutdown
        raise asyncio.CancelledError()
    while True:
        if is_downloading():
            # A request that waits for its result (without background=true)
            await asyncio.sleep(SCHEDULER_CHECK_SECONDS)
            continue
        # The same condition as in the job's wait, else both could wait for each other
        if _go_first.intersection(_pending):
            break
        try:
            # New session per check, so no pooled connection is held while waiting
            with SessionLocal() as db:
                flag = db.query(ApplicationSettings).filter(
                    ApplicationSettings.key == "scheduled_downloads_running"
                ).first()
                if not flag or flag.value != "true":
                    break
        except Exception as e:
            # E.g. database is locked: giving up here would lose the request
            logger.warning(f"Could not check for a running scheduled job, trying again: {e}")
        await asyncio.sleep(SCHEDULER_CHECK_SECONDS)
    _downloading = True


async def run_before_next_channel() -> Set[int]:
    """
    Let the waiting channels download now; called by a scheduled job between channels.

    A job over many channels can take hours, too long for a click to wait. The
    job pauses meanwhile, so there is still only one download at a time. That
    also holds if this worker was already downloading when the job started.

    Only clicks made before the pause are served, so repeated clicks cannot hold
    the job up forever. It goes on if the worker is gone, but not while a
    download is running: that one ends like any of the job's own downloads.

    Returns:
        Ids of the channels whose download began in the pause and was successful
    """
    _go_first.update(_pending)
    _downloaded.clear()
    try:
        while True:
            worker_alive = _worker is not None and not _worker.done()
            busy = (_downloading and worker_alive) or is_downloading()
            if not busy and not (worker_alive and _go_first.intersection(_pending)):
                return set(_downloaded)
            await asyncio.sleep(JOB_CHECK_SECONDS)
    finally:
        _go_first.clear()


def resume():
    """
    Continue with the channels that were still waiting when the app stopped.

    Never raises: a damaged queue must not keep the app from starting.
    """
    try:
        with SessionLocal() as db:
            for entry in get_queue(db):
                _pending.setdefault(entry["channel_id"], latest_history_id(db, entry["channel_id"]))
            if _pending:
                logger.info(f"Resuming {len(_pending)} manual download(s) from before the restart")
                start(db, next(iter(_pending)), scheduler_running=False)
    except Exception as e:
        logger.error(f"Could not resume the manual downloads from before the restart: {e}")


async def _run_channel(channel_id: int):
    """Download and clean up one channel with a session of its own."""
    interrupts_job = channel_id in _go_first
    _go_first.discard(channel_id)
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

        try:
            success, videos_downloaded, error_message = await download(channel, db)
        except asyncio.CancelledError:
            db = SessionLocal()  # the thread still uses the old session, so do not close that one
            raise
        if not success:
            # process_channel_downloads has already recorded this in the history
            logger.error(f"Background download for '{channel.name}' failed: {error_message}")
            return
        if interrupts_job:  # else it began before the job, with an older list of videos
            _downloaded.add(channel_id)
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


async def _run_next_retry():
    """Retry the first waiting video and count the outcome."""
    download_id = next(iter(_pending_retries))
    result = "failed"
    try:
        await _wait_for_scheduled_job()
        result = await _retry_video(download_id)
    except Exception as e:
        logger.error(f"Background retry of download {download_id} failed: {e}")
    finally:
        _pending_retries.pop(download_id, None)
        _retry_results[result] += 1


async def _retry_video(download_id: int) -> str:
    """Retry one failed video with a session of its own and return the outcome."""
    with SessionLocal() as db:
        # Hours may have passed since the click, so look at everything again
        async with _media_delete_lock:
            download = db.query(Download).filter(Download.id == download_id).first()
            channel = download and db.query(Channel).filter(Channel.id == download.channel_id).first()
        if not channel or not channel.enabled or download.status != "failed":
            logger.info(f"Download {download_id} no longer needs a retry, skipping")
            return "skipped"

        if not _pending_retries[download_id] and _is_beyond_limit(download, channel, db):
            logger.info(f"Not retrying '{download.title}': channel '{channel.name}' has its {channel.limit} newer videos")
            download.error_message = f"Not retried: the channel already has {channel.limit} newer videos (its limit)."
            db.commit()
            return "skipped"

        # Fresh retry budget, as for a synchronous retry
        download.retry_count = 0
        db.commit()
        success, _ = await asyncio.to_thread(
            video_download_service.download_video_with_retry,
            {"id": download.video_id, "title": download.title}, channel, db,
        )
        return "downloaded" if success else "failed"


def _latest_upload_day(download) -> str:
    """
    Return the latest day (YYYYMMDD) on which the video can have been uploaded.

    The upload date is only known after a download. A failed video usually has
    none, but it was uploaded before its record was created.
    """
    return download.upload_date or (download.created_at or utc_now()).strftime("%Y%m%d")


def _is_beyond_limit(download: Download, channel: Channel, db: Session) -> bool:
    """
    Whether cleanup_old_videos would certainly delete this video again.

    That is the case when the channel holds as many newer videos as its limit.
    """
    newer = db.query(Download).filter(
        Download.channel_id == channel.id,
        Download.status == "completed",
        Download.file_exists == True,
        Download.deleted_at.is_(None),
        Download.upload_date > _latest_upload_day(download),
    ).count()
    return newer >= channel.limit
