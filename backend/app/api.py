"""API endpoints for the application."""
import os
import re
import glob
import shutil
import asyncio
import logging
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app.database import get_db
from app.config import get_settings
from app.models import Channel, Download, DownloadHistory, ApplicationSettings
from app.overlap_prevention import scheduler_lock, media_delete_lock, JobAlreadyRunningError
from app.youtube_service import youtube_service
from app.metadata_service import metadata_service
from app.video_download_service import video_download_service
from app.scheduled_download_job import cleanup_old_videos
from app.nfo_backfill_service import waits_for_nfo_writes
from app.utils import update_channel_in_yaml, remove_channel_from_yaml, sync_setting_to_yaml, get_default_video_limit as get_default_limit_setting, get_default_quality_preset, channel_dir_name
from app.time_utils import utc_now, utc_from_timestamp
from app.schemas import (
    Channel as ChannelSchema,
    ChannelCreate,
    ChannelUpdate,
    ChannelList,
    SystemHealth,
    DefaultVideoLimitUpdate,
    DefaultVideoLimitResponse,
    DefaultQualityUpdate,
    DefaultQualityResponse,
    Download as DownloadSchema,
    DownloadList,
    DownloadWithChannel,
    GlobalDownloadList,
    RetryDownloadResponse,
    DownloadHistory as DownloadHistorySchema,
    NfoSettingsUpdate,
    NotificationSettingsUpdate,
    DiskUsage,
    ChannelDashboardItem,
    DashboardTotals,
    DashboardResponse,
    DownloadTriggerResponse,
    SchedulerStatusResponse,
    UpdateScheduleRequest,
    UpdateScheduleResponse,
    SchedulerEnableRequest,
    ValidateCronResponse,
)

logger = logging.getLogger(__name__)

# Create API router
router = APIRouter()


def _normalize_schedule_override(value: Optional[str]) -> Optional[str]:
    """Validate a channel schedule_override, normalizing blank values to None.

    Raises:
        HTTPException 400: If the cron expression is invalid
    """
    # Deferred import: cron_validation resolves the configured timezone at
    # import time; keeping it lazy avoids ordering surprises at module load
    from app.cron_validation import validate_cron_expression

    if value is None or not value.strip():
        return None

    value = value.strip()
    is_valid, error, _ = validate_cron_expression(value)
    if not is_valid:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid schedule_override: {error}"
        )
    return value


def _sync_channel_schedule_safe(channel: Channel):
    """Sync a channel's per-channel scheduler job, never failing the request.

    Scheduler updates are supplementary to the database change — if the
    scheduler is unavailable (e.g., during tests), log and continue. Jobs
    are also reconciled from the database on every startup.
    """
    # Deferred import: importing scheduler_service instantiates the global
    # APScheduler; keep it lazy so importing the API module stays side-effect free
    from app.scheduler_service import scheduler_service

    try:
        scheduler_service.sync_channel_schedule(
            channel.id, channel.schedule_override, channel.enabled
        )
    except Exception as e:
        logger.warning(f"Failed to sync scheduler job for channel {channel.id}: {e}")


def _remove_channel_schedule_safe(channel_id: int):
    """Remove a deleted channel's per-channel scheduler job, never failing the request."""
    # Deferred import: importing scheduler_service instantiates the global
    # APScheduler; keep it lazy so importing the API module stays side-effect free
    from app.scheduler_service import scheduler_service

    try:
        scheduler_service.sync_channel_schedule(channel_id, None, False)
    except Exception as e:
        logger.warning(f"Failed to remove scheduler job for channel {channel_id}: {e}")


@router.get("/channels", response_model=ChannelList)
async def list_channels(db: Session = Depends(get_db)):
    """List all channels with summary statistics."""
    channels = db.query(Channel).all()
    enabled_count = db.query(Channel).filter(Channel.enabled == True).count()
    
    return ChannelList(
        channels=channels,
        total=len(channels),
        enabled=enabled_count
    )


@router.post("/channels", response_model=ChannelSchema)
async def create_channel(channel: ChannelCreate, db: Session = Depends(get_db)):
    """
    Create a new YouTube channel for monitoring.
    
    This endpoint handles the complete channel addition workflow:
    1. Validates and normalizes the YouTube URL
    2. Extracts channel metadata using yt-dlp (without downloading videos)
    3. Checks for duplicate channels using YouTube's channel_id
    4. Stores the channel in the database for future monitoring
    5. Starts downloading the recent videos in the background: the response does
       not wait for them (see manual_pending in GET /downloads/active)
    
    Args:
        channel: Channel creation data including URL and monitoring settings
        db: Database session dependency
    
    Returns:
        Channel: The created channel with extracted metadata
        
    Raises:
        HTTPException 400: If URL is invalid or channel already exists
        HTTPException 400: If YouTube channel cannot be accessed or doesn't exist
        
    Example:
        POST /api/v1/channels
        {
            "url": "https://www.youtube.com/@MrsRachel",
            "limit": 10,
            "enabled": true,
            "quality_preset": "best"
        }
    """
    from app import background_downloads

    # Validate custom schedule before doing any expensive work
    channel.schedule_override = _normalize_schedule_override(channel.schedule_override)

    # Normalize URL to consistent format (handles www, mobile URLs, etc.)
    # This prevents duplicates when users enter different URL formats for same channel
    normalized_url = youtube_service.normalize_channel_url(str(channel.url))
    
    # Extract channel metadata using yt-dlp (Story 1: metadata only, no video downloads)
    # Runs in a worker thread: yt-dlp network I/O is blocking and must not
    # stall the event loop for other requests
    success, channel_info, error = await asyncio.to_thread(
        youtube_service.extract_channel_info, normalized_url
    )
    if not success:
        raise HTTPException(status_code=400, detail=f"Failed to extract channel information: {error}")
    
    # Check for duplicate channels using YouTube's unique channel_id
    # This prevents adding the same channel multiple times even with different URL formats
    # (e.g., /@handle vs /channel/UC... URLs for the same channel)
    existing = db.query(Channel).filter(Channel.channel_id == channel_info['channel_id']).first()
    if existing:
        raise HTTPException(
            status_code=400, 
            detail=f"This channel is already being monitored as '{existing.name}' with URL: {existing.url}"
        )
    
    # === APPLY DEFAULT VIDEO LIMIT (User Story 3) ===
    # If no limit specified, use the global default setting
    # This implements the core functionality of User Story 3
    channel_limit = channel.limit
    if channel_limit is None:
        channel_limit = get_default_limit_setting(db)
        logger.info(f"Applied default video limit {channel_limit} to new channel: {channel_info['name']}")

    # === APPLY DEFAULT QUALITY PRESET (US-015) ===
    # If no quality specified, use the global default setting
    channel_quality = channel.quality_preset
    if channel_quality is None:
        channel_quality = get_default_quality_preset(db)
        logger.info(f"Applied default quality preset '{channel_quality}' to new channel: {channel_info['name']}")

    # SQLite would reuse the id of the newest channel once that is deleted. Its
    # download may still be running then, and this channel would be mistaken for
    # it. So skip every id that has a download history.
    last_id = max(
        db.query(func.max(Channel.id)).scalar() or 0,
        db.query(func.max(DownloadHistory.channel_id)).scalar() or 0,
    )

    # Create new channel record with extracted YouTube metadata
    db_channel = Channel(
        id=last_id + 1,
        url=normalized_url,                              # Normalized URL for consistency
        channel_id=channel_info['channel_id'],           # YouTube's unique channel identifier
        name=channel_info['name'],                       # Channel name extracted from YouTube
        limit=channel_limit,                             # User-specified or default video limit
        enabled=channel.enabled,                         # Monitoring enabled/disabled
        schedule_override=channel.schedule_override,     # Custom schedule (if any)
        quality_preset=channel_quality,                  # User-specified or default quality
        metadata_status="pending",                       # Initial metadata status
    )
    
    # Persist to database. The duplicate check above is not atomic with this
    # commit: now that metadata extraction runs in a worker thread, two
    # near-simultaneous requests for the same channel can both pass the check.
    # The unique constraint on channel_id is the real guard — translate its
    # violation into the same friendly 400 the check produces.
    try:
        db.add(db_channel)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail="This channel is already being monitored (it was added by a concurrent request)."
        )
    db.refresh(db_channel)  # Refresh to get auto-generated fields (id, timestamps)
    
    # === METADATA PROCESSING (Story 004) ===
    # Process complete channel metadata including directory creation and image
    # downloads (blocking network/disk I/O → worker thread)
    metadata_success, metadata_errors = await asyncio.to_thread(
        metadata_service.process_channel_metadata, db, db_channel, normalized_url, channel_info
    )
    
    if not metadata_success:
        logger.warning(f"Metadata processing failed for channel {db_channel.id}: {metadata_errors}")
        # Channel was created successfully, metadata processing is supplementary
        # Don't fail the API call, but log the warnings
    elif db_channel.enabled:
        # === VIDEO DOWNLOADS (Story 005) ===
        # Only registered here, the background worker downloads the videos: that
        # takes minutes, and the web UI's proxy gives up on a request after two
        logger.info(f"Starting initial video downloads in the background for new channel: {db_channel.name}")
        background_downloads.start(db, db_channel.id, scheduler_running=False)

    # Sync to YAML configuration
    try:
        channel_dict = {
            "url": db_channel.url,
            "name": db_channel.name,
            "limit": db_channel.limit,
            "enabled": db_channel.enabled,
            "quality_preset": db_channel.quality_preset,
            "schedule_override": db_channel.schedule_override,
        }
        update_channel_in_yaml(channel_dict)
    except Exception as e:
        logger.warning(f"Failed to sync new channel to YAML: {e}")
        # Don't fail the API call if YAML sync fails

    # Register per-channel scheduler job if a custom schedule was provided (US-016)
    if db_channel.schedule_override:
        _sync_channel_schedule_safe(db_channel)

    return db_channel


