"""The board's tables and the rules on them that agent tools, user actions and notes share."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import TypedDict

from mz_relay.clock import iso_utc
from mz_relay.ext import board_handoff, board_observation, item_links
from mz_relay.extensions import ExtArgs, ExtensionError, HumanCall, ManagedAccess, ToolCall
from mz_relay.managed.contracts import AttemptRef, GrantSet, ProcessState, WorkerAction
from mz_relay.message_wake import BOARD_WAKE_PAGE_SIZE, BoardWakeCursor, BoardWakePage
from mz_relay.roster import MANAGED_PREFIX, USER_NAME, AgentSpec, ToolMode

log = logging.getLogger(__name__)

LEASE_S = 1800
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
    "operation_id": 128,
}
EVENTS_SHOWN = 10
LINKS_COLUMN = "links TEXT NOT NULL DEFAULT '[]'"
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
        name TEXT PRIMARY KEY, title TEXT NOT NULL, zone TEXT NOT NULL CHECK(length(zone)>0),
        archived INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL)""",
    """CREATE TRIGGER projects_zone_immutable BEFORE UPDATE OF zone ON projects
        WHEN OLD.zone IS NOT NEW.zone BEGIN
            SELECT RAISE(ABORT, 'project zone is immutable');
        END""",
    f"""CREATE TABLE tasks(
        id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(name), n INTEGER NOT NULL,
        title TEXT NOT NULL, body TEXT NOT NULL, acceptance TEXT NOT NULL, state TEXT NOT NULL,
        priority INTEGER NOT NULL DEFAULT 0, creator TEXT NOT NULL, assignee TEXT,
        lease_until REAL, version INTEGER NOT NULL DEFAULT 1, attempt_id TEXT,
        designated_worker TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
        archived INTEGER NOT NULL DEFAULT 0
            CHECK (archived = 0 OR (archived = 1 AND state IN ('done', 'cancelled'))),
        {LINKS_COLUMN},
        UNIQUE(project, n))""",
    """CREATE TABLE task_deps(
        task TEXT NOT NULL REFERENCES tasks(id), depends_on TEXT NOT NULL REFERENCES tasks(id),
        PRIMARY KEY(task, depends_on))""",
    """CREATE TRIGGER task_deps_same_zone BEFORE INSERT ON task_deps
        WHEN (SELECT p.zone FROM tasks t JOIN projects p ON p.name=t.project
              WHERE t.id=NEW.task) IS NOT
             (SELECT p.zone FROM tasks t JOIN projects p ON p.name=t.project
              WHERE t.id=NEW.depends_on)
        BEGIN SELECT RAISE(ABORT, 'task dependencies must use the same zone'); END""",
    """CREATE TABLE task_events(
        id INTEGER PRIMARY KEY, task TEXT NOT NULL, at REAL NOT NULL, actor TEXT NOT NULL,
        kind TEXT NOT NULL, note TEXT)""",
    """CREATE TABLE notices(
        id INTEGER PRIMARY KEY, agent TEXT NOT NULL, text TEXT NOT NULL,
        project TEXT NOT NULL REFERENCES projects(name))""",
    "CREATE INDEX tasks_ready ON tasks(project, state, priority DESC, n)",
    "CREATE INDEX tasks_archive ON tasks(project, n) WHERE archived = 1",
)

RESERVATION_SCHEMA = (
    """CREATE TABLE static_reservations(
        operation_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL REFERENCES tasks(id),
        worker TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)""",
    "CREATE UNIQUE INDEX static_reservation_ticket "
    "ON static_reservations(ticket_id) WHERE active=1",
    "CREATE INDEX static_reservation_worker ON static_reservations(worker) WHERE active=1",
)


class StaticReservation(TypedDict):
    operation_id: str
    project: str
    ticket_id: str
    worker: str


_STATIC_RESERVATION_ROWS = (
    "SELECT r.operation_id, r.ticket_id, t.project, t.priority, t.n FROM static_reservations r "
    "JOIN tasks t ON t.id=r.ticket_id WHERE r.active=1 AND r.worker=? "
    "AND t.designated_worker=r.worker AND t.state='open' "
    "AND t.assignee IS NULL AND t.attempt_id IS NULL AND t.lease_until IS NULL"
)
_STATIC_RESERVATION_ORDER = " ORDER BY t.priority DESC, t.project, t.n"

