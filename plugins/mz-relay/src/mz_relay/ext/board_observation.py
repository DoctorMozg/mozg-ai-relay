"""Durable, ID-only Board observations for the planner reservation consumer."""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from hashlib import sha256
from typing import TypedDict

from mz_relay.message_wake import BOARD_WAKE_PAGE_SIZE, BoardWakeCursor, BoardWakePage
from mz_relay.roster import PlannerScope, Roster

log = logging.getLogger(__name__)

PAGE_SIZE = 100
PLANNER_WAKE_PREFIX = "planner-notice:"

_SCHEMA = (
    """CREATE TABLE board_observations(
        ticket_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
        version INTEGER NOT NULL,
        ready INTEGER NOT NULL,
        ready_generation INTEGER NOT NULL,
        received_by TEXT)""",
    "CREATE TABLE board_observation_dirty(ticket_id TEXT PRIMARY KEY)",
    "CREATE INDEX task_deps_reverse ON task_deps(depends_on, task)",
    """CREATE TRIGGER board_observation_post AFTER INSERT ON tasks BEGIN
        INSERT INTO board_observation_dirty VALUES(NEW.id) ON CONFLICT DO NOTHING;
    END""",
    """CREATE TRIGGER board_observation_change
        AFTER UPDATE OF version, state, assignee, attempt_id, designated_worker ON tasks
        WHEN OLD.version IS NOT NEW.version OR OLD.state IS NOT NEW.state
            OR OLD.assignee IS NOT NEW.assignee OR OLD.attempt_id IS NOT NEW.attempt_id
            OR OLD.designated_worker IS NOT NEW.designated_worker
    BEGIN
        INSERT INTO board_observation_dirty VALUES(NEW.id) ON CONFLICT DO NOTHING;
    END""",
    """CREATE TRIGGER board_observation_dependency_state AFTER UPDATE OF state ON tasks
        WHEN (OLD.state = 'done') != (NEW.state = 'done')
    BEGIN
        INSERT INTO board_observation_dirty SELECT task FROM task_deps WHERE depends_on = NEW.id
            ON CONFLICT DO NOTHING;
    END""",
    """CREATE TRIGGER board_observation_dependency_add AFTER INSERT ON task_deps BEGIN
        INSERT INTO board_observation_dirty VALUES(NEW.task) ON CONFLICT DO NOTHING;
    END""",
    """CREATE TRIGGER board_observation_dependency_remove AFTER DELETE ON task_deps BEGIN
        INSERT INTO board_observation_dirty VALUES(OLD.task) ON CONFLICT DO NOTHING;
    END""",
    """CREATE TRIGGER board_observation_project AFTER UPDATE OF archived ON projects
        WHEN OLD.archived IS NOT NEW.archived
    BEGIN
        INSERT INTO board_observation_dirty SELECT id FROM tasks WHERE project = NEW.name
            ON CONFLICT DO NOTHING;
    END""",
)


@dataclass(frozen=True)
class Observation:
    ticket_id: str
    version: int
    ready: bool
    ready_generation: int


class PlannerNotice(TypedDict):
    id: str
    project: str
    ticket_id: str
    version: int
    ready: bool
    ready_generation: int


def migrate(db: sqlite3.Connection) -> None:
    for statement in _SCHEMA:
        db.execute(statement)
    db.execute("INSERT INTO board_observation_dirty SELECT id FROM tasks")
    flush(db)


def migrate_receipts(db: sqlite3.Connection) -> None:
    if (
        db.execute(
            "SELECT 1 FROM pragma_table_info('board_observations') WHERE name = 'received_by'"
        ).fetchone()
        is None
    ):
        db.execute("ALTER TABLE board_observations ADD COLUMN received_by TEXT")


def flush(db: sqlite3.Connection) -> None:
    """Refresh once per Board transaction, after all changes to each ticket and its dependencies."""
    from mz_relay.ext.board_data import UNFINISHED_DEPENDENCIES

    # Managed records can also use the transaction helper while opening an older Board schema.
    installed = db.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'board_observation_dirty'"
    ).fetchone()
    if (
        installed is None
        or db.execute("SELECT 1 FROM board_observation_dirty LIMIT 1").fetchone() is None
    ):
        return
    db.execute(
        f"""WITH snapshot AS (
            SELECT t.id, t.version,
                (p.archived = 0 AND t.state = 'open' AND t.assignee IS NULL
                    AND t.attempt_id IS NULL AND t.designated_worker IS NULL
                    AND NOT EXISTS ({UNFINISHED_DEPENDENCIES} AND d.task = t.id)) AS ready
            FROM board_observation_dirty dirty JOIN tasks t ON t.id = dirty.ticket_id
            JOIN projects p ON p.name = t.project
        )
        INSERT INTO board_observations(ticket_id, version, ready, ready_generation)
            SELECT id, version, ready, ready FROM snapshot WHERE true
        ON CONFLICT(ticket_id) DO UPDATE SET
            version = excluded.version,
            ready = excluded.ready,
            ready_generation = board_observations.ready_generation
                + (excluded.ready AND NOT board_observations.ready),
            received_by = NULL
        WHERE excluded.version != board_observations.version
            OR excluded.ready != board_observations.ready"""
    )
    reconciled = db.execute("DELETE FROM board_observation_dirty").rowcount
    log.debug("reconciled Board observations for %d tickets", reconciled)