@router.get("/channels/{channel_id}", response_model=ChannelSchema)
async def get_channel(channel_id: int, db: Session = Depends(get_db)):
    """Get a specific channel by ID."""
    channel = db.query(Channel).filter(Channel.id == channel_id).first()
    if not channel:
        logger.info(f"Delete requested for channel_id={channel_id}, but channel was not found")
        raise HTTPException(status_code=404, detail="Channel not found")
    return channel


@router.put("/channels/{channel_id}", response_model=ChannelSchema)
async def update_channel(
    channel_id: int, 
    channel_update: ChannelUpdate, 
    db: Session = Depends(get_db)
):
    """
    Update a channel's settings including video limit.
    
    This endpoint implements User Story 2: Configure Channel Video Limit
    
    Supports partial updates - only provided fields are modified:
    - limit: Video limit (1-100, validated by Pydantic)
    - enabled: Enable/disable monitoring 
    - name: Channel display name
    - schedule_override: Custom cron schedule
    - quality_preset: Video quality preference
    
    Features:
    - Input validation via Pydantic schemas (1-100 range for limits)
    - Automatic YAML configuration sync after database update
    - Graceful error handling - YAML sync failures don't fail API call
    - Returns complete updated channel object
    
    Args:
        channel_id: Database ID of channel to update
        channel_update: Partial channel update data (only changed fields)
        
    Returns:
        Channel: Complete updated channel object with new timestamps
        
    Raises:
        HTTPException 404: Channel not found
        HTTPException 422: Validation error (invalid limit range, etc.)
        
    Example:
        PUT /api/v1/channels/123
        {
            "limit": 25
        }
    """
    channel = db.query(Channel).filter(Channel.id == channel_id).first()
    if not channel:
        raise HTTPException(status_code=404, detail="Channel not found")

    # Update only provided fields
    update_data = channel_update.model_dump(exclude_unset=True)
    if 'schedule_override' in update_data:
        update_data['schedule_override'] = _normalize_schedule_override(update_data['schedule_override'])
    for field, value in update_data.items():
        setattr(channel, field, value)

    db.commit()
    db.refresh(channel)

    # Keep the per-channel scheduler job in sync when the schedule or
    # enabled state changes (US-016)
    if 'schedule_override' in update_data or 'enabled' in update_data:
        _sync_channel_schedule_safe(channel)
    
    # === YAML CONFIGURATION SYNC ===
    # Keep YAML config file in sync with database changes for User Story 2
    # This ensures web UI changes are reflected in the configuration file
    try:
        channel_dict = {
            "url": channel.url,
            "name": channel.name,
            "limit": channel.limit,                    # Updated limit from user input
            "enabled": channel.enabled,
            "quality_preset": channel.quality_preset,
            "schedule_override": channel.schedule_override,
        }
        update_channel_in_yaml(channel_dict)          # Thread-safe YAML update
    except Exception as e:
        # Graceful degradation: Log warning but don't fail the API call
        # Database update succeeded, YAML sync is supplementary
        logger.warning(f"Failed to sync channel update to YAML: {e}")
        # API continues to return success since database update worked
    
    return channel


@router.post("/channels/{channel_id}/refresh-metadata")
def refresh_channel_metadata(channel_id: int, db: Session = Depends(get_db)):
    """
    Refresh channel metadata including directory structure and images.

    This endpoint implements metadata refresh functionality for Story 004.
    It extracts fresh metadata from YouTube, updates the JSON file,
    and redownloads cover/backdrop images.

    Declared sync (not async) on purpose: the refresh is blocking
    network/disk I/O, so FastAPI runs it in the threadpool instead of
    stalling the event loop.

    Args:
        channel_id: Database ID of channel to refresh
        
    Returns:
        dict: Status message and any warnings
        
    Raises:
        HTTPException 404: Channel not found
        HTTPException 400: Metadata refresh failed
    """
    channel = db.query(Channel).filter(Channel.id == channel_id).first()
    if not channel:
        raise HTTPException(status_code=404, detail="Channel not found")
    
    # Refresh metadata using metadata service
    success, errors = metadata_service.refresh_channel_metadata(db, channel)
    
    if not success:
        raise HTTPException(
            status_code=400,
            detail=f"Metadata refresh failed: {'; '.join(errors)}"
        )
    
    response_data = {"message": "Channel metadata refreshed successfully"}
    if errors:
        response_data["warnings"] = errors
    
    return response_data


@router.post("/channels/{channel_id}/reindex")
def reindex_channel(channel_id: int, db: Session = Depends(get_db)):
    """
    Reindex a channel's media folder to sync database with disk state.

    Protected by an application-level lock (same mechanism as the scheduler)
    so concurrent reindex operations cannot create duplicate records.

    Declared sync (not async) on purpose: the reindex walks the media tree
    and probes files (blocking disk I/O), so FastAPI runs it in the
    threadpool instead of stalling the event loop.

    This will:
    - Find all video files on disk
    - Update/create Download records to match
    - Mark missing files as file_exists=False

    Args:
        channel_id: Database ID of channel to reindex
        db: Database session

    Returns:
        dict: Statistics about reindex operation

    Raises:
        HTTPException 404: If channel not found
        HTTPException 409: If another reindex operation is already running
    """
    channel = db.query(Channel).filter(Channel.id == channel_id).first()
    if not channel:
        raise HTTPException(status_code=404, detail="Channel not found")

    settings = get_settings()

    try:
        with scheduler_lock(db, "reindex"):
            return _reindex_channel_media(channel, settings, db)
    except JobAlreadyRunningError:
        raise HTTPException(
            status_code=409,
            detail="A reindex is already in progress (possibly for another channel). Please wait and try again."
        )


def _reindex_channel_media(channel: Channel, settings, db: Session) -> dict:
    """Scan a channel's media directory and sync Download records with disk state."""
    # Find channel media directory - first try stored path, then directory search
    media_path = None

    # Method 1: Try database-stored directory path
    if channel.directory_path and os.path.exists(channel.directory_path):
        media_path = channel.directory_path
        logger.info(f"Using stored directory path for reindex: {media_path}")
    else:
        # Method 2: Fallback directory search
        all_dirs = glob.glob(os.path.join(settings.media_dir, '*/'))
        for directory in all_dirs:
            if channel.channel_id in os.path.basename(directory.rstrip('/')):
                media_path = directory.rstrip('/')
                # Update the database with the found path for next time
                channel.directory_path = media_path
                db.add(channel)
                db.commit()
                logger.info(f"Found and saved media directory for reindex: {media_path}")
                break

    stats = {
        "channel": channel.name,
        "found": 0,
        "missing": 0,
        "added": 0,
        "skipped": 0,  # Videos without valid metadata
        "errors": []
    }

    try:
        # Find all video files on disk
        video_ids_on_disk = set()
        if media_path and os.path.exists(media_path):
            # Load the channel's rows once: a video has ~5 files on disk, and a
            # query per file adds up on large channels
            known_downloads = {
                d.video_id: d
                for d in db.query(Download).filter(Download.channel_id == channel.id)
            }

            for root, dirs, files in os.walk(media_path):
                for file in files:
                    # Skip partial downloads
                    if file.endswith('.part'):
                        continue
                    
                    # Extract video ID from filename [video_id]
                    match = re.search(r'\[([a-zA-Z0-9_-]{11})\]', file)
                    if match:
                        video_id = match.group(1)
                        video_ids_on_disk.add(video_id)
                        
                        is_sidecar = file.endswith(video_download_service.SIDECAR_EXTENSIONS)

                        # Check if we have a record
                        download = known_downloads.get(video_id)
                        if download is None and not is_sidecar:
                            # Downloads can run during a reindex, so this row may
                            # be newer than known_downloads. Adding it a second
                            # time would fail the whole reindex at commit.
                            download = db.query(Download).filter(
                                Download.video_id == video_id,
                                Download.channel_id == channel.id
                            ).first()
                        
                        if not download and db.query(Download.id).filter(Download.video_id == video_id).first():
                            continue  # A collaboration that is recorded under another channel

                        if download:
                            if not download.file_exists:
                                download.file_exists = True
                                download.file_path = os.path.join(root, file)
                                stats["found"] += 1

                                # Try to backfill upload_date if missing
                                if not download.upload_date:
                                    video_file_path = os.path.join(root, file)
                                    upload_date = video_download_service.extract_upload_date_from_info_json(video_file_path)
                                    if upload_date:
                                        download.upload_date = upload_date
                                        logger.debug(f"Reindex: Backfilled upload_date={upload_date} for existing {video_id}")
                        else:
                            # Create new record for orphaned file
                            try:
                                # Extract metadata (.info.json + embedded fallback)
                                video_file_path = os.path.join(root, file)
                                # Sidecars never yield any, so don't spawn ffprobe for them
                                metadata = None if is_sidecar else video_download_service.extract_video_metadata(video_file_path)

                                if metadata and metadata.get('title'):
                                    # Create DB record with real metadata
                                    download = Download(
                                        channel_id=channel.id,
                                        video_id=video_id,
                                        title=metadata['title'],
                                        upload_date=metadata.get('upload_date'),
                                        status='completed',
                                        file_exists=True,
                                        file_path=video_file_path,
                                        completed_at=utc_now()
                                    )
                                    db.add(download)
                                    stats["added"] += 1
                                    logger.debug(f"Reindex: Added record with metadata for {video_id}: {metadata['title']}")
                                else:
                                    # Skip videos without valid metadata
                                    stats["skipped"] += 1
                                    logger.warning(f"Reindex: Skipping {video_id} - no valid metadata (.info.json or embedded)")
                            except Exception as e:
                                stats["errors"].append(f"Failed to add record for {video_id}: {str(e)}")
        
        # Mark missing files in database
        db_downloads = db.query(Download).filter(
            Download.channel_id == channel.id,
            Download.status == 'completed'
        ).all()
        
        for download in db_downloads:
            if download.video_id not in video_ids_on_disk:
                # The channel can have a second folder that was not scanned (see
                # _find_channel_video), so also check the recorded file itself
                if download.file_exists and not (download.file_path and os.path.exists(download.file_path)):
                    download.file_exists = False
                    stats["missing"] += 1
        
        db.commit()
        
        logger.info(f"Reindex completed for channel {channel.name}: found={stats['found']}, missing={stats['missing']}, added={stats['added']}")
        
        return stats
        
    except Exception as e:
        db.rollback()
        logger.error(f"Error during reindex of channel {channel.id}: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Reindex failed: {str(e)}"
        )


