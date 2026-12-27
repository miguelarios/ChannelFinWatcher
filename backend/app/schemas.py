"""Pydantic schemas for API request/response validation."""
from datetime import datetime
from typing import Optional, List, Literal
from pydantic import BaseModel, ConfigDict, HttpUrl, Field

# Quality presets supported by the download pipeline (US-015).
# Must stay in sync with VideoDownloadService.QUALITY_FORMATS.
QualityPreset = Literal['best', '2160p', '1080p', '720p', '480p']


# Base schemas for common patterns
class TimestampMixin(BaseModel):
    """Mixin for models with timestamps."""
    created_at: datetime
    updated_at: datetime


# Channel schemas
class ChannelBase(BaseModel):
    """Base channel schema with common fields."""
    url: HttpUrl = Field(..., description="YouTube channel URL")
    name: str = Field(..., min_length=1, max_length=255, description="Channel display name")
    limit: int = Field(default=10, ge=1, le=100, description="Maximum videos to keep")
    enabled: bool = Field(default=True, description="Whether channel monitoring is enabled")
    schedule_override: Optional[str] = Field(None, description="Custom cron schedule for this channel")
    quality_preset: str = Field(default="best", description="Video quality preset")


class ChannelCreate(BaseModel):
    """Schema for creating a new channel."""
    url: HttpUrl = Field(..., description="YouTube channel URL")
    limit: Optional[int] = Field(None, ge=1, le=100, description="Maximum videos to keep (uses default if not specified)")
    enabled: bool = Field(default=True, description="Whether channel monitoring is enabled")
    schedule_override: Optional[str] = Field(None, description="Custom cron schedule for this channel")
    quality_preset: Optional[QualityPreset] = Field(None, description="Video quality preset (uses global default if not specified)")


class ChannelUpdate(BaseModel):
    """Schema for updating a channel (all fields optional)."""
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    limit: Optional[int] = Field(None, ge=1, le=100)
    enabled: Optional[bool] = None
    schedule_override: Optional[str] = None
    quality_preset: Optional[QualityPreset] = None


class Channel(ChannelBase, TimestampMixin):
    """Complete channel schema for API responses."""
    id: int
    channel_id: Optional[str] = Field(None, description="YouTube's internal channel ID")
    last_check: Optional[datetime] = Field(None, description="Last time channel was checked")
    
    # Metadata management fields (Story 004)
    metadata_path: Optional[str] = Field(None, description="Path to channel metadata JSON file")
    directory_path: Optional[str] = Field(None, description="Path to channel directory")
    last_metadata_update: Optional[datetime] = Field(None, description="Last metadata extraction")
    metadata_status: str = Field(default="pending", description="Metadata processing status")
    cover_image_path: Optional[str] = Field(None, description="Path to cover image")
    backdrop_image_path: Optional[str] = Field(None, description="Path to backdrop image")

    model_config = ConfigDict(from_attributes=True)


# Download schemas
class DownloadBase(BaseModel):
    """Base download schema."""
    video_id: str = Field(..., description="YouTube video ID")
    title: str = Field(..., min_length=1, description="Video title")
    upload_date: Optional[str] = Field(None, description="Video upload date (YYYYMMDD format)")
    duration: Optional[str] = Field(None, description="Video duration")


class DownloadCreate(DownloadBase):
    """Schema for creating a download record."""
    channel_id: int = Field(..., description="Associated channel ID")


class Download(DownloadBase):
    """Complete download schema for API responses."""
    id: int
    channel_id: int
    file_path: Optional[str] = Field(None, description="Path to downloaded file")
    file_size: Optional[int] = Field(None, description="File size in bytes")
    status: str = Field(..., description="Download status")
    error_message: Optional[str] = Field(None, description="Error message if failed")
    retry_count: int = Field(0, description="Number of failed run attempts for this video")
    created_at: datetime = Field(..., description="When download was created")
    completed_at: Optional[datetime] = Field(None, description="When download completed")

    model_config = ConfigDict(from_attributes=True)


