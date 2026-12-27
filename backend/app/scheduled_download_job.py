"""Scheduled download job with three-tier error handling.

This module implements the main scheduled job that processes all enabled channels
and downloads new videos. It integrates with the existing video_download_service
and uses the overlap prevention mechanism to prevent concurrent executions.

Three-Tier Error Handling:
1. Job Level: Prevent overlaps, continue on individual channel failures
2. Channel Level: Log errors, update history, continue with next channel
3. Video Level: Log errors, continue with next video (handled in video_download_service)

Key Features:
- Sequential channel processing (prevents system overload)
- Individual channel error isolation
- Retry logic for transient errors
- Comprehensive job statistics
- Integration with overlap prevention
- DownloadHistory tracking for all runs

Usage:
    This job is scheduled by SchedulerService and runs automatically
    based on the cron schedule in ApplicationSettings.
"""

import logging
import asyncio
import functools
import shutil
import os
from typing import Tuple
from pathlib import Path
from sqlalchemy import inspect
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import ObjectDeletedError

from app.config import get_settings
from app.database import SessionLocal
from app.media_layout import parse_season_dir
from app.models import Channel, ApplicationSettings, DownloadHistory, Download
from app.video_download_service import video_download_service
from app.overlap_prevention import scheduler_lock, media_delete_lock, JobAlreadyRunningError
from app.utils import YOUTUBE_UNREACHABLE, is_retryable_error
from app.time_utils import utc_now
from app.nfo_backfill_service import waits_for_nfo_writes

logger = logging.getLogger(__name__)

# Turn-taking between the scheduled jobs of this process, first come first served
_scheduled_job_turn = asyncio.Lock()


def _wait_for_turn(job):
    """
    Make a scheduled job wait until the other scheduled jobs are done.

    Jobs due in the same minute all start together, and the database flag taken
    by scheduler_lock only lets the first one through. Skipping the others would
    repeat at every run, so channels sharing a schedule would never update.

    The wait happens before the job opens its session or reads its channel, so
    it holds no database connection and sees changes made in the meantime. The
    queue stays short: with max_instances=1 (see SchedulerService) a job that is
    still waiting or running is not started a second time.
    """
    @functools.wraps(job)  # Keeps the name that persisted APScheduler jobs refer to
    async def wrapper(*args, **kwargs):
        async with _scheduled_job_turn:
            return await job(*args, **kwargs)
    return wrapper


def _is_switched_off(db: Session) -> bool:
    """
    Whether the user turned off automatic downloads (the "scheduler_enabled" setting).

    Every scheduled job asks this when it starts. The jobs themselves stay
    planned, so that turning the switch on again needs no re-planning and
    continues at the next due time.
    """
    setting = db.query(ApplicationSettings).filter(
        ApplicationSettings.key == "scheduler_enabled"
    ).first()
    return setting is not None and setting.value == "false"


def get_channels_for_global_run(db: Session):
    """
    Select the channels the global scheduled job should process.

    Channels with a custom schedule_override are excluded — they are
    processed by their own per-channel jobs (US-016) instead of the
    global cron schedule.

    Args:
        db: Database session

    Returns:
        List of enabled channels without a custom schedule
    """
    return db.query(Channel).filter(
        Channel.enabled == True,  # noqa: E712 (SQLAlchemy expression)
        (Channel.schedule_override.is_(None)) | (Channel.schedule_override == '')
    ).all()