def _find_channel_media_dir(
    directory_path: Optional[str], youtube_channel_id: str, media_dir: str
) -> Optional[str]:
    """
    Locate a channel's media directory: the stored path, else a directory search.

    Blocking disk access; run in a worker thread.
    """
    # Method 1: Try database-stored directory path
    if directory_path and os.path.exists(directory_path):
        logger.info(f"Using stored directory path: {directory_path}")
        return directory_path

    # Method 2: Fallback directory search
    for directory in glob.glob(os.path.join(media_dir, '*/')):
        if youtube_channel_id in os.path.basename(directory.rstrip('/')):
            media_path = directory.rstrip('/')
            logger.info(f"Found media directory: {media_path}")
            return media_path

    return None


def _delete_channel_media(media_path: str, media_dir: str, channel_id: int) -> tuple[bool, int]:
    """
    Delete a channel's media directory, refusing any path outside media_dir.

    Blocking disk access (seconds on a NAS); run in a worker thread. Failures
    are logged, not raised, so the channel itself can still be removed.

    Returns:
        Tuple of (media_deleted, files_deleted)
    """
    files_deleted = 0
    try:
        if not os.path.exists(media_path):
            return False, 0
        # Safety check - ensure we're only deleting within media directory
        media_path = os.path.abspath(media_path)
        media_root = os.path.abspath(media_dir)
        # Use commonpath for safer validation
        if os.path.commonpath([media_path, media_root]) == media_root and media_path != media_root:
            # Count files before deletion
            for root, dirs, files in os.walk(media_path):
                files_deleted += len(files)
            shutil.rmtree(media_path)
            logger.info(f"Deleted {files_deleted} files from {media_path}")
            return True, files_deleted
    except Exception as e:
        logger.warning(f"Failed to delete media for channel {channel_id}: {e}")
    return False, 0


@router.delete("/channels/{channel_id}")
@waits_for_nfo_writes
async def delete_channel(
    channel_id: int, 
    delete_media: bool = False,
    db: Session = Depends(get_db)
):
    """
    Delete a channel with optional media deletion.
    
    Args:
        channel_id: ID of channel to delete
        delete_media: If True, also delete downloaded video files
        db: Database session
        
    Returns:
        dict: Deletion status with media deletion summary
    """
    # The lookup is inside the lock so that a second delete of the same channel
    # waits for the first one and then gets a clean 404.
    async with media_delete_lock:
        return await _delete_channel_locked(channel_id, delete_media, db)


async def _delete_channel_locked(channel_id: int, delete_media: bool, db: Session) -> dict:
    """Body of delete_channel; the caller must hold media_delete_lock."""
    channel = db.query(Channel).filter(Channel.id == channel_id).first()
    if not channel:
        raise HTTPException(status_code=404, detail="Channel not found")
    
    # Store info for response before deletion
    settings = get_settings()
    channel_id = channel.id  # Store ID before deletion
    channel_name = channel.name
    channel_url = channel.url
    
    # Find channel media directory - first try stored path, then directory search.
    # Disk work runs in a worker thread: on slow storage (NAS) it takes seconds
    # and would otherwise freeze every other request.
    media_path = await asyncio.to_thread(
        _find_channel_media_dir, channel.directory_path, channel.channel_id, settings.media_dir
    )
    
    # Optionally delete media files BEFORE database (for better consistency)
    media_deleted = False
    files_deleted = 0
    if delete_media and media_path:
        media_deleted, files_deleted = await asyncio.to_thread(
            _delete_channel_media, media_path, settings.media_dir, channel_id
        )
    
    # Delete from database AFTER filesystem operations (cascade deletes Download records)
    db.delete(channel)
    db.commit()

    # Remove from YAML config
    try:
        remove_channel_from_yaml(channel_url)
    except Exception as e:
        logger.warning(f"Failed to remove channel from YAML: {e}")

    # Remove any per-channel scheduler job (US-016)
    _remove_channel_schedule_safe(channel_id)

    return {
        "message": f"Channel '{channel_name}' deleted successfully",
        "channel_id": channel_id,
        "channel_name": channel_name,
        "media_deleted": media_deleted,
        "files_deleted": files_deleted
    }


# === APPLICATION SETTINGS ENDPOINTS (User Story 3) ===

@router.get("/settings/default-video-limit", response_model=DefaultVideoLimitResponse)
async def get_default_video_limit(db: Session = Depends(get_db)):
    """
    Get the current default video limit setting.
    
    This endpoint supports User Story 3: Set Global Default Video Limit
    by providing access to the current default limit configuration.
    
    The default video limit is applied to new channels automatically
    when they are created without specifying a custom limit.
    
    Returns:
        DefaultVideoLimitResponse: Current default limit with metadata
        
    Raises:
        HTTPException 404: If default setting is not found
        HTTPException 500: If database error occurs
        
    Example:
        GET /api/v1/settings/default-video-limit
        Response: {
            "limit": 10,
            "description": "Default number of videos to keep per channel...",
            "updated_at": "2024-01-01T12:00:00"
        }
    """
    try:
        # Query the default video limit setting from database
        setting = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == 'default_video_limit'
        ).first()
        
        if not setting:
            raise HTTPException(
                status_code=404, 
                detail="Default video limit setting not found. Please check application initialization."
            )
        
        # Convert string value to integer with validation
        try:
            limit_value = int(setting.value)
            if not (1 <= limit_value <= 100):
                raise ValueError(f"Invalid limit value: {limit_value}")
        except (ValueError, TypeError) as e:
            logger.error(f"Invalid default video limit in database: {setting.value}")
            raise HTTPException(
                status_code=500,
                detail=f"Invalid default video limit value in database: {setting.value}"
            )
        
        return DefaultVideoLimitResponse(
            limit=limit_value,
            description=setting.description or "Default video limit for new channels",
            updated_at=setting.updated_at
        )
        
    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Failed to get default video limit: {e}")
        raise HTTPException(
            status_code=500,
            detail="Internal server error while retrieving default video limit"
        )


@router.put("/settings/default-video-limit", response_model=DefaultVideoLimitResponse)
async def update_default_video_limit(
    setting_update: DefaultVideoLimitUpdate,
    db: Session = Depends(get_db)
):
    """
    Update the default video limit setting.
    
    This endpoint supports User Story 3: Set Global Default Video Limit
    by allowing users to configure the default limit applied to new channels.
    
    The new default will apply to:
    - All channels created after this change
    - Channels imported from YAML without explicit limits
    - Manual channel additions via web UI (unless user specifies custom limit)
    
    Existing channels are NOT affected and retain their current limits.
    
    Args:
        setting_update: New default video limit (1-100)
        
    Returns:
        DefaultVideoLimitResponse: Updated setting with metadata
        
    Raises:
        HTTPException 400: If limit is outside valid range (handled by Pydantic)
        HTTPException 404: If default setting is not found
        HTTPException 500: If database error occurs
        
    Example:
        PUT /api/v1/settings/default-video-limit
        Body: {"limit": 25}
        Response: {
            "limit": 25,
            "description": "Default number of videos to keep per channel...",
            "updated_at": "2024-01-01T12:30:00"
        }
    """
    try:
        # Find the existing default video limit setting
        setting = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == 'default_video_limit'
        ).first()
        
        if not setting:
            raise HTTPException(
                status_code=404,
                detail="Default video limit setting not found. Please check application initialization."
            )
        
        # Update the setting value and timestamp
        setting.value = str(setting_update.limit)
        setting.updated_at = utc_now()
        
        # Commit to database
        db.commit()
        db.refresh(setting)
        
        logger.info(f"Default video limit updated to {setting_update.limit}")
        
        # === YAML CONFIGURATION SYNC ===
        # Sync the updated setting to YAML configuration for transparency
        # This ensures the YAML file reflects the current database state
        try:
            sync_success = sync_setting_to_yaml('default_video_limit', str(setting_update.limit))
            if sync_success:
                logger.info("Default video limit synced to YAML configuration")
            else:
                logger.warning("Failed to sync default video limit to YAML configuration")
                # Don't fail the API call since database update succeeded
        except Exception as e:
            logger.warning(f"YAML sync failed for default video limit: {e}")
            # Continue - YAML sync is supplementary to database update
        
        return DefaultVideoLimitResponse(
            limit=setting_update.limit,
            description=setting.description or "Default video limit for new channels",
            updated_at=setting.updated_at
        )
        
    except HTTPException:
        raise  # Re-raise HTTP exceptions as-is
    except Exception as e:
        logger.error(f"Failed to update default video limit: {e}")
        db.rollback()  # Rollback any partial database changes
        raise HTTPException(
            status_code=500,
            detail="Internal server error while updating default video limit"
        )