def pending(
    db: sqlite3.Connection, roster: Roster, principal: str, project: str, *, after: str = ""
) -> tuple[Observation, ...]:
    """Read a bounded page for the configured principal, without invoking Board tools."""
    scope = roster.planner
    if (
        scope is None
        or scope.principal != principal
        or scope.project != project
        or principal not in roster.agents
    ):
        return ()
    rows = db.execute(
        f"{_visible()} AND o.ticket_id > ? ORDER BY o.ticket_id LIMIT ?",
        (project, principal, after, PAGE_SIZE),
    )
    return tuple(
        Observation(ticket, version, bool(ready), gen) for ticket, version, ready, gen in rows
    )


def allows_feed(
    db: sqlite3.Connection, scope: PlannerScope | None, principal: str, *, write: bool = False
) -> bool:
    from mz_relay.ext.board_data import PROJECT_ACCESS, managed_project

    if scope is None or principal != scope.principal:
        return False
    row = db.execute(
        f"{PROJECT_ACCESS} WHERE p.name = ? AND p.archived = 0", (principal, scope.project)
    ).fetchone()
    if write:
        return row is not None and row[0] == "write" and not managed_project(db, scope.project)
    return row is not None and row[0] in ("read", "write")


def notices(db: sqlite3.Connection, scope: PlannerScope) -> list[PlannerNotice]:
    rows = db.execute(
        f"{_visible()} AND o.received_by IS NOT ? ORDER BY o.ticket_id LIMIT ?",
        (scope.project, scope.principal, scope.principal, PAGE_SIZE),
    )
    return [
        _notice(scope, Observation(ticket, version, bool(ready), gen))
        for ticket, version, ready, gen in rows
    ]


def acknowledge(
    db: sqlite3.Connection, scope: PlannerScope, ticket_id: str, notice_id: str
) -> bool:
    if not db.in_transaction:
        raise ValueError("acknowledging a planner notice requires a Board transaction")
    notice = current_notice(db, scope, ticket_id)
    if notice is None or notice["id"] != notice_id:
        return False
    db.execute(
        "UPDATE board_observations SET received_by = ? "
        "WHERE ticket_id = ? AND received_by IS NOT ?",
        (scope.principal, ticket_id, scope.principal),
    )
    return True


def current_notice(
    db: sqlite3.Connection, scope: PlannerScope, ticket_id: str
) -> PlannerNotice | None:
    row = db.execute(
        f"{_visible()} AND o.ticket_id = ?", (scope.project, scope.principal, ticket_id)
    ).fetchone()
    if row is None:
        return None
    ticket, version, ready, gen = row
    return _notice(scope, Observation(ticket, version, bool(ready), gen))


def wake_page(
    db: sqlite3.Connection, scope: PlannerScope, after: BoardWakeCursor | None
) -> BoardWakePage:
    from mz_relay.ext.board_data import PRIORITY_MAX

    # Feed keys sort before all reservation priorities and use the project's ticket number index.
    marker = PRIORITY_MAX + 1
    if after is not None and after[0] != marker:
        return BoardWakePage()
    number = after[2] if after is not None and after[1] == scope.project else 0
    rows = db.execute(
        f"{_visible(include_number=True)} AND t.n > ? AND o.received_by IS NOT ? "
        "ORDER BY t.n LIMIT ?",
        (scope.project, scope.principal, number, scope.principal, BOARD_WAKE_PAGE_SIZE),
    ).fetchall()
    if not rows:
        return BoardWakePage()
    operations = tuple(
        _wake_operation(_notice(scope, Observation(ticket, version, bool(ready), gen)))
        for ticket, version, ready, gen, _ in rows
    )
    return BoardWakePage(operations, (marker, scope.project, rows[-1][4]))


def admits_wake(db: sqlite3.Connection, scope: PlannerScope, operation: str) -> bool:
    ticket, separator, _ = operation.removeprefix(PLANNER_WAKE_PREFIX).partition(":")
    if not separator:
        return False
    row = db.execute(
        f"{_visible()} AND o.ticket_id = ? AND o.received_by IS NOT ?",
        (scope.project, scope.principal, ticket, scope.principal),
    ).fetchone()
    if row is None:
        return False
    ticket, version, ready, gen = row
    return operation == _wake_operation(
        _notice(scope, Observation(ticket, version, bool(ready), gen))
    )


def _wake_operation(notice: PlannerNotice) -> str:
    return f"{PLANNER_WAKE_PREFIX}{notice['ticket_id']}:{notice['id']}"


def _visible(*, include_number: bool = False) -> str:
    from mz_relay.ext.board_data import PROJECT_ACCESS

    number = ", t.n" if include_number else ""
    return f"""SELECT o.ticket_id, o.version, o.ready, o.ready_generation{number}
        FROM board_observations o
        JOIN tasks t ON t.id = o.ticket_id
        WHERE t.project = ?
            AND ({PROJECT_ACCESS} WHERE p.name = t.project AND p.archived = 0) IN ('read', 'write')
            AND NOT EXISTS (SELECT 1 FROM board_observation_dirty d WHERE d.ticket_id = t.id)
    """


def _notice(scope: PlannerScope, observed: Observation) -> PlannerNotice:
    identity = (
        scope.principal,
        scope.project,
        observed.ticket_id,
        observed.version,
        observed.ready,
        observed.ready_generation,
    )
    return {
        "id": sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest(),
        "project": scope.project,
        "ticket_id": observed.ticket_id,
        "version": observed.version,
        "ready": observed.ready,
        "ready_generation": observed.ready_generation,
    }