@_wait_for_turn
async def scheduled_download_job():
    """
    Main scheduled download job with three-tier error handling.

    This job:
    1. Acquires lock to prevent overlapping executions
    2. Queries all enabled channels
    3. Processes each channel sequentially
    4. Retries transient errors
    5. Tracks statistics for monitoring
    6. Always releases lock (even on exceptions)

    Error Handling Strategy:
    - Job Level: Catches all exceptions to prevent scheduler disruption
    - Channel Level: Individual failures don't stop processing
    - Video Level: Handled by video_download_service

    The job is designed to be resilient and continue processing even
    when individual channels fail.
    """
    logger.info("Starting scheduled download job")

    db = SessionLocal()
    downloaded_summary = {
        "total_channels": 0,
        "successful_channels": 0,
        "failed_channels": 0,
        "total_videos": 0,
        "total_videos_deleted": 0,
        "start_time": utc_now()
    }

    try:
        if _is_switched_off(db):
            logger.info("Automatic downloads are turned off, skipping scheduled run")
            return

        # Job-level overlap prevention
        with scheduler_lock(db, "scheduled_downloads"):

            # Get enabled channels on the global schedule (channels with a
            # custom schedule_override run via their own per-channel jobs)
            channels = get_channels_for_global_run(db)
            downloaded_summary["total_channels"] = len(channels)
            manually_done = set()

            if not channels:
                logger.info("No enabled channels found for scheduled downloads")
                return

            logger.info(f"Processing {len(channels)} enabled channels")

            # Process each channel with individual error handling
            # Give up on the run after this many channels in a row couldn't reach YouTube.
            # Each was already retried after 30 s, so this rides out a short outage; more
            # than one, so a problem with a single channel can't block those after it.
            max_unreachable = 3
            unreachable_in_a_row = 0
            for channel in channels:
                if unreachable_in_a_row >= max_unreachable:
                    # Without a network each channel takes minutes to time out, and
                    # the lock would block later runs long after it is back
                    downloaded_summary["failed_channels"] += 1
                    _create_failed_history_record(channel.id, f"Not checked: {YOUTUBE_UNREACHABLE}", db)
                    continue

                channel_start_time = utc_now()

                try:
                    # Channels the user clicked on go first instead of after the whole job
                    manually_done |= await _let_clicks_go_first()
                    db.expire(channel)  # may have been changed or deleted in the meantime
                    if channel.id in manually_done:
                        logger.info(f"Channel '{channel.name}' was just downloaded manually, skipping")
                        downloaded_summary["successful_channels"] += 1
                        continue

                    logger.info(f"Processing channel: {channel.name} (ID: {channel.id})")

                    # Channel-level processing with error isolation
                    success, videos_downloaded, error_message = await _process_channel_with_recovery(
                        channel, db
                    )

                    unreachable_in_a_row = unreachable_in_a_row + 1 if error_message == YOUTUBE_UNREACHABLE else 0
                    if unreachable_in_a_row == max_unreachable:
                        logger.error(f"{YOUTUBE_UNREACHABLE}: not checking the remaining channels in this run")

                    if success:
                        downloaded_summary["successful_channels"] += 1
                        downloaded_summary["total_videos"] += videos_downloaded

                        # === BE-004B: AUTOMATIC VIDEO CLEANUP ===
                        # Clean up old videos if channel exceeds configured limit
                        # This runs after downloads complete to maintain storage limits
                        try:
                            deleted_count = await cleanup_old_videos(channel, db)
                            downloaded_summary["total_videos_deleted"] += deleted_count
                            if deleted_count > 0:
                                logger.info(
                                    f"Cleaned up {deleted_count} old video(s) for channel '{channel.name}' "
                                    f"(limit: {channel.limit})"
                                )
                        except Exception as e:
                            # Cleanup errors shouldn't stop the job
                            logger.error(f"Cleanup failed for channel '{channel.name}': {e}")

                        processing_time = (utc_now() - channel_start_time).total_seconds()
                        logger.info(
                            f"Channel '{channel.name}' completed successfully: "
                            f"{videos_downloaded} videos in {processing_time:.1f}s"
                        )
                    else:
                        downloaded_summary["failed_channels"] += 1
                        logger.error(f"Channel '{channel.name}' failed: {error_message}")

                except ObjectDeletedError:
                    logger.info("Skipping a channel that was deleted during this run")
                    continue

                except Exception as e:
                    # Individual channel failure shouldn't stop the entire job
                    db.rollback()
                    downloaded_summary["failed_channels"] += 1
                    # Not channel.id: reading it raises if the channel was deleted meanwhile
                    channel_id = inspect(channel).identity[0]
                    logger.error(f"Unexpected error processing channel {channel_id}: {e}")

                    # Create failed history record for monitoring
                    _create_failed_history_record(channel_id, str(e), db)

                    continue  # Continue with next channel

            # Log final summary
            total_time = (utc_now() - downloaded_summary["start_time"]).total_seconds()
            logger.info(
                f"Scheduled download job completed in {total_time:.1f}s: "
                f"{downloaded_summary['successful_channels']}/{downloaded_summary['total_channels']} channels successful, "
                f"{downloaded_summary['total_videos']} total videos downloaded"
            )

            # Update global job statistics
            _update_job_statistics(downloaded_summary, db)

            # Best-effort failure notification (no-op unless configured)
            if downloaded_summary["failed_channels"] > 0:
                from app.notification_service import send_notification
                # Worker thread: Apprise performs blocking network I/O and a
                # slow endpoint must not stall the shared event loop
                await asyncio.to_thread(
                    send_notification,
                    db,
                    "ChannelFinWatcher: scheduled run had failures",
                    f"{downloaded_summary['failed_channels']} of "
                    f"{downloaded_summary['total_channels']} channels failed. "
                    f"{downloaded_summary['total_videos']} videos downloaded. "
                    f"Check the dashboard for per-channel errors."
                )

    except JobAlreadyRunningError:
        logger.warning("Scheduled download job skipped - another instance already running")
        return
    except Exception as e:
        logger.error(f"Critical error in scheduled download job: {e}")
        # Don't re-raise - let scheduler continue with next scheduled run
    finally:
        db.close()