@router.get("/settings/default-quality", response_model=DefaultQualityResponse, tags=["Settings"])
async def get_default_quality(db: Session = Depends(get_db)):
    """
    Get the default video quality preset for new channels (US-015).

    Applied automatically when channels are created without an explicit
    quality_preset. Existing channels are unaffected by changes.

    Example:
        GET /api/v1/settings/default-quality
        Response: {"quality": "best", "description": "...", "updated_at": "..."}
    """
    setting = db.query(ApplicationSettings).filter(
        ApplicationSettings.key == 'default_quality_preset'
    ).first()

    return DefaultQualityResponse(
        quality=setting.value if setting and setting.value else 'best',
        description=(setting.description if setting else None) or "Default video quality preset for new channels",
        updated_at=setting.updated_at if setting else None,
    )


@router.put("/settings/default-quality", response_model=DefaultQualityResponse, tags=["Settings"])
async def update_default_quality(
    setting_update: DefaultQualityUpdate,
    db: Session = Depends(get_db)
):
    """
    Update the default video quality preset for new channels (US-015).

    Applies to channels created after this change; existing channels keep
    their current quality_preset. Value is validated against the supported
    presets by the request schema (422 on unknown values).

    Example:
        PUT /api/v1/settings/default-quality
        Body: {"quality": "1080p"}
    """
    try:
        setting = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == 'default_quality_preset'
        ).first()

        if setting:
            setting.value = setting_update.quality
            setting.updated_at = utc_now()
        else:
            setting = ApplicationSettings(
                key='default_quality_preset',
                value=setting_update.quality,
                description='Default video quality preset for new channels',
                created_at=utc_now(),
                updated_at=utc_now(),
            )
            db.add(setting)

        db.commit()
        db.refresh(setting)
        logger.info(f"Default quality preset updated to '{setting_update.quality}'")

        # Sync to YAML configuration (supplementary; DB is source of truth)
        try:
            sync_setting_to_yaml('default_quality_preset', setting_update.quality)
        except Exception as e:
            logger.warning(f"YAML sync failed for default quality preset: {e}")

        return DefaultQualityResponse(
            quality=setting.value,
            description=setting.description or "Default video quality preset for new channels",
            updated_at=setting.updated_at,
        )

    except Exception as e:
        logger.error(f"Failed to update default quality preset: {e}")
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Internal server error while updating default quality preset"
        )


@router.get("/settings/cookies-status", tags=["Settings"])
async def get_cookies_status():
    """
    Report the state of the YouTube cookies file (operational hardening).

    Cookies are the #1 operational breakage source (they expire silently and
    downloads start failing with auth-shaped errors). Surfacing presence and
    age lets the UI warn before that happens.

    Example:
        GET /api/v1/settings/cookies-status
        Response: {"present": true, "size_bytes": 4096,
                   "modified_at": "...", "age_days": 12, "stale": false}
    """
    settings = get_settings()
    path = settings.cookies_file

    if not os.path.exists(path):
        return {"present": False, "path": path, "size_bytes": None,
                "modified_at": None, "age_days": None, "stale": False}

    stat = os.stat(path)
    modified = utc_from_timestamp(stat.st_mtime)
    age_days = (utc_now() - modified).days
    return {
        "present": True,
        "path": path,
        "size_bytes": stat.st_size,
        "modified_at": modified.isoformat(),
        "age_days": age_days,
        # YouTube session cookies commonly rot within weeks
        "stale": age_days >= 30,
    }


@router.get("/settings/notifications", tags=["Settings"])
async def get_notification_settings(db: Session = Depends(get_db)):
    """
    Get the configured Apprise notification URL (blank = disabled).

    The URL may embed credentials (tokens/webhooks), so it is returned
    as-is only to this trusted single-user API — consistent with the
    app's no-auth, trusted-LAN deployment model.
    """
    from app.notification_service import get_notification_url

    url = get_notification_url(db)
    return {"url": url or "", "enabled": bool(url)}


