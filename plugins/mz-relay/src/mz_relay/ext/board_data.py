"""The board's tables and the rules on them that agent tools, user actions and notes share."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from mz_relay.clock import iso_utc
from mz_relay.extensions import ExtArgs, ExtensionError, ToolCall
from mz_relay.managed.contracts import AttemptRef, GrantSet, ProcessState, WorkerAction
from mz_relay.roster import AgentSpec

log = logging.getLogger(__name__)

LEASE_S = 1800
ACCESS = ("none", "read", "write")
STATES = ("open", "in_progress", "review", "done", "cancelled")
ACTIVE = ("open", "in_progress", "review")
PRIORITY_MIN, PRIORITY_MAX = -100, 100
LIMITS = {
    "title": 200,
    "body": 8000,
    "acceptance": 4000,
    "note": 2000,
    "reason": 2000,
    "comment": 2000,
}
EVENTS_SHOWN = 10
TASK_FIELDS = (
    "id",
    "project",
    "title",
    "state",
    "priority",
    "creator",
    "assignee",
    "designated_worker",
    "lease_until",
    "updated_at",
)

SCHEMA = (
    """CREATE TABLE projects(
        name TEXT PRIMARY KEY, title TEXT NOT NULL, default_access TEXT NOT NULL,
        archived INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL)""",
    """CREATE TABLE grants(
        project TEXT NOT NULL REFERENCES projects(name), agent TEXT NOT NULL,
        access TEXT NOT NULL, PRIMARY KEY(project, agent))""",
    """CREATE TABLE tasks(
        id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(name), n INTEGER NOT NULL,
        title TEXT NOT NULL, body TEXT NOT NULL, acceptance TEXT NOT NULL, state TEXT NOT NULL,
        priority INTEGER NOT NULL DEFAULT 0, creator TEXT NOT NULL, assignee TEXT,
        lease_until REAL, version INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL, updated_at REAL NOT NULL, UNIQUE(project, n))""",
    """CREATE TABLE task_deps(
        task TEXT NOT NULL REFERENCES tasks(id), depends_on TEXT NOT NULL REFERENCES tasks(id),
        PRIMARY KEY(task, depends_on))""",
    """CREATE TABLE task_events(
        id INTEGER PRIMARY KEY, task TEXT NOT NULL, at REAL NOT NULL, actor TEXT NOT NULL,
        kind TEXT NOT NULL, note TEXT)""",
    "CREATE TABLE notices(id INTEGER PRIMARY KEY, agent TEXT NOT NULL, text TEXT NOT NULL)",
    "CREATE INDEX tasks_ready ON tasks(project, state, priority DESC, n)",
)

LIVE_CLAIM = """
    EXISTS (SELECT 1 FROM managed_attempts a WHERE a.worker_id = tasks.assignee
        AND a.attempt_id = tasks.attempt_id AND a.is_current = 1
        AND a.process_state IN ('starting', 'running'))
"""

_PROJECT_ACCESS = """
    SELECT CASE WHEN p.archived AND COALESCE(g.access, p.default_access) = 'write'
        THEN 'read' ELSE COALESCE(g.access, p.default_access) END
    FROM projects p LEFT JOIN grants g ON g.project = p.name AND g.agent = ?
