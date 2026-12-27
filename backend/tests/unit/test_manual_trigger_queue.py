"""Unit tests for manual trigger queue (BE-007).

Tests the manual_trigger_queue module which stores the manual
download triggers that wait for their turn.

TEST-001: Manual trigger queue testing
"""

import json

from app.manual_trigger_queue import (
    add_to_queue,
    get_queue,
    remove_from_queue,
    QUEUE_KEY
)
from app.models import ApplicationSettings
from app.time_utils import utc_now


class TestAddToQueue:
    """Test suite for add_to_queue function."""

    def test_adds_entry_to_empty_queue(self, db_session):
        """Test adding entry to empty queue."""
        position = add_to_queue(db_session, 123)

        assert position == 1

        # Verify queue in database
        queue_setting = db_session.query(ApplicationSettings).filter(
            ApplicationSettings.key == QUEUE_KEY
        ).first()

        assert queue_setting is not None
        queue = json.loads(queue_setting.value)
        assert len(queue) == 1
        assert queue[0]["channel_id"] == 123
        assert queue[0]["user"] == "manual"

    def test_adds_entry_to_existing_queue(self, db_session):
        """Test adding entry to existing queue."""
        # Create initial queue
        initial_queue = [{"channel_id": 111, "user": "manual", "timestamp": utc_now().isoformat()}]
        queue_setting = ApplicationSettings(
            key=QUEUE_KEY,
            value=json.dumps(initial_queue),
            description="Queue",
            created_at=utc_now(),
            updated_at=utc_now()
        )
        db_session.add(queue_setting)
        db_session.commit()

        # Add new entry
        position = add_to_queue(db_session, 222)

        assert position == 2

        # Verify queue
        updated_setting = db_session.query(ApplicationSettings).filter(
            ApplicationSettings.key == QUEUE_KEY
        ).first()

        queue = json.loads(updated_setting.value)
        assert len(queue) == 2
        assert queue[1]["channel_id"] == 222


class TestGetQueue:
    """Test suite for get_queue function."""

    def test_returns_empty_list_when_no_queue(self, db_session):
        """Test returns empty list when queue doesn't exist."""
        queue = get_queue(db_session)

        assert queue == []

    def test_returns_queue_entries(self, db_session):
        """Test returns queue entries."""
        entries = [
            {"channel_id": 111, "user": "manual", "timestamp": utc_now().isoformat()},
            {"channel_id": 222, "user": "manual", "timestamp": utc_now().isoformat()}
        ]

        queue_setting = ApplicationSettings(
            key=QUEUE_KEY,
            value=json.dumps(entries),
            description="Queue",
            created_at=utc_now(),
            updated_at=utc_now()
        )
        db_session.add(queue_setting)
        db_session.commit()

        queue = get_queue(db_session)

        assert len(queue) == 2
        assert queue[0]["channel_id"] == 111
        assert queue[1]["channel_id"] == 222


class TestRemoveFromQueue:
    """Test suite for remove_from_queue function."""

    def test_removes_only_the_given_channel(self, db_session):
        """Test clicks on other channels stay, also ones made in the meantime."""
        for channel_id in (111, 222, 333, 111):
            add_to_queue(db_session, channel_id)
        assert [entry["channel_id"] for entry in get_queue(db_session)] == [111, 222, 333]

        remove_from_queue(db_session, 222)

        assert [entry["channel_id"] for entry in get_queue(db_session)] == [111, 333]

    def test_no_queue(self, db_session):
        """Test removing without a queue does nothing."""
        remove_from_queue(db_session, 1)

        assert get_queue(db_session) == []