@router.put("/settings/notifications", tags=["Settings"])
async def update_notification_settings(
    payload: NotificationSettingsUpdate,
    db: Session = Depends(get_db)
):
    """
    Set or clear the Apprise notification URL.

    Blank URL disables notifications. Non-blank URLs are validated against
    Apprise's URL parser (400 on unrecognized formats).

    Example:
        PUT /api/v1/settings/notifications
        Body: {"url": "ntfy://ntfy.sh/my-topic"}
    """
    from app.notification_service import validate_notification_url, NOTIFICATION_URL_KEY

    url = (payload.url or "").strip()
    if url:
        is_valid, error = validate_notification_url(url)
        if not is_valid:
            raise HTTPException(status_code=400, detail=error)

    setting = db.query(ApplicationSettings).filter(
        ApplicationSettings.key == NOTIFICATION_URL_KEY
    ).first()
    if setting:
        setting.value = url
        setting.updated_at = utc_now()
    else:
        setting = ApplicationSettings(
            key=NOTIFICATION_URL_KEY,
            value=url,
            description="Apprise URL for failure notifications (blank = disabled)",
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        db.add(setting)
    db.commit()

    logger.info(f"Notifications {'configured' if url else 'disabled'}")
    return {"url": url, "enabled": bool(url)}


@router.post("/settings/notifications/test", tags=["Settings"])
def send_test_notification(db: Session = Depends(get_db)):
    """
    Send a test notification to the configured URL.

    Sync handler on purpose: Apprise performs blocking network I/O, so
    FastAPI runs this in the threadpool.
    """
    from app.notification_service import get_notification_url, send_notification

    if not get_notification_url(db):
        raise HTTPException(status_code=400, detail="No notification URL configured")

    sent = send_notification(db, "ChannelFinWatcher test",
                             "Notifications are working correctly.")
    if not sent:
        raise HTTPException(
            status_code=502,
            detail="Notification dispatch failed - check the URL and service logs"
        )
    return {"message": "Test notification sent"}


@router.get("/logs/recent", tags=["System"])
async def get_recent_logs(
    limit: int = Query(100, ge=1, le=500, description="Maximum records to return"),
    level: Optional[str] = Query(None, description="Minimum level (INFO, WARNING, ERROR)"),
):
    """
    Get recent application log records from the in-memory buffer (US-014).

    Complements (does not replace) docker logs: gives the web UI and API
    consumers quick access to the last 500 records without host shell access.

    Example:
        GET /api/v1/logs/recent?limit=50&level=WARNING
    """
    from app.log_buffer import log_buffer_handler

    if level and level.upper() not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise HTTPException(status_code=400, detail=f"Unknown log level: {level}")

    records = log_buffer_handler.recent(limit=limit, level=level)
    return {"logs": records, "count": len(records)}


# === DOWNLOAD ENDPOINTS (User Story 5) ===

@router.post("/channels/{channel_id}/download", response_model=DownloadTriggerResponse)
async def trigger_channel_download(
    channel_id: int,
    background: bool = Query(False, description="Return at once and download in the background"),
    db: Session = Depends(get_db)
):
    """
    Manually trigger download process for a specific channel.

    This endpoint initiates the download process for a channel's recent videos,
    implementing the core functionality of User Story 5. Downloads are processed
    sequentially to avoid overwhelming system resources.

    BE-007: Coordinate Manual Trigger with Scheduler Lock
    - If a scheduled or background download is running: Queues the request and returns at once
    - If nothing is running: Returns 200 OK and executes immediately

    With background=true the response is sent before the download runs. Status
    is then "started" or "queued", and the result is the first record in
    GET /channels/{id}/download-history with an id above last_history_id, once
    the channel has left manual_pending in GET /downloads/active.

    Args:
        channel_id: Database ID of the channel to download from
        background: Do not wait for the download to finish
        db: Database session dependency

    Returns:
        DownloadTriggerResponse: Results of the download operation or queue status

    Raises:
        HTTPException 404: If channel not found
        HTTPException 400: If channel is disabled
        HTTPException 500: If download process fails unexpectedly

    Example (Immediate Execution - 200 OK):
        POST /api/v1/channels/123/download
        Response:
        {
            "success": true,
            "videos_downloaded": 3,
            "error_message": null,
            "download_history_id": 456,
            "status": "completed"
        }

    Example (Queued - 202 Accepted):
        POST /api/v1/channels/123/download
        Response:
        {
            "status": "queued",
            "message": "Waiting for other downloads to finish.",
            "position": 1,
            "success": null,
            "videos_downloaded": null
        }
    """
    from fastapi import Response
    from app import background_downloads

    # Find the channel. If a channel delete is removing files right now, wait for
    # it: downloading into a directory that is being removed would leave files
    # behind for a channel that no longer exists.
    async with media_delete_lock:
        channel = db.query(Channel).filter(Channel.id == channel_id).first()
    if not channel:
        raise HTTPException(status_code=404, detail="Channel not found")

    if not channel.enabled:
        raise HTTPException(status_code=400, detail="Channel is disabled")

    logger.info(f"Manual download triggered for channel: {channel.name} (ID: {channel_id})")

    # === BE-007: CHECK SCHEDULER LOCK ===
    # Check if scheduled job is currently running
    scheduler_running_flag = db.query(ApplicationSettings).filter(
        ApplicationSettings.key == "scheduled_downloads_running"
    ).first()

    scheduler_running = bool(scheduler_running_flag and scheduler_running_flag.value == "true")

    if background:
        return background_downloads.start(db, channel_id, scheduler_running)

    if scheduler_running or background_downloads.pending_channel_ids() or background_downloads.is_downloading():
        # Another download is running - queue this manual request
        logger.info(
            f"Another download is running, queueing manual download for channel {channel_id}"
        )

        response = background_downloads.start(db, channel_id, scheduler_running)
        response.status = "queued"
        response.position = (response.position or 0) + 1  # 1-based here
        return response

    # === IMMEDIATE EXECUTION (Scheduler not running) ===
    try:
        # Process channel downloads in a worker thread — this is minutes of
        # blocking yt-dlp work that must not stall the event loop
        success, videos_downloaded, error_message = await background_downloads.download(channel, db)

        # === AUTOMATIC VIDEO CLEANUP ===
        # Clean up old videos if channel exceeds configured limit
        # This ensures video limit is enforced for manual downloads (same as scheduled)
        videos_deleted = 0
        if success:
            try:
                videos_deleted = await cleanup_old_videos(channel, db)
                if videos_deleted > 0:
                    logger.info(
                        f"Cleaned up {videos_deleted} old video(s) for channel '{channel.name}' "
                        f"(limit: {channel.limit})"
                    )
            except Exception as cleanup_error:
                # Cleanup errors shouldn't fail the download response
                logger.error(f"Cleanup failed for channel '{channel.name}': {cleanup_error}")

        # Get the most recent download history record for this channel
        download_history = db.query(DownloadHistory).filter(
            DownloadHistory.channel_id == channel_id
        ).order_by(DownloadHistory.run_date.desc()).first()

        return DownloadTriggerResponse(
            success=success,
            videos_downloaded=videos_downloaded,
            error_message=error_message,
            download_history_id=download_history.id if download_history else None,
            status="completed"
        )

    except Exception as e:
        logger.error(f"Unexpected error during manual download for channel {channel_id}: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Download process failed: {str(e)}"
        )


@router.get("/channels/{channel_id}/downloads", response_model=DownloadList)
async def get_channel_downloads(
    channel_id: int,
    limit: int = 50,
    offset: int = 0,
    db: Session = Depends(get_db)
):
    """
    Get download history for a specific channel.
    
    Returns a paginated list of video downloads for the specified channel,
    ordered by creation date (most recent first). Useful for monitoring
    download activity and troubleshooting issues.
    
    Args:
        channel_id: Database ID of the channel
        limit: Maximum number of downloads to return (default: 50)
        offset: Number of downloads to skip for pagination (default: 0)
        db: Database session dependency
    
    Returns:
        DownloadList: Paginated list of downloads
        
    Raises:
        HTTPException 404: If channel not found
        
    Example:
        GET /api/v1/channels/123/downloads?limit=10&offset=0
    """
    # Verify channel exists
    channel = db.query(Channel).filter(Channel.id == channel_id).first()
    if not channel:
        raise HTTPException(status_code=404, detail="Channel not found")
    
    # Query downloads for this channel with pagination
    downloads_query = db.query(Download).filter(
        Download.channel_id == channel_id
    ).order_by(Download.created_at.desc())
    
    total_downloads = downloads_query.count()
    downloads = downloads_query.offset(offset).limit(limit).all()
    
    return DownloadList(
        downloads=downloads,
        total=total_downloads
    )


STORAGE_WARNING_THRESHOLD_PERCENT = 80.0


@router.get("/dashboard", response_model=DashboardResponse)
async def get_dashboard(db: Session = Depends(get_db)):
    """
    Get aggregated channel health and storage data for the status dashboard
    (US-009: Channel Status Dashboard, US-012: Storage Usage Monitoring).

    Returns, in a single round-trip:
    - Disk capacity for the volume backing the media directory, with a
      warning flag at >= 80% usage
    - System-wide totals (channels, enabled channels, videos, storage)
    - Per-channel summaries: video count vs limit, storage used, last check
      time, and the status/error of the most recent download run

    Storage per channel is aggregated from the database (sum of file_size for
    completed downloads still on disk) rather than walking the filesystem, so
    the endpoint stays fast regardless of library size.

    Example:
        GET /api/v1/dashboard
    """
    settings = get_settings()

    channels = db.query(Channel).all()

    # Per-channel video count and storage in one aggregate query
    aggregates = db.query(
        Download.channel_id,
        func.count(Download.id).label("video_count"),
        func.coalesce(func.sum(Download.file_size), 0).label("storage_bytes"),
    ).filter(
        Download.status == "completed",
        Download.file_exists == True  # noqa: E712 (SQLAlchemy expression, not a bool comparison)
    ).group_by(Download.channel_id).all()
    stats_by_channel = {row.channel_id: row for row in aggregates}

    # Most recent download run per channel. The correlated top-1 subquery reads
    # one entry of idx_history_channel_date per channel. A GROUP BY max(run_date)
    # would scan every run ever recorded, and history rows are never purged.
    # Tie-break identical run_dates by highest id so the result is deterministic.
    history = aliased(DownloadHistory)
    latest_run_id = select(history.id).where(
        history.channel_id == Channel.id,
        history.run_date.isnot(None),
    ).order_by(
        history.run_date.desc(), history.id.desc()
    ).limit(1).correlate(Channel).scalar_subquery()
    latest_runs = db.query(DownloadHistory).join(
        Channel, DownloadHistory.id == latest_run_id
    ).all()
    run_by_channel = {run.channel_id: run for run in latest_runs}

    items = []
    total_videos = 0
    total_storage = 0
    for channel in channels:
        stats = stats_by_channel.get(channel.id)
        video_count = stats.video_count if stats else 0
        storage_bytes = int(stats.storage_bytes) if stats else 0
        total_videos += video_count
        total_storage += storage_bytes

        last_run = run_by_channel.get(channel.id)
        items.append(ChannelDashboardItem(
            id=channel.id,
            name=channel.name,
            url=channel.url,
            enabled=channel.enabled,
            limit=channel.limit,
            metadata_status=channel.metadata_status,
            schedule_override=channel.schedule_override,
            video_count=video_count,
            storage_bytes=storage_bytes,
            last_check=channel.last_check,
            last_run_status=last_run.status if last_run else None,
            last_run_date=last_run.run_date if last_run else None,
            last_run_error=last_run.error_message if last_run else None,
        ))

    # Most recently checked first; never-checked channels last
    items.sort(key=lambda i: (i.last_check is None, -(i.last_check.timestamp() if i.last_check else 0)))

    # Volume capacity (null rather than 500 if the media dir isn't mounted)
    disk = None
    try:
        usage = shutil.disk_usage(settings.media_dir)
        usage_percent = (usage.used / usage.total * 100) if usage.total > 0 else 0.0
        disk = DiskUsage(
            total_bytes=usage.total,
            used_bytes=usage.used,
            free_bytes=usage.free,
            usage_percent=round(usage_percent, 1),
            warning=usage_percent >= STORAGE_WARNING_THRESHOLD_PERCENT,
        )
    except OSError as e:
        logger.warning(f"Could not read disk usage for {settings.media_dir}: {e}")

    return DashboardResponse(
        disk=disk,
        totals=DashboardTotals(
            channels=len(channels),
            enabled_channels=sum(1 for c in channels if c.enabled),
            videos=total_videos,
            storage_bytes=total_storage,
        ),
        channels=items,
        generated_at=utc_now(),
    )


@router.get("/downloads/active")
async def get_active_downloads():
    """
    Get all currently-active downloads with real-time progress (US-010).

    Snapshot of the in-memory progress store fed by yt-dlp progress hooks.
    Designed for lightweight polling from the UI; for push-based consumption
    use /downloads/progress/stream (SSE).

    Example:
        GET /api/v1/downloads/active
        Response: {"active": [{"video_id": "...", "percent": 42.3, ...}], "count": 1,
                   "manual_pending": [3, 7],
                   "retries": {"pending": [12], "downloaded": 4, "failed": 1, "skipped": 0}}

    manual_pending lists the channels whose background download is waiting or
    running, so a client notices when a restart dropped its request. retries does
    the same for videos: pending are download ids, the counters are the outcomes
    since the first of them was queued.
    """
    from app.progress_store import download_progress_store
    from app import background_downloads

    active = download_progress_store.snapshot()
    return {
        "active": active,
        "count": len(active),
        "manual_pending": background_downloads.pending_channel_ids(),
        "retries": background_downloads.retry_state(),
    }


async def _progress_event_stream(request: Request):
    """SSE event generator: one JSON snapshot per second until disconnect.

    Module-level (not a closure) so tests can drive it directly with a fake
    request — TestClient cannot cleanly disconnect an infinite stream.
    """
    import json
    from app.progress_store import download_progress_store

    while True:
        if await request.is_disconnected():
            break
        active = download_progress_store.snapshot()
        payload = json.dumps({"active": active, "count": len(active)})
        yield f"data: {payload}\n\n"
        await asyncio.sleep(1)


@router.get("/downloads/progress/stream")
async def stream_download_progress(request: Request):
    """
    Server-Sent Events stream of active download progress (US-010).

    Emits a JSON snapshot of active downloads every second while the client
    stays connected. Intended for direct API consumers; the bundled web UI
    polls /downloads/active instead because the Next.js pages-router proxy
    buffers streaming responses.

    Example:
        GET /api/v1/downloads/progress/stream
        data: {"active": [...], "count": 1}
    """
    return StreamingResponse(
        _progress_event_stream(request),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/downloads", response_model=GlobalDownloadList)
async def list_all_downloads(
    channel_id: Optional[int] = Query(None, description="Filter by channel database ID"),
    status: Optional[str] = Query(None, description="Filter by status (pending, downloading, completed, failed)"),
    limit: int = Query(50, ge=1, le=200, description="Maximum number of downloads to return"),
    offset: int = Query(0, ge=0, description="Number of downloads to skip for pagination"),
    db: Session = Depends(get_db)
):
    """
    Get download history across all channels (US-011: Download History View).

    Returns a paginated list of individual video downloads across every channel,
    ordered by creation date (most recent first). Each record includes the
    channel name so the UI can display history without extra lookups.

    Args:
        channel_id: Optional channel filter
        status: Optional status filter (pending, downloading, completed, failed)
        limit: Maximum number of downloads to return (default: 50, max: 200)
        offset: Number of downloads to skip for pagination (default: 0)
        db: Database session dependency

    Returns:
        GlobalDownloadList: Paginated, filterable list of downloads

    Example:
        GET /api/v1/downloads?status=failed&limit=50&offset=0
    """
    valid_statuses = {"pending", "downloading", "completed", "failed"}
    if status is not None and status not in valid_statuses:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status '{status}'. Must be one of: {', '.join(sorted(valid_statuses))}"
        )

    query = db.query(Download, Channel.name).join(
        Channel, Download.channel_id == Channel.id
    )

    if channel_id is not None:
        query = query.filter(Download.channel_id == channel_id)
    if status is not None:
        query = query.filter(Download.status == status)

    # Count before adding ORDER BY: query.count() on the ordered query would sort
    # every row (all columns) just to count them.
    total = query.with_entities(func.count(Download.id)).scalar()

    # Newest first by id, not created_at. Every insert stamps created_at with the
    # current time, so ids are assigned in the same order, and SQLite can walk the
    # primary key (or a filter's index) backwards. There is no index on created_at,
    # so ordering by it sorts all matching rows for every page.
    rows = query.order_by(Download.id.desc()).offset(offset).limit(limit).all()

    downloads = []
    for download, channel_name in rows:
        # model_validate(download) populates all fields (including file_exists
        # and deleted_at) from the ORM row; channel_name comes from the join
        downloads.append(
            DownloadWithChannel.model_validate(download).model_copy(
                update={"channel_name": channel_name}
            )
        )

    return GlobalDownloadList(downloads=downloads, total=total)


@router.post("/downloads/retry-failed")
async def retry_failed_downloads(
    channel_id: Optional[int] = Query(None, description="Only retry videos of this channel"),
    db: Session = Depends(get_db)
):
    """
    Retry every failed download in the background, one at a time.

    Answers at once. Videos of disabled channels are left out, and so are old
    videos of a channel that already holds as many newer ones as its limit:
    the next cleanup would delete them again. Progress and outcome are in
    "retries" of GET /downloads/active.

    Example:
        POST /api/v1/downloads/retry-failed?channel_id=1
        Response: {"queued": 12}
    """
    from app import background_downloads

    download_ids = background_downloads.failed_download_ids(db, channel_id)
    background_downloads.start_retries(download_ids)
    logger.info(f"Queued {len(download_ids)} failed downloads for a retry")
    return {"queued": len(download_ids)}


@router.post("/downloads/{download_id}/retry", response_model=RetryDownloadResponse)
def retry_download(
    download_id: int,
    background: bool = Query(False, description="Return at once and retry in the background"),
    db: Session = Depends(get_db)
):
    """
    Manually retry a failed download.

    Declared sync (not async) on purpose: the download work is blocking
    (yt-dlp plus retry backoff sleeps), so FastAPI runs this handler in its
    threadpool instead of stalling the event loop.

    Resets the video's retry budget (so a video that exhausted its automatic
    retries becomes eligible again) and immediately attempts the download,
    including within-run retries for transient errors.

    With background=true the response is sent before the retry runs, success is
    null and a running scheduled job is waited for. Progress and outcome are in
    "retries" of GET /downloads/active.

    Args:
        download_id: Database ID of the failed download
        background: Do not wait for the retry to finish
        db: Database session dependency

    Returns:
        RetryDownloadResponse: Outcome plus the updated download record

    Raises:
        HTTPException 404: If download not found
        HTTPException 400: If download is not in failed state or channel is disabled
        HTTPException 409: If a scheduled download job is currently running

    Example:
        POST /api/v1/downloads/789/retry
    """
    from anyio import from_thread
    from app import background_downloads

    download = db.query(Download).filter(Download.id == download_id).first()
    if not download:
        raise HTTPException(status_code=404, detail="Download not found")

    if download.status != 'failed':
        raise HTTPException(
            status_code=400,
            detail=f"Only failed downloads can be retried (current status: {download.status})"
        )

    channel = db.query(Channel).filter(Channel.id == download.channel_id).first()
    if not channel:
        raise HTTPException(status_code=404, detail="Channel for this download no longer exists")
    if not channel.enabled:
        raise HTTPException(status_code=400, detail="Channel is disabled")

    if background:
        # The queue belongs to the event loop, and this handler runs in a thread
        from_thread.run_sync(background_downloads.start_retries, [download_id], True)
        return RetryDownloadResponse(success=None, download=download)

    # Don't compete with a running scheduled job for the same channel/files.
    # Note: this is a best-effort check, not a lock — a scheduled job could
    # acquire the scheduled_downloads lock between this check and the download
    # below. Worst case both attempt the same video and one becomes a no-op
    # (download_video skips already-completed videos), so we accept the small
    # window instead of holding the scheduler lock from a threadpool handler.
    running_flag = db.query(ApplicationSettings).filter(
        ApplicationSettings.key == "scheduled_downloads_running"
    ).first()
    if running_flag and running_flag.value == "true":
        raise HTTPException(
            status_code=409,
            detail="A scheduled download job is currently running. Try again when it completes."
        )

    logger.info(f"Manual retry triggered for download {download_id} ({download.video_id})")

    # Reset the retry budget so the manual attempt (and future automatic
    # attempts) start fresh
    download.retry_count = 0
    db.commit()

    # Minimum video_info shape: download_video requires 'id' and 'title';
    # upload_date/duration_string are read via .get() and backfilled from
    # .info.json after download
    video_info = {'id': download.video_id, 'title': download.title}
    success, error_message = video_download_service.download_video_with_retry(video_info, channel, db)

    db.refresh(download)
    return RetryDownloadResponse(
        success=success,
        error_message=error_message,
        download=download,
    )


@router.get("/downloads/{download_id}", response_model=DownloadSchema)
async def get_download_details(download_id: int, db: Session = Depends(get_db)):
    """
    Get details for a specific download.
    
    Returns complete information about an individual video download,
    including status, file information, and any error messages.
    
    Args:
        download_id: Database ID of the download
        db: Database session dependency
    
    Returns:
        Download: Complete download information
        
    Raises:
        HTTPException 404: If download not found
        
    Example:
        GET /api/v1/downloads/789
    """
    download = db.query(Download).filter(Download.id == download_id).first()
    if not download:
        raise HTTPException(status_code=404, detail="Download not found")
    
    return download


@router.get("/channels/{channel_id}/download-history", response_model=List[DownloadHistorySchema])
async def get_channel_download_history(
    channel_id: int,
    limit: int = 20,
    db: Session = Depends(get_db)
):
    """
    Get download run history for a channel.
    
    Returns a list of download runs (each representing one execution of the
    download process for this channel), showing summary statistics and timing.
    
    Args:
        channel_id: Database ID of the channel
        limit: Maximum number of history records to return (default: 20)
        db: Database session dependency
    
    Returns:
        List[DownloadHistory]: List of download run records
        
    Raises:
        HTTPException 404: If channel not found
        
    Example:
        GET /api/v1/channels/123/download-history?limit=10
    """
    # Verify channel exists
    channel = db.query(Channel).filter(Channel.id == channel_id).first()
    if not channel:
        raise HTTPException(status_code=404, detail="Channel not found")
    
    # Query download history for this channel
    history = db.query(DownloadHistory).filter(
        DownloadHistory.channel_id == channel_id
    ).order_by(DownloadHistory.run_date.desc()).limit(limit).all()

    return history


# Scheduler Management Endpoints (Story 007)

@router.get("/scheduler/status", response_model=SchedulerStatusResponse, tags=["Scheduler"])
async def get_scheduler_status(db: Session = Depends(get_db)):
    """
    Get current scheduler status and configuration.

    Returns comprehensive information about the scheduler state including:
    - Whether scheduler is running and enabled
    - Current cron schedule
    - Next and last run times
    - Active jobs count

    Returns:
        SchedulerStatusResponse: Current scheduler status

    Example:
        GET /api/v1/scheduler/status
    """
    from app.scheduler_service import scheduler_service

    # Get scheduler status from service
    scheduler_status = scheduler_service.get_schedule_status()

    # Get database settings
    cron_setting = db.query(ApplicationSettings).filter(
        ApplicationSettings.key == "cron_schedule"
    ).first()

    enabled_setting = db.query(ApplicationSettings).filter(
        ApplicationSettings.key == "scheduler_enabled"
    ).first()

    last_run_setting = db.query(ApplicationSettings).filter(
        ApplicationSettings.key == "scheduled_downloads_last_run"  # Written by scheduler_lock
    ).first()
    enabled = enabled_setting.value == "true" if enabled_setting else False

    return {
        # Explicit None check to ensure boolean type (handles None from scheduler_status)
        "scheduler_running": scheduler_status.get("scheduler_running") or False,
        "scheduler_enabled": enabled,
        "cron_schedule": cron_setting.value if cron_setting else None,
        "next_run": scheduler_status.get("next_run_time") if enabled else None,
        # Stored as naive UTC; without the Z a browser takes it for local time
        "last_run": f"{last_run_setting.value}Z" if last_run_setting and last_run_setting.value else None,
        "download_job_active": scheduler_status.get("download_job_active", False),
        "total_jobs": scheduler_status.get("total_jobs", 0)
    }


@router.post("/scheduler/schedule", response_model=UpdateScheduleResponse, tags=["Scheduler"])
async def update_scheduler_schedule(
    request: UpdateScheduleRequest,
    db: Session = Depends(get_db)
):
    """
    Update the cron schedule for automatic downloads.

    Validates the cron expression and updates the scheduler if valid.
    Returns the next 5 scheduled run times for verification.

    Args:
        request: UpdateScheduleRequest with cron_expression
        db: Database session dependency

    Returns:
        UpdateScheduleResponse: Updated schedule details with next runs

    Raises:
        HTTPException 400: If cron expression is invalid

    Example:
        POST /api/v1/scheduler/schedule
        {"cron_expression": "0 */6 * * *"}
    """
    from app.cron_validation import validate_cron_expression, get_cron_schedule_info
    from app.scheduler_service import scheduler_service

    cron_expr = request.cron_expression

    # Validate cron expression
    is_valid, error_msg, trigger = validate_cron_expression(cron_expr)
    if not is_valid:
        raise HTTPException(status_code=400, detail=error_msg)

    # Update database setting
    cron_setting = db.query(ApplicationSettings).filter(
        ApplicationSettings.key == "cron_schedule"
    ).first()

    if cron_setting:
        cron_setting.value = cron_expr
        cron_setting.updated_at = utc_now()
    else:
        cron_setting = ApplicationSettings(
            key="cron_schedule",
            value=cron_expr,
            description="Cron expression for automatic downloads",
            created_at=utc_now(),
            updated_at=utc_now()
        )
        db.add(cron_setting)

    db.commit()

    # Update scheduler job
    try:
        scheduler_service.update_download_schedule(cron_expr)
    except Exception as e:
        logger.error(f"Failed to update scheduler: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to update scheduler: {str(e)}")

    # Get schedule info for response
    schedule_info = get_cron_schedule_info(cron_expr)

    return {
        "success": True,
        "schedule": cron_expr,
        "next_run": schedule_info.get("next_run"),
        "next_5_runs": schedule_info.get("next_5_runs", []),
        "human_readable": schedule_info.get("human_readable", "")
    }


@router.put("/scheduler/enable", tags=["Scheduler"])
async def toggle_scheduler(
    request: SchedulerEnableRequest,
    db: Session = Depends(get_db)
):
    """
    Enable or disable the scheduler.

    When disabled, scheduled downloads will not run (neither global nor
    per-channel ones), but the schedule configuration is preserved. A run that
    has already started is not stopped, and manual downloads still work.

    Args:
        request: SchedulerEnableRequest with enabled boolean
        db: Database session dependency

    Returns:
        dict: Success status and new enabled state

    Example:
        PUT /api/v1/scheduler/enable
        {"enabled": false}
    """
    enabled_setting = db.query(ApplicationSettings).filter(
        ApplicationSettings.key == "scheduler_enabled"
    ).first()

    new_value = "true" if request.enabled else "false"

    if enabled_setting:
        enabled_setting.value = new_value
        enabled_setting.updated_at = utc_now()
    else:
        enabled_setting = ApplicationSettings(
            key="scheduler_enabled",
            value=new_value,
            description="Enable/disable automatic scheduled downloads",
            created_at=utc_now(),
            updated_at=utc_now()
        )
        db.add(enabled_setting)

    db.commit()

    return {
        "success": True,
        "enabled": request.enabled,
        "message": f"Scheduler {'enabled' if request.enabled else 'disabled'} successfully"
    }


@router.get("/scheduler/validate", response_model=ValidateCronResponse, tags=["Scheduler"])
async def validate_cron_expression(expression: str):
    """
    Validate a cron expression without saving it.

    Useful for real-time validation in the UI before the user saves.
    Returns validation status and next run times if valid.

    Args:
        expression: Cron expression to validate (query parameter)

    Returns:
        ValidateCronResponse: Validation result with next runs

    Example:
        GET /api/v1/scheduler/validate?expression=0%20*%2F6%20*%20*%20*
    """
    from app.cron_validation import get_cron_schedule_info

    schedule_info = get_cron_schedule_info(expression)

    return {
        "valid": schedule_info.get("valid", False),
        "error": schedule_info.get("error"),
        "next_run": schedule_info.get("next_run"),
        "next_5_runs": schedule_info.get("next_5_runs", []),
        "time_until_next": schedule_info.get("time_until_next"),
        "human_readable": schedule_info.get("human_readable", "")
    }


# === NFO BACKFILL ENDPOINTS (Story 008) ===

@router.post("/nfo/backfill/start", tags=["NFO"])
async def start_nfo_backfill():
    """
    Start NFO backfill process for existing channels.

    This endpoint initiates the background job that retroactively generates
    NFO files for channels that were added before the NFO generation feature
    was implemented.

    The backfill process:
    1. Identifies channels with nfo_last_generated = NULL
    2. Processes each channel sequentially (one at a time)
    3. Generates tvshow.nfo, season.nfo, and episode.nfo files
    4. Updates nfo_last_generated timestamp when complete

    Returns:
        dict: 202 Accepted with job status

    Raises:
        HTTPException 409: If backfill is already running

    Example:
        POST /api/v1/nfo/backfill/start
        Response:
        {
            "status": "started",
            "total_channels": 5,
            "message": "NFO backfill job started"
        }
    """
    from app.nfo_backfill_service import nfo_backfill_service

    try:
        # Check if already running
        if nfo_backfill_service.running:
            raise HTTPException(status_code=409, detail="Backfill job is already running")

        # Get count of channels needing backfill
        total_channels = nfo_backfill_service.get_channels_needing_backfill()

        # Start backfill in background (fire and forget)
        # Why in the background? Allows API to return immediately while job runs
        nfo_backfill_service.start_in_background()

        return {
            "status": "started",
            "total_channels": total_channels,
            "message": "NFO backfill job started in background"
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to start NFO backfill: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to start backfill: {str(e)}")


@router.post("/nfo/backfill/pause", tags=["NFO"])
async def pause_nfo_backfill():
    """
    Pause currently running NFO backfill job.

    The job will finish processing the current channel and then pause
    before starting the next channel. This ensures no partial processing.

    Returns:
        dict: Current status with pause confirmation

    Example:
        POST /api/v1/nfo/backfill/pause
        Response:
        {
            "status": "pausing",
            "message": "Backfill will pause after current channel completes",
            "current_channel": "Mrs Rachel",
            "channels_processed": 2,
            "total_channels": 5
        }
    """
    from app.nfo_backfill_service import nfo_backfill_service

    result = nfo_backfill_service.pause()
    return result


@router.post("/nfo/backfill/resume", tags=["NFO"])
async def resume_nfo_backfill():
    """
    Resume paused NFO backfill job.

    Continues processing from where it left off. The idempotent nature
    of backfill (based on NULL timestamps) means we can safely restart
    even if interrupted unexpectedly.

    Returns:
        dict: 202 Accepted with resume confirmation

    Example:
        POST /api/v1/nfo/backfill/resume
        Response:
        {
            "status": "resumed",
            "message": "NFO backfill job resumed"
        }
    """
    from app.nfo_backfill_service import nfo_backfill_service

    try:
        # Check if not paused
        if not nfo_backfill_service.paused:
            return {
                "status": "not_paused",
                "message": "Backfill is not currently paused"
            }

        # Resume in background (fire and forget)
        nfo_backfill_service.resume_in_background()

        return {
            "status": "resumed",
            "message": "NFO backfill job resumed"
        }

    except Exception as e:
        logger.error(f"Failed to resume NFO backfill: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to resume backfill: {str(e)}")


@router.get("/nfo/backfill/status", tags=["NFO"])
async def get_nfo_backfill_status():
    """
    Get current NFO backfill job status.

    Returns comprehensive status information including:
    - Whether job is running or paused
    - Current channel being processed
    - Progress (channels processed/total)
    - File counts (created/skipped/failed)

    Returns:
        dict: Current status with progress details

    Example:
        GET /api/v1/nfo/backfill/status
        Response:
        {
            "running": true,
            "paused": false,
            "current_channel_id": 3,
            "current_channel_name": "Mrs Rachel",
            "total_channels": 5,
            "channels_processed": 2,
            "channels_remaining": 3,
            "files_created": 127,
            "files_skipped": 5,
            "files_failed": 2,
            "started_at": "2025-11-08T22:30:00"
        }
    """
    from app.nfo_backfill_service import nfo_backfill_service

    status = nfo_backfill_service.get_status()
    return status


@router.get("/settings/nfo", tags=["Settings"])
async def get_nfo_settings(db: Session = Depends(get_db)):
    """
    Get NFO generation settings.

    Returns current configuration for NFO file generation including:
    - enabled: Whether NFO generation is globally enabled
    - overwrite_existing: Whether to overwrite existing NFO files during regeneration

    Returns:
        dict: NFO settings configuration

    Example:
        GET /api/v1/settings/nfo
        Response:
        {
            "enabled": true,
            "overwrite_existing": false,
            "description": {
                "enabled": "Enable/disable NFO file generation...",
                "overwrite_existing": "Overwrite existing NFO files..."
            }
        }
    """
    try:
        # Query NFO settings from database
        enabled_setting = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == 'nfo_enabled'
        ).first()

        overwrite_setting = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == 'nfo_overwrite_existing'
        ).first()

        # Return current settings (with defaults if not found)
        return {
            "enabled": enabled_setting.value == "true" if enabled_setting else True,
            "overwrite_existing": overwrite_setting.value == "true" if overwrite_setting else False,
            "description": {
                "enabled": enabled_setting.description if enabled_setting else "Enable/disable NFO file generation",
                "overwrite_existing": overwrite_setting.description if overwrite_setting else "Overwrite existing NFO files during regeneration"
            }
        }

    except Exception as e:
        logger.error(f"Failed to get NFO settings: {e}")
        raise HTTPException(
            status_code=500,
            detail="Internal server error while retrieving NFO settings"
        )


