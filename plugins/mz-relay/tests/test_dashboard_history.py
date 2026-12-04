"""Dashboard history survives reconnects without counting pre-collection usage."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from mz_relay.dashboard_history import (
    UsageObservation,
    initialize_usage,
    record_usage,
)
from mz_relay.roster import Harness
from mz_relay.store import EVENTS_KEPT, Registration, Store

DAY = 86_400
NOW = 2_000_000_000


def test_usage_deltas_survive_reopen_and_model_changes(tmp_path: Path) -> None:
    path = tmp_path / "usage.db"
    with closing(sqlite3.connect(path)) as db, db:
        initialize_usage(db)
        record_usage(db, UsageObservation("agent", "session", NOW, "first", 110, 40))
        record_usage(db, UsageObservation("agent", "session", NOW + 1, "first", 130, 45))
    with closing(sqlite3.connect(path)) as db, db:
        initialize_usage(db)
        record_usage(db, UsageObservation("agent", "session", NOW + 2, "second", 135, 47))
        record_usage(db, UsageObservation("agent", "session", NOW + 2, "second", 135, 47))
        record_usage(db, UsageObservation("agent", "session", NOW + 3, "second", 142, 50))
        record_usage(db, UsageObservation("agent", "other", NOW + 4, "second", 60, 20))
        assert db.execute(
            "SELECT model,input_tokens,output_tokens FROM dashboard_usage ORDER BY model"
        ).fetchall() == [("", "5", "2"), ("first", "20", "5"), ("second", "7", "3")]


def test_cumulative_counter_regression_does_not_recount_previous_usage(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "usage.db")) as db, db:
        initialize_usage(db)
        for offset, count in enumerate((10, 20, 15, 20, 25)):
            record_usage(db, UsageObservation("agent", "session", NOW + offset, "model", count, 0))
        assert db.execute("SELECT input_tokens FROM dashboard_usage").fetchall() == [("15",)]


def test_hourly_total_keeps_full_integer_precision_and_context_time(tmp_path: Path) -> None:
    largest = 2**63 - 1
    with closing(sqlite3.connect(tmp_path / "usage.db")) as db, db:
        initialize_usage(db)
        for session in ("first", "second"):
            record_usage(db, UsageObservation("agent", session, NOW, "model", 0, 0))
            record_usage(db, UsageObservation("agent", session, NOW + 1, "model", largest, 0, 20))
            record_usage(db, UsageObservation("agent", session, NOW + 2, "model", largest, 0, 20))
        assert db.execute("SELECT input_tokens,context_at FROM dashboard_usage").fetchall() == [
            (str(2 * largest), NOW + 1)
        ]


def test_usage_after_a_long_sampling_gap_starts_a_fresh_interval(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "usage.db")) as db, db:
        initialize_usage(db)
        record_usage(db, UsageObservation("agent", "session", NOW, "model", 10, 0))
        record_usage(db, UsageObservation("agent", "session", NOW + 1800, "model", 40, 0))
        record_usage(db, UsageObservation("agent", "session", NOW + 1801, "model", 43, 0))
        assert db.execute("SELECT input_tokens FROM dashboard_usage").fetchall() == [("3",)]


def test_restart_marks_the_unobserved_presence_interval(tmp_path: Path) -> None:
    path = tmp_path / "relay.db"
    with closing(Store(path)) as store:
        store.upsert_registration(
            Registration("token", "alice", Harness.CODEX, "mcp", None, None, 1, NOW, NOW, True)
        )
        store.upsert_registration(
            Registration("token2", "bob", Harness.CODEX, "mcp", None, None, 2, NOW, NOW, True)
        )
        store.set_online("token2", False, NOW + 5)
        store.maintain_dashboard(NOW + 30)
    with closing(Store(path)) as store, closing(sqlite3.connect(path)) as db:
        store.mark_all_offline(NOW + 90)
        assert db.execute(
            "SELECT at,online FROM dashboard_events WHERE agent='alice' ORDER BY at,seq"
        ).fetchall()[:3] == [(NOW, 1), (NOW + 30, None), (NOW + 90, 0)]
        assert db.execute(
            "SELECT at,online FROM dashboard_events WHERE agent='bob' ORDER BY at,seq"
        ).fetchall() == [(NOW, 1), (NOW + 5, 0), (NOW + 30, None), (NOW + 90, 0)]


def test_delivery_history_outlives_the_ui_event_buffer(tmp_path: Path) -> None:
    path = tmp_path / "relay.db"
    with closing(Store(path)), closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO events(at,kind,source,id,recipient,status) "
            "VALUES (?, 'message', 'alice', 'message', 'bob', 'delivered')",
            (NOW,),
        )
        db.executemany(
            "INSERT INTO events(at,kind) VALUES (?, 'ext')",
            [(NOW + 1,)] * EVENTS_KEPT,
        )
        assert db.execute("SELECT COUNT(*) FROM events WHERE kind='message'").fetchone() == (0,)
        assert db.execute("SELECT source,id,recipient,status FROM dashboard_events").fetchall() == [
            ("alice", "message", "bob", "delivered")
        ]


def test_pruning_keeps_last_presence_boundary_and_drops_old_delivery(tmp_path: Path) -> None:
    path = tmp_path / "relay.db"
    with closing(Store(path)) as store, closing(sqlite3.connect(path)) as db:
        with db:
            db.executemany(
                "INSERT INTO events(at,kind,agent,online) VALUES (?, 'presence', 'alice', ?)",
                [(NOW - 40 * DAY, 0), (NOW - 31 * DAY, 1), (NOW - 29 * DAY, 0)],
            )
            db.execute("INSERT INTO events(at,kind) VALUES (?, 'message')", (NOW - 31 * DAY,))

        store.maintain_dashboard(NOW)
        assert db.execute("SELECT kind,at,online FROM dashboard_events ORDER BY at").fetchall() == [
            ("presence", NOW - 31 * DAY, 1),
            ("presence", NOW - 29 * DAY, 0),
        ]
