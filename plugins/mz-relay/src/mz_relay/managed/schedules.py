"""Durable recurring schedules and the state a lifecycle consumer can admit."""

from __future__ import annotations

import logging
import math
import sqlite3
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from mz_relay.clock import Clock
from mz_relay.errors import RelayError
from mz_relay.ext.board_data import transaction
from mz_relay.ids import MAX_MS, new_id, valid_id
from mz_relay.managed.team_data import worker_record
from mz_relay.roster import NAME_RE

if TYPE_CHECKING:
    from mz_relay.managed.records import ManagedRecords

log = logging.getLogger(__name__)
MAX_PAGE = 64
_MAX_INTERVAL = 2**31 - 1
_MAX_CLOCK = MAX_MS // 1000
_MAX_GENERATION = 2**63 - 1
_MAX_TEXT = 8000


class RunState(StrEnum):
    PENDING = "pending"
    STARTING = "starting"
    RUNNING = "running"
    START_FAILED = "start_failed"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


_ACTIVE = "'pending', 'starting', 'running'"
_STATES = ", ".join(f"'{state}'" for state in RunState)
_PREVIOUS = {
    RunState.STARTING: RunState.PENDING,
    RunState.RUNNING: RunState.STARTING,
    RunState.START_FAILED: RunState.STARTING,
    RunState.SUCCEEDED: RunState.RUNNING,
    RunState.FAILED: RunState.RUNNING,
}

SCHEDULE_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS managed_schedules(
        schedule_id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES managed_projects(project),
        worker_id TEXT NOT NULL REFERENCES managed_workers(worker_id),
        interval_s INTEGER NOT NULL CHECK(interval_s > 0), intent TEXT NOT NULL,
        enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)), next_due_slot INTEGER NOT NULL)""",
    f"""CREATE TABLE IF NOT EXISTS managed_schedule_runs(
        run_id TEXT PRIMARY KEY,
        schedule_id TEXT NOT NULL REFERENCES managed_schedules(schedule_id),
        due_slot INTEGER NOT NULL, generation INTEGER NOT NULL CHECK(generation > 0),
        state TEXT NOT NULL CHECK(state IN ({_STATES})), detail TEXT, last_start_failure TEXT,
        created_at REAL NOT NULL, updated_at REAL NOT NULL,
        UNIQUE(schedule_id, due_slot))""",
    "CREATE INDEX IF NOT EXISTS managed_schedule_due "
    "ON managed_schedules(next_due_slot, schedule_id) WHERE enabled = 1",
    "CREATE UNIQUE INDEX IF NOT EXISTS managed_schedule_active "
    f"ON managed_schedule_runs(schedule_id) WHERE state IN ({_ACTIVE})",
    """CREATE TABLE IF NOT EXISTS managed_schedule_tickets(
        run_id TEXT NOT NULL REFERENCES managed_schedule_runs(run_id),
        generation INTEGER NOT NULL, ticket_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
        attempt_id TEXT NOT NULL REFERENCES managed_attempts(attempt_id),
        revision INTEGER NOT NULL, designation_version INTEGER NOT NULL,
        owns_start INTEGER NOT NULL CHECK(owns_start IN (0, 1)),
        launch_blocked INTEGER NOT NULL DEFAULT 0 CHECK(launch_blocked IN (0, 1)),
        report TEXT, outcome TEXT CHECK(outcome IN ('submitted', 'released')),
        PRIMARY KEY(run_id, generation))""",
    """CREATE INDEX IF NOT EXISTS managed_schedule_attempt
        ON managed_schedule_tickets(attempt_id)""",
    """CREATE TABLE IF NOT EXISTS managed_schedule_deliveries(
        run_id TEXT NOT NULL, generation INTEGER NOT NULL, acceptance TEXT, retry_at REAL,
        tries INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(run_id, generation),
        FOREIGN KEY(run_id, generation) REFERENCES managed_schedule_tickets(run_id, generation)
    )""",
)

_RUN_SELECT = """
    SELECT r.*, s.project, s.worker_id, s.intent
    FROM managed_schedule_runs r JOIN managed_schedules s USING(schedule_id)