@_wait_for_turn
async def channel_download_job(channel_id: int):
    """
    Scheduled job for a single channel with a custom schedule (US-016).

    Created by SchedulerService for each channel whose schedule_override is
    set. Shares the "scheduled_downloads" lock with the global job, so a
    per-channel run never overlaps a global run (or another per-channel run).
    Scheduled jobs due at the same time run one after another; only if the lock
    is held by something else (e.g. the media migration command) is this
    execution skipped and the channel picked up at its next scheduled time.

    Args:
        channel_id: Database ID of the channel to process
    """
    db = SessionLocal()
    try:
        if _is_switched_off(db):
            logger.info(f"Automatic downloads are turned off, skipping scheduled run of channel {channel_id}")
            return

        channel = db.query(Channel).filter(Channel.id == channel_id).first()
        if not channel:
            logger.warning(f"Per-channel job: channel {channel_id} no longer exists, skipping")
            return
        if not channel.enabled:
            logger.info(f"Per-channel job: channel '{channel.name}' is disabled, skipping")
            return

        logger.info(f"Starting per-channel scheduled download for '{channel.name}' (ID: {channel_id})")

        # Shared lock: per-channel jobs serialize with the global job AND each
        # other. Custom schedules control *when* a channel runs, not parallelism
        # — sequential downloads are deliberate (one yt-dlp process at a time).
        with scheduler_lock(db, "scheduled_downloads"):
            # Channels the user clicked on go first, also when many of these jobs follow each other
            if channel_id in await _let_clicks_go_first():
                logger.info(f"Channel '{channel.name}' was just downloaded manually, skipping")
                return

            success, videos_downloaded, error_message = await _process_channel_with_recovery(channel, db)

            if success:
                try:
                    deleted_count = await cleanup_old_videos(channel, db)
                    if deleted_count > 0:
                        logger.info(
                            f"Cleaned up {deleted_count} old video(s) for channel '{channel.name}' "
                            f"(limit: {channel.limit})"
                        )
                except Exception as e:
                    logger.error(f"Cleanup failed for channel '{channel.name}': {e}")

                logger.info(
                    f"Per-channel job for '{channel.name}' completed: {videos_downloaded} videos downloaded"
                )
            else:
                logger.error(f"Per-channel job for '{channel.name}' failed: {error_message}")
                # Best-effort failure notification (no-op unless configured;
                # worker thread keeps blocking network I/O off the event loop)
                from app.notification_service import send_notification
                await asyncio.to_thread(
                    send_notification,
                    db,
                    f"ChannelFinWatcher: '{channel.name}' download failed",
                    f"Scheduled download for '{channel.name}' failed: {error_message}"
                )

    except JobAlreadyRunningError:
        logger.info(
            f"Per-channel job for channel {channel_id} skipped - another download job is running"
        )
    except Exception as e:
        db.rollback()
        logger.error(f"Critical error in per-channel job for channel {channel_id}: {e}")
        # Record the failure so it's visible in the Download History view,
        # matching the global job's behavior for unexpected errors
        _create_failed_history_record(channel_id, str(e), db)
    finally:
        db.close()


