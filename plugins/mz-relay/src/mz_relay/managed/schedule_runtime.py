"""Admit due schedules into the ordinary managed worker and Board workflow."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict
from typing import TYPE_CHECKING

from mz_relay.errors import RelayError
from mz_relay.ext import board_data
from mz_relay.ids import new_id
from mz_relay.managed.attempts import DEAD
from mz_relay.managed.contracts import (
    AttemptRef,
    ControlAction,
    ProcessState,
    WorkerAction,
    WorkerSpec,
)
from mz_relay.managed.records import ManagedProject, MutationScope, project_record
from mz_relay.managed.schedules import (
    RunRef,
    RunState,
    ScheduleRecords,
    ScheduleRun,
    ScheduleSpec,
    _read_run,
    _read_schedule,
    advance_run,
)
from mz_relay.managed.team_data import current_attempt, worker_record
from mz_relay.roster import NAME_RE
from mz_relay.service import _Args

if TYPE_CHECKING:
    from mz_relay.managed.control import ControlDeps

log = logging.getLogger(__name__)
_BATCH = 8
_RUN_PAGE = 16
_ACTIONS = {
    "schedule_create": {"schedule_id", "project", "worker_id", "interval_s", "intent"},
    "schedule_pause": {"schedule_id"},
    "schedule_resume": {"schedule_id"},
    "schedule_runs": {"schedule_id", "limit"},
    "schedule_retry": {"run_id", "generation"},
}


class ScheduleRuntime:
    def __init__(self, deps: ControlDeps) -> None:
        self.deps = deps
        self.records = ScheduleRecords(deps.records, deps.clock)
        self._after: str | None = None

    def operator(self, action: str, arguments: Mapping[str, object]) -> dict[str, object]:
        fields = _ACTIONS.get(action)
        if fields is None or arguments.keys() - fields:
            raise RelayError("invalid_args", "unsupported schedule action or arguments")
        args = _Args(action, arguments)
        if action == "schedule_retry":
            ref = RunRef(args.message_id("run_id"), args.integer("generation", 1, 2**63 - 1))
            return self._card(self.records.retry_run(ref))
        schedule_id = args.text("schedule_id")
        if action == "schedule_create":
            try:
                spec = ScheduleSpec(
                    schedule_id,
                    args.text("project"),
                    args.text("worker_id"),
                    args.integer("interval_s", 1, 2**31 - 1),
                    args.text("intent"),
                )
            except ValueError as error:
                raise RelayError("invalid_args", str(error)) from error
            with self.deps.records.connect() as db:
                self._target(db, spec.project, spec.worker_id)
            schedule = self.records.create(spec)
        elif action in {"schedule_pause", "schedule_resume"}:
            schedule = self.records.set_enabled(schedule_id, action == "schedule_resume")
        else:
            if not NAME_RE.fullmatch(schedule_id):
                raise RelayError("invalid_args", "invalid schedule ID")
            with self.deps.records.connect() as db:
                stored = _read_schedule(db, schedule_id)
            if stored is None:
                raise RelayError("not_found", "schedule not found")
            limit = args.integer("limit", 1, _RUN_PAGE, _RUN_PAGE)
            return {
                "schedule": asdict(stored),
                "runs": [
                    self._card(run) for run in self.records.list_runs(schedule_id, limit=limit)
                ],
            }
        return asdict(schedule)

    def _card(self, run: ScheduleRun) -> dict[str, object]:
        with self.deps.records.connect() as db:
            link = db.execute(
                "SELECT ticket_id, attempt_id FROM managed_schedule_tickets "
                "WHERE run_id=? AND generation=?",
                (run.ref.run_id, run.ref.generation),
            ).fetchone()
        card = asdict(run)
        del card["intent"]
        card["ticket_id"] = link["ticket_id"] if link is not None else None
        card["attempt_id"] = link["attempt_id"] if link is not None else None
        return card

    def _target(
        self, db: sqlite3.Connection, project: str, worker: str
    ) -> tuple[ManagedProject, WorkerSpec]:
        desired = project_record(db, project)
        member = worker_record(db, worker)
        if (
            desired is None
            or member is None
            or member.spec is None
            or member.project != project
            or not board_data.may_claim(db, project, worker)
            or WorkerAction.UPDATE not in member.spec.grants.actions
        ):
            raise RelayError(
                "not_allowed", "scheduled worker cannot claim and report in the project"
            )
        config = self.deps.config()
        if not config.operator_configured:
            raise RelayError("not_allowed", "schedule requires a configured operator capability")
        config.resolve_repository(desired.spec)
        config.resolve_profile(member.spec)
        return desired, member.spec

    def reconcile(self) -> bool:
        """Reserve a bounded page and resume exact durable work from that queue."""
        if not self.has_background_work():
            return False
        due = self.records.scan_due(limit=_BATCH)
        page = self.records.active_runs(after=self._after, limit=_BATCH)
        self._after = page[-1].ref.run_id if len(page) == _BATCH else None
        changed = bool(due)
        for observed in page:
            with self.deps.records.connect() as db, board_data.transaction(db):
                run = _read_run(db, observed.ref.run_id)
                if run is None or run.ref != observed.ref:
                    continue
                if run.state is RunState.PENDING:
                    changed = self._admit(db, run) or changed
                elif run.state in {RunState.STARTING, RunState.RUNNING}:
                    changed = self._settle(db, run) or changed
        return changed

    def has_background_work(self) -> bool:
        with self.deps.records.connect() as db:
            return bool(
                db.execute(
                    """SELECT EXISTS(SELECT 1 FROM managed_schedules WHERE enabled=1)
                    OR EXISTS(SELECT 1 FROM managed_schedule_runs
                              WHERE state IN ('pending','starting','running'))"""
                ).fetchone()[0]
            )

    def _admit(self, db: sqlite3.Connection, run: ScheduleRun) -> bool:
        schedule = _read_schedule(db, run.schedule_id)
        if schedule is None or not schedule.enabled:
            return False
        current = current_attempt(db, run.worker_id)
        owns_start = False
        try:
            desired, spec = self._target(db, run.project, run.worker_id)
            revision = desired.revision
            if current is not None and current.process_state in {
                ProcessState.STARTING,
                ProcessState.RUNNING,
            }:
                if (
                    current.process_state is ProcessState.STARTING
                    or self.deps.store.managed_closing(current.ref)
                ):
                    return False
                ref = current.ref
            else:
                if not self.deps.supervisor.attempts.can_start_worker(db, run.worker_id, current):
                    raise RelayError(
                        "conflict",
                        "scheduled worker cannot start without operator restart approval",
                    )
                scope = MutationScope(
                    "user",
                    lambda selection: (
                        selection.action is ControlAction.START
                        and selection.project == run.project
                        and selection.repo_alias == desired.spec.repo_alias
                        and selection.profile_ids == frozenset({spec.profile_id})
                    ),
                )
                self.deps.supervisor.start_worker(
                    run.project,
                    revision,
                    worker_id=run.worker_id,
                    operation_id=new_id(),
                    scope=scope,
                    connection=db,
                )
                queued = current_attempt(db, run.worker_id)
                assert queued is not None
                ref = queued.ref
                owns_start = True
        except RelayError as error:
            now = self.deps.clock.now()
            advance_run(db, run.ref, RunState.STARTING, now)
            advance_run(db, run.ref, RunState.START_FAILED, now, detail=str(error))
            log.info("scheduled run %s could not be admitted: %s", run.ref.run_id, error.code)
            return True

        now = self.deps.clock.now()
        ticket = self._post(db, run, now)
        db.execute(
            """INSERT INTO managed_schedule_tickets
               (run_id,generation,ticket_id,attempt_id,revision,designation_version,owns_start)
               VALUES (?,?,?,?,?,1,?)""",
            (
                run.ref.run_id,
                run.ref.generation,
                ticket,
                ref.attempt_id,
                revision,
                owns_start,
            ),
        )
        advance_run(db, run.ref, RunState.STARTING, now)
        log.info(
            "scheduled run %s generation %d reserved %s", run.ref.run_id, run.ref.generation, ticket
        )
        return True

    @staticmethod
    def _post(db: sqlite3.Connection, run: ScheduleRun, now: float) -> str:
        n = db.execute(
            "SELECT coalesce(max(n), 0) + 1 FROM tasks WHERE project=?", (run.project,)
        ).fetchone()[0]
        ticket = f"{run.project}-{n}"
        db.execute(
            """INSERT INTO tasks(id,project,n,title,body,acceptance,state,creator,
                                  designated_worker,created_at,updated_at)
               VALUES (?,?,?,?,?,?,'open','user',?,?,?)""",
            (
                ticket,
                run.project,
                n,
                f"Scheduled task: {run.schedule_id}",
                run.intent,
                f"Report the result for run {run.ref.run_id} generation {run.ref.generation} "
                "through the normal Board review workflow.",
                run.worker_id,
                now,
                now,
            ),
        )
        board_data.add_event(db, ticket, now, "user", "schedule_posted", run.ref.run_id)
        return ticket

    def _settle(self, db: sqlite3.Connection, run: ScheduleRun) -> bool:
        link = db.execute(
            """SELECT l.*, t.state AS ticket_state, t.designated_worker, t.assignee,
                      a.is_current, a.process_state, j.reason
               FROM managed_schedule_tickets l JOIN tasks t ON t.id=l.ticket_id
               LEFT JOIN managed_attempts a ON a.attempt_id=l.attempt_id
               LEFT JOIN managed_launch_jobs j ON j.attempt_id=a.attempt_id
               WHERE l.run_id=? AND l.generation=?""",
            (run.ref.run_id, run.ref.generation),
        ).fetchone()
        now = self.deps.clock.now()
        failure = RunState.START_FAILED if run.state is RunState.STARTING else RunState.FAILED
        if link is None:
            advance_run(
                db, run.ref, failure, now, detail="Scheduled run has no linked Board ticket."
            )
            return True
        state = link["ticket_state"]
        from_worker = (
            link["designated_worker"] == run.worker_id and link["assignee"] == run.worker_id
        )
        if (
            state == "done"
            and from_worker
            and link["outcome"] == "submitted"
            and run.state is RunState.RUNNING
        ):
            advance_run(
                db,
                run.ref,
                RunState.SUCCEEDED,
                now,
                detail=link["report"] or "The assigned worker's report was approved.",
            )
            return True
        if state == "review" and from_worker and link["outcome"] == "submitted":
            return False
        if link["outcome"] == "released":
            reason = link["report"] or "The assigned worker released the scheduled ticket."
        elif state in {"done", "cancelled"} or link["designated_worker"] != run.worker_id:
            reason = "The scheduled ticket closed or changed assignment without an approved report."
        elif not link["is_current"] or link["process_state"] in DEAD:
            reason = (
                "The schedule was paused before launch."
                if link["launch_blocked"]
                else link["reason"] or "The assigned managed attempt is no longer active."
            )
        else:
            return False
        advance_run(db, run.ref, failure, now, detail=reason)
        if state not in {"done", "cancelled"} and link["designated_worker"] == run.worker_id:
            board_data.set_state(db, link["ticket_id"], "cancelled", now, keep_assignee=False)
        board_data.add_event(db, link["ticket_id"], now, "user", "schedule_failed", reason)
        return True

    def check_handoff(self, db: sqlite3.Connection, ref: AttemptRef) -> None:
        row = db.execute(
            """SELECT l.*, r.state, r.generation AS current_generation, s.enabled, s.project
               FROM managed_schedule_tickets l JOIN managed_schedule_runs r USING(run_id)
               JOIN managed_schedules s USING(schedule_id)
               WHERE l.attempt_id=? AND l.owns_start=1""",
            (ref.attempt_id,),
        ).fetchone()
        if row is None:
            return
        desired, _ = self._target(db, row["project"], ref.worker_id)
        task = board_data.any_task(db, row["ticket_id"])
        if (
            not row["enabled"]
            or row["launch_blocked"]
            or row["state"] != RunState.STARTING
            or row["generation"] != row["current_generation"]
            or row["revision"] != desired.revision
            or task["project"] != row["project"]
            or task["state"] != "open"
            or task["assignee"] is not None
            or task["designated_worker"] != ref.worker_id
            or task["version"] != row["designation_version"]
            or not board_data.ready(db, row["ticket_id"])
        ):
            raise RelayError("conflict", "scheduled start is no longer eligible")

    def has_pending(self, ref: AttemptRef) -> bool:
        with self.deps.records.connect() as db:
            return (
                db.execute(
                    """SELECT 1 FROM managed_schedule_tickets l JOIN tasks t ON t.id=l.ticket_id
                   JOIN managed_schedule_runs r USING(run_id)
                   WHERE l.attempt_id=? AND l.generation=r.generation AND t.state='open'
                   AND t.designated_worker=? AND r.state IN ('starting','running')
                   AND l.outcome IS NOT 'released' LIMIT 1""",
                    (ref.attempt_id, ref.worker_id),
                ).fetchone()
                is not None
            )