"""


def board_args(args: Mapping[str, object], allowed: set[str]) -> ExtArgs:
    return ExtArgs(args, allowed, LIMITS)


@contextmanager
def transaction(db: sqlite3.Connection) -> Iterator[None]:
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")


def not_found(what: str) -> ExtensionError:
    return ExtensionError("not_found", f"no {what}")


def access(db: sqlite3.Connection, project: str, agent: str) -> str:
    row = db.execute(f"{_PROJECT_ACCESS} WHERE p.name = ?", (agent, project)).fetchone()
    return "none" if row is None else str(row[0])


def renew_static_claims(db: sqlite3.Connection, agent: str, now: float) -> None:
    db.execute(
        "UPDATE tasks SET lease_until = ? WHERE assignee = ? AND state = 'in_progress' "
        f"AND attempt_id IS NULL AND ({_PROJECT_ACCESS} WHERE p.name = tasks.project) = 'write'",
        (now + LEASE_S, agent, agent),
    )


def require(db: sqlite3.Connection, me: AgentSpec, project: str, need: str) -> None:
    level = access(db, project, me.name)
    # No access looks exactly like no project, so a name gives nothing away.
    if level == "none":
        raise not_found(f"project {project}")
    if need == "write" and level != "write":
        raise ExtensionError("not_allowed", f"{me.name} may read {project} but not change it")


def managed_schema(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM pragma_table_list WHERE name = 'managed_workers' "
            "AND schema IN ('main', 'board')"
        ).fetchone()
        is not None
    )


def managed_project(db: sqlite3.Connection, project: str) -> bool:
    return (
        managed_schema(db)
        and db.execute("SELECT 1 FROM managed_projects WHERE project = ?", (project,)).fetchone()
        is not None
    )


def require_managed(
    call: ToolCall, project: str, action: WorkerAction | None, *, write: bool = False
) -> GrantSet | None:
    # Team records already depend on board storage and its admin helpers.
    from mz_relay.managed.team_data import current_attempt, worker_record

    scope = call.managed
    db, name = call.db, call.caller.name
    if scope is None:
        if name.startswith("mzr-") and managed_schema(db) and worker_record(db, name):
            raise ExtensionError("not_allowed", "managed worker requires an attempt")
        return None
    if project != scope.project:
        raise not_found(f"project {project}")
    if name != scope.attempt.worker_id or not scope.permits(action, write=write):
        raise ExtensionError("not_allowed", "managed action is not allowed")
    worker = worker_record(db, name) if managed_schema(db) else None
    if worker is None or worker.spec is None or worker.project != project:
        raise not_found(f"project {project}")
    require(db, call.caller, project, "write" if write or action is not None else "read")
    if write and not worker.spec.grants.board_write:
        raise ExtensionError("not_allowed", "managed Board write grant was revoked")
    if action is not None and action not in worker.spec.grants.actions:
        raise ExtensionError("not_allowed", "managed action grant was revoked")
    current = current_attempt(db, name)
    if (
        current is None
        or current.ref != scope.attempt
        or current.process_state not in (ProcessState.STARTING, ProcessState.RUNNING)
    ):
        raise ExtensionError("not_allowed", "managed attempt is no longer active")
    return worker.spec.grants


def task_for(call: ToolCall, task_id: str, need: str) -> sqlite3.Row:
    """The task as the agent may see it; a hidden project reads as a missing task."""
    db, me = call.db, call.caller
    project, _, _ = task_id.rpartition("-")
    if (call.managed is not None and project != call.managed.project) or (
        access(db, project, me.name) == "none"
    ):
        raise not_found(f"task {task_id}")
    task = any_task(db, task_id)
    if task["project"] != project:
        raise not_found(f"task {task_id}")
    require(db, me, project, need)
    return task


def any_task(db: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    task: sqlite3.Row | None = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if task is None:
        raise not_found(f"task {task_id}")
    return task


def ready(db: sqlite3.Connection, task_id: str) -> bool:
    return not db.execute(
        "SELECT 1 FROM task_deps d JOIN tasks t ON t.id = d.depends_on "
        "WHERE d.task = ? AND t.state != 'done'",
        (task_id,),
    ).fetchone()


def wake_owners_available(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM pragma_table_list WHERE name='managed_board_wake_owners' "
            "AND schema IN ('main','board')"
        ).fetchone()
        is not None
    )


def live_wake_ticket(db: sqlite3.Connection, attempt: AttemptRef) -> sqlite3.Row | None:
    if not wake_owners_available(db):
        return None
    task: sqlite3.Row | None = db.execute(
        """SELECT t.* FROM managed_board_wake_owners o
           JOIN managed_board_wakes w ON w.reservation_id=o.reservation_id
           JOIN tasks t ON t.id=o.ticket_id AND t.id=w.ticket_id AND t.project=w.project
           JOIN managed_attempts a ON a.attempt_id=w.attempt_id AND a.worker_id=w.worker_id
           WHERE w.attempt_id=? AND w.worker_id=? AND w.state='admitted'
           AND a.is_current=1 AND a.process_state IN ('starting','running')
           AND t.state='open' AND t.assignee IS NULL AND t.designated_worker=w.worker_id
           AND t.version=w.designation_version""",
        (attempt.attempt_id, attempt.worker_id),
    ).fetchone()
    if task is None or not may_claim(db, task["project"], attempt.worker_id):
        return None
    return task if ready(db, task["id"]) else None


def require_wake_claim(db: sqlite3.Connection, ticket: str, attempt: AttemptRef | None) -> None:
    if (
        not wake_owners_available(db)
        or not db.execute(
            "SELECT 1 FROM managed_board_wake_owners WHERE ticket_id=?", (ticket,)
        ).fetchone()
    ):
        return
    live = None if attempt is None else live_wake_ticket(db, attempt)
    if live is None or live["id"] != ticket:
        raise ExtensionError("conflict", "ticket requires its exact admitted managed attempt")


def top_ready(db: sqlite3.Connection, project: str, agent: str) -> sqlite3.Row | None:
    rows = db.execute(
        "SELECT * FROM tasks WHERE project = ? AND state = 'open' "
        "AND (designated_worker IS NULL OR designated_worker = ?) ORDER BY priority DESC, n",
        (project, agent),
    )
    return next((row for row in rows if ready(db, row["id"])), None)


def set_state(
    db: sqlite3.Connection,
    task_id: str,
    state: str,
    now: float,
    *,
    keep_assignee: bool,
    expected: sqlite3.Row | None = None,
) -> None:
    # A worker transition preserves the matching claim. An owner override retires it.
    sql = (
        "UPDATE tasks SET state = ?, assignee = CASE WHEN ? THEN assignee END, "
        "attempt_id = CASE WHEN ? AND ? IN ('in_progress', 'review') THEN attempt_id END, "
        "lease_until = CASE WHEN ? = 'in_progress' THEN lease_until END, "
        "version = version + 1, updated_at = ? WHERE id = ?"
    )
    params = [
        state,
        keep_assignee,
        expected is not None and keep_assignee,
        state,
        state,
        now,
        task_id,
    ]
    if expected is not None:
        sql += " AND state = 'in_progress' AND version = ? AND attempt_id = ?"
        params += [expected["version"], expected["attempt_id"]]
    if not db.execute(sql, params).rowcount:
        raise ExtensionError("conflict", f"{task_id} claim changed")


def add_event(
    db: sqlite3.Connection,
    task_id: str,
    now: float,
    actor: str,
    kind: str,
    note: str | None = None,
) -> None:
    db.execute(
        "INSERT INTO task_events(task, at, actor, kind, note) VALUES(?, ?, ?, ?, ?)",
        (task_id, now, actor, kind, note),
    )


def add_notice(db: sqlite3.Connection, project: str, agent: str, text: str) -> None:
    db.execute("INSERT INTO notices(project, agent, text) VALUES(?, ?, ?)", (project, agent, text))


def release_attempt_claims(db: sqlite3.Connection, attempt: AttemptRef, now: float) -> None:
    """Release this attempt's dead or expired claims inside the caller's board transaction."""
    if not db.in_transaction:
        raise ValueError("releasing attempt claims requires a board transaction")
    if managed_schema(db):
        _reclaim(db, now, attempt)


def reclaim(db: sqlite3.Connection, now: float) -> None:
    _reclaim(db, now, None)


def _reclaim(db: sqlite3.Connection, now: float, attempt: AttemptRef | None) -> None:
    condition = "lease_until < ?"
    params: list[object] = [now]
    if managed_schema(db):
        condition += f" OR (attempt_id IS NOT NULL AND (lease_until <= ? OR NOT {LIVE_CLAIM}))"
        params.append(now)
    query = f"SELECT * FROM tasks WHERE state = 'in_progress' AND ({condition})"
    if attempt is not None:
        query += " AND assignee = ? AND attempt_id = ?"
        params += [attempt.worker_id, attempt.attempt_id]
    expired = db.execute(query, params).fetchall()
    for task in expired:
        fenced = task if task["attempt_id"] is not None else None
        set_state(db, task["id"], "open", now, keep_assignee=False, expected=fenced)
        lease = task["lease_until"]
        reason = "expired" if lease is not None and lease <= now else "ended"
        add_event(
            db, task["id"], now, "board", "reclaimed", f"lease of {task['assignee']} {reason}"
        )
        add_notice(
            db,
            task["project"],
            task["creator"],
            f"{task['id']} went back to open: {task['assignee']}'s claim {reason}",
        )
        log.info("reclaimed %s from %s", task["id"], task["assignee"])


def can_resume_claim(db: sqlite3.Connection, task: sqlite3.Row) -> bool:
    if task["attempt_id"] is None:
        assignee = task["assignee"]
        return (
            assignee is not None
            and not managed_project(db, task["project"])
            and access(db, task["project"], assignee) == "write"
        )
    if not db.execute(
        f"SELECT 1 FROM tasks WHERE id = ? AND {LIVE_CLAIM}", (task["id"],)
    ).fetchone():
        return False
    return may_claim(db, task["project"], task["assignee"])


def may_claim(db: sqlite3.Connection, project: str, worker_id: str) -> bool:
    from mz_relay.managed.team_data import worker_record

    worker = worker_record(db, worker_id)
    return (
        worker is not None
        and worker.project == project
        and worker.spec is not None
        and WorkerAction.CLAIM in worker.spec.grants.actions
        and access(db, project, worker_id) == "write"
    )


def task_text(
    db: sqlite3.Connection,
    task: sqlite3.Row,
    now: float,
    *,
    scoped: bool = False,
    comments_before: int | None = None,
) -> str:
    """One task whole as text: state, holder, claim, dependencies, body and recent events."""
    deps = db.execute(
        "SELECT t.id, t.state FROM task_deps d JOIN tasks t ON t.id = d.depends_on "
        "WHERE d.task = ? AND (NOT ? OR t.project = ?) ORDER BY t.n",
        (task["id"], scoped, task["project"]),
    ).fetchall()
    events = db.execute(
        "SELECT actor, kind, note FROM task_events WHERE task = ? AND kind != 'comment' "
        "ORDER BY id DESC LIMIT ?",
        (task["id"], EVENTS_SHOWN),
    ).fetchall()
    comments = db.execute(
        "SELECT id, at, actor, note FROM task_events WHERE task = ? AND kind = 'comment' "
        "AND (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?",
        (task["id"], comments_before, comments_before, EVENTS_SHOWN + 1),
    ).fetchall()
    lines = [
        f"{task['id']} [{task['state']}] p{task['priority']} {task['title']}",
        f"created by {task['creator']}"
        + (f", held by {task['assignee']}" if task["assignee"] else ""),
    ]
    if task["designated_worker"] is not None:
        lines.append(f"designated for {task['designated_worker']}")
    if task["lease_until"] is not None:
        lines.append(f"claim expires in {max(0, int((task['lease_until'] - now) // 60))} min")
    if deps:
        lines.append("depends on: " + ", ".join(f"{d['id']} ({d['state']})" for d in deps))
    lines += [
        f"acceptance: {task['acceptance']}",
        "--- body ---",
        task["body"],
        "--- events ---",
    ]
    for event in reversed(events):
        note = f": {event['note']}" if event["note"] else ""
        lines.append(f"{event['actor']} {event['kind']}{note}")
    if comments:
        lines.append("--- comments ---")
        lines.extend(
            f"{iso_utc(comment['at'])} {comment['actor']} comment: {comment['note']}"
            for comment in reversed(comments[:EVENTS_SHOWN])
        )
        if len(comments) > EVENTS_SHOWN:
            lines.append(f"Older comments: comments_before={comments[EVENTS_SHOWN - 1]['id']}")
    return "\n".join(lines)