# Download History schemas
class DownloadHistoryBase(BaseModel):
    """Base download history schema."""
    channel_id: int = Field(..., description="Associated channel ID")
    videos_found: int = Field(default=0, ge=0, description="Videos found in channel")
    videos_downloaded: int = Field(default=0, ge=0, description="Videos successfully downloaded")
    videos_skipped: int = Field(default=0, ge=0, description="Videos skipped (already exist)")
    videos_failed: int = Field(default=0, ge=0, description="Videos that failed to download")


class DownloadHistoryCreate(DownloadHistoryBase):
    """Schema for creating download history record."""
    pass


class DownloadHistory(DownloadHistoryBase):
    """Complete download history schema for API responses."""
    id: int
    run_date: datetime = Field(..., description="When this download run occurred")
    duration_seconds: Optional[int] = Field(None, description="How long the run took")
    error_message: Optional[str] = Field(None, description="Run-level error message")
    status: str = Field(..., description="Overall run status")

    model_config = ConfigDict(from_attributes=True)


# Application Settings schemas
class ApplicationSettingBase(BaseModel):
    """Base application setting schema."""
    key: str = Field(..., min_length=1, description="Setting key")
    value: Optional[str] = Field(None, description="Setting value")
    description: Optional[str] = Field(None, description="Setting description")


class ApplicationSettingCreate(ApplicationSettingBase):
    """Schema for creating application setting."""
    pass


class ApplicationSettingUpdate(BaseModel):
    """Schema for updating application setting."""
    value: Optional[str] = None
    description: Optional[str] = None


class ApplicationSetting(ApplicationSettingBase, TimestampMixin):
    """Complete application setting schema for API responses."""
    id: int

    model_config = ConfigDict(from_attributes=True)


# Response schemas for collections
class ChannelList(BaseModel):
    """Schema for channel list responses."""
    channels: List[Channel]
    total: int = Field(..., description="Total number of channels")
    enabled: int = Field(..., description="Number of enabled channels")


class DownloadList(BaseModel):
    """Schema for download list responses."""
    downloads: List[Download]
    total: int = Field(..., description="Total number of downloads")


class DownloadWithChannel(Download):
    """Download record enriched with channel info for the global history view."""
    channel_name: Optional[str] = Field(None, description="Display name of the channel")
    # file_exists/deleted_at exist on the ORM model but not on the parent Download
    # schema; they're exposed here (only) so the history view can show cleaned-up videos
    file_exists: bool = Field(default=True, description="Whether the downloaded file still exists on disk")
    deleted_at: Optional[datetime] = Field(None, description="When the file was deleted by cleanup (null = not deleted)")


class GlobalDownloadList(BaseModel):
    """Schema for the global (cross-channel) download history view."""
    downloads: List[DownloadWithChannel]
    total: int = Field(..., description="Total number of downloads matching the filters")


class RetryDownloadResponse(BaseModel):
    """Response for manually retrying a failed download."""
    success: Optional[bool] = Field(..., description="Whether the retry succeeded (null with background=true)")
    error_message: Optional[str] = Field(None, description="Error message if the retry failed")
    download: Download = Field(..., description="The download record after the retry attempt")


class DownloadTriggerResponse(BaseModel):
    """
    Schema for download trigger responses.

    Supports three response modes:
    - 200 OK: Download completed immediately (success=True/False, videos_downloaded set)
    - 202 Accepted: Download queued due to scheduler running (status='queued', position set)
    - background=true: Download runs after the response (status='started' or 'queued')

    BE-007: Coordinate Manual Trigger with Scheduler Lock
    """
    success: Optional[bool] = Field(None, description="Whether download was successful (None if queued)")
    videos_downloaded: Optional[int] = Field(None, description="Number of videos downloaded (None if queued)")
    error_message: Optional[str] = Field(None, description="Error message if failed")
    download_history_id: Optional[int] = Field(None, description="ID of the download history record")

    # Queue-related fields (BE-007)
    status: Optional[str] = Field(None, description="Status: 'completed', 'queued' or 'started'")
    message: Optional[str] = Field(None, description="Human-readable status message")
    position: Optional[int] = Field(None, description="Queue position (1-based, for queued requests)")
    last_history_id: Optional[int] = Field(
        None,
        description="With background=true: newest history record before this run (the run's own record has a higher id)"
    )