_STATIC_WAKE_OPEN = (
    "state='open' AND assignee IS NULL AND attempt_id IS NULL AND lease_until IS NULL"
)
STATIC_WAKE_ORDER_INDEX = (
    "CREATE INDEX static_wake_order ON tasks(designated_worker, priority DESC, project, n) "
    f"WHERE {_STATIC_WAKE_OPEN}"
)
_STATIC_WAKE_PAGE_ROWS = (
    "SELECT r.operation_id, t.id AS ticket_id, t.project, t.priority, t.n "
    "FROM tasks t INDEXED BY static_wake_order "
    "LEFT JOIN static_reservations r INDEXED BY static_reservation_ticket "
    "ON r.ticket_id=t.id AND r.active=1 AND r.worker=t.designated_worker "
    f"WHERE t.designated_worker=? AND {_STATIC_WAKE_OPEN}"
)


LIVE_CLAIM = """
    EXISTS (SELECT 1 FROM managed_attempts a WHERE a.worker_id = tasks.assignee
        AND a.attempt_id = tasks.attempt_id AND a.is_current = 1
        AND a.process_state IN ('starting', 'running'))
"""

UNFINISHED_DEPENDENCIES = """
    SELECT 1 FROM task_deps d JOIN tasks dependency ON dependency.id = d.depends_on
    WHERE dependency.state != 'done'
"""


def board_args(args: Mapping[str, object], allowed: set[str]) -> ExtArgs:
    return ExtArgs(args, allowed, LIMITS)


@contextmanager
def transaction(db: sqlite3.Connection) -> Iterator[None]:
    from mz_relay.ext import board_watchers

    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        board_observation.flush(db)
        board_watchers.flush(db)
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")


def not_found(what: str) -> ExtensionError:
    return ExtensionError("not_found", f"no {what}")


def project_zone(db: sqlite3.Connection, project: str) -> str | None:
    row = db.execute("SELECT zone FROM projects WHERE name = ?", (project,)).fetchone()
    return None if row is None else str(row[0])


def can_access(db: sqlite3.Connection, project: str, zone: str) -> bool:
    return project_zone(db, project) == zone


def project_open(db: sqlite3.Connection, project: str) -> bool:
    return (
        db.execute("SELECT 1 FROM projects WHERE name = ? AND archived = 0", (project,)).fetchone()
        is not None
    )


def can_write(db: sqlite3.Connection, project: str, agent: AgentSpec) -> bool:
    return (
        agent.tools is not ToolMode.READ_ONLY
        and db.execute(
            "SELECT 1 FROM projects WHERE name = ? AND zone = ? AND archived = 0",
            (project, agent.zone),
        ).fetchone()
        is not None
    )


def renew_static_claims(db: sqlite3.Connection, agent: AgentSpec, now: float) -> None:
    if agent.tools is ToolMode.READ_ONLY:
        return
    db.execute(
        "UPDATE tasks SET lease_until = ? WHERE assignee = ? AND state = 'in_progress' "
        "AND attempt_id IS NULL AND project IN "
        "(SELECT name FROM projects WHERE zone = ? AND archived = 0)",
        (now + LEASE_S, agent.name, agent.zone),
    )


def require(db: sqlite3.Connection, me: AgentSpec, project: str, need: str) -> None:
    row = db.execute(
        "SELECT archived FROM projects WHERE name = ? AND zone = ?", (project, me.zone)
    ).fetchone()
    # No access looks exactly like no project, so a name gives nothing away.
    if row is None:
        raise not_found(f"project {project}")
    if need == "write" and row[0]:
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
    if name != scope.attempt.worker_id or not scope.permits(action):
        raise ExtensionError("not_allowed", "managed action is not allowed")
    worker = worker_record(db, name) if managed_schema(db) else None
    if worker is None or worker.spec is None or worker.project != project:
        raise not_found(f"project {project}")
    require(db, call.caller, project, "write" if write or action is not None else "read")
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
        not can_access(db, project, me.zone)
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


def reviewer_is_independent(db: sqlite3.Connection, task: sqlite3.Row, worker: str) -> bool:
    if task["assignee"] == worker:
        return False
    # Owner moves can clear assignment without removing a worker's retained report.
    return not managed_project(db, task["project"]) or (
        db.execute(
            "SELECT 1 FROM task_events WHERE task=? AND actor=? "
            "AND kind IN ('note', 'to_review') LIMIT 1",
            (task["id"], worker),
        ).fetchone()
        is None
    )


