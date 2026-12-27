"""Manual channel downloads and video retries that run after the HTTP response was sent.

Why: a download run takes minutes. Holding the request open that long uses up
the browser's six connections per host, so a few clicks on "Download recent
videos" froze the whole UI. Here the request only registers the channel and one
worker task does the work.

Design:
- One worker, one channel at a time: downloads are sequential on purpose, and a
  single task needs a single thread of asyncio's small default thread pool.
- State lives in memory and is only touched from the event loop, so it needs no
  lock. Channels still waiting are lost on restart; the UI sees that they are no
  longer pending and tells the user to click again.
- Retries of failed videos use the same worker. A waiting channel goes first, so
  a click on it does not wait behind hundreds of retries.
- Clicks during a scheduled job wait here too, not in manual_trigger_queue: only
  the global job empties that queue, and it drops entries after 30 minutes.
"""
import asyncio
import contextlib
import logging
from typing import Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import overlap_prevention
from app.database import SessionLocal
from app.models import ApplicationSettings, Channel, Download, DownloadHistory
from app.scheduled_download_job import _create_failed_history_record, cleanup_old_videos
from app.schemas import DownloadTriggerResponse
from app.time_utils import utc_now
from app.video_download_service import video_download_service

logger = logging.getLogger(__name__)

SCHEDULER_CHECK_SECONDS = 5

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
                await _run_channel(channel_id)
            except Exception as e:
                logger.error(f"Background download for channel {channel_id} failed: {e}")
            finally:
                _pending.pop(channel_id, None)
    finally:
        # Only non-empty here when the task was cancelled (shutdown)
        _pending.clear()
        _pending_retries.clear()


async def _wait_for_scheduled_job():
    """
    Wait until no scheduled download job is running.

    The job's lock is not taken for the manual run, because a scheduled run that
    finds it taken is skipped entirely.
    """
    while True:
        # New session per check, so no pooled connection is held while waiting
        with SessionLocal() as db:
            flag = db.query(ApplicationSettings).filter(
                ApplicationSettings.key == "scheduled_downloads_running"
            ).first()
            if not flag or flag.value != "true":
                return
        await asyncio.sleep(SCHEDULER_CHECK_SECONDS)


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