# Health check and system schemas
class DirectoryInfo(BaseModel):
    """Directory status information."""
    path: str
    exists: bool
    is_dir: bool
    writable: bool


class SystemHealth(BaseModel):
    """System health check response."""
    status: str
    service: str
    version: str
    database: str
    directories: dict[str, DirectoryInfo]


# Global Settings schemas for User Story 3: Set Global Default Video Limit
class DefaultVideoLimitUpdate(BaseModel):
    """
    Schema for updating the default video limit setting.
    
    This schema validates input for the PUT /settings/default-video-limit endpoint
    in User Story 3. The constraint (1-100) ensures reasonable storage usage
    while providing flexibility for different channel types.
    
    Validation:
    - limit: Must be between 1 and 100 (inclusive)
    - Pydantic automatically returns 422 for invalid values
    
    Example Valid Requests:
        {"limit": 25}  # Valid
        {"limit": 1}   # Valid (minimum)
        {"limit": 100} # Valid (maximum)
        
    Example Invalid Requests:
        {"limit": 0}   # Invalid - returns 422 Unprocessable Entity
        {"limit": 101} # Invalid - returns 422 Unprocessable Entity
    """
    limit: int = Field(..., ge=1, le=100, description="Default video limit for new channels (1-100)")


class DefaultVideoLimitResponse(BaseModel):
    """
    Schema for default video limit API responses.
    
    Used by both GET and PUT endpoints in User Story 3 to return the current
    default setting with metadata for debugging and UI display.
    
    Fields:
    - limit: The actual default value (1-100) applied to new channels
    - description: Human-readable explanation of the setting's purpose
    - updated_at: Timestamp for change tracking and cache invalidation
    
    Example Response:
        {
            "limit": 15,
            "description": "Default number of videos to keep per channel",
            "updated_at": "2024-01-01T12:30:00.123456"
        }
    """
    limit: int = Field(..., description="Current default video limit")
    description: str = Field(..., description="Setting description")
    updated_at: datetime = Field(..., description="When setting was last updated")

    model_config = ConfigDict(from_attributes=True)


# NFO settings schemas (Story 008)
class NfoSettingsUpdate(BaseModel):
    """
    Schema for updating NFO generation settings.

    Both fields are optional so callers can update them independently,
    but at least one must be provided (enforced by the endpoint).
    """
    enabled: Optional[bool] = Field(None, description="Enable/disable NFO file generation for new downloads")
    overwrite_existing: Optional[bool] = Field(None, description="Overwrite existing NFO files during regeneration")


# Dashboard schemas (US-009/US-012: status dashboard + storage monitoring)
class DiskUsage(BaseModel):
    """Disk capacity for the volume backing the media directory."""
    total_bytes: int = Field(..., description="Total size of the volume")
    used_bytes: int = Field(..., description="Bytes currently used on the volume")
    free_bytes: int = Field(..., description="Bytes still available on the volume")
    usage_percent: float = Field(..., description="Used percentage of the volume (0-100)")
    warning: bool = Field(..., description="True when usage is at or above the warning threshold (80%)")


class ChannelDashboardItem(BaseModel):
    """Per-channel health and storage summary for the dashboard."""
    id: int
    name: str
    url: str
    enabled: bool
    limit: int
    metadata_status: str
    schedule_override: Optional[str] = Field(None, description="Custom cron schedule (null = global schedule)")
    video_count: int = Field(0, description="Number of downloaded videos currently on disk")
    storage_bytes: int = Field(0, description="Total bytes used by this channel's videos")
    last_check: Optional[datetime] = Field(None, description="Last time the channel was checked (null = never)")
    last_run_status: Optional[str] = Field(None, description="Status of the most recent download run")
    last_run_date: Optional[datetime] = Field(None, description="When the most recent download run started")
    last_run_error: Optional[str] = Field(None, description="Error message from the most recent run, if failed")