@router.put("/settings/nfo", tags=["Settings"])
async def update_nfo_settings(
    settings: NfoSettingsUpdate,
    db: Session = Depends(get_db)
):
    """
    Update NFO generation settings.

    Updates the global NFO generation configuration. Changes take effect:
    - enabled: Affects new video downloads (existing videos unchanged)
    - overwrite_existing: Affects NFO regeneration operations

    Args:
        settings: Dictionary with enabled and/or overwrite_existing boolean values

    Returns:
        dict: Updated NFO settings

    Raises:
        HTTPException 400: If settings validation fails
        HTTPException 500: If database update fails

    Example:
        PUT /api/v1/settings/nfo
        Body: {
            "enabled": true,
            "overwrite_existing": false
        }
    """
    try:

        # Validate input
        if settings.enabled is None and settings.overwrite_existing is None:
            raise HTTPException(
                status_code=400,
                detail="At least one setting (enabled or overwrite_existing) must be provided"
            )

        # Update enabled setting if provided
        if settings.enabled is not None:
            enabled_value = "true" if settings.enabled else "false"
            enabled_setting = db.query(ApplicationSettings).filter(
                ApplicationSettings.key == 'nfo_enabled'
            ).first()

            if enabled_setting:
                enabled_setting.value = enabled_value
                enabled_setting.updated_at = utc_now()
            else:
                # Create if doesn't exist
                enabled_setting = ApplicationSettings(
                    key='nfo_enabled',
                    value=enabled_value,
                    description='Enable/disable NFO file generation for new video downloads.',
                    created_at=utc_now(),
                    updated_at=utc_now()
                )
                db.add(enabled_setting)

            logger.info(f"NFO generation {'enabled' if settings.enabled else 'disabled'}")

        # Update overwrite setting if provided
        if settings.overwrite_existing is not None:
            overwrite_value = "true" if settings.overwrite_existing else "false"
            overwrite_setting = db.query(ApplicationSettings).filter(
                ApplicationSettings.key == 'nfo_overwrite_existing'
            ).first()

            if overwrite_setting:
                overwrite_setting.value = overwrite_value
                overwrite_setting.updated_at = utc_now()
            else:
                # Create if doesn't exist
                overwrite_setting = ApplicationSettings(
                    key='nfo_overwrite_existing',
                    value=overwrite_value,
                    description='Overwrite existing NFO files during regeneration.',
                    created_at=utc_now(),
                    updated_at=utc_now()
                )
                db.add(overwrite_setting)

            logger.info(f"NFO overwrite existing set to {settings.overwrite_existing}")

        # Commit changes
        db.commit()

        # Sync to YAML configuration
        try:
            if settings.enabled is not None:
                sync_setting_to_yaml('nfo_enabled', "true" if settings.enabled else "false")
            if settings.overwrite_existing is not None:
                sync_setting_to_yaml('nfo_overwrite_existing', "true" if settings.overwrite_existing else "false")
        except Exception as e:
            logger.warning(f"Failed to sync NFO settings to YAML: {e}")
            # Don't fail the request - database update succeeded

        # Return updated settings (query current values so unchanged fields are accurate)
        enabled_row = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == 'nfo_enabled'
        ).first()
        overwrite_row = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == 'nfo_overwrite_existing'
        ).first()

        return {
            "enabled": enabled_row.value == "true" if enabled_row else True,
            "overwrite_existing": overwrite_row.value == "true" if overwrite_row else False,
            "message": "NFO settings updated successfully"
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update NFO settings: {e}")
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Internal server error while updating NFO settings"
        )


