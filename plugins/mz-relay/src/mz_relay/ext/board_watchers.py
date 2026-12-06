"""Durable ticket subscriptions and reference-only notices."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping
from typing import TypedDict

from mz_relay.ext import board_data as data
from mz_relay.extensions import ExtensionError, HumanCall, ToolCall
from mz_relay.managed.team_data import pool_allows_work, project_peers, worker_record
from mz_relay.message_wake import BOARD_WAKE_PAGE_SIZE, BoardWakeCursor, BoardWakePage
from mz_relay.roster import MANAGED_PREFIX, NAME_RE, AgentSpec

log = logging.getLogger(__name__)

WAKE_PREFIX = "watcher-notice:"
WAKE_PRIORITY = data.PRIORITY_MIN - 1
MAX_NOTICE_ID = 2**63 - 1

_SCHEMA = (
    """CREATE TABLE board_watchers(
        ticket_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        watcher TEXT NOT NULL,
        PRIMARY KEY(ticket_id, watcher))""",
    """CREATE TABLE board_watcher_notices(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id TEXT NOT NULL, watcher TEXT NOT NULL,
        FOREIGN KEY(ticket_id, watcher) REFERENCES board_watchers(ticket_id, watcher)
            ON DELETE CASCADE)""",
    "CREATE INDEX board_watcher_pending ON board_watcher_notices(watcher, id)",
    "CREATE TABLE board_watcher_dirty(ticket_id TEXT PRIMARY KEY)",
    """CREATE TRIGGER board_watcher_event AFTER INSERT ON task_events
    WHEN EXISTS(SELECT 1 FROM board_watchers WHERE ticket_id=NEW.task) BEGIN
        INSERT INTO board_watcher_dirty VALUES(NEW.task) ON CONFLICT DO NOTHING;
    END""",
    """CREATE TRIGGER board_watcher_update
        AFTER UPDATE OF version, state, assignee, attempt_id, designated_worker, archived ON tasks
        WHEN (OLD.version IS NOT NEW.version OR OLD.state IS NOT NEW.state
            OR OLD.assignee IS NOT NEW.assignee OR OLD.attempt_id IS NOT NEW.attempt_id
            OR OLD.designated_worker IS NOT NEW.designated_worker
            OR OLD.archived IS NOT NEW.archived)
            AND EXISTS(SELECT 1 FROM board_watchers WHERE ticket_id=NEW.id)
    BEGIN
        INSERT INTO board_watcher_dirty VALUES(NEW.id) ON CONFLICT DO NOTHING;
    END""",
)

_VISIBLE = """SELECT n.id, n.ticket_id, t.project
    FROM board_watcher_notices n JOIN tasks t ON t.id = n.ticket_id
    JOIN projects p ON p.name = t.project
    WHERE n.watcher = ? AND p.zone = ? AND (? IS NULL OR t.project = ?)"""


class WatchNotice(TypedDict):
    id: int
    ticket_id: str
    project: str


def migrate(db: sqlite3.Connection) -> None:
    for statement in _SCHEMA:
        db.execute(statement)


def flush(db: sqlite3.Connection) -> None:
    # The Board transaction helper also serves managed tables during bootstrap.
    installed = db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='board_watcher_dirty'"
    ).fetchone()
    if installed is None:
        return
    if db.execute("SELECT 1 FROM board_watcher_dirty LIMIT 1").fetchone() is None:
        return
    db.execute("""INSERT INTO board_watcher_notices(ticket_id, watcher)
        SELECT w.ticket_id, w.watcher FROM board_watcher_dirty d
        JOIN board_watchers w ON w.ticket_id = d.ticket_id
        ORDER BY w.ticket_id, w.watcher""")
    db.execute("DELETE FROM board_watcher_dirty")


def membership(db: sqlite3.Connection, ticket: str) -> list[str]:
    return [
        name
        for (name,) in db.execute(
            "SELECT watcher FROM board_watchers WHERE ticket_id=? ORDER BY watcher", (ticket,)
        )
    ]


def eligible(
    db: sqlite3.Connection, task: sqlite3.Row, agents: Mapping[str, AgentSpec]
) -> list[str]:
    project: str = task["project"]
    zone = data.project_zone(db, project)
    candidates = {name for name, spec in agents.items() if spec.zone == zone}
    if data.managed_schema(db):
        candidates.update(
            worker.worker_id
            for worker in project_peers(db, project)
            if pool_allows_work(db, worker.worker_id)
        )
    return sorted(candidates)


def change(call: ToolCall | HumanCall) -> dict[str, object]:
    args = data.board_args(call.args, {"id", "watcher", "watching"})
    ticket, watcher = args.text("id"), args.text("watcher")
    if not NAME_RE.fullmatch(watcher) or "watching" not in call.args:
        raise ExtensionError("invalid_args", "a valid watcher and watching flag are required")
    watching = args.flag("watching")
    db = call.db
    with data.transaction(db):
        if isinstance(call, ToolCall):
            task = data.task_for(call, ticket, "write")
            data.require_managed(call, task["project"], None, write=True)
        else:
            task = data.any_task(db, ticket)
        if watching:
            if watcher not in eligible(db, task, call.static_agents or {}):
                raise data.not_found("eligible watcher")
            changed = db.execute(
                "INSERT OR IGNORE INTO board_watchers(ticket_id, watcher) VALUES (?,?)",
                (ticket, watcher),
            ).rowcount
        else:
            changed = db.execute(
                "DELETE FROM board_watchers WHERE ticket_id=? AND watcher=?", (ticket, watcher)
            ).rowcount
        watchers = membership(db, ticket)
    if changed:
        log.info("ticket %s watcher %s %s", ticket, watcher, "added" if watching else "removed")
    return {
        "text": json.dumps({"watchers": watchers}),
        "watchers": watchers,
        "changed": bool(changed),
    }


def notices(call: ToolCall) -> dict[str, object]:
    data.board_args(call.args, set())
    project = call.managed.project if call.managed is not None else None
    if project is not None:
        data.require_managed(call, project, None)
    rows: list[WatchNotice] = [
        {"id": notice_id, "ticket_id": ticket, "project": slug}
        for notice_id, ticket, slug in call.db.execute(
            f"{_VISIBLE} ORDER BY n.id LIMIT ?",
            (call.caller.name, call.caller.zone, project, project, BOARD_WAKE_PAGE_SIZE),
        )
    ]
    return {"text": json.dumps({"notices": rows}), "notices": rows}


def acknowledge(call: ToolCall) -> dict[str, object]:
    args = data.board_args(call.args, {"notice_id"})
    notice_id = args.integer("notice_id", 0, 1, MAX_NOTICE_ID)
    project = call.managed.project if call.managed is not None else None
    db = call.db
    with data.transaction(db):
        if project is not None:
            data.require_managed(call, project, None)
        found = db.execute(
            f"{_VISIBLE} AND n.id=?",
            (call.caller.name, call.caller.zone, project, project, notice_id),
        ).fetchone()
        if found is not None:
            db.execute("DELETE FROM board_watcher_notices WHERE id=?", (notice_id,))
    result = {"acknowledged": found is not None}
    return {"text": json.dumps(result), **result}


def _managed_project(db: sqlite3.Connection, watcher: str) -> str:
    member = worker_record(db, watcher) if data.managed_schema(db) else None
    if member is None or member.spec is None or not pool_allows_work(db, watcher):
        return ""
    return member.project


def wake_page(
    db: sqlite3.Connection,
    worker: AgentSpec,
    after: BoardWakeCursor | None,
    *,
    planner_project: str = "",
) -> BoardWakePage:
    number = after[2] if after is not None and after[0] == WAKE_PRIORITY else 0
    project = _managed_project(db, worker.name) if worker.name.startswith(MANAGED_PREFIX) else None
    rows = db.execute(
        f"{_VISIBLE} AND t.project != ? AND n.id > ? ORDER BY n.id LIMIT ?",
        (worker.name, worker.zone, project, project, planner_project, number, BOARD_WAKE_PAGE_SIZE),
    ).fetchall()
    operations = tuple(f"{WAKE_PREFIX}{ticket}:{notice_id}" for notice_id, ticket, _ in rows)
    after = (WAKE_PRIORITY, "", rows[-1][0]) if len(rows) == BOARD_WAKE_PAGE_SIZE else None
    return BoardWakePage(operations, after)


def admits(db: sqlite3.Connection, worker: AgentSpec, operation: str) -> bool:
    if not operation.startswith(WAKE_PREFIX):
        return False
    ticket, separator, raw_id = operation.removeprefix(WAKE_PREFIX).partition(":")
    if not separator or len(raw_id) > 19 or not raw_id.isascii() or not raw_id.isdecimal():
        return False
    notice_id = int(raw_id)
    if not 1 <= notice_id <= MAX_NOTICE_ID:
        return False
    project = _managed_project(db, worker.name) if worker.name.startswith(MANAGED_PREFIX) else None
    row = db.execute(
        f"{_VISIBLE} AND n.id=? AND n.ticket_id=?",
        (worker.name, worker.zone, project, project, notice_id, ticket),
    ).fetchone()
    return row is not None
