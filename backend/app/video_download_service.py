"""Video download service for YouTube channels using yt-dlp."""
import asyncio
import os
import logging
import json
import threading
import time
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from datetime import datetime
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
import yt_dlp

from app.models import Channel, Download, DownloadHistory
from app.config import get_settings
from app.utils import (
    channel_dir_name,
    is_connection_failure,
    is_retryable_error,
    YtdlpErrorCapture,
    YOUTUBE_UNREACHABLE,
    friendly_download_error,
)
from app.nfo_service import get_nfo_service
from app.media_layout import OUTPUT_TEMPLATE
from app.progress_store import download_progress_store
from app.time_utils import utc_now

logger = logging.getLogger(__name__)

# Error of a video or run that was cut off because the app stopped
INTERRUPTED_ERROR = "Interrupted by a restart of the app."


def mark_interrupted_downloads(db: Session) -> int:
    """
    Mark downloads that a killed process left behind as failed.

    Called at startup, when nothing can be downloading yet. Otherwise they stay
    "downloading" forever, and only failed videos have a Retry button.

    Returns:
        Number of videos marked
    """
    videos = db.query(Download).filter(Download.status == 'downloading').update(
        {'status': 'failed', 'file_exists': False, 'error_message': INTERRUPTED_ERROR}
    )
    db.query(DownloadHistory).filter(DownloadHistory.status == 'running').update(
        {'status': 'failed', 'error_message': INTERRUPTED_ERROR, 'completed_at': utc_now()}
    )
    db.commit()
    return videos