"""


def _name(value: object) -> bool:
    return isinstance(value, str) and NAME_RE.fullmatch(value) is not None


def _text(value: object) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > _MAX_TEXT or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


@dataclass(frozen=True)
class ScheduleSpec:
    schedule_id: str
    project: str
    worker_id: str
    interval_s: int
    intent: str

    def __post_init__(self) -> None:
        if not all(map(_name, (self.schedule_id, self.project, self.worker_id))):
            raise ValueError("invalid schedule, project or worker ID")
        if type(self.interval_s) is not int or not 0 < self.interval_s <= _MAX_INTERVAL:
            raise ValueError("schedule interval must be a positive number of seconds")
        if not _text(self.intent):
            raise ValueError("schedule intent must contain valid bounded text")


@dataclass(frozen=True)
class Schedule:
    spec: ScheduleSpec
    enabled: bool
    next_due_slot: int


@dataclass(frozen=True)
class RunRef:
    run_id: str
    generation: int

    def __post_init__(self) -> None:
        if (
            not valid_id(self.run_id)
            or type(self.generation) is not int
            or not 1 <= self.generation <= _MAX_GENERATION
        ):
            raise ValueError("invalid schedule run reference")


@dataclass(frozen=True)
class ScheduleRun:
    ref: RunRef
    schedule_id: str
    due_slot: int
    project: str
    worker_id: str
    intent: str
    state: RunState
    detail: str | None
    last_start_failure: str | None
    created_at: float
    updated_at: float


def _schedule(row: sqlite3.Row) -> Schedule:
    spec = ScheduleSpec(
        row["schedule_id"], row["project"], row["worker_id"], row["interval_s"], row["intent"]
    )
    return Schedule(spec, bool(row["enabled"]), row["next_due_slot"])


def _run(row: sqlite3.Row) -> ScheduleRun:
    return ScheduleRun(
        RunRef(row["run_id"], row["generation"]),
        row["schedule_id"],
        row["due_slot"],
        row["project"],
        row["worker_id"],
        row["intent"],
        RunState(row["state"]),
        row["detail"],
        row["last_start_failure"],
        row["created_at"],
        row["updated_at"],
    )


def _read_run(db: sqlite3.Connection, run_id: str) -> ScheduleRun | None:
    row = db.execute(f"{_RUN_SELECT} WHERE r.run_id = ?", (run_id,)).fetchone()
    return None if row is None else _run(row)


def _read_schedule(db: sqlite3.Connection, schedule_id: str) -> Schedule | None:
    row = db.execute(
        "SELECT * FROM managed_schedules WHERE schedule_id = ?", (schedule_id,)
    ).fetchone()
    return None if row is None else _schedule(row)


def _page_limit(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise RelayError("invalid_args", f"schedule page limit must be 1 to {MAX_PAGE}")


def advance_run(
    db: sqlite3.Connection, ref: RunRef, state: RunState, now: float, *, detail: str | None = None
) -> ScheduleRun | None:
    """Apply a generation-fenced transition inside the caller's Board transaction."""
    if not db.in_transaction:
        raise ValueError("scheduled run transition requires a Board transaction")
    if not isinstance(ref, RunRef) or not isinstance(state, RunState):
        raise RelayError("invalid_args", "invalid schedule run transition")
    previous = _PREVIOUS.get(state)
    if previous is None:
        return None
    has_outcome = state in {RunState.START_FAILED, RunState.SUCCEEDED, RunState.FAILED}
    if (has_outcome and not _text(detail)) or (not has_outcome and detail is not None):
        raise RelayError("invalid_args", "terminal outcomes require valid bounded detail")
    changed = db.execute(
        "UPDATE managed_schedule_runs SET state=?, detail=?, updated_at=max(updated_at, ?), "
        "last_start_failure=CASE WHEN ?='start_failed' THEN ? ELSE last_start_failure END "
        "WHERE run_id=? AND generation=? AND state=?",
        (state, detail, now, state, detail, ref.run_id, ref.generation, previous),
    )
    return _read_run(db, ref.run_id) if changed.rowcount else None