@router.get("/nfo/backfill/needed", tags=["NFO"])
async def get_nfo_backfill_needed(db: Session = Depends(get_db)):
    """
    Check how many channels need NFO backfill.

    Queries the database for channels with nfo_last_generated = NULL.
    Useful for UI to show backfill status before starting.

    Args:
        db: Database session dependency

    Returns:
        dict: Count of channels needing backfill

    Example:
        GET /api/v1/nfo/backfill/needed
        Response:
        {
            "channels_needing_backfill": 5,
            "message": "5 channels need NFO backfill"
        }
    """
    from app.nfo_backfill_service import nfo_backfill_service

    count = nfo_backfill_service.get_channels_needing_backfill()

    return {
        "channels_needing_backfill": count,
        "message": f"{count} channel{'s' if count != 1 else ''} need{'s' if count == 1 else ''} NFO backfill"
    }


@router.post("/channels/{channel_id}/nfo/regenerate", tags=["NFO"])
async def regenerate_channel_nfo(channel_id: int, db: Session = Depends(get_db)):
    """
    Regenerate all NFO files for a specific channel.

    This endpoint regenerates tvshow.nfo, season.nfo files, and episode.nfo
    files for all videos in the specified channel. Useful for:
    - Fixing corrupted NFO files
    - Updating metadata after manual changes
    - Re-generating NFO files after Jellyfin issues

    The regeneration process:
    1. Generates/overwrites tvshow.nfo (channel-level metadata)
    2. Generates/overwrites season.nfo for each year directory
    3. Generates/overwrites episode.nfo for each video
    4. Updates nfo_last_generated timestamp

    Args:
        channel_id: Database ID of channel to regenerate NFO files for
        db: Database session dependency

    Returns:
        dict: Regeneration results with file counts

    Raises:
        HTTPException 404: If channel not found
        HTTPException 400: If channel directory doesn't exist
        HTTPException 500: If regeneration fails

    Example:
        POST /api/v1/channels/123/nfo/regenerate
        Response:
        {
            "success": true,
            "channel_name": "Mrs Rachel",
            "files_created": 127,
            "files_skipped": 5,
            "files_failed": 0,
            "message": "Successfully regenerated NFO files for Mrs Rachel"
        }
    """
    import asyncio
    from app.nfo_backfill_service import nfo_backfill_service

    try:
        # Verify channel exists first
        channel = db.query(Channel).filter(Channel.id == channel_id).first()
        if not channel:
            raise HTTPException(status_code=404, detail="Channel not found")

        logger.info(f"NFO regeneration requested for channel: {channel.name} (ID: {channel_id})")

        # Run regeneration (async operation)
        result = await nfo_backfill_service.regenerate_channel_nfo(channel_id)

        if not result["success"]:
            # Check if it's a "not found" error (shouldn't happen since we checked above)
            if "not found" in result.get("error", "").lower():
                raise HTTPException(status_code=404, detail=result["error"])
            # Check if it's a directory error
            elif "directory not found" in result.get("error", "").lower():
                raise HTTPException(status_code=400, detail=result["error"])
            # Other errors
            else:
                raise HTTPException(status_code=500, detail=result.get("error", "Unknown error"))

        # Success response
        return {
            "success": True,
            "channel_name": result["channel_name"],
            "files_created": result["files_created"],
            "files_skipped": result["files_skipped"],
            "files_failed": result["files_failed"],
            "message": f"Successfully regenerated NFO files for {result['channel_name']}"
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Unexpected error regenerating NFO for channel {channel_id}: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to regenerate NFO files: {str(e)}"
        )