async def _let_clicks_go_first() -> set:
    """
    Download the channels the user clicked on before the job goes on.

    Clicks are an extra: whatever goes wrong with them, the job continues and
    counts no channel as failed or done because of it.

    Returns:
        Ids of the channels that were just downloaded, so the job can skip them
    """
    try:
        # Import here to avoid circular dependency
        from app.background_downloads import run_before_next_channel

        return await run_before_next_channel()
    except Exception as e:
        logger.error(f"Could not run the waiting manual downloads, continuing without them: {e}")
        return set()


async def _process_channel_with_recovery(channel: Channel, db: Session) -> Tuple[bool, int, str]:
    """
    Process single channel with comprehensive error recovery.

    Implements retry logic for transient errors (network issues, rate limits).
    Non-retryable errors (channel deleted, invalid URL) fail immediately.

    Args:
        channel: Channel database model
        db: Database session

    Returns:
        Tuple of (success, videos_downloaded, error_message)

    Retry Strategy:
        - Maximum 2 retries
        - 30 second delay between retries
        - Only retry transient/network errors
        - Fail fast on permanent errors
    """
    max_retries = 2
    retry_count = 0

    while retry_count < max_retries:
        try:
            # Use existing video download service (worker thread: this is
            # minutes of blocking yt-dlp work and the scheduler shares the
            # event loop with the API)
            success, videos_downloaded, error_message = await asyncio.to_thread(
                video_download_service.process_channel_downloads, channel, db
            )

            # If successful or non-retryable error, return immediately
            if success or not _is_retryable_error(error_message):
                return success, videos_downloaded, error_message

            # Retryable error - log and try again
            retry_count += 1
            if retry_count < max_retries:
                logger.warning(
                    f"Retryable error for channel '{channel.name}' (attempt {retry_count}/{max_retries}): "
                    f"{error_message}"
                )
                await asyncio.sleep(30)  # Wait before retry

        except Exception as e:
            db.rollback()  # Else the retry and all later channels fail as well
            error_message = str(e)
            retry_count += 1

            if retry_count < max_retries:
                logger.warning(f"Exception in channel processing, retrying: {error_message}")
                await asyncio.sleep(30)
            else:
                logger.error(f"Max retries exceeded for channel '{channel.name}': {error_message}")
                return False, 0, error_message

    return False, 0, error_message


def _is_retryable_error(error_message: str) -> bool:
    """
    Determine if an error is worth retrying.

    Retryable errors include:
    - Network timeouts and connection issues
    - Rate limiting (HTTP 429, 503)
    - Temporary service unavailability

    Non-retryable errors include:
    - Channel deleted or private
    - Invalid URL format
    - Disk space exhausted
    - Authentication issues

    Args:
        error_message: Error message string from failed operation

    Returns:
        True if error should be retried, False otherwise
    """
    # Delegates to the shared classifier so channel-level and per-video
    # retry logic agree on what counts as transient
    return is_retryable_error(error_message)


def _create_failed_history_record(channel_id: int, error_message: str, db: Session):
    """
    Create history record for failed channel processing.

    This ensures all job runs are tracked, even failures, for monitoring
    and debugging purposes.

    Args:
        channel_id: Channel database ID
        error_message: Error description
        db: Database session
    """
    try:
        history = DownloadHistory(
            channel_id=channel_id,
            run_date=utc_now(),
            videos_found=0,
            videos_downloaded=0,
            videos_skipped=0,
            status='failed',
            error_message=error_message[:500],  # Truncate long errors
            completed_at=utc_now()
        )
        db.add(history)
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Failed to create history record for channel {channel_id}: {e}")