class ScheduleRecords:
    """Records for already-authorized schedules. Lifecycle callers own actual starts."""

    def __init__(self, records: ManagedRecords, clock: Clock) -> None:
        self._records = records
        self._clock = clock

    def _now(self) -> float:
        now = self._clock.now()
        if not 0 <= now <= _MAX_CLOCK:
            raise ValueError("schedule clock must return a valid Unix timestamp")
        return now

    def create(self, spec: ScheduleSpec) -> Schedule:
        if not isinstance(spec, ScheduleSpec):
            raise RelayError("invalid_args", "invalid schedule definition")
        with self._records.connect() as db, transaction(db):
            existing = _read_schedule(db, spec.schedule_id)
            if existing is not None:
                if existing.spec != spec:
                    raise RelayError("conflict", "schedule ID belongs to a different definition")
                return existing
            worker = worker_record(db, spec.worker_id)
            if worker is None or worker.project != spec.project or worker.spec is None:
                raise RelayError("not_found", "no configured worker in the schedule project")
            due = math.ceil(self._now()) + spec.interval_s
            db.execute(
                "INSERT INTO managed_schedules VALUES (?, ?, ?, ?, ?, 1, ?)",
                (spec.schedule_id, spec.project, spec.worker_id, spec.interval_s, spec.intent, due),
            )
        log.info("created schedule %s for %s", spec.schedule_id, spec.worker_id)
        return Schedule(spec, True, due)

    def set_enabled(self, schedule_id: str, enabled: bool) -> Schedule:
        if not _name(schedule_id) or type(enabled) is not bool:
            raise RelayError("invalid_args", "invalid schedule ID or enabled state")
        with self._records.connect() as db, transaction(db):
            schedule = _read_schedule(db, schedule_id)
            if schedule is None:
                raise RelayError("not_found", "schedule not found")
            if schedule.enabled == enabled:
                return schedule
            now = self._now()
            due = schedule.next_due_slot
            if enabled:
                due = max(due, math.ceil(now) + schedule.spec.interval_s)
            else:
                # Leave handed-off work active, and fence queued starts even if resumed later.
                db.execute(
                    "UPDATE managed_schedule_runs SET state='cancelled', detail='schedule paused', "
                    "updated_at=max(updated_at, ?) WHERE schedule_id=? AND state='pending'",
                    (now, schedule_id),
                )
                if db.execute(
                    "SELECT 1 FROM managed_schedule_tickets WHERE owns_start=1 LIMIT 1"
                ).fetchone():
                    db.execute(
                        """UPDATE managed_schedule_tickets AS l SET launch_blocked=1
                           WHERE l.owns_start=1 AND EXISTS (
                               SELECT 1 FROM managed_schedule_runs r
                               JOIN managed_launch_jobs j ON j.attempt_id=l.attempt_id
                               WHERE r.run_id=l.run_id AND r.generation=l.generation
                               AND r.schedule_id=? AND r.state='starting'
                               AND j.stage IN ('queued','preparing'))""",
                        (schedule_id,),
                    )
            db.execute(
                "UPDATE managed_schedules SET enabled=?, next_due_slot=? WHERE schedule_id=?",
                (enabled, due, schedule_id),
            )
        log.info("set schedule %s enabled=%s", schedule_id, enabled)
        return Schedule(schedule.spec, enabled, due)

    def scan_due(self, *, limit: int = MAX_PAGE) -> tuple[ScheduleRun, ...]:
        """Reserve at most the latest elapsed slot for each due schedule in this scan."""
        _page_limit(limit)
        runs: list[ScheduleRun] = []
        with self._records.connect() as db, transaction(db):
            now = self._now()
            due = db.execute(
                "SELECT s.* FROM managed_schedules s WHERE enabled=1 AND next_due_slot<=? "
                "AND NOT EXISTS (SELECT 1 FROM managed_schedule_runs r "
                f"WHERE r.schedule_id=s.schedule_id AND r.state IN ({_ACTIVE})) "
                "ORDER BY next_due_slot, schedule_id LIMIT ?",
                (now, limit),
            ).fetchall()
            for row in due:
                interval = row["interval_s"]
                first = row["next_due_slot"]
                slot = first + ((math.floor(now) - first) // interval) * interval
                run_id = new_id(math.floor(now * 1000))
                db.execute(
                    "INSERT INTO managed_schedule_runs "
                    "(run_id, schedule_id, due_slot, generation, state, created_at, updated_at) "
                    "VALUES (?, ?, ?, 1, 'pending', ?, ?)",
                    (run_id, row["schedule_id"], slot, now, now),
                )
                db.execute(
                    "UPDATE managed_schedules SET next_due_slot=? WHERE schedule_id=?",
                    (slot + interval, row["schedule_id"]),
                )
                run = _read_run(db, run_id)
                assert run is not None
                runs.append(run)
        if runs:
            log.info("reserved %d scheduled runs", len(runs))
        return tuple(runs)

    def get_run(self, run_id: str) -> ScheduleRun | None:
        if not valid_id(run_id):
            raise RelayError("invalid_args", "invalid schedule run ID")
        with self._records.connect() as db:
            return _read_run(db, run_id)

    def active_runs(
        self, *, after: str | None = None, limit: int = MAX_PAGE
    ) -> tuple[ScheduleRun, ...]:
        """Page active reservations by run ID for lifecycle reconciliation."""
        _page_limit(limit)
        if after is not None and not valid_id(after):
            raise RelayError("invalid_args", "invalid active run cursor")
        with self._records.connect() as db:
            return tuple(
                _run(row)
                for row in db.execute(
                    f"{_RUN_SELECT} WHERE r.state IN ({_ACTIVE}) AND r.run_id>? "
                    "ORDER BY r.run_id LIMIT ?",
                    (after or "", limit),
                )
            )

    def list_runs(self, schedule_id: str, *, limit: int = MAX_PAGE) -> tuple[ScheduleRun, ...]:
        if not _name(schedule_id):
            raise RelayError("invalid_args", "invalid schedule ID")
        _page_limit(limit)
        with self._records.connect() as db:
            return tuple(
                _run(row)
                for row in db.execute(
                    f"{_RUN_SELECT} WHERE r.schedule_id=? ORDER BY due_slot DESC LIMIT ?",
                    (schedule_id, limit),
                )
            )

    def advance(
        self, ref: RunRef, state: RunState, *, detail: str | None = None
    ) -> ScheduleRun | None:
        """Accept one legal transition from the matching generation."""
        with self._records.connect() as db, transaction(db):
            run = advance_run(db, ref, state, self._now(), detail=detail)
        if run is not None:
            log.info("scheduled run %s generation %d is %s", ref.run_id, ref.generation, state)
        return run

    def retry_run(self, failed_ref: RunRef) -> ScheduleRun:
        """Reserve a new generation of a recorded failed run with the same ID and due slot."""
        if not isinstance(failed_ref, RunRef):
            raise RelayError("invalid_args", "invalid schedule run reference")
        with self._records.connect() as db, transaction(db):
            run = _read_run(db, failed_ref.run_id)
            if run is None:
                raise RelayError("not_found", "scheduled run not found")
            if run.ref.generation > failed_ref.generation:
                return run
            if run.ref != failed_ref or run.state not in {RunState.START_FAILED, RunState.FAILED}:
                raise RelayError("conflict", "retry requires a recorded start or task failure")
            if run.ref.generation == _MAX_GENERATION:
                raise RelayError("conflict", "scheduled run exhausted its retry generations")
            schedule = _read_schedule(db, run.schedule_id)
            assert schedule is not None
            if not schedule.enabled:
                raise RelayError("conflict", "schedule is paused")
            if db.execute(
                f"SELECT 1 FROM managed_schedule_runs WHERE schedule_id=? AND state IN ({_ACTIVE})",
                (run.schedule_id,),
            ).fetchone():
                raise RelayError("conflict", "schedule already has an active run")
            db.execute(
                "UPDATE managed_schedule_runs SET generation=generation+1, state='pending', "
                "detail=NULL, updated_at=max(updated_at, ?) WHERE run_id=?",
                (self._now(), failed_ref.run_id),
            )
            retry = _read_run(db, failed_ref.run_id)
            assert retry is not None
        log.info("retried schedule run %s at generation %d", retry.ref.run_id, retry.ref.generation)
        return retry
