"""Dashboard statistics over local, project-scoped history."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from mz_relay.dashboard import dashboard_stats
from mz_relay.errors import RelayError
from mz_relay.ids import new_id
from mz_relay.paths import Paths

NOW = 2_000_001_700


def record(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return dict(value)


def rows(value: object) -> list[dict[str, object]]:
    assert isinstance(value, list)
    return list(map(record, value))


@pytest.fixture
def history(tmp_path: Path) -> Paths:
    paths = Paths(tmp_path, tmp_path, tmp_path, tmp_path)
    (tmp_path / "ext").mkdir()
    usage = """CREATE TABLE dashboard_usage(bucket INTEGER, agent TEXT, model TEXT,
       input_tokens TEXT, output_tokens TEXT, context_tokens INTEGER,
       context_capacity INTEGER, context_at REAL);"""
    with closing(sqlite3.connect(paths.db)) as db, db:
        db.executescript(
            """CREATE TABLE messages(source TEXT, id TEXT, recipient TEXT, status TEXT,
               created_at REAL, updated_at REAL);
               CREATE TABLE dashboard_events(seq INTEGER PRIMARY KEY, at REAL, kind TEXT,
               source TEXT, id TEXT, recipient TEXT, status TEXT, agent TEXT, online INTEGER);
               CREATE TABLE human_decisions(id INTEGER PRIMARY KEY, project TEXT, request TEXT,
               status TEXT, created_at REAL, answered_at REAL);"""
            + usage
        )
        db.executemany(
            "INSERT INTO messages VALUES ('operator', ?, ?, ?, ?, ?)",
            [
                ("sample-01", "mzr-alpha", "acked", NOW - 400, NOW - 100),
                ("sample-02", "mzr-beta", "acked", NOW - 300, NOW - 200),
            ],
        )
        db.executemany(
            "INSERT INTO dashboard_events VALUES "
            "(NULL, ?, 'message', 'operator', ?, ?, ?, NULL, NULL)",
            [
                (NOW - 400, "sample-01", "mzr-alpha", "held"),
                (NOW - 390, "sample-01", "mzr-alpha", "queued"),
                (NOW - 350, "sample-01", "mzr-alpha", "delivered"),
                (NOW - 100, "sample-01", "mzr-alpha", "acked"),
                (NOW - 200, "sample-02", "mzr-beta", "acked"),
            ],
        )
        db.executemany(
            "INSERT INTO dashboard_events VALUES "
            "(NULL, ?, 'presence', NULL, NULL, NULL, NULL, ?, ?)",
            [
                (NOW - 86_500, "mzr-alpha", 1),
                (NOW - 600, "mzr-alpha", None),
                (NOW - 300, "mzr-alpha", 0),
                (NOW - 100, "mzr-alpha", 1),
                (NOW - 250, "static-agent", 1),
            ],
        )
        hour = NOW // 3600 * 3600
        db.execute(
            "INSERT INTO dashboard_usage VALUES (?, 'static-agent', '', 3, 8, NULL, NULL, NULL)",
            (hour,),
        )
        db.execute(
            "INSERT INTO human_decisions VALUES (1, 'alpha', ?, 'pending', ?, NULL)",
            ('{"ticket":"alpha-1","question":"private request"}', NOW - 10),
        )
    with closing(sqlite3.connect(tmp_path / "ext" / "board.db")) as db, db:
        db.executescript(
            """CREATE TABLE projects(name TEXT PRIMARY KEY, title TEXT, archived INTEGER);
               CREATE TABLE tasks(id TEXT PRIMARY KEY, project TEXT, state TEXT, archived INTEGER,
                                  created_at REAL, updated_at REAL);
               CREATE TABLE task_events(id INTEGER PRIMARY KEY, task TEXT, at REAL, kind TEXT);
               CREATE TABLE managed_workers(worker_id TEXT PRIMARY KEY, project TEXT);
               CREATE TABLE managed_dispatch_outbox(message_id TEXT PRIMARY KEY, principal TEXT,
                    worker_id TEXT, project TEXT);
               CREATE TABLE managed_attempts(attempt_id TEXT PRIMARY KEY, worker_id TEXT);
               CREATE TABLE managed_launch_jobs(attempt_id TEXT PRIMARY KEY, job_id TEXT, job TEXT);
               CREATE TABLE managed_schedules(schedule_id TEXT PRIMARY KEY, project TEXT);
               CREATE TABLE managed_schedule_runs(run_id TEXT PRIMARY KEY, schedule_id TEXT,
                    generation INTEGER, state TEXT, created_at REAL, updated_at REAL);
               CREATE TABLE managed_schedule_tickets(run_id TEXT, generation INTEGER,
                    ticket_id TEXT);"""
            + usage
        )
        db.executescript(
            """INSERT INTO projects VALUES ('alpha', 'Alpha', 0), ('beta', 'Beta', 0);
               INSERT INTO managed_workers VALUES ('mzr-alpha', 'alpha'), ('mzr-beta', 'beta');
               INSERT INTO managed_dispatch_outbox VALUES
                    ('sample-01', 'operator', 'mzr-alpha', 'alpha'),
                    ('sample-02', 'operator', 'mzr-beta', 'beta');
               INSERT INTO managed_attempts VALUES ('attempt-01', 'mzr-alpha');
               INSERT INTO managed_schedules VALUES ('schedule-01', 'alpha');
               INSERT INTO managed_schedule_tickets VALUES ('run-01', 1, 'alpha-1');"""
        )
        db.execute(
            "INSERT INTO tasks VALUES ('alpha-1', 'alpha', 'done', 1, ?, ?)",
            (NOW - 500, NOW - 40),
        )
        db.execute(
            "INSERT INTO tasks VALUES ('beta-1', 'beta', 'open', 0, ?, ?)",
            (NOW - 90_000, NOW - 90_000),
        )
        db.executemany(
            "INSERT INTO task_events VALUES (NULL, 'alpha-1', ?, ?)",
            [
                (NOW - 500, "posted"),
                (NOW - 300, "claimed"),
                (NOW - 250, "reassigned"),
                (NOW - 200, "to_review"),
                (NOW - 80, "approve"),
                (NOW - 40, "archived"),
            ],
        )
        db.execute(
            "INSERT INTO managed_launch_jobs VALUES ('attempt-01', ?, 'succeeded')",
            (new_id((NOW - 500) * 1000),),
        )
        db.execute(
            "INSERT INTO managed_schedule_runs VALUES "
            "('run-01', 'schedule-01', 1, 'succeeded', ?, ?)",
            (NOW - 490, NOW - 80),
        )
        db.execute(
            "INSERT INTO dashboard_usage VALUES (?, 'mzr-alpha', 'model-a', 40, 12, 80, 100, ?)",
            (hour, NOW - 20),
        )
    return paths


def test_selected_project_joins_only_durable_associations(history: Paths) -> None:
    data = dashboard_stats(history, NOW, 24, "alpha")
    tickets, relay, agents = (record(data[k]) for k in ("tickets", "relay", "agents"))
    assert data["projects"] == [{"id": "alpha", "title": "Alpha"}, {"id": "beta", "title": "Beta"}]
    assert tickets["stages"] == [
        {"key": "archived", "count": 1, "project": "alpha", "ticket": "alpha-1"}
    ]
    final_ticket_bucket = rows(tickets["throughput"])[-1]
    assert final_ticket_bucket["done"] == 1
    assert final_ticket_bucket["ticket"] == "alpha-1"
    assert {row["key"]: row["median_s"] for row in rows(tickets["time_in_stage"])} == {
        "open": 200,
        "review": 120,
    }
    assert relay["delivery"] == {"count": 1, "median_s": 40, "p95_s": 40}
    assert relay["ack"] == {"count": 1, "median_s": 250, "p95_s": 250}
    final_relay_bucket = rows(relay["activity"])[-1]
    assert final_relay_bucket["sent"] == 1
    assert final_relay_bucket["id"] == "sample-01"
    assert agents["presence"] == [
        {"agent": "mzr-alpha", "project": "alpha", "online_s": 85_900, "observed_s": 86_100}
    ]
    assert agents["jobs"] == [{"key": "succeeded", "count": 1, "agent": "mzr-alpha"}]
    usage = rows(data["usage"])[0]
    assert usage["input_tokens"] == "40"
    assert rows(usage["agents"])[0]["context_tokens"] == "80"
    assert rows(data["schedules"])[0]["ticket"] == "alpha-1"
    assert rows(data["decisions"])[0]["key"] == "pending"
    assert "private request" not in str(data)


def test_all_projects_keep_unscoped_history_and_unknown_latency(history: Paths) -> None:
    data = dashboard_stats(history, NOW, 168, None)
    tickets, relay, agents = (record(data[k]) for k in ("tickets", "relay", "agents"))
    assert data["project"] is None
    activity = rows(relay["activity"])
    assert [sum(int(str(row[k])) for row in activity) for k in ("sent", "delivered", "acked")] == [
        2,
        1,
        2,
    ]
    assert record(relay["delivery"])["count"] == 1
    assert record(relay["ack"])["count"] == 1
    assert rows(relay["outcomes"])[0]["count"] == 2
    assert {row["model"] for row in rows(data["usage"])} == {"model-a", None}
    assert {row["agent"] for row in rows(agents["presence"])} == {"mzr-alpha", "static-agent"}
    assert sum(int(str(row["opened"])) for row in rows(tickets["throughput"])) == 2


def test_empty_relay_and_disallowed_selectors(tmp_path: Path) -> None:
    paths = Paths(tmp_path, tmp_path, tmp_path, tmp_path)
    data = dashboard_stats(paths, NOW, 720, None)
    assert data["links"] == {"board": False}
    assert record(data["relay"])["delivery"] == {"count": 0, "median_s": None, "p95_s": None}
    assert data["usage"] == []
    assert not paths.db.exists()
    with pytest.raises(RelayError, match="range"):
        dashboard_stats(paths, NOW, 12, None)
    with pytest.raises(RelayError, match="project"):
        dashboard_stats(paths, NOW, 24, "../other")


def test_message_requeue_does_not_invent_a_latency_when_history_starts_late(history: Paths) -> None:
    with closing(sqlite3.connect(history.db)) as db, db:
        db.execute("DELETE FROM dashboard_events WHERE status='held'")
    relay = record(dashboard_stats(history, NOW, 24, "alpha")["relay"])
    assert relay["observed_from"] == NOW - 390
    assert record(relay["delivery"])["count"] == 0
    assert record(relay["ack"])["count"] == 1


def test_model_totals_keep_exact_large_counters_and_exclude_partial_hours(history: Paths) -> None:
    hour = NOW // 3600 * 3600
    partial = (NOW - 86_400) // 3600 * 3600
    huge = 2**65 + 123
    with closing(sqlite3.connect(history.db)) as db, db:
        db.execute("UPDATE dashboard_usage SET input_tokens=?", (str(huge),))
        db.executemany(
            "INSERT INTO dashboard_usage VALUES (?, 'static-agent', '', ?, 0, NULL, NULL, NULL)",
            [(hour - 3600, str(huge)), (partial, "9000")],
        )
    data = dashboard_stats(history, NOW, 24, None)
    unknown = next(model for model in rows(data["usage"]) if model["model"] is None)
    assert unknown["input_tokens"] == str(2 * huge)
    assert data["usage_from"] == partial + 3600


def test_rejection_keeps_known_review_time(history: Paths) -> None:
    with closing(sqlite3.connect(history.state_dir / "ext" / "board.db")) as db, db:
        db.execute("UPDATE task_events SET kind='reject' WHERE kind='approve'")

    tickets = record(dashboard_stats(history, NOW, 24, "alpha")["tickets"])
    durations = {row["key"]: row["median_s"] for row in rows(tickets["time_in_stage"])}
    assert durations["review"] == 120


def test_context_only_is_unavailable_but_lifetime_usage_is_visible(history: Paths) -> None:
    with closing(sqlite3.connect(history.db)) as db, db:
        db.execute("UPDATE dashboard_usage SET input_tokens='0',output_tokens='0'")
        db.execute(
            "CREATE TABLE static_session_usage("
            "agent TEXT,input_tokens INTEGER,output_tokens INTEGER)"
        )
        db.execute("INSERT INTO static_session_usage VALUES ('static-agent',45,0)")
    with closing(sqlite3.connect(history.state_dir / "ext" / "board.db")) as db, db:
        db.execute("UPDATE dashboard_usage SET input_tokens='0',output_tokens='0'")
        db.execute("""CREATE TABLE managed_session_usage(worker_id TEXT,input_tokens INTEGER,
            output_tokens INTEGER,input_incomplete INTEGER,output_incomplete INTEGER)""")
        db.execute("INSERT INTO managed_session_usage VALUES ('mzr-alpha',70,12,0,1)")

    data = dashboard_stats(history, NOW, 24, None)
    model = next(row for row in rows(data["usage"]) if row["model"] == "model-a")
    assert model["input_tokens"] is None
    assert model["output_tokens"] is None
    (agent,) = rows(model["agents"])
    assert agent["context_tokens"] == "80"
    assert agent["input_tokens"] is None
    assert rows(data["lifetime_usage"]) == [
        {"agent": "mzr-alpha", "input_tokens": "70", "output_tokens": None},
        {"agent": "static-agent", "input_tokens": "45", "output_tokens": "0"},
    ]
    scoped = dashboard_stats(history, NOW, 168, "alpha")
    assert rows(scoped["lifetime_usage"]) == [
        {"agent": "mzr-alpha", "input_tokens": "70", "output_tokens": None}
    ]
