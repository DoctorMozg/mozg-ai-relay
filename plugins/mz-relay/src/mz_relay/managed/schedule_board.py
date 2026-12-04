"""Bind normal authenticated Board claims and reports to scheduled run generations."""

from __future__ import annotations

import sqlite3

from mz_relay.ext import board_data
from mz_relay.extensions import ExtensionError
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.schedules import RunRef, RunState, _text, advance_run

# Each scheduled generation creates its own ticket; a later Board reassign ends
# that generation's ownership even if the operator picks the same worker.
REASSIGNED = "EXISTS (SELECT 1 FROM task_events e WHERE e.task=t.id AND e.kind='reassigned')"
# Before pickup, only audited priority edits may advance the original designation version.
ORIGINAL_VERSION = """(t.version=l.designation_version OR (
    t.version>l.designation_version AND t.version-l.designation_version=(
        SELECT count(*) FROM task_events e WHERE e.task=t.id AND e.kind='reprioritized'
    )
))"""


# report() records the post-release version in the same transaction as Board's
# authenticated release event. Only count version bumps after that event.
RELEASED_VERSION = """(
    l.outcome='released' AND t.state='open' AND t.designated_worker=a.worker_id
    AND t.assignee IS NULL AND t.attempt_id IS NULL AND t.lease_until IS NULL
    AND t.version>l.designation_version
    AND EXISTS (
        SELECT 1 FROM task_events released
        WHERE released.task=t.id AND released.kind='released' AND released.actor=a.worker_id
        AND released.id=(
            SELECT min(id) FROM task_events WHERE task=t.id AND kind='released'
        )
        AND NOT EXISTS (
            SELECT 1 FROM task_events later WHERE later.task=t.id AND later.id>released.id
            AND later.kind!='comment'
            AND NOT (later.kind='reprioritized' AND later.actor='user')
        )
        AND t.version-l.designation_version=(
            SELECT count(*) FROM task_events later WHERE later.task=t.id AND later.id>released.id
            AND later.kind='reprioritized' AND later.actor='user'
        )
    )
)"""


def _installed(db: sqlite3.Connection) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM pragma_table_list WHERE name='managed_schedule_tickets' "
            "AND schema IN ('main', 'board')"
        ).fetchone()
        is not None
    )


def assignment(db: sqlite3.Connection, attempt: AttemptRef) -> sqlite3.Row | None:
    if not _installed(db):
        return None
    row: sqlite3.Row | None = db.execute(
        f"""SELECT t.*, l.run_id, l.generation
           FROM managed_schedule_tickets l JOIN tasks t ON t.id=l.ticket_id
           JOIN managed_schedule_runs r USING(run_id)
           JOIN managed_schedules s USING(schedule_id)
           JOIN managed_attempts a ON a.attempt_id=l.attempt_id AND a.worker_id=s.worker_id
           WHERE l.attempt_id=? AND s.worker_id=? AND t.project=s.project
           AND a.is_current=1 AND a.process_state='running'
           AND t.designated_worker=s.worker_id AND t.attempt_id IS NULL
           AND t.state='open' AND t.assignee IS NULL
           AND r.state='starting' AND l.generation=r.generation AND l.launch_blocked=0
           AND s.enabled=1 AND NOT {REASSIGNED} AND {ORIGINAL_VERSION}
           AND NOT EXISTS ({board_data.UNFINISHED_DEPENDENCIES} AND d.task=t.id)
           ORDER BY r.due_slot, l.run_id LIMIT 1""",
        (attempt.attempt_id, attempt.worker_id),
    ).fetchone()
    if row is not None and not board_data.may_claim(db, row["project"], attempt.worker_id):
        return None
    return row


def _link(db: sqlite3.Connection, ticket: str) -> sqlite3.Row | None:
    if not _installed(db):
        return None
    row: sqlite3.Row | None = db.execute(
        f"""SELECT l.*, r.generation AS current_generation, r.state,
                   s.worker_id, s.enabled FROM managed_schedule_tickets l
            JOIN tasks t ON t.id=l.ticket_id
            JOIN managed_schedule_runs r USING(run_id)
            JOIN managed_schedules s USING(schedule_id)
            WHERE l.ticket_id=? AND NOT {REASSIGNED}
            AND (r.state NOT IN ('starting','start_failed') OR {ORIGINAL_VERSION})""",
        (ticket,),
    ).fetchone()
    return row


def _require_attempt(link: sqlite3.Row, worker: str, attempt: str | None) -> RunRef:
    if (
        attempt is None
        or attempt != link["attempt_id"]
        or worker != link["worker_id"]
        or link["generation"] != link["current_generation"]
        or link["state"] not in (RunState.STARTING, RunState.RUNNING)
        or link["outcome"] == "released"
    ):
        raise ExtensionError("conflict", "scheduled ticket belongs to another run or attempt")
    return RunRef(link["run_id"], link["generation"])


def claim(
    db: sqlite3.Connection, task: sqlite3.Row, worker: str, attempt: str | None, now: float
) -> None:
    if (link := _link(db, task["id"])) is not None:
        ref = _require_attempt(link, worker, attempt)
        if not link["enabled"] or link["launch_blocked"]:
            raise ExtensionError("conflict", "scheduled assignment is paused")
        if task["designated_worker"] != worker:
            raise ExtensionError("conflict", "scheduled assignment changed")
        advance_run(db, ref, RunState.RUNNING, now)


def report(
    db: sqlite3.Connection,
    ticket: str,
    worker: str,
    attempt: str | None,
    state: str | None,
    note: str | None,
) -> None:
    if (link := _link(db, ticket)) is not None:
        _require_attempt(link, worker, attempt)
        if note is not None and not _text(note):
            raise ExtensionError("invalid_args", "invalid scheduled result text")
        outcome = {"review": "submitted", "open": "released"}.get(state or "")
        db.execute(
            """UPDATE managed_schedule_tickets SET report=coalesce(?, report), outcome=?,
               designation_version=CASE WHEN ?='released'
                   THEN (SELECT version+1 FROM tasks WHERE id=?) ELSE designation_version END
               WHERE ticket_id=?""",
            (note, outcome, outcome, ticket, ticket),
        )


def reject(db: sqlite3.Connection, ticket: str) -> None:
    if _link(db, ticket) is not None:
        db.execute(
            "UPDATE managed_schedule_tickets SET outcome=NULL "
            "WHERE ticket_id=? AND outcome='submitted'",
            (ticket,),
        )


def approve(db: sqlite3.Connection, task: sqlite3.Row, actor: str, now: float) -> None:
    link = _link(db, task["id"])
    if (
        link is None
        or link["state"] != RunState.RUNNING
        or link["current_generation"] != link["generation"]
        or link["outcome"] != "submitted"
        or task["state"] != "review"
        or task["attempt_id"] != link["attempt_id"]
        or task["assignee"] != link["worker_id"]
        or task["designated_worker"] != link["worker_id"]
    ):
        return
    ref = RunRef(link["run_id"], link["generation"])
    advance_run(
        db,
        ref,
        RunState.SUCCEEDED,
        now,
        detail=link["report"] or "The assigned worker's report was approved.",
    )
    board_data.add_event(
        db, task["id"], now, actor, "schedule_approved", f"{ref.run_id} generation {ref.generation}"
    )