def _remove_video_files(file_path: Path, video_id: str) -> None:
    """
    Delete one video's files, and its folder if the folder belongs to it alone.

    Downloads get a folder per video, but reindexed files can lie loose in a
    season or channel folder, next to other videos. Those must survive.

    Args:
        file_path: Recorded path of the video file
        video_id: YouTube video ID

    Raises:
        OSError: If a file cannot be deleted, or a symlink leads out of the media folder
    """
    video_dir = file_path.parent
    if not video_dir.exists():
        logger.warning(f"Video directory not found (already deleted?): {video_dir}")
        return

    media_root = Path(get_settings().media_dir)
    if video_dir.is_relative_to(media_root) and not video_dir.resolve().is_relative_to(media_root.resolve()):
        raise OSError(f"Refusing to follow a symlink out of the media folder: {video_dir}")

    def is_own(path: Path) -> bool:
        return f"[{video_id}]" in path.name or path.name.startswith(f"{file_path.stem}.")

    if f"[{video_id}]" in video_dir.name:
        # Other files in the video's own folder go with it, except another video
        own_folder = not any(
            p.name.lower().endswith(video_download_service.VIDEO_EXTENSIONS) and not is_own(p)
            for p in video_dir.rglob("*")
        )
    elif video_dir == media_root or video_dir.parent == media_root or parse_season_dir(str(video_dir.name)):
        own_folder = False
    else:
        own_folder = all(is_own(p) for p in video_dir.iterdir())

    if own_folder:
        shutil.rmtree(video_dir)
        logger.debug(f"Deleted video directory: {video_dir}")
        return

    for path in video_dir.iterdir():
        if is_own(path) and (path.is_symlink() or not path.is_dir()):
            path.unlink()
            logger.debug(f"Deleted video file: {path}")


def _update_job_statistics(summary: dict, db: Session):
    """
    Update global job statistics for monitoring dashboard.

    Stores comprehensive job statistics in ApplicationSettings for display
    in the UI dashboard and monitoring endpoints.

    Args:
        summary: Dictionary with job execution statistics
        db: Database session

    Statistics Stored:
        - scheduler_last_run_summary: Full summary dict as string
        - scheduler_last_successful_run: ISO timestamp
        - scheduler_total_channels_last_run: Channel count
        - scheduler_successful_channels_last_run: Success count
        - scheduler_total_videos_last_run: Video count
    """
    try:
        stats_keys = [
            ("scheduler_last_run_summary", str(summary)),
            ("scheduler_last_successful_run", summary["start_time"].isoformat()),
            ("scheduler_total_channels_last_run", str(summary["total_channels"])),
            ("scheduler_successful_channels_last_run", str(summary["successful_channels"])),
            ("scheduler_total_videos_last_run", str(summary["total_videos"])),
            ("scheduler_total_videos_deleted_last_run", str(summary.get("total_videos_deleted", 0)))
        ]

        for key, value in stats_keys:
            setting = db.query(ApplicationSettings).filter(
                ApplicationSettings.key == key
            ).first()

            if setting:
                setting.value = value
                setting.updated_at = utc_now()
            else:
                setting = ApplicationSettings(
                    key=key,
                    value=value,
                    description=f"Scheduler statistic: {key}",
                    created_at=utc_now(),
                    updated_at=utc_now()
                )
                db.add(setting)

        db.commit()

    except Exception as e:
        db.rollback()
        logger.error(f"Failed to update job statistics: {e}")


@waits_for_nfo_writes
async def cleanup_old_videos(channel: Channel, db: Session) -> int:
    """
    Delete oldest videos when channel exceeds configured limit.

    This function maintains the video count at the channel's configured limit
    by deleting the oldest videos (by upload_date). It handles both database
    records and physical files on disk.

    Process:
    1. Query all completed downloads for the channel
    2. Sort by upload_date (newest first)
    3. Calculate how many videos exceed the limit
    4. Delete oldest videos (both DB records and files)
    5. Return count of deleted videos

    Args:
        channel: Channel database model with configured limit
        db: Database session

    Returns:
        Number of videos deleted

    Error Handling:
        - Missing files are logged but don't stop deletion
        - Individual file deletion errors don't prevent DB cleanup
        - All errors logged with context for debugging

    Example:
        Channel has limit=10, currently has 13 videos
        → Deletes 3 oldest videos
        → Returns 3
    """
    async with media_delete_lock:
        return await _cleanup_old_videos_locked(channel, db)