def ready(db: sqlite3.Connection, task_id: str) -> bool:
    return not db.execute(
        f"{UNFINISHED_DEPENDENCIES} AND d.task = ?",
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


def require_wake_claim(
    db: sqlite3.Connection, ticket: str, attempt: AttemptRef | None
) -> str | None:
    if not wake_owners_available(db):
        return None
    owner = db.execute(
        "SELECT reservation_id FROM managed_board_wake_owners WHERE ticket_id=?", (ticket,)
    ).fetchone()
    if owner is None:
        return None
    live = None if attempt is None else live_wake_ticket(db, attempt)
    if live is None or live["id"] != ticket:
        raise ExtensionError("conflict", "ticket requires its exact admitted managed attempt")
    return str(owner["reservation_id"])


def record_wake_claim(db: sqlite3.Connection, reservation_id: str) -> None:
    if not db.execute(
        """UPDATE managed_board_wakes AS w SET state='claimed'
           WHERE reservation_id=? AND state='admitted' AND EXISTS (
               SELECT 1 FROM tasks t WHERE t.id=w.ticket_id AND t.project=w.project
               AND t.state='in_progress'
               AND t.assignee=w.worker_id AND t.attempt_id=w.attempt_id)""",
        (reservation_id,),
    ).rowcount:
        raise ExtensionError("conflict", "managed reservation changed while claiming")


def recover_legacy_wake_owner(db: sqlite3.Connection, reservation_id: str) -> bool:
    """Recover a version advance explained exclusively by audited priority changes."""
    # Early events omitted the reservation ID. A unique wake and anchor for this
    # principal/worker pair are required to tie the subsequent history to this receipt.
    return bool(
        db.execute(
            """INSERT OR IGNORE INTO managed_board_wake_owners(ticket_id, reservation_id)
           SELECT t.id, w.reservation_id FROM managed_board_wakes w
           JOIN tasks t ON t.id=w.ticket_id AND t.project=w.project
           JOIN task_events anchor ON anchor.task=t.id AND anchor.kind='managed_start_reserved'
                 AND anchor.actor=w.principal AND anchor.note=w.worker_id
           WHERE w.reservation_id=? AND w.state IN ('pending','admitted','failed')
             AND NOT EXISTS (SELECT 1 FROM managed_board_wake_owners o WHERE o.ticket_id=t.id)
             AND t.state='open' AND t.assignee IS NULL AND t.attempt_id IS NULL
             AND t.lease_until IS NULL AND t.designated_worker=w.worker_id
             AND t.version>w.designation_version
             AND (SELECT count(*) FROM managed_board_wakes same
                   WHERE same.ticket_id=w.ticket_id AND same.principal=w.principal
                     AND same.worker_id=w.worker_id)=1
             AND (SELECT count(*) FROM task_events same
                   WHERE same.task=anchor.task AND same.kind=anchor.kind
                     AND same.actor=anchor.actor AND same.note=anchor.note)=1
             AND NOT EXISTS (SELECT 1 FROM task_events newer
                   WHERE newer.task=t.id AND newer.id>anchor.id
                     AND newer.kind NOT IN ('reprioritized','comment'))
             AND (SELECT count(*) FROM task_events newer
                   WHERE newer.task=t.id AND newer.id>anchor.id
                     AND newer.kind='reprioritized')=t.version-w.designation_version""",
            (reservation_id,),
        ).rowcount
    )


def clear_wake_designation(db: sqlite3.Connection, ticket: str, reservation_id: str) -> bool:
    return bool(
        db.execute(
            """UPDATE tasks SET designated_worker=NULL, version=version+1
           WHERE id=? AND state='open' AND assignee IS NULL AND attempt_id IS NULL
             AND lease_until IS NULL AND EXISTS (
                 SELECT 1 FROM managed_board_wake_owners o JOIN managed_board_wakes w
                   ON w.reservation_id=o.reservation_id
                 WHERE o.ticket_id=tasks.id AND o.reservation_id=?
                   AND w.ticket_id=tasks.id AND w.project=tasks.project
                   AND w.worker_id=tasks.designated_worker
                   AND w.state IN ('pending','admitted','failed'))""",
            (ticket, reservation_id),
        ).rowcount
    )


def can_reserve_for(db: sqlite3.Connection, project: str, worker: AgentSpec) -> bool:
    return (
        not worker.name.startswith(MANAGED_PREFIX)
        and not managed_project(db, project)
        and can_write(db, project, worker)
    )


def next_static_reservation(
    db: sqlite3.Connection, worker: AgentSpec, *, operation_id: str | None = None
) -> StaticReservation | None:
    return next(static_reservations(db, worker, operation_id=operation_id), None)


def static_reservations(
    db: sqlite3.Connection, worker: AgentSpec, *, operation_id: str | None = None
) -> Iterator[StaticReservation]:
    """Read durable Board work for a current static roster entry, without touching leases."""
    sql = _STATIC_RESERVATION_ROWS
    params: tuple[str, ...] = (worker.name,)
    if operation_id is not None:
        sql += " AND r.operation_id=?"
        params += (operation_id,)
    for row in db.execute(sql + _STATIC_RESERVATION_ORDER, params):
        project, ticket = row["project"], row["ticket_id"]
        if can_reserve_for(db, project, worker) and ready(db, ticket):
            yield StaticReservation(
                operation_id=row["operation_id"],
                project=project,
                ticket_id=ticket,
                worker=worker.name,
            )


def static_wake_page(
    db: sqlite3.Connection, worker: AgentSpec, after: BoardWakeCursor | None
) -> BoardWakePage:
    """Page raw rows before testing eligibility, so blocked rows consume the same scan budget."""
    rows: list[sqlite3.Row] = []
    bound = ""
    params: tuple[str | int, ...] = (worker.name,)
    limit = _STATIC_RESERVATION_ORDER + " LIMIT ?"
    if after is not None:
        priority, project, number = after
        # Separate ranges let SQLite seek into the priority index in both cases.
        rows = db.execute(
            _STATIC_WAKE_PAGE_ROWS + " AND t.priority=? AND (t.project, t.n) > (?, ?)" + limit,
            (worker.name, priority, project, number, BOARD_WAKE_PAGE_SIZE),
        ).fetchall()
        bound = " AND t.priority < ?"
        params += (priority,)
    if remaining := BOARD_WAKE_PAGE_SIZE - len(rows):
        rows.extend(db.execute(_STATIC_WAKE_PAGE_ROWS + bound + limit, (*params, remaining)))
    operations = tuple(
        row["operation_id"]
        for row in rows
        if row["operation_id"] is not None
        and can_reserve_for(db, row["project"], worker)
        and ready(db, row["ticket_id"])
    )
    if len(rows) < BOARD_WAKE_PAGE_SIZE:
        return BoardWakePage(operations)
    last = rows[-1]
    return BoardWakePage(operations, (last["priority"], last["project"], last["n"]))


def retire_static_reservation(
    db: sqlite3.Connection, ticket_id: str, *, operation_id: str | None = None
) -> bool:
    """Retire the active operation and release its designation in the Board transaction."""
    row = db.execute(
        "UPDATE static_reservations SET active=0 WHERE ticket_id=? AND active=1 "
        "AND (? IS NULL OR operation_id=?) RETURNING worker",
        (ticket_id, operation_id, operation_id),
    ).fetchone()
    if row is None:
        return False
    db.execute(
        "UPDATE tasks SET designated_worker=NULL, version=version+1 "
        "WHERE id=? AND designated_worker=?",
        (ticket_id, row["worker"]),
    )
    return True


def retire_ineligible_reservations(
    db: sqlite3.Connection,
    static_agents: Mapping[str, AgentSpec] | None,
    now: float,
    *,
    ticket_id: str | None = None,
    project: str | None = None,
) -> bool:
    """Recheck current static roster and access before a Board read or claim."""
    if static_agents is None:
        return False
    reservations = db.execute(
        "SELECT r.operation_id, r.ticket_id, r.worker, t.project FROM static_reservations r "
        "JOIN tasks t ON t.id=r.ticket_id AND t.designated_worker=r.worker "
        "WHERE r.active=1 AND (? IS NULL OR r.ticket_id=?) AND (? IS NULL OR t.project=?)",
        (ticket_id, ticket_id, project, project),
    ).fetchall()
    retired = False
    for row in reservations:
        name = row["worker"]
        worker = static_agents.get(name)
        if worker is None:
            reason = f"{name} no longer in the static roster"
        elif worker.tools is ToolMode.READ_ONLY:
            reason = f"{name} has read-only tools"
        elif not can_reserve_for(db, row["project"], worker):
            reason = f"{name} is no longer eligible to claim in {row['project']}"
        else:
            continue
        if retire_static_reservation(db, row["ticket_id"], operation_id=row["operation_id"]):
            add_event(db, row["ticket_id"], now, "user", "reservation_revoked", reason)
            log.info("retired Board reservation for %s: %s", row["ticket_id"], reason)
            retired = True
    return retired


def top_ready(
    db: sqlite3.Connection, project: str, agent: str, access: ManagedAccess | None = None
) -> sqlite3.Row | None:
    rows = db.execute(
        "SELECT * FROM tasks WHERE project = ? AND state = 'open' "
        "AND (designated_worker IS NULL OR designated_worker = ?) ORDER BY priority DESC, n",
        (project, agent),
    )
    return next(
        (row for row in rows if ready(db, row["id"]) and claim_is_eligible(db, row, agent, access)),
        None,
    )


def claim_is_eligible(
    db: sqlite3.Connection, task: sqlite3.Row, agent: str, access: ManagedAccess | None
) -> bool:
    if not board_handoff.can_claim(db, task["id"], agent):
        return False
    worker = planned_worker(db, task["id"])
    if worker is None:
        return True
    if worker != agent or access is None:
        return False
    if has_admitted_dispatch(db, task, access):
        return True
    wake = live_wake_ticket(db, access.attempt)
    return wake is not None and wake["id"] == task["id"]


def planned_worker(db: sqlite3.Connection, ticket: str) -> str | None:
    if not db.execute(
        "SELECT 1 FROM pragma_table_list WHERE name='managed_plan_tickets' AND schema='main'"
    ).fetchone():
        return None
    row = db.execute("SELECT worker FROM managed_plan_tickets WHERE ticket=?", (ticket,)).fetchone()
    return str(row["worker"]) if row is not None else None


def set_state(
    db: sqlite3.Connection,
    task_id: str,
    state: str,
    now: float,
    *,
    keep_assignee: bool,
    expected: sqlite3.Row | None = None,
    approval: board_handoff.ReviewApproval | None = None,
) -> None:
    if state == "done":
        board_handoff.require_done(db, task_id, approval)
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
    retire_static_reservation(db, task_id)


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


def append_task_links(
    call: ToolCall | HumanCall, task: sqlite3.Row, links: list[item_links.ItemLink]
) -> list[item_links.ItemLink]:
    db = call.db
    previous = item_links.load_links(task["links"])
    merged = item_links.merge_links(task["links"], links)
    added = merged[len(previous) :]
    if added:
        item_links.ensure_targets(db, task["project"], added)
        # Evidence can be added without changing the ticket's assignment version.
        db.execute(
            "UPDATE tasks SET links = ?, updated_at = ? WHERE id = ?",
            (item_links.dump_links(merged), call.now, task["id"]),
        )
        actor = call.caller.name if isinstance(call, ToolCall) else USER_NAME
        add_event(db, task["id"], call.now, actor, "links_added", str(len(added)))
        log.info("%s added %d links to %s", actor, len(added), task["id"])
    return merged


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


def can_resume_claim(
    db: sqlite3.Connection, task: sqlite3.Row, agents: Mapping[str, AgentSpec] | None
) -> bool:
    if task["attempt_id"] is None:
        assignee = None if agents is None else agents.get(task["assignee"])
        return (
            assignee is not None
            and not managed_project(db, task["project"])
            and can_write(db, task["project"], assignee)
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
        and project_open(db, project)
    )


def has_admitted_dispatch(
    db: sqlite3.Connection, task: sqlite3.Row, access: ManagedAccess | None
) -> bool:
    if (
        access is None
        or access.dispatch_is_admitted is None
        or task["designated_worker"] != access.attempt.worker_id
    ):
        return False
    outbox = db.execute(
        "SELECT * FROM managed_dispatch_outbox WHERE project=? AND ticket_id=? "
        "AND worker_id=? AND attempt_id=? AND designation_version=? AND state='processed'",
        (
            access.project,
            task["id"],
            access.attempt.worker_id,
            access.attempt.attempt_id,
            task["version"],
        ),
    )
    return any(map(access.dispatch_is_admitted, outbox))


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
    if task["archived"]:
        lines.append("Archived")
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
    ]
    if task["links"] != "[]":
        lines.extend(("--- links ---", task["links"]))
    lines.append("--- events ---")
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
