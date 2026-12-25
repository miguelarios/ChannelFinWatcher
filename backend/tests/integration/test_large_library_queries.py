"""The global history and the dashboard must not read or sort whole tables.

downloads and download_history rows are never purged, so these endpoints would
get slower for as long as the app runs. The tests check SQLite's query plan
instead of wall-clock time, which is unreliable on small test data.
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event

from app.models import Channel, Download, DownloadHistory

BASE_TIME = datetime(2026, 1, 1)


@pytest.fixture
def library(db_session):
    """Three channels (the last one never ran) with ties in both timestamps."""
    channels = [
        Channel(url=f"https://www.youtube.com/@c{i}", channel_id=f"UC{i}", name=f"C{i}")
        for i in range(3)
    ]
    db_session.add_all(channels)
    db_session.commit()
    statuses = ["completed", "failed", "pending", "downloading"]
    for i in range(24):
        db_session.add(Download(
            channel_id=channels[i % 2].id, video_id=f"v{i}", title=f"T{i}",
            status=statuses[i % 4], created_at=BASE_TIME + timedelta(hours=i // 3),
        ))
    # Inserted out of order: the newest run is not the row with the highest id
    for channel in channels[:2]:
        for hours, status in ((5, "failed"), (9, "failed"), (9, "completed"), (2, "failed")):
            db_session.add(DownloadHistory(
                channel_id=channel.id, run_date=BASE_TIME + timedelta(hours=hours), status=status,
            ))
    db_session.commit()
    return channels


@pytest.fixture
def query_plans(db_engine):
    """Record (sql, query plan) for each SELECT the endpoint runs."""
    recorded = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            plan = conn.connection.cursor().execute("EXPLAIN QUERY PLAN " + statement, parameters)
            recorded.append((statement, [row[3] for row in plan.fetchall()]))

    event.listen(db_engine, "before_cursor_execute", record)
    yield recorded
    event.remove(db_engine, "before_cursor_execute", record)


@pytest.mark.parametrize("filters", ["", "&status=completed", "&channel_id=1", "&channel_id=1&status=failed"])
def test_history_is_read_in_order_without_sorting(test_client, library, query_plans, filters):
    assert test_client.get(f"/api/v1/downloads?limit=5{filters}").status_code == 200

    selects = [(sql, plan) for sql, plan in query_plans if "FROM downloads" in sql]
    assert len(selects) == 2  # count and page
    for sql, plan in selects:
        assert not any("TEMP B-TREE" in step for step in plan), (sql, plan)


def test_ids_follow_created_at_for_rows_added_in_one_commit(db_session, library):
    """The history orders by id, so a bulk insert (reindex) must assign ids in time order."""
    db_session.query(Download).delete()
    for i in range(1500):  # more than one insert batch
        db_session.add(Download(channel_id=library[0].id, video_id=f"bulk{i}", title="T"))
    db_session.commit()

    rows = db_session.query(Download.created_at, Download.video_id).order_by(Download.id).all()
    assert [r.video_id for r in rows] == [f"bulk{i}" for i in range(1500)]
    assert [r.created_at for r in rows] == sorted(r.created_at for r in rows)


def test_dashboard_reads_only_the_latest_run_of_each_channel(test_client, library, query_plans):
    assert test_client.get("/api/v1/dashboard").status_code == 200

    history = [(sql, plan) for sql, plan in query_plans if "download_history" in sql]
    assert history
    for sql, plan in history:
        assert not any(step.startswith("SCAN download_history") for step in plan), (sql, plan)
        assert any("idx_history_channel_date (channel_id=?" in step for step in plan), (sql, plan)


def test_dashboard_latest_run_ignores_insert_order_and_breaks_ties_by_id(test_client, library):
    channels = {c["name"]: c for c in test_client.get("/api/v1/dashboard").json()["channels"]}

    for name in ("C0", "C1"):
        assert channels[name]["last_run_status"] == "completed"
        assert channels[name]["last_run_date"] == "2026-01-01T09:00:00"
    assert channels["C2"]["last_run_status"] is None


@pytest.mark.parametrize("channel", [None, 0, 1, 2])
@pytest.mark.parametrize("status", [None, "completed", "failed", "pending", "downloading"])
def test_paging_returns_every_row_once_newest_first(test_client, db_session, library, channel, status):
    params = {"limit": 5}
    expected = db_session.query(Download).all()
    if channel is not None:
        params["channel_id"] = library[channel].id
        expected = [d for d in expected if d.channel_id == library[channel].id]
    if status is not None:
        params["status"] = status
        expected = [d for d in expected if d.status == status]
    expected_ids = [d.id for d in sorted(expected, key=lambda d: (d.created_at, d.id), reverse=True)]

    ids = []
    for offset in range(0, len(expected_ids) + 5, 5):
        body = test_client.get("/api/v1/downloads", params={**params, "offset": offset}).json()
        assert body["total"] == len(expected_ids)
        ids += [d["id"] for d in body["downloads"]]
    assert ids == expected_ids