class VideoDownloadService:
    """
    Service for downloading videos from YouTube channels using yt-dlp.

    This service handles the core video download functionality, including:
    - Querying channels for recent videos without downloading
    - Downloading individual videos with proper organization
    - Sequential processing of multiple videos per channel
    - Status tracking and error handling

    Key Features:
    - Uses database records to prevent duplicate downloads
    - Organizes files in Jellyfin-compatible directory structure
    - Sequential downloads to avoid overwhelming system resources
    - Comprehensive error handling for network and storage issues

    Example:
        service = VideoDownloadService()
        success, count, error = service.process_channel_downloads(channel, db)
        if success:
            print(f"Downloaded {count} new videos")
    """

    # Recognized video file extensions
    # Used for file detection, verification, and .info.json path derivation
    VIDEO_EXTENSIONS = ('.mkv', '.mp4', '.webm', '.avi', '.mov', '.flv', '.m4v', '.3gp')

    # Files this app writes next to a video. ffprobe never finds a title in
    # these, so probing them only costs a process spawn. Keep other types out
    # unless that holds for them too (e.g. ffprobe can read a title from a
    # .description file whose text looks like song lyrics).
    SIDECAR_EXTENSIONS = ('.info.json', '.nfo', '.webp', '.jpg', '.vtt')

    # Quality preset → yt-dlp format string (US-015).
    # Each capped preset falls back to progressively lower quality and finally
    # to best-available, so downloads degrade gracefully when the preferred
    # quality doesn't exist for a video.
    QUALITY_FORMATS = {
        'best': 'bv*+ba/b',
        '2160p': 'bv*[height<=2160]+ba/b[height<=2160]/bv*+ba/b',
        '1080p': 'bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b',
        '720p': 'bv*[height<=720]+ba/b[height<=720]/bv*+ba/b',
        '480p': 'bv*[height<=480]+ba/b[height<=480]/bv*+ba/b',
    }

    HANDLED_ELSEWHERE = "Another channel or run already takes care of this video."

    # Per-video retry policy:
    # - Within a run: retry transient failures up to WITHIN_RUN_RETRIES extra
    #   times with a short backoff (handles brief network hiccups)
    # - Across runs: stop auto-attempting a failed video once retry_count
    #   reaches MAX_AUTO_RETRIES (prevents hammering permanently broken videos
    #   on every run; a manual retry resets the counter)
    WITHIN_RUN_RETRIES = 2
    RETRY_BACKOFF_SECONDS = 10
    MAX_AUTO_RETRIES = 5
    # Stop downloading fragments in parallel, until the next restart, after this
    # many videos failed that way. Caps what it can cost in total if YouTube
    # ever starts to block parallel requests.
    MAX_PARALLEL_FAILURES = 2

    # yt-dlp live_status values of videos that are not finished yet. A running stream would be
    # recorded until it ends, and a coming premiere has nothing to download. Finished
    # streams ('was_live') are normal videos.
    UNFINISHED_LIVE_STATUSES = ('is_live', 'is_upcoming')
    UNFINISHED_LIVE_MESSAGE = (
        "This is a live stream or premiere that has not finished yet. "
        "It is downloaded once it is a regular video."
    )

    # Limits for downloading deleted videos again. New videos are not affected.
    # - Per channel and run: raising a limit can bring back up to 100 videos at
    #   once, and the channels after this one have to wait for them. 10 is the
    #   default video limit, so the usual case is still done in one run.
    # - Free space to keep on the media volume: enough for the new videos of a
    #   few runs. A fixed size, because on a large disk that is 95% full, as is
    #   common on a NAS, there is still plenty of room.
    MAX_REDOWNLOADS_PER_RUN = 10
    REDOWNLOAD_MIN_FREE_BYTES = 10 * 1024 ** 3

    def __init__(self):
        """
        Initialize the video download service with yt-dlp configuration.

        Configuration based on the reference bash script from Story 5,
        optimized for Jellyfin directory structure and reliable downloads.
        """
        settings = get_settings()

        self._parallel_failures = 0
        self._parallel_failed_videos = set()  # Waiting for their one-at-a-time retry

        # Base paths for media organization
        self.media_path = settings.media_dir
        self.temp_path = settings.temp_dir
        self._videos_in_progress = {}  # video_id -> the call that is downloading it

        self._stopping = threading.Event()
        self._running_threads = set()  # Threads inside process_channel_downloads

        # Check if DEBUG logging is enabled for level-aware yt-dlp verbosity
        is_debug = logger.isEnabledFor(logging.DEBUG)
        
        # Configuration file path
        self.cookie_file = settings.cookies_file
        
        # Ensure required directories exist
        os.makedirs(self.media_path, exist_ok=True)
        os.makedirs(self.temp_path, exist_ok=True)
        
        # yt-dlp configuration for video downloads
        # Based on exact parameters from TDD reference bash script
        # Added anti-bot detection headers
        # Multi-client fallback strategy to handle YouTube changes
        #
        # IMPORTANT: YouTube requires JavaScript execution to decode video tokens
        # We enable Node.js as the JS runtime (requires Node.js 22+)
        # See: https://github.com/yt-dlp/yt-dlp/wiki/EJS
        self.download_opts = {
            'paths': {
                'temp': self.temp_path,
                'home': self.media_path
            },
            # Season/episode naming for Jellyfin; see app/media_layout.py
            'outtmpl': OUTPUT_TEMPLATE,
            'format': 'bv*+ba/b',  # Best video + best audio
            'merge_output_format': 'mkv',
            'writeinfojson': True,
            'writethumbnail': True,
            'embedthumbnail': True,
            'writesubtitles': True,
            'writeautomaticsub': True,
            'subtitleslangs': ['en', 'es', '-live_chat'],
            'embedsubtitles': True,
            'addmetadata': True,
            'embedmetadata': True,
            'parse_metadata': [
                'description:(?s)(?P<meta_comment>.+)',
                'upload_date:(?s)(?P<meta_DATE_RELEASED>.+)',
                'uploader:%(meta_ARTIST)s'
            ],
            # Option names of the Python API, which differ from the CLI flags
            # (yt-dlp silently ignores unknown names). Only fragmented (HLS/DASH)
            # formats download in parallel; single-file HTTPS formats don't.
            'concurrent_fragment_downloads': 4,
            # The API retries nothing by default (the CLI retries 10 times), and
            # by default skips a fragment it can't get. Without these, one failed
            # fragment leaves a hole in a video we then mark as completed.
            'retries': 5,
            'fragment_retries': 5,
            'skip_unavailable_fragments': False,
            # 0.5s, 1s, then 2s: short on purpose, because every broken video
            # holds up the run. download_video_with_retry handles longer trouble.
            'retry_sleep_functions': {
                'http': self._download_retry_delay,
                'fragment': self._download_retry_delay,
            },
            'ignoreerrors': True,  # Continue on individual video errors
            # Level-aware logging: verbose only in DEBUG mode, quiet in INFO mode
            'quiet': not is_debug,           # Suppress output unless DEBUG
            'noprogress': not is_debug,      # Hide progress bars unless DEBUG
            'no_warnings': not is_debug,     # Hide warnings unless DEBUG
            'js_runtimes': {'node': {}},  # Use Node.js runtime (fixes yt-dlp >=2025.09.26 validation error)
            # Keep yt-dlp's automatic client selection ('default') but add
            # web_safari back. yt-dlp 2026.08.19 dropped it from the defaults,
            # and for some channels (e.g. made-for-kids videos where the
            # embedded/TV clients are UNPLAYABLE and 'web' is forced onto SABR)
            # its HLS formats are the only ones above 360p. Without it those
            # videos silently download as format 18 (360p mp4).
            'extractor_args': {'youtube': {'player_client': ['default', 'web_safari']}},
            # Anti-bot detection headers
            'http_headers': {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'en-US,en;q=0.5',
                'Accept-Encoding': 'gzip, deflate',
                'DNT': '1',
                'Connection': 'keep-alive',
                'Upgrade-Insecure-Requests': '1'
            },
            'sleep_interval': 1,        # Wait 1 second between requests
            'max_sleep_interval': 5,    # Random sleep up to 5 seconds
        }
        
        # Add cookie file if it exists for age-restricted content
        if os.path.exists(self.cookie_file):
            self.download_opts['cookiefile'] = self.cookie_file
            logger.info(f"[VideoDownloadService] Using cookies file for downloads: {self.cookie_file}")
        else:
            logger.warning(f"[VideoDownloadService] Cookies file not found at {self.cookie_file} - downloads may be blocked by YouTube bot detection")

        # Query-only configuration for getting recent videos
        # Using flat-playlist approach for fast, lightweight video ID extraction
        self.query_opts = {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': True,   # Flat playlist - only get IDs and titles (like --flat-playlist)
            'ignoreerrors': True,
            'match_filter': self._filter_shorts,  # Filter out YouTube Shorts at extraction time
            'js_runtimes': {'node': {}},  # Use Node.js runtime (fixes yt-dlp >=2025.09.26 validation error)
            # NOTE: Removed extractor_args player_client override
            # yt-dlp 2025.09.26+ automatically selects optimal client
            # Minimal headers to avoid bot detection during light queries
            'http_headers': {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            },
            'sleep_interval': 1,
            'max_sleep_interval': 2,  # Shorter sleep for lighter requests
        }
        
        # Add cookie file to query_opts for auth/region context
        if os.path.exists(self.cookie_file):
            self.query_opts['cookiefile'] = self.cookie_file
            logger.info(f"[VideoDownloadService] Using cookies file for video discovery: {self.cookie_file}")
        else:
            logger.warning(f"[VideoDownloadService] Cookies file not found for video discovery at {self.cookie_file}")

    @staticmethod
    def _download_retry_delay(n: int) -> float:
        """Seconds yt-dlp waits before retry number n (0-based) of one request."""
        return min(0.5 * 2 ** n, 2)

    def _discard_fragment_resume_state(self, video_id: str, include_finished: bool = False) -> None:
        """
        Make yt-dlp rebuild a half-finished fragmented download of this video.

        With parallel fragments, yt-dlp's worker threads advance the fragment
        index while it is being saved to the .ytdl file. The saved index can be
        too high, and resuming from it silently skips fragments. The partial
        file goes first: yt-dlp would append to one that has no .ytdl file.
        Single-file partials (no .ytdl) always resume correctly, so they stay.
        Complete out-of-order fragments (.part-FragN) do too, but they are only
        worth their disk space while another attempt follows in this run.

        Args:
            video_id: YouTube video ID
            include_finished: Also delete the complete fragments
        """
        if include_finished:
            for fragment in Path(self.temp_path).rglob(f"*[[]{video_id}]*.part-Frag*"):
                fragment.unlink(missing_ok=True)
        for ytdl_file in Path(self.temp_path).rglob(f"*[[]{video_id}]*.ytdl"):
            ytdl_file.with_suffix('.part').unlink(missing_ok=True)
            ytdl_file.unlink(missing_ok=True)

    def _filter_shorts(self, info, *, incomplete):
        """
        Filter to exclude YouTube Shorts during yt-dlp extraction.

        This function is called by yt-dlp for each video during extraction.
        It allows us to skip shorts at the source, so yt-dlp automatically
        fetches additional videos to meet the requested limit.

        Checks in order:
        1. URL pattern (/shorts/) - most definitive indicator
        2. Duration (≤60 seconds) - fallback for edge cases

        Args:
            info: Video information dict from yt-dlp
            incomplete: Whether extraction is incomplete (required by yt-dlp)

        Returns:
            None to accept video, string reason to reject it
        """
        # Check URL first (most reliable indicator)
        url = info.get('url', '') or info.get('webpage_url', '')
        if '/shorts/' in url:
            return 'YouTube Short (URL pattern)'

        # Fallback to duration check (catches shorts in playlists)
        duration = info.get('duration')
        if duration and duration <= 60:
            return 'YouTube Short (≤60s duration)'

        return None  # Accept the video

    def _extract_video_id(self, entry: Dict) -> Optional[str]:
        """
        Extract video ID from various entry formats.
        
        YouTube entries can provide video IDs in multiple ways:
        - Direct 'id' field
        - Embedded in 'url' field (watch?v=, youtu.be/, shorts/)
        
        Args:
            entry: Dictionary containing video entry data
            
        Returns:
            11-character video ID if found, None otherwise
        """
        import re
        
        # Try direct ID first
        video_id = entry.get('id')
        if video_id and len(video_id) == 11 and video_id.isalnum():
            return video_id
        
        # Parse from URL if available
        url = entry.get('url', '') or entry.get('webpage_url', '')
        if not url:
            return None
        
        # Match common YouTube URL patterns
        patterns = [
            r'watch\?v=([a-zA-Z0-9_-]{11})',      # youtube.com/watch?v=...
            r'youtu\.be/([a-zA-Z0-9_-]{11})',     # youtu.be/...
            r'shorts/([a-zA-Z0-9_-]{11})',        # youtube.com/shorts/...
        ]
        
        for pattern in patterns:
            match = re.search(pattern, url)
            if match:
                extracted_id = match.group(1)
                if len(extracted_id) == 11:
                    return extracted_id
        
        return None
    
    async def stop(self, timeout: float = 4):
        """
        End running channel downloads because the app is shutting down.

        Python cannot stop a thread from outside, and the process only exits
        when its threads have ended. A download therefore ends itself at its
        next progress report. Merging and moving a finished file is not cut
        off, because that would leave a broken file in the media folder.

        Args:
            timeout: Seconds to wait for the runs to record their result. Must
                stay below the 10 seconds after which supervisord and Docker
                kill the process.
        """
        self._stopping.set()
        for _ in range(int(timeout / 0.1)):
            if not self._running_threads:
                return
            await asyncio.sleep(0.1)
        logger.warning("Shutting down although a download is still busy")

    def _raise_if_stopping(self):
        """Abort during a shutdown; yt-dlp passes this exception on to us."""
        if self._stopping.is_set():
            raise yt_dlp.utils.DownloadCancelled(INTERRUPTED_ERROR)

    def should_download_video(self, video_id: str, channel: Channel, db: Session) -> Tuple[bool, Optional[Download]]:
        """
        Determine if a video should be downloaded based on database and disk state.
        
        Args:
            video_id: YouTube video ID
            channel: Channel database model
            db: Database session
        
        Returns:
            Tuple of (should_download, existing_download_record)
        """
        # Check database first. video_id is unique over all channels: YouTube lists
        # a collaboration in every collaborator's channel, but we keep one copy.
        download = db.query(Download).filter(Download.video_id == video_id).first()

        if download and download.channel_id != channel.id:
            return self._can_take_over(download, channel, db), download

        if download:
            if download.status == 'completed' and download.file_exists:
                return False, download  # Skip - already have it
            elif download.status == 'failed' and self._find_channel_video(
                video_id, channel, get_settings().media_dir
            ):
                # Older versions marked a download failed when they looked in the wrong
                # folder. Let download_video record the file, even after the retry cap.
                return True, download
            elif download.status == 'failed' and download.retry_count >= self.MAX_AUTO_RETRIES:
                # Permanently failing video - stop auto-retrying it every run.
                # A manual retry (which resets retry_count) can revive it.
                logger.debug(
                    f"Skipping video {video_id}: failed {download.retry_count} times "
                    f"(max auto-retries: {self.MAX_AUTO_RETRIES})"
                )
                return False, download
            elif not download.file_exists:
                if self._cleanup_could_delete(download, channel, db):
                    logger.debug(f"Skipping video {video_id}: channel already holds {channel.limit} newer videos")
                    return False, download
                if download.status == 'completed' and self._relink_file_on_disk(download, channel, db):
                    return False, download
                return True, download   # Re-download missing file
            else:
                # Never finished, e.g. the app was killed. The file on disk can be
                # incomplete, and the record exists, so don't add the file below.
                return True, download
        
        # No DB record - check disk
        settings = get_settings()
        video_file_path = self._find_channel_video(video_id, channel, settings.media_dir)

        if video_file_path:
            # Extract metadata (.info.json + embedded fallback)
            metadata = self.extract_video_metadata(video_file_path)

            if metadata and metadata.get('title'):
                # Create DB record for existing file with real metadata
                download = Download(
                    channel_id=channel.id,
                    video_id=video_id,
                    title=metadata['title'],
                    upload_date=metadata.get('upload_date'),
                    file_path=video_file_path,
                    status='completed',
                    file_exists=True
                )
                db.add(download)
                db.commit()

                logger.debug(
                    f"Created DB record for existing file: {metadata['title']} "
                    f"(video_id={video_id}, upload_date={metadata.get('upload_date')})"
                )
                return False, download  # Skip - found on disk with metadata
            else:
                # No valid metadata - treat as needs download
                #
                # Edge Case Behavior: Video file exists but both .info.json and embedded
                # metadata are missing/corrupt. We choose to re-download because:
                #
                # 1. Without metadata, we can't properly organize or track the video
                # 2. Re-download will regenerate .info.json with complete YouTube metadata
                # 3. yt-dlp will skip actual download if file hash matches (saves bandwidth)
                # 4. This ensures data quality - we never have incomplete records
                #
                # Trade-off: Might re-download large files if .info.json was manually deleted
                # Alternative: Could implement metadata-repair mode (fetch info without download)
                #
                # Why this design: Favors data quality over avoiding re-downloads. In practice,
                # missing .info.json is rare (only happens with manual file operations or corruption).
                logger.warning(
                    f"Video {video_id} exists but no valid metadata - will re-download to regenerate .info.json"
                )
                return True, None

        return True, None  # Need to download

    def _cleanup_could_delete(self, download: Download, channel: Channel, db: Session) -> bool:
        """
        Whether cleanup_old_videos could delete this video again after a re-download.

        YouTube's newest N and the N we keep can differ: when a creator hides a
        video that we still have, YouTube lists one older video instead. Without
        this check that video would be downloaded and deleted on every run.

        Kept videos with the same or no upload date count as newer: the order of
        equal dates is not defined, and this way a video that passes is certain
        to stay. A video that was downloaded without yielding a date counts as
        the oldest, as in cleanup. One that was never downloaded has no date yet
        either, but can be brand new, so it is always allowed.
        """
        if not download.upload_date and download.status != 'completed':
            return False

        kept = db.query(Download).filter(
            Download.channel_id == channel.id,
            Download.id != download.id,
            Download.status == 'completed',
            Download.file_exists == True,  # noqa: E712 (SQLAlchemy expression)
            Download.deleted_at.is_(None)
        )
        if download.upload_date:
            kept = kept.filter(
                (Download.upload_date >= download.upload_date) | Download.upload_date.is_(None)
            )
        return kept.count() >= channel.limit

    def _has_space_to_redownload(self, download: Optional[Download]) -> bool:
        """
        Whether the media volume keeps its reserve if this video is downloaded again.

        The video counts twice, because merging needs room for a second copy. If
        the free space is unknown, the answer is yes: a failing check must not
        block downloads.
        """
        try:
            usage = shutil.disk_usage(self.media_path)
        except OSError as e:
            logger.warning(f"Could not read free space of {self.media_path}: {e}")
            return True
        if not usage.total:  # Some network mounts report no sizes at all
            return True
        size = (download.file_size if download else None) or 0
        return usage.free >= self.REDOWNLOAD_MIN_FREE_BYTES + 2 * size

    def _relink_file_on_disk(self, download: Download, channel: Channel, db: Session) -> bool:
        """
        Mark a video as present again if its file is on disk after all.

        For example after a reindex while the media volume was not mounted:
        without this, every video of the channel would be downloaded again.
        """
        video_file_path = self._find_video_file_path(
            download.video_id, os.path.join(self.media_path, channel_dir_name(channel))
        )
        if not video_file_path:
            return False
        download.file_exists = True
        download.file_path = video_file_path
        download.deleted_at = None
        db.commit()
        return True

    def check_video_on_disk(self, video_id: str, media_path: str) -> bool:
        """
        Check if video file exists on disk by looking for [video_id] in filename.

        Only matches actual video files, not metadata (.info.json), thumbnails, or subtitles.
        Uses the same video extension list as _find_video_file_path for consistency.
        """
        if not os.path.exists(media_path):
            return False

        for root, dirs, files in os.walk(media_path):
            for file in files:
                # Must contain video ID AND be an actual video file AND not be a partial download
                if (f"[{video_id}]" in file and
                    file.lower().endswith(self.VIDEO_EXTENSIONS) and
                    not file.endswith('.part')):
                    return True
        return False

    def _can_take_over(self, download: Download, channel: Channel, db: Session) -> bool:
        """
        Whether a channel may download a video that is recorded under another channel.

        Only if that channel neither has the video nor still tries to get it (its cleanup
        deleted the video, or it is disabled), and only if our own cleanup is certain to
        keep it. Otherwise the channels would download and delete it in turns, in every run.
        """
        if download.status == 'completed' and download.file_exists:
            return False
        if download.status != 'completed' and download.channel is not None and download.channel.enabled:
            return False
        if not download.upload_date:
            # Cleanup deletes videos without a date first, so one deletion is enough to know
            return download.deleted_at is None

        # Equal and missing dates count as newer, because cleanup may keep those instead
        newer = db.query(Download).filter(
            Download.channel_id == channel.id,
            Download.status == 'completed',
            Download.file_exists == True,  # noqa: E712 (SQLAlchemy expression)
            Download.deleted_at.is_(None),
            (Download.upload_date >= download.upload_date) | Download.upload_date.is_(None)
        ).count()
        return newer < channel.limit

    def _is_in_own_library_folder(self, video_id: str, path: str) -> bool:
        """
        Whether a path is <media>/<channel>/<season>/<... [video_id]>/<file>.

        Cleanup later deletes the folder that contains the recorded file, so a path
        anywhere else must never be recorded.
        """
        relative = os.path.relpath(os.path.realpath(path), os.path.realpath(self.media_path))
        parts = Path(relative).parts
        return len(parts) == 4 and '..' not in parts and f"[{video_id}]" in parts[2]

    def _find_video_file_path(self, video_id: str, channel_dir_path: str) -> Optional[str]:
        """
        Find the actual video file path by searching for video_id in filename.

        This method performs filesystem verification after yt-dlp download to confirm
        the video file actually exists. With ignoreerrors=True, yt-dlp may "succeed"
        without creating a file, so this verification is critical.

        Args:
            video_id: YouTube video ID (11 characters)
            channel_dir_path: Full path to channel directory to search

        Returns:
            Full path to video file if found, None otherwise

        The search:
        - Walks the entire channel directory tree
        - Looks for files containing [video_id] in filename
        - Excludes partial downloads (.part files)
        - Only matches actual video files (mkv, mp4, webm, etc.)
        - Ignores metadata files (.info.json, thumbnails, etc.)
        """
        if not os.path.exists(channel_dir_path):
            logger.warning(f"Channel directory not found: {channel_dir_path}")
            return None

        # Walk directory tree looking for video file
        for root, dirs, files in os.walk(channel_dir_path):
            for filename in files:
                # Check if filename contains the video ID in [brackets]
                if f"[{video_id}]" in filename:
                    # Exclude partial downloads
                    if filename.endswith('.part'):
                        logger.debug(f"Found partial download (skipping): {filename}")
                        continue

                    # Check if it's a video file (not .info.json, .jpg, etc.)
                    if filename.lower().endswith(self.VIDEO_EXTENSIONS):
                        full_path = os.path.join(root, filename)
                        logger.debug(f"Found video file for {video_id}: {full_path}")
                        return full_path

        logger.warning(f"No video file found for video_id={video_id} in {channel_dir_path}")
        return None

    def _find_channel_video(self, video_id: str, channel: Channel, media_root: str) -> Optional[str]:
        """
        Find a video in any of the channel's folders.

        yt-dlp names the folder itself, from YouTube's current channel name and with
        its own character replacements ("AC/DC" becomes "AC⧸DC"), so it can differ from
        channel_dir_name(). Only the "[channel_id]" ending is always the same.

        Args:
            video_id: YouTube video ID (11 characters)
            channel: Channel database model
            media_root: Media directory that holds the channel folders

        Returns:
            Full path to video file if found, None otherwise
        """
        expected_dir = channel_dir_name(channel)
        video_file_path = self._find_video_file_path(video_id, os.path.join(media_root, expected_dir))
        if video_file_path:
            return video_file_path

        # Only now list the media root, which can be slow on a NAS
        try:
            names = sorted(os.listdir(media_root))
        except OSError as e:
            logger.warning(f"Could not list media directory {media_root}: {e}")
            return None

        for name in names:
            if name.endswith(f"[{channel.channel_id}]") and name != expected_dir:
                video_file_path = self._find_video_file_path(video_id, os.path.join(media_root, name))
                if video_file_path:
                    return video_file_path
        return None

    def _wait_for_info_json_ready(self, video_file_path: str, timeout: int = 10, check_interval: float = 0.2) -> bool:
        """
        Wait for .info.json file to be fully written by yt-dlp.

        Instead of using a fixed sleep, this method polls the .info.json file
        until its size stabilizes, indicating yt-dlp has finished writing it.
        This is more robust than a fixed delay, especially on slow systems or
        network-mounted storage.

        Args:
            video_file_path: Full path to the downloaded video file
            timeout: Maximum seconds to wait for file readiness (default: 10)
            check_interval: Seconds between file size checks (default: 0.2)

        Returns:
            True if .info.json file is ready, False if timeout or not found

        How it works:
            1. Derive .info.json path from video file path
            2. Wait for file to appear (up to timeout)
            3. Check file size, wait, check again
            4. If size unchanged between checks, file is ready
            5. If timeout exceeded, return False
        """
        if not video_file_path:
            return False

        # Derive .info.json path
        info_json_path = None
        for ext in self.VIDEO_EXTENSIONS:
            if video_file_path.endswith(ext):
                info_json_path = video_file_path[:-len(ext)] + '.info.json'
                break

        if not info_json_path:
            info_json_path = f"{video_file_path}.info.json"

        start_time = time.time()
        last_size = -1

        while time.time() - start_time < timeout:
            if os.path.exists(info_json_path):
                try:
                    current_size = os.path.getsize(info_json_path)

                    # File size stabilized? (Same size as last check)
                    if current_size > 0 and current_size == last_size:
                        logger.debug(f"info.json ready at {info_json_path} ({current_size} bytes)")
                        return True

                    last_size = current_size
                except OSError:
                    # File might be locked or being written, continue waiting
                    pass

            time.sleep(check_interval)

        # Timeout: file not ready or not found
        logger.warning(f"Timeout waiting for info.json at {info_json_path} after {timeout}s")
        return False

    def extract_upload_date_from_info_json(self, video_file_path: str) -> Optional[str]:
        """
        Extract ONLY upload_date from the .info.json file created by yt-dlp.

        After yt-dlp downloads a video, it creates a .info.json file alongside
        the video file containing full metadata. We read this file to populate
        the upload_date field in the database, which is needed for proper cleanup sorting.

        This is a public method as it's used by both the download service and the
        reindex functionality in the API module.

        NOTE: This method is NOT deprecated. It serves a different purpose than
        extract_video_metadata():
        - extract_upload_date_from_info_json(): Use when you ONLY need upload_date
          (e.g., backfilling existing records, post-download date extraction)
        - extract_video_metadata(): Use when you need COMPLETE metadata
          (e.g., creating new records, reindex, video discovery)

        Use cases for this method:
        1. Backfilling upload_date for existing records that have titles
        2. Extracting upload_date during/after video download
        3. Any scenario where only the date is needed (more efficient than full extraction)

        Args:
            video_file_path: Full path to the video file (e.g., /path/video.mkv)

        Returns:
            upload_date string (format: YYYYMMDD) if found and valid, None otherwise

        Example:
            video_path = "/media/Channel/2023/video [abc123].mkv"
            info_json_path = "/media/Channel/2023/video [abc123].info.json"
            upload_date = extract_upload_date_from_info_json(video_path)
            # Returns: "20231115"
        """
        if not video_file_path:
            return None

        # Derive .info.json path from video file path
        # Pattern: /path/to/video.mkv -> /path/to/video.info.json
        info_json_path = None

        for ext in self.VIDEO_EXTENSIONS:
            if video_file_path.endswith(ext):
                # Use string slicing instead of replace() to avoid issues when
                # the extension appears earlier in the path (e.g., "My.mkv Collection")
                info_json_path = video_file_path[:-len(ext)] + '.info.json'
                break

        # Fallback: append .info.json if no extension matched
        if not info_json_path:
            info_json_path = f"{video_file_path}.info.json"

        # Try to read and parse the .info.json file
        try:
            if not os.path.exists(info_json_path):
                logger.debug(f"info.json not found at {info_json_path}")
                return None

            with open(info_json_path, 'r', encoding='utf-8') as f:
                info_data = json.load(f)
                upload_date = info_data.get('upload_date')

                if upload_date:
                    # Validate format AND semantic correctness
                    upload_date_str = str(upload_date)

                    # First check: Must be 8 digits
                    if len(upload_date_str) == 8 and upload_date_str.isdigit():
                        try:
                            # Second check: Must be a valid calendar date
                            # This rejects impossible dates like 99999999 or 20251399
                            datetime.strptime(upload_date_str, '%Y%m%d')
                            logger.debug(f"Extracted upload_date from info.json: {upload_date_str}")
                            return upload_date_str
                        except ValueError:
                            logger.warning(f"Invalid date value in info.json: {upload_date_str} (not a valid calendar date)")
                            return None
                    else:
                        logger.warning(f"Invalid upload_date format in info.json: {upload_date} (expected YYYYMMDD)")
                        return None
                else:
                    logger.debug(f"No upload_date field in info.json")
                    return None

        except json.JSONDecodeError as e:
            logger.warning(f"JSON parse error reading {info_json_path}: {e}")
            return None
        except IOError as e:
            logger.warning(f"Could not read {info_json_path}: {e}")
            return None
        except Exception as e:
            logger.warning(f"Unexpected error reading {info_json_path}: {e}")
            return None

    def extract_video_metadata(self, video_file_path: str) -> Optional[Dict]:
        """
        Extract video metadata with fallback chain.

        Priority order:
        1. Try .info.json (YouTube metadata) - most complete
        2. Fall back to embedded video metadata (ffprobe) - survives renames
        3. Return None if neither available

        This is a public method used by both reindex and should_skip_video.

        Args:
            video_file_path: Full path to the video file

        Returns:
            Dict with metadata (title, upload_date, description, etc.) or None

        Example:
            metadata = extract_video_metadata("/path/to/video.mp4")
            if metadata:
                title = metadata['title']
                upload_date = metadata.get('upload_date')
        """
        # Try .info.json first
        metadata = self._extract_from_info_json(video_file_path)
        if metadata and metadata.get('title'):
            logger.debug(f"Extracted metadata from .info.json for {os.path.basename(video_file_path)}")
            return metadata

        # Fallback to embedded video metadata
        metadata = self._extract_from_video_file(video_file_path)
        if metadata and metadata.get('title'):
            logger.debug(f"Extracted metadata from video file for {os.path.basename(video_file_path)}")
            return metadata

        logger.warning(f"Could not extract metadata for {video_file_path}")
        return None

    def _extract_from_info_json(self, video_file_path: str) -> Optional[Dict]:
        """
        Extract ALL metadata from .info.json file.

        This reads the complete metadata JSON created by yt-dlp and returns
        relevant fields for database storage.

        Args:
            video_file_path: Full path to the video file

        Returns:
            Dict with extracted fields or None
        """
        if not video_file_path:
            return None

        # Derive .info.json path from video file path
        info_json_path = None
        for ext in self.VIDEO_EXTENSIONS:
            if video_file_path.endswith(ext):
                info_json_path = video_file_path[:-len(ext)] + '.info.json'
                break

        if not info_json_path:
            info_json_path = f"{video_file_path}.info.json"

        # Read and parse .info.json
        try:
            if not os.path.exists(info_json_path):
                logger.debug(f"info.json not found at {info_json_path}")
                return None

            with open(info_json_path, 'r', encoding='utf-8') as f:
                info_data = json.load(f)

                # Extract all relevant metadata fields
                metadata = {
                    'title': info_data.get('title'),
                    'upload_date': info_data.get('upload_date'),
                    'description': info_data.get('description'),
                    'duration': info_data.get('duration'),
                    'view_count': info_data.get('view_count')
                }

                # Validate upload_date format if present
                if metadata['upload_date']:
                    upload_date_str = str(metadata['upload_date'])
                    if len(upload_date_str) == 8 and upload_date_str.isdigit():
                        try:
                            datetime.strptime(upload_date_str, '%Y%m%d')
                        except ValueError:
                            logger.warning(f"Invalid upload_date in .info.json: {upload_date_str}")
                            metadata['upload_date'] = None
                    else:
                        metadata['upload_date'] = None

                return metadata if metadata.get('title') else None

        except json.JSONDecodeError as e:
            logger.warning(f"JSON parse error reading {info_json_path}: {e}")
            return None
        except Exception as e:
            logger.warning(f"Error reading {info_json_path}: {e}")
            return None

    def _extract_from_video_file(self, video_file_path: str) -> Optional[Dict]:
        """
        Extract metadata from video file itself using ffprobe.

        This reads embedded metadata tags that are stored in the video container.
        Works as a fallback when .info.json is missing or corrupted.

        Args:
            video_file_path: Full path to the video file

        Returns:
            Dict with extracted metadata or None
        """
        # Validate and normalize path before calling subprocess
        # This prevents crashes from malformed paths or missing files
        try:
            video_file_path = str(Path(video_file_path).resolve())
            if not os.path.exists(video_file_path):
                logger.debug(f"Video file does not exist: {video_file_path}")
                return None
            if not os.path.isfile(video_file_path):
                logger.debug(f"Path is not a file: {video_file_path}")
                return None
        except Exception as e:
            logger.warning(f"Invalid video file path: {e}")
            return None

        # Extract metadata using ffprobe
        try:
            import subprocess

            result = subprocess.run(
                ['ffprobe', '-v', 'quiet', '-print_format', 'json',
                 '-show_format', video_file_path],
                capture_output=True,
                text=True,
                timeout=10
            )

            if result.returncode == 0:
                data = json.loads(result.stdout)
                format_tags = data.get('format', {}).get('tags', {})

                # Extract metadata from common tag fields
                # Different containers use different tag names
                metadata = {
                    'title': (format_tags.get('title') or
                             format_tags.get('TITLE') or
                             format_tags.get('Title')),
                    'upload_date': self._parse_creation_time(
                        format_tags.get('creation_time') or
                        format_tags.get('CREATION_TIME') or
                        format_tags.get('date') or
                        format_tags.get('DATE')
                    ),
                    'description': (format_tags.get('comment') or
                                   format_tags.get('COMMENT') or
                                   format_tags.get('description') or
                                   format_tags.get('DESCRIPTION'))
                }

                return metadata if metadata.get('title') else None

        except subprocess.TimeoutExpired:
            logger.warning(f"ffprobe timeout for {video_file_path}")
            return None
        except FileNotFoundError:
            logger.warning("ffprobe not found - cannot extract embedded metadata")
            return None
        except Exception as e:
            logger.debug(f"Could not extract metadata from video file: {e}")
            return None

    def _parse_creation_time(self, creation_time_str: Optional[str]) -> Optional[str]:
        """
        Parse creation_time from video metadata and convert to YYYYMMDD format.

        Video files store creation times in various formats:
        - ISO 8601: "2023-11-15T14:30:00Z"
        - Simple date: "2023-11-15"
        - Other formats

        Args:
            creation_time_str: Creation time string from video metadata

        Returns:
            Date in YYYYMMDD format or None
        """
        if not creation_time_str:
            return None

        try:
            # Try parsing ISO 8601 format (most common)
            if 'T' in creation_time_str:
                dt = datetime.fromisoformat(creation_time_str.replace('Z', '+00:00'))
                return dt.strftime('%Y%m%d')

            # Try simple date format YYYY-MM-DD
            if '-' in creation_time_str:
                parts = creation_time_str.split('-')
                if len(parts) >= 3:
                    year, month, day = parts[0], parts[1], parts[2]
                    # Remove any time portion from day
                    day = day.split('T')[0].split(' ')[0]
                    return f"{year}{month.zfill(2)}{day.zfill(2)}"

        except Exception as e:
            logger.debug(f"Could not parse creation_time '{creation_time_str}': {e}")

        return None

    def get_recent_videos(self, channel_url: str, limit: int = 10, channel_id: str = None) -> Tuple[bool, List[Dict], Optional[str]]:
        """
        Query channel for recent videos using robust fallback approach.

        If YouTube can't be reached at all, only the first strategy is tried: the
        others use the same host, and each can take minutes to time out.

        This method tries multiple extraction strategies in order:
        1. Channel /videos tab - excludes shorts and live streams naturally
        2. Uploads playlist (UC -> UU conversion) - fallback, includes all content
        3. Original channel URL
        4. Non-flat extraction as last resort

        A short answer (below min(limit, max(3, limit // 3))) is cross-checked
        against the uploads playlist, and the longest list seen is returned.

        Args:
            channel_url: YouTube channel URL (fallback if channel_id not provided)
            limit: Maximum number of recent videos to return
            channel_id: YouTube channel ID (UC...) - preferred for direct access

        Returns:
            Tuple of (success, list_of_video_dicts, error_message)

        Example:
            success, videos, error = service.get_recent_videos("https://youtube.com/@MrsRachel", 10, "UCfInIsouvaKEtbtGHeTy1oA")
            if success:
                for video in videos:
                    print(f"Video: {video['title']} ({video['id']})")
        """
        cookies_applied = os.path.exists(self.cookie_file)
        logger.info(f"Discovering videos for channel {channel_id or 'from URL'} (limit: {limit})")
        
        failure = "Could not extract videos using any method"

        # Define fallback URLs to try in order
        fallback_attempts = []

        # 1. Channel videos tab (excludes shorts and live streams naturally)
        if channel_id and channel_id.startswith('UC'):
            fallback_attempts.append({
                'url': f"https://www.youtube.com/channel/{channel_id}/videos",
                'description': 'channel videos tab',
                'opts_override': {}  # Auto-detect from URL suffix
            })

        # 2. Uploads playlist (fallback - includes shorts and lives)
        if channel_id and channel_id.startswith('UC'):
            uploads_id = 'UU' + channel_id[2:]  # Convert UC to UU
            fallback_attempts.append({
                'url': f"https://www.youtube.com/playlist?list={uploads_id}",
                'description': 'uploads playlist',
                'opts_override': {}
            })
        
        # 3. Original channel URL
        fallback_attempts.append({
            'url': channel_url,
            'description': 'original channel URL',
            'opts_override': {}
        })
        
        # 4. Non-flat extraction (last resort)
        fallback_attempts.append({
            'url': channel_url,
            'description': 'non-flat extraction',
            'opts_override': {
                'extract_flat': False,
                'noplaylist': True,  # Avoid heavy enumeration
                'quiet': False,      # Show more details for debugging
                'no_warnings': False
            }
        })
        
        best_videos = []          # Longest list seen so far that was below the threshold
        channel_answered = False  # That includes a list from the channel itself, not only its uploads playlist

        # Try each fallback in order
        for attempt_num, attempt in enumerate(fallback_attempts, 1):
            # The channel URL lists the Videos tab again (slowly, when non-flat), so it
            # is only worth trying if the channel hasn't given us a list yet
            if channel_answered and attempt['url'] == channel_url:
                break

            try:
                # Configure yt-dlp options
                opts = self.query_opts.copy()
                opts['playlistend'] = limit
                opts.update(attempt['opts_override'])
                # ignoreerrors hides the reason of a failure; the capture keeps it
                capture = YtdlpErrorCapture(logger)
                opts['logger'] = capture

                logger.info(f"Attempt {attempt_num}/{len(fallback_attempts)}: Trying {attempt['description']} - {attempt['url']}")

                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(attempt['url'], download=False)

                    if not info:
                        logger.warning(f"Attempt {attempt_num}: No info returned - {' | '.join(capture.errors)}")
                        if is_connection_failure(capture.errors):
                            failure = YOUTUBE_UNREACHABLE
                            break
                        continue
                    
                    # Log extraction details
                    info_type = info.get('_type', 'unknown')
                    entries = info.get('entries', [])
                    raw_entries_count = len(entries)

                    logger.info(f"Extraction successful (Attempt {attempt_num}): Found {raw_entries_count} entries")

                    if not entries:
                        logger.warning(f"No entries returned, trying next fallback")
                        continue

                    # Process entries using flexible ID extraction
                    logger.info(f"Processing {min(len(entries), limit)} entries")

                    videos = []
                    skipped_count = 0

                    for idx, entry in enumerate(entries[:limit], 1):  # Ensure we don't exceed limit
                        if not entry:
                            continue

                        # Use flexible video ID extraction
                        video_id = self._extract_video_id(entry)
                        if not video_id:
                            skipped_count += 1
                            logger.debug(f"  ⏭️  Entry {idx}: Skipped (no valid video ID) - {entry.get('title', 'Unknown')}")
                            continue

                        # Build video info with flexible parsing
                        video_info = {
                            'id': video_id,
                            'title': entry.get('title', 'Unknown Title'),
                            'upload_date': entry.get('upload_date'),
                            'duration': entry.get('duration'),
                            'duration_string': entry.get('duration_string'),
                            'view_count': entry.get('view_count'),
                            'webpage_url': entry.get('webpage_url') or entry.get('url') or f"https://www.youtube.com/watch?v={video_id}",
                            'channel': entry.get('channel') or entry.get('uploader'),
                            'channel_id': entry.get('channel_id') or channel_id,
                            'live_status': entry.get('live_status'),
                        }

                        # Validate video info
                        if video_info['title'] != 'Unknown Title':
                            videos.append(video_info)
                            logger.debug(f"  ✅ Entry {idx}: {video_info['title'][:60]} ({video_id})")
                        else:
                            skipped_count += 1
                            logger.debug(f"  ⏭️  Entry {idx}: Skipped (no title) - ID: {video_id}")

                    logger.info(f"Extracted {len(videos)} valid videos ({skipped_count} skipped)")

                    # Check if we got suspiciously few videos compared to what we requested
                    # If we asked for 10 videos but only got 1-2, try the next fallback method
                    # This handles cases where the uploads playlist (UC→UU) is broken/incomplete
                    # Capped at limit: a full answer to a limit of 1 or 2 is not suspicious
                    if len(videos) > 0 and len(videos) < min(limit, max(3, limit // 3)):
                        logger.warning(f"Got only {len(videos)}/{limit} videos, trying next fallback method")
                        # Keep it: the channel may really have only this many videos
                        if len(videos) > len(best_videos):
                            best_videos = videos
                        if attempt['description'] != 'uploads playlist':
                            channel_answered = True
                        continue  # Try next fallback method

                    # Channels with several tabs (Videos/Shorts/Live) list the tabs here, not
                    # videos: keep the short list instead of reporting an empty channel
                    if not videos and best_videos:
                        break

                    # Success! Return even if videos list is empty (valid channel with no videos)
                    if videos:
                        # Log first few video titles for validation
                        sample_titles = [v['title'][:50] + '...' if len(v['title']) > 50 else v['title']
                                       for v in videos[:3]]
                        logger.info(f"Sample videos (first {min(3, len(videos))}): {sample_titles}")

                    logger.info(f"Discovery complete: Found {len(videos)} videos")
                    return True, videos, None
                        
            except yt_dlp.DownloadError as e:
                error_msg = str(e)
                logger.warning(f"Attempt {attempt_num}: yt-dlp error - {error_msg}")
                
                # Check for permanent errors that shouldn't be retried
                if any(msg in error_msg.lower() for msg in ["private", "does not exist", "unavailable"]):
                    if best_videos:
                        break  # The channel already gave us videos, so it isn't gone
                    return False, [], f"Channel error: {error_msg}"
                
                # Continue to next fallback for other errors
                continue
                
            except Exception as e:
                logger.warning(f"Attempt {attempt_num}: Unexpected error - {str(e)}")
                continue
        
        if best_videos:
            logger.info(f"Discovery complete: Found {len(best_videos)} videos (fewer than the limit of {limit})")
            return True, best_videos, None

        # All fallbacks failed
        logger.error(f"Video discovery failed: {failure}")
        return False, [], failure
    
    def format_for_quality(self, quality_preset: Optional[str]) -> str:
        """
        Resolve a channel's quality preset to a yt-dlp format string (US-015).

        Args:
            quality_preset: Preset name ('best', '2160p', '1080p', '720p', '480p')

        Returns:
            yt-dlp format string; unknown/missing presets resolve to 'best'
        """
        if quality_preset in self.QUALITY_FORMATS:
            return self.QUALITY_FORMATS[quality_preset]

        if quality_preset:
            logger.warning(
                f"Unknown quality preset '{quality_preset}', falling back to 'best'"
            )
        return self.QUALITY_FORMATS['best']

    def download_video_with_retry(self, video_info: Dict, channel: Channel, db: Session) -> Tuple[bool, Optional[str]]:
        """
        Download a single video, retrying transient failures within the run.

        Wraps download_video with the per-video retry policy:
        - If parallel fragments failed: once more right away, one at a time
        - Up to WITHIN_RUN_RETRIES extra attempts for retryable errors
          (network/timeout/rate-limit), with a short backoff between attempts
        - On success: resets the record's retry_count so future failures
          start a fresh budget
        - On final failure: increments retry_count (once per run, not per
          attempt) so should_download_video can stop auto-retrying the video
          after MAX_AUTO_RETRIES failed runs

        Args:
            video_info: Dictionary containing video metadata
            channel: Channel database model
            db: Database session

        Returns:
            Tuple of (success, error_message)
        """
        video_id = video_info['id']
        attempts = 1 + self.WITHIN_RUN_RETRIES

        success, error = False, None
        for attempt in range(1, attempts + 1):
            success, error = self._download_exclusively(video_info, channel, db)

            if video_id in self._parallel_failed_videos:
                # Parallel requests may be the cause, whatever the error says, so
                # this doesn't count as an attempt. It can only happen once per
                # video: after a failure, download_video never goes parallel.
                self._parallel_failed_videos.discard(video_id)
                logger.warning(f"Retrying video {video_id} one fragment at a time: {error}")
                success, error = self._download_exclusively(video_info, channel, db)

            if success or not is_retryable_error(error):
                break

            if attempt < attempts:
                logger.warning(
                    f"Transient failure for video {video_id} "
                    f"(attempt {attempt}/{attempts}), retrying in {self.RETRY_BACKOFF_SECONDS}s: {error}"
                )
                time.sleep(self.RETRY_BACKOFF_SECONDS)

        if error == self.HANDLED_ELSEWHERE:
            return success, error  # The record and the temp files belong to the other run

        if not success:
            # Out of attempts for this run: a video that never succeeds must not
            # leave up to its full size in the temp folder
            try:
                self._discard_fragment_resume_state(video_id, include_finished=True)
            except OSError as e:
                logger.warning(f"Could not clean up temp fragments of video {video_id}: {e}")

        # Update the retry budget on the download record
        download = db.query(Download).filter(
            Download.video_id == video_id,
            Download.channel_id == channel.id
        ).first()
        if download and error != self.UNFINISHED_LIVE_MESSAGE:
            download.retry_count = 0 if success else download.retry_count + 1
            db.commit()

        return success, error

    def _download_exclusively(self, video_info: Dict, channel: Channel, db: Session) -> Tuple[bool, Optional[str]]:
        """
        Call download_video, unless another run is downloading the same video.

        While that run copies the video to the library, its file looks exactly like
        one that a killed app left behind, and must not be removed.
        """
        video_id, this_call = video_info['id'], object()
        if self._videos_in_progress.setdefault(video_id, this_call) is not this_call:
            return False, self.HANDLED_ELSEWHERE
        try:
            self._remove_cut_off_copy(video_id)
            return self.download_video(video_info, channel, db)
        finally:
            del self._videos_in_progress[video_id]

    def _remove_cut_off_copy(self, video_id: str):
        """
        Remove the library file of a video if the app was killed while copying it there.

        yt-dlp copies a finished video from temp to the library and then deletes the temp
        file. After a kill in between it would accept the cut-off file as complete. Without
        that file it copies the finished one again. Nothing can get lost: the file is only
        removed if the temp file contains all of it, and more.
        """
        for root, dirs, files in os.walk(self.temp_path):
            for filename in files:
                if f"[{video_id}]" not in filename or not filename.lower().endswith(self.VIDEO_EXTENSIONS):
                    continue
                finished = os.path.join(root, filename)
                copy = os.path.join(self.media_path, os.path.relpath(finished, self.temp_path))
                try:
                    if self._is_beginning_of(copy, finished):
                        os.remove(copy)
                        logger.warning(f"Removed a copy that was cut off by a restart: {copy}")
                except OSError as e:
                    logger.warning(f"Could not check for a cut-off copy of {video_id}: {e}")

    def _is_beginning_of(self, path: str, longer_path: str) -> bool:
        """Whether a file is shorter than another one and has the same content up to its end."""
        if not os.path.isfile(path) or os.path.islink(path) or os.path.islink(longer_path):
            return False
        if os.path.getsize(path) >= os.path.getsize(longer_path):
            return False
        with open(path, 'rb') as file, open(longer_path, 'rb') as longer_file:
            while chunk := file.read(1024 * 1024):
                if longer_file.read(len(chunk)) != chunk:
                    return False
        return True

    def download_video(self, video_info: Dict, channel: Channel, db: Session) -> Tuple[bool, Optional[str]]:
        """
        Download a single video with status tracking.
        
        This method downloads an individual video, tracks its progress in the database,
        and handles errors gracefully to avoid stopping the overall download process.
        
        Args:
            video_info: Dictionary containing video metadata
            channel: Channel database model
            db: Database session for status updates
            
        Returns:
            Tuple of (success, error_message)
        """
        video_id = video_info['id']
        video_title = video_info['title']
        parallel = False
        fragment_progress = []

        try:
            # Check if download record already exists
            existing_download = db.query(Download).filter(Download.video_id == video_id).first()
            taken_over = None
            if existing_download and existing_download.channel_id != channel.id:
                if not self._can_take_over(existing_download, channel, db):
                    return False, self.HANDLED_ELSEWHERE
                taken_over, existing_download = existing_download, None
            
            self._raise_if_stopping()
            if existing_download and existing_download.status == 'completed' and existing_download.file_exists:
                logger.info(f"Video {video_id} already downloaded successfully")
                return True, None
            
            # After a failure, fetch fragments one at a time: if parallel requests
            # caused it (rate limiting), the retry must not repeat the mistake
            parallel = (
                self._parallel_failures < self.MAX_PARALLEL_FAILURES
                and not (existing_download and existing_download.status == 'failed')
            )

            # Create or update download record
            previous_state = existing_download and (existing_download.status, existing_download.error_message)
            if existing_download:
                download = existing_download
                download.status = 'downloading'
                download.error_message = None
            elif taken_over:
                # Change the record in place, so that one commit moves it completely or not
                # at all. The upload date stays: it decides who may take the video over.
                download = taken_over
                download.channel_id = channel.id
                download.status = 'downloading'
                download.error_message = None
                download.retry_count = 0
                download.file_exists = False
                download.file_path = None
                download.file_size = None
                download.deleted_at = None
                download.completed_at = None
                download.created_at = utc_now()
            else:
                # Note: upload_date from flat extraction is usually NULL/None
                # We'll populate it from .info.json after download completes
                download = Download(
                    channel_id=channel.id,
                    video_id=video_id,
                    title=video_title,
                    upload_date=video_info.get('upload_date'),  # Returns None if not found
                    duration=video_info.get('duration_string'),
                    status='downloading'
                )
                db.add(download)
            
            try:
                db.commit()
            except IntegrityError:
                # A run in another session recorded the video since the check above
                db.rollback()
                logger.info(f"Skipping {video_title} ({video_id}): {self.HANDLED_ELSEWHERE}")
                return False, self.HANDLED_ELSEWHERE

            # Configure yt-dlp for this specific video
            opts = self.download_opts.copy()
            # Apply the channel's quality preset (US-015); unknown presets
            # fall back to 'best' with a warning rather than failing
            opts['format'] = self.format_for_quality(channel.quality_preset)
            if not parallel:
                opts['concurrent_fragment_downloads'] = 1
            # Real-time progress reporting (US-010): register with the
            # progress store and stream yt-dlp progress into it
            download_progress_store.start(video_id, channel.id, channel.name, video_title)
            opts['progress_hooks'] = [
                download_progress_store.make_progress_hook(video_id),
                lambda d: fragment_progress.append(True) if d.get('fragment_count') and not fragment_progress else None,
            ]
            # Capture yt-dlp's real error output. Because ignoreerrors=True makes
            # yt-dlp swallow failures (so one bad video doesn't abort the run),
            # the actual reason is otherwise lost. Routing yt-dlp through this
            # logger lets us translate the failure into a friendly message below.
            error_capture = YtdlpErrorCapture(logger)
            opts['logger'] = error_capture

            # Safety net for streams that the channel listing did not flag as live
            unfinished_live = []

            def skip_unfinished_live(info, *, incomplete):
                if info.get('live_status') in self.UNFINISHED_LIVE_STATUSES:
                    unfinished_live.append(info['live_status'])
                    return self.UNFINISHED_LIVE_MESSAGE
                return None

            opts['match_filter'] = skip_unfinished_live
            video_url = f"https://www.youtube.com/watch?v={video_id}"
            opts['progress_hooks'].append(lambda _: self._raise_if_stopping())

            # Verify the cookie file referenced in options is still present on disk
            # (it can be deleted/rotated between service startup and download time)
            cookie_in_opts = opts.get('cookiefile')
            if cookie_in_opts and not os.path.exists(cookie_in_opts):
                logger.warning(f"Cookie file configured but not found on disk: {cookie_in_opts}")
            elif cookie_in_opts:
                logger.debug(f"Using cookie file for download: {cookie_in_opts}")

            final_paths = []  # Filled by yt-dlp once the finished video is in the library
            opts['post_hooks'] = [final_paths.append]

            logger.info(f"Starting download: {video_title} ({video_id})")
            self._discard_fragment_resume_state(video_id)

            with yt_dlp.YoutubeDL(opts) as ydl:
                # Download the video
                # A failed record whose file is on disk only needs recording. The upload date
                # is required because cleanup deletes videos without one first.
                on_disk = self._find_channel_video(video_id, channel, self.media_path) if existing_download else None
                if not (on_disk and self.extract_upload_date_from_info_json(on_disk)):
                    ydl.download([video_url])

                # CRITICAL: With ignoreerrors=True, yt-dlp doesn't throw exceptions on failure
                # We MUST verify the file actually exists on disk before marking as successful

                # Verify download by finding the actual video file on disk
                video_file_path = self._find_channel_video(video_id, channel, self.media_path)

                # yt-dlp puts a collaboration into the folder of its host channel
                if not video_file_path and final_paths and self._is_in_own_library_folder(video_id, final_paths[-1]):
                    video_file_path = final_paths[-1]

                if video_file_path and os.path.exists(video_file_path):
                    # SUCCESS: Video file exists on disk
                    download.status = 'completed'
                    download.file_exists = True
                    download.deleted_at = None  # Else cleanup would not count a re-downloaded video
                    download.file_path = video_file_path
                    download.file_size = os.path.getsize(video_file_path)

                    # ========================================================================
                    # BACKFILL UPLOAD_DATE FROM .INFO.JSON
                    # ========================================================================
                    # Why? Flat extraction doesn't provide upload_date, but yt-dlp writes
                    # it to .info.json during download. We read it back to populate the
                    # database for proper cleanup sorting by age.
                    #
                    # IMPORTANT: This happens BEFORE setting completed_at to ensure all
                    # metadata is populated before marking the record as complete.
                    # ========================================================================

                    if not download.upload_date:
                        # Wait for .info.json file to be fully written by yt-dlp
                        # This is more robust than a fixed sleep, especially on slow
                        # systems or network-mounted storage
                        if self._wait_for_info_json_ready(video_file_path):
                            upload_date_from_json = self.extract_upload_date_from_info_json(video_file_path)
                            if upload_date_from_json:
                                download.upload_date = upload_date_from_json
                                logger.debug(f"Populated upload_date={upload_date_from_json} from .info.json")
                            else:
                                logger.warning(
                                    f"Could not extract upload_date from .info.json for video {video_id}. "
                                    f"Cleanup logic will treat this as an old video."
                                )
                        else:
                            logger.warning(
                                f"Timeout waiting for .info.json for video {video_id}. "
                                f"Skipping upload_date backfill."
                            )

                    # Mark as completed AFTER all metadata is populated
                    download.completed_at = utc_now()
                    db.commit()

                    # ========================================================================
                    # NFO FILE GENERATION (Post-download processing)
                    # ========================================================================
                    # Why here? After db.commit() ensures download is recorded even if NFO fails
                    # Pattern: Call downstream service, handle errors gracefully
                    # ========================================================================

                    try:
                        nfo_service = get_nfo_service()

                        # Generate episode.nfo for this video
                        # This reads the .info.json created by yt-dlp and transforms to Jellyfin XML
                        success, error = nfo_service.generate_episode_nfo(video_file_path, channel)
                        if not success:
                            # Log warning but don't fail the download
                            # Why? Video downloaded successfully - NFO is nice-to-have metadata
                            logger.warning(f"NFO generation failed for {video_id}: {error}")

                        # Generate season.nfo if this is the first video in a new year
                        # Extract year directory from video path
                        # Example: /media/.../Channel/2021/Video/video.mkv → /media/.../Channel/2021/
                        video_dir = os.path.dirname(video_file_path)
                        year_dir = os.path.dirname(video_dir)
                        season_nfo_path = os.path.join(year_dir, 'season.nfo')

                        # Only generate if season.nfo doesn't exist yet (avoid unnecessary writes)
                        if not os.path.exists(season_nfo_path):
                            success, error = nfo_service.generate_season_nfo(year_dir)
                            if not success:
                                logger.warning(f"Season NFO generation failed for {year_dir}: {error}")

                    except Exception as e:
                        # Catch-all for unexpected NFO errors (don't crash the download process)
                        # Why broad except? NFO is non-critical, download should always complete
                        logger.error(f"Unexpected error during NFO generation for {video_id}: {e}")

                    logger.info(f"Successfully downloaded: {video_title} → {video_file_path}")
                    return True, None
                elif unfinished_live:
                    # Not a failure: leave no trace, so a later run handles it like a new video
                    if previous_state:
                        download.status, download.error_message = previous_state
                    else:
                        db.delete(download)
                    db.commit()

                    logger.info(f"Skipped {video_title} ({video_id}): {unfinished_live[0]}")
                    return False, self.UNFINISHED_LIVE_MESSAGE
                else:
                    # FAILURE: yt-dlp completed but no video file found
                    # This happens when yt-dlp encounters errors but doesn't throw (ignoreerrors=True)
                    #
                    # Translate yt-dlp's captured error into a message the user
                    # can act on (refresh cookies, update the app, etc.). If we
                    # captured nothing recognizable, fall back to a plainly worded
                    # hint (this text is shown in the web UI, so keep it friendly).
                    error_msg = friendly_download_error(error_capture.messages) or (
                        "The download didn't produce a video file and no reason was "
                        "reported. Try again later; if it keeps happening, check the "
                        "container logs for details."
                    )
                    download.status = 'failed'
                    download.file_exists = False
                    download.error_message = error_msg[:500]
                    db.commit()

                    logger.error(f"Download failed for {video_title} ({video_id}): {error_msg}")
                    return False, error_msg
                
        except yt_dlp.DownloadError as e:
            raw_msg = str(e)
            # Translate only the RAISED exception text, deliberately NOT
            # error_capture.messages. When yt-dlp actually raises, the exception
            # is the authoritative fatal cause. Combining it with captured lines
            # would be unsafe here: error_capture.messages returns warnings when
            # no error() was captured, and per-line priority matching could then
            # let a benign warning (e.g. "format is not available") outrank the
            # raised cause and even flip its retryability. Keep raw yt-dlp text
            # as the fallback so no detail is lost.
            error_msg = friendly_download_error([raw_msg]) or f"Download error: {raw_msg}"
            logger.warning(f"Download failed for {video_title} ({video_id}): {raw_msg}")

            # Update download record with error
            if 'download' in locals():
                download.status = 'failed'
                download.error_message = error_msg[:500]  # Truncate long error messages
                db.commit()

            return False, error_msg
            
        except yt_dlp.utils.DownloadCancelled:
            if 'download' in locals():
                logger.info(f"Download interrupted by shutdown: {video_title} ({video_id})")
                download.status = 'failed'
                download.file_exists = False
                download.error_message = INTERRUPTED_ERROR
                db.commit()

            # Ends the whole run. As an ordinary failure it would cost the video
            # one of its automatic retries, the job would go on with the next
            # channel, and the user would get a failure notification.
            raise asyncio.CancelledError(INTERRUPTED_ERROR)

        except Exception as e:
            # Deliberately NOT run through friendly_download_error(): that
            # translator is tuned for yt-dlp's failure vocabulary, whereas this
            # branch catches unexpected non-yt-dlp errors (bugs, I/O, DB) whose
            # raw text is more useful verbatim for debugging.
            db.rollback()  # After a failed statement the session is unusable until then
            error_msg = str(e)
            logger.error(f"Unexpected error downloading {video_title} ({video_id}): {error_msg}")

            # Update download record with error
            if 'download' in locals():
                download.status = 'failed'
                download.error_message = error_msg[:500]
                db.commit()

            return False, f"Unexpected error: {error_msg}"
        finally:
            # Always clear from the active-progress display, on every exit
            # path (no-op when the download never registered)
            download_progress_store.finish(video_id)
            # Single-file downloads never go parallel, so their failures don't
            # count. No progress but a .ytdl file: not one fragment succeeded.
            if parallel and 'download' in locals() and download.status == 'failed' and (
                    fragment_progress or any(Path(self.temp_path).rglob(f"*[[]{video_id}]*.ytdl"))):
                self._parallel_failures += 1
                self._parallel_failed_videos.add(video_id)
                if self._parallel_failures == self.MAX_PARALLEL_FAILURES:
                    logger.warning("Parallel fragment downloads failed too often: turned off until the next restart")
    
    def process_channel_downloads(self, channel: Channel, db: Session) -> Tuple[bool, int, Optional[str]]:
        """
        Process downloads for a channel sequentially.

        This is the main orchestration method that:
        1. Queries the channel for recent videos
        2. Downloads new videos sequentially
        3. Updates channel and download history
        4. Handles errors gracefully

        Args:
            channel: Channel database model
            db: Database session

        Returns:
            Tuple of (success, videos_downloaded, error_message)

        Raises:
            asyncio.CancelledError: If the app is shutting down
        """
        if self._stopping.is_set():
            raise asyncio.CancelledError(INTERRUPTED_ERROR)

        logger.info(f"Starting download process for '{channel.name}' (limit: {channel.limit})")

        if not channel.enabled:
            logger.warning(f"Channel '{channel.name}' is disabled, skipping")
            return False, 0, "Channel is disabled"
        
        # Create download history record
        history = DownloadHistory(
            channel_id=channel.id,
            run_date=utc_now(),
            videos_found=0,
            videos_downloaded=0,
            videos_skipped=0,
            status='running'
        )
        db.add(history)
        db.commit()
        
        self._running_threads.add(threading.get_ident())
        try:
            # Get recent videos using flat-playlist approach with channel ID
            success, videos, error = self.get_recent_videos(channel.url, channel.limit, channel.channel_id)

            if not success:
                history.status = 'failed'
                history.error_message = error
                history.completed_at = utc_now()
                db.commit()
                return False, 0, error

            # Cleanup needs these: a missing upload date must not make them look old
            channel.listed_video_ids = {video['id'] for video in videos}

            history.videos_found = len(videos)
            db.commit()

            logger.info(f"Found {len(videos)} videos for channel '{channel.name}'")

            if not videos:
                # No videos found, but not an error
                history.status = 'completed'
                history.completed_at = utc_now()
                channel.last_check = utc_now()
                db.commit()
                logger.info(f"⚠️  No videos found for channel: {channel.name}")
                return True, 0, None

            # ========================================================================
            # PRE-FILTERING: Determine which videos are new vs already downloaded
            # ========================================================================
            # Why? Provide clear user feedback on what will actually be downloaded
            # Before: "Found 20 videos, Processing 20 videos" (confusing)
            # After: "Found 20 videos, 6 new to download, 14 already exist" (clear)
            # ========================================================================

            logger.info(f"Checking which videos are new...")
            new_videos = []
            existing_videos = []
            taken_over = []  # Downloaded last, when it is known what else the channel keeps

            for video_info in videos:
                # Skipped here and not in get_recent_videos, where a shorter list
                # would look like a broken listing and trigger the fallbacks
                if video_info.get('live_status') in self.UNFINISHED_LIVE_STATUSES:
                    logger.info(f"Skipping {video_info['title']} ({video_info['id']}): {video_info['live_status']}")
                    continue

                should_download, existing_download = self.should_download_video(video_info['id'], channel, db)

                if should_download:
                    is_taken_over = existing_download and existing_download.channel_id != channel.id
                    (taken_over if is_taken_over else new_videos).append(video_info)
                else:
                    existing_videos.append(video_info)
            new_videos += taken_over

            # Log clear summary of what will happen
            if new_videos:
                logger.info(f"✓ Found {len(new_videos)} new video(s) to download ({len(existing_videos)} already exist)")
            else:
                logger.info(f"✓ All {len(existing_videos)} videos already downloaded, nothing new to download")
                history.status = 'completed'
                history.videos_skipped = len(existing_videos)
                history.completed_at = utc_now()
                channel.last_check = utc_now()
                db.commit()
                return True, 0, None

            # Process each NEW video sequentially
            downloaded_count = 0
            skipped_count = len(existing_videos)  # Already counted existing videos

            # Videos we had before come last, so they never delay a new one
            redownload_ids = {row.video_id for row in db.query(Download.video_id).filter(
                Download.video_id.in_([video['id'] for video in new_videos]),
                (Download.status == 'completed') | Download.completed_at.isnot(None) | Download.deleted_at.isnot(None)
            ).all()}
            new_videos.sort(key=lambda video: video['id'] in redownload_ids)
            redownload_count = 0

            logger.info(f"Processing {len(new_videos)} new video(s) for download")

            # Download only NEW videos (already filtered above)
            for idx, video_info in enumerate(new_videos, 1):
                video_title_short = video_info['title'][:50] + '...' if len(video_info['title']) > 50 else video_info['title']

                # Videos downloaded earlier in this run may have filled the channel
                existing_download = db.query(Download).filter(
                    Download.video_id == video_info['id'], Download.channel_id == channel.id
                ).first()
                if existing_download and self._cleanup_could_delete(existing_download, channel, db):
                    skipped_count += 1
                    logger.info(f"  ⏭️  Video {idx}/{len(new_videos)}: SKIPPED (beyond the channel limit) - {video_title_short}")
                    continue

                if video_info['id'] in redownload_ids:
                    remaining = len(new_videos) - idx + 1  # Only videos we had before are left
                    if redownload_count >= self.MAX_REDOWNLOADS_PER_RUN:
                        logger.info(f"Leaving {remaining} deleted video(s) of '{channel.name}' for the next run")
                        skipped_count += remaining
                        break
                    if not self._has_space_to_redownload(existing_download):
                        logger.warning(
                            f"Not downloading {remaining} deleted video(s) of '{channel.name}' again: "
                            f"the media volume is short of space"
                        )
                        skipped_count += remaining
                        break
                    redownload_count += 1

                # Download the video (with within-run retry for transient errors)
                logger.info(f"  ⬇️  Video {idx}/{len(new_videos)}: DOWNLOADING - {video_title_short}")
                download_success, download_error = self.download_video_with_retry(video_info, channel, db)

                if download_success:
                    downloaded_count += 1
                    logger.info(f"  ✅ Video {idx}/{len(new_videos)}: SUCCESS - {video_title_short}")
                elif download_error == self.HANDLED_ELSEWHERE:
                    skipped_count += 1
                else:
                    # Log error but continue with remaining videos
                    logger.warning(f"  ❌ Video {idx}/{len(new_videos)}: FAILED - {video_title_short}: {download_error}")
            
            # Update history and channel
            history.videos_downloaded = downloaded_count
            history.videos_skipped = skipped_count
            history.status = 'completed'
            history.completed_at = utc_now()

            channel.last_check = utc_now()

            db.commit()

            logger.info(f"Channel '{channel.name}' complete: {downloaded_count} downloaded, {skipped_count} skipped, {len(videos)} total")

            return True, downloaded_count, None
            
        except asyncio.CancelledError:
            history.videos_downloaded = downloaded_count
            history.videos_skipped = skipped_count
            history.status = 'failed'
            history.error_message = INTERRUPTED_ERROR
            history.completed_at = utc_now()
            db.commit()
            raise

        except Exception as e:
            # The session is shared by the whole run. Without the rollback, a database
            # error here would also fail every channel after this one.
            db.rollback()
            error_msg = str(e)
            logger.error(f"Unexpected error processing channel {channel.name}: {error_msg}")
            
            history.status = 'failed'
            history.error_message = error_msg[:500]
            history.completed_at = utc_now()
            channel.last_check = utc_now()
            db.commit()
            
            return False, 0, error_msg
        finally:
            self._running_threads.discard(threading.get_ident())
    
    def _make_filesystem_safe(self, name: str, max_length: int = 100) -> str:
        """
        Convert text to filesystem-safe name, preserving spaces.
        
        Args:
            name: Original text
            max_length: Maximum length for the safe name
            
        Returns:
            str: Filesystem-safe name
        """
        import unicodedata
        import re
        
        # Normalize unicode characters
        name = unicodedata.normalize('NFKD', name)
        
        # Replace problematic filesystem characters but preserve spaces
        name = re.sub(r'[<>:"/\\|?*]', '', name)  # Remove problematic chars
        name = re.sub(r'\.+$', '', name)  # Remove trailing dots
        name = re.sub(r'\s+', ' ', name)  # Collapse multiple spaces to single space
        name = name.strip()  # Remove leading/trailing whitespace
        
        # Truncate if too long
        if len(name) > max_length:
            name = name[:max_length].strip()
        
        return name


# Global instance
video_download_service = VideoDownloadService()