class DashboardTotals(BaseModel):
    """System-wide aggregates for the dashboard header."""
    channels: int
    enabled_channels: int
    videos: int
    storage_bytes: int


class DashboardResponse(BaseModel):
    """Aggregated payload for the channel status dashboard."""
    disk: Optional[DiskUsage] = Field(None, description="Volume capacity info (null if media dir unavailable)")
    totals: DashboardTotals
    channels: List[ChannelDashboardItem]
    generated_at: datetime


# Default quality preset schemas (US-015)
class DefaultQualityUpdate(BaseModel):
    """Schema for updating the default quality preset for new channels."""
    quality: QualityPreset = Field(..., description="Default quality preset for new channels")


class DefaultQualityResponse(BaseModel):
    """Schema for default quality preset responses."""
    quality: str = Field(..., description="Current default quality preset")
    description: str = Field(..., description="Setting description")
    updated_at: Optional[datetime] = Field(None, description="When setting was last updated")

    model_config = ConfigDict(from_attributes=True)


# Notification settings schema (operational hardening)
class NotificationSettingsUpdate(BaseModel):
    """Schema for setting the Apprise notification URL (blank disables)."""
    url: Optional[str] = Field(None, max_length=1000, description="Apprise notification URL, blank to disable")


# Error response schemas
class ErrorDetail(BaseModel):
    """Error detail schema."""
    message: str
    code: Optional[str] = None
    field: Optional[str] = None


class ErrorResponse(BaseModel):
    """Standard error response schema."""
    error: str
    details: Optional[List[ErrorDetail]] = None
    timestamp: datetime = Field(default_factory=datetime.utcnow)


# Scheduler schemas (Story 007)
class SchedulerStatusResponse(BaseModel):
    """Scheduler status response schema."""
    scheduler_running: bool = Field(..., description="Whether scheduler is currently active")
    scheduler_enabled: bool = Field(..., description="Whether scheduled downloads are enabled")
    cron_schedule: Optional[str] = Field(None, description="Current cron expression")
    next_run: Optional[str] = Field(None, description="ISO timestamp of next scheduled run")
    last_run: Optional[str] = Field(None, description="ISO timestamp of last run")
    download_job_active: bool = Field(..., description="Whether main download job is scheduled")
    total_jobs: int = Field(..., description="Total number of scheduled jobs")


class UpdateScheduleRequest(BaseModel):
    """Request to update cron schedule."""
    cron_expression: str = Field(
        ...,
        description="5-field cron expression (minute hour day month dow)",
        min_length=9,
        max_length=100,
        examples=["0 */6 * * *", "0 0 * * *", "30 2 * * 1-5"]
    )


class UpdateScheduleResponse(BaseModel):
    """Response after updating schedule."""
    success: bool = Field(..., description="Whether update was successful")
    schedule: str = Field(..., description="New cron expression")
    next_run: Optional[str] = Field(None, description="ISO timestamp of next run")
    next_5_runs: List[str] = Field(default_factory=list, description="Next 5 scheduled runs")
    human_readable: str = Field(..., description="Human-readable schedule description")


class SchedulerEnableRequest(BaseModel):
    """Request to enable/disable scheduler."""
    enabled: bool = Field(..., description="Whether to enable or disable scheduler")


class ValidateCronResponse(BaseModel):
    """Response for cron expression validation."""
    valid: bool = Field(..., description="Whether expression is valid")
    error: Optional[str] = Field(None, description="Error message if invalid")
    next_run: Optional[str] = Field(None, description="ISO timestamp of next run")
    next_5_runs: List[str] = Field(default_factory=list, description="Next 5 scheduled runs")
    time_until_next: Optional[str] = Field(None, description="Human-readable time until next run")
    human_readable: str = Field(..., description="Human-readable schedule description")
