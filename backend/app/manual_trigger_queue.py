"""Stored copy of the manual download clicks that wait for their turn.

The clicks are processed by background_downloads, which keeps them in memory.
This copy in the ApplicationSettings table exists so that a restart does not
lose them: a click is removed when its download starts, not before.

Queue Entry Format:
    {
        "channel_id": 123,
        "user": "manual",
        "timestamp": "2025-10-04T10:30:00Z"
    }

All functions run on the event loop without awaiting, so their
read-modify-write of the JSON value cannot interleave.
"""

import json
import logging
from typing import List, Dict, Optional
from sqlalchemy.orm import Session

from app.models import ApplicationSettings
from app.time_utils import utc_now

logger = logging.getLogger(__name__)

QUEUE_KEY = "manual_trigger_queue"


def _parse(value: Optional[str]) -> List[Dict]:
    """Return the usable entries of the stored JSON; anything else is ignored."""
    try:
        queue = json.loads(value or "[]")
    except ValueError:
        logger.warning("Invalid queue JSON, treating the queue as empty")
        return []
    if not isinstance(queue, list):
        return []
    # SQLite cannot look up an id beyond 64 bits
    return [
        entry for entry in queue
        if isinstance(entry, dict) and type(entry.get("channel_id")) is int and 0 < entry["channel_id"] < 2**63
    ]


def add_to_queue(db: Session, channel_id: int) -> int:
    """
    Add a manual trigger request to the queue, unless the channel is in it already.

    Args:
        db: Database session
        channel_id: Channel ID to queue for download

    Returns:
        int: Queue position (1-based index)

    Example:
        >>> position = add_to_queue(db, 123)
        >>> logger.info(f"Request queued at position {position}")
    """
    try:
        # Get existing queue or create empty one
        queue_setting = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == QUEUE_KEY
        ).first()

        queue = _parse(queue_setting.value if queue_setting else None)

        queued_ids = [entry["channel_id"] for entry in queue]
        if channel_id in queued_ids:
            return queued_ids.index(channel_id) + 1

        # Add new entry to queue
        new_entry = {
            "channel_id": channel_id,
            "user": "manual",
            "timestamp": utc_now().isoformat()
        }
        queue.append(new_entry)

        # Save back to database
        if queue_setting:
            queue_setting.value = json.dumps(queue)
            queue_setting.updated_at = utc_now()
        else:
            queue_setting = ApplicationSettings(
                key=QUEUE_KEY,
                value=json.dumps(queue),
                description="Queue for manual download triggers during scheduler runs",
                created_at=utc_now(),
                updated_at=utc_now()
            )
            db.add(queue_setting)

        db.commit()

        position = len(queue)
        logger.info(f"Added channel {channel_id} to manual trigger queue at position {position}")
        return position

    except Exception as e:
        logger.error(f"Failed to add channel {channel_id} to queue: {e}")
        db.rollback()
        raise


def get_queue(db: Session) -> List[Dict]:
    """
    Get the current manual trigger queue.

    Args:
        db: Database session

    Returns:
        List of queue entries (may be empty)

    Example:
        >>> queue = get_queue(db)
        >>> logger.info(f"Queue has {len(queue)} pending requests")
    """
    try:
        queue_setting = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == QUEUE_KEY
        ).first()

        return _parse(queue_setting.value if queue_setting else None)

    except Exception as e:
        logger.error(f"Failed to get queue: {e}")
        return []


def remove_from_queue(db: Session, channel_id: int):
    """
    Remove a channel's request from the queue.

    A failure is only logged: the worst case is one more download run of this
    channel after a restart, which is no reason to give up the current one.

    Args:
        db: Database session
        channel_id: Channel whose download is starting
    """
    try:
        queue_setting = db.query(ApplicationSettings).filter(
            ApplicationSettings.key == QUEUE_KEY
        ).first()
        if queue_setting:
            remaining = [entry for entry in _parse(queue_setting.value) if entry["channel_id"] != channel_id]
            queue_setting.value = json.dumps(remaining)
            queue_setting.updated_at = utc_now()
            db.commit()

    except Exception as e:
        logger.error(f"Failed to remove channel {channel_id} from queue: {e}")
        db.rollback()