async def _cleanup_old_videos_locked(channel: Channel, db: Session) -> int:
    """Body of cleanup_old_videos; the caller must hold media_delete_lock."""
    try:
        # Query all completed downloads with existing files, sorted to put NULLs first, then oldest to newest
        # This ensures videos without upload_date metadata are deleted first, followed by oldest videos
        #
        # IMPORTANT: Filter for deleted_at IS NULL to prevent edge case where a manually restored
        # deleted video (file_exists=True but deleted_at NOT NULL) would be incorrectly counted
        downloads = db.query(Download).filter(
            Download.channel_id == channel.id,
            Download.status == "completed",
            Download.file_exists == True,
            Download.deleted_at.is_(None)  # Only count active videos, not manually restored deleted ones
        ).order_by(
            Download.upload_date.is_(None).desc(),  # NULLs first (they're old videos without metadata)
            Download.upload_date.asc()               # Then oldest to newest by actual date
        ).all()

        # A video without upload_date is not old if YouTube just listed it as recent: move those
        # to the end (stable sort). Deleting them would lose the newest videos for good, because
        # a completed download is not fetched again.
        listed_ids = getattr(channel, "listed_video_ids", set())
        downloads.sort(key=lambda d: d.upload_date is None and d.video_id in listed_ids)

        current_count = len(downloads)

        # If we're at or under the limit, no cleanup needed
        if current_count <= channel.limit:
            logger.debug(f"Channel '{channel.name}' has {current_count} videos (limit: {channel.limit}), no cleanup needed")
            return 0

        # Calculate how many videos to delete (oldest ones)
        excess_count = current_count - channel.limit
        videos_to_delete = downloads[:excess_count]  # Get the oldest videos (at the start of list)

        logger.info(
            f"Channel '{channel.name}' has {current_count} videos (limit: {channel.limit}), "
            f"deleting {excess_count} oldest video(s)"
        )

        deleted_count = 0
        deleted_video_names = []  # Track deleted video names for logging

        for download in videos_to_delete:
            try:
                # Delete physical file/directory if it exists
                if download.file_path and download.file_exists:
                    # Only the disk work leaves the event loop: on slow storage
                    # (NAS) it would otherwise freeze every other request
                    await asyncio.to_thread(
                        _remove_video_files, Path(download.file_path), download.video_id
                    )

                # Mark database record as deleted (preserve history)
                # Don't delete the record - just mark when it was removed from disk
                download.file_exists = False
                download.deleted_at = utc_now()
                deleted_count += 1
                deleted_video_names.append(download.title)  # Track for summary log

                logger.debug(
                    f"Marked video as deleted '{download.title}' (ID: {download.video_id}, "
                    f"uploaded: {download.upload_date})"
                )

            except Exception as e:
                # Log error but continue with other deletions
                logger.error(
                    f"Failed to delete video '{download.title}' (ID: {download.video_id}): {e}"
                )
                # Still try to mark the DB record as deleted
                try:
                    download.file_exists = False
                    download.deleted_at = utc_now()
                    deleted_count += 1
                    deleted_video_names.append(download.title)  # Track even if file deletion failed
                except Exception as db_error:
                    logger.error(f"Failed to mark database record as deleted for video {download.video_id}: {db_error}")

        # Commit all deletions
        db.commit()

        # Build detailed log message with video names
        if deleted_video_names:
            video_list = "\n  - ".join(deleted_video_names)
            logger.info(
                f"Cleanup completed for channel '{channel.name}': "
                f"deleted {deleted_count}/{excess_count} video(s), "
                f"now has {current_count - deleted_count} videos (limit: {channel.limit})\n"
                f"  Deleted videos:\n  - {video_list}"
            )
        else:
            logger.info(
                f"Cleanup completed for channel '{channel.name}': "
                f"deleted {deleted_count}/{excess_count} video(s), "
                f"now has {current_count - deleted_count} videos (limit: {channel.limit})"
            )

        return deleted_count

    except Exception as e:
        db.rollback()
        logger.error(f"Error during cleanup for channel '{channel.name}': {e}")
        return 0
