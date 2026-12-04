"""Bind normal authenticated Board claims and reports to scheduled run generations."""

from __future__ import annotations

import sqlite3

from mz_relay.extensions import ExtensionError
from mz_relay.managed.schedules import RunRef, RunState, _text, advance_run


def _link(db: sqlite3.Connection, ticket: str) -> sqlite3.Row | None:
    if not db.execute(
        "SELECT 1 FROM pragma_table_list WHERE name='managed_schedule_tickets' "
        "AND schema IN ('main', 'board')"
    ).fetchone():
        return None
    row: sqlite3.Row | None = db.execute(
        """SELECT l.*, r.generation AS current_generation, r.state,
                  s.worker_id FROM managed_schedule_tickets l
           JOIN managed_schedule_runs r USING(run_id)
           JOIN managed_schedules s USING(schedule_id) WHERE l.ticket_id=?""",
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
    db: sqlite3.Connection, ticket: str, worker: str, attempt: str | None, now: float
) -> None:
    if (link := _link(db, ticket)) is not None:
        ref = _require_attempt(link, worker, attempt)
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
            "UPDATE managed_schedule_tickets SET report=coalesce(?, report), outcome=? "
            "WHERE ticket_id=?",
            (note, outcome, ticket),
        )


def reject(db: sqlite3.Connection, ticket: str) -> None:
    if _link(db, ticket) is not None:
        db.execute(
            "UPDATE managed_schedule_tickets SET outcome=NULL "
            "WHERE ticket_id=? AND outcome='submitted'",
            (ticket,),
        )
