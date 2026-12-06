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
from mz_relay.managed import schedule_board
from mz_relay.managed.attempts import DEAD
from mz_relay.managed.contracts import (
    AttemptRef,
    ControlAction,
    JobState,
    ProcessState,
    WorkerAction,
    WorkerSpec,
)
from mz_relay.managed.driver import DeliveryAcceptance
from mz_relay.managed.keeper_client import KeeperError, KeeperUnavailable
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
_DELIVERY_RETRY_S = 5
_MAX_DELIVERY_TRIES = 3
_UNREACHABLE = "unreachable"
# probe_timed_out is eligible for a fresh probe on the same attempt.
_TERMINAL_READINESS_FAILURES = frozenset(
    {"registration_timeout", "probe_failed", "probe_unsupported"}
)
_DELIVERY_FAILURES = {
    DeliveryAcceptance.UNSUPPORTED: "The assigned Keeper does not support scheduled delivery.",
    DeliveryAcceptance.REJECTED: "The assigned Keeper repeatedly rejected scheduled delivery.",
    _UNREACHABLE: "The assigned Keeper could not be reached for scheduled delivery.",
}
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
                """SELECT l.ticket_id, l.attempt_id, d.acceptance
                   FROM managed_schedule_tickets l
                   LEFT JOIN managed_schedule_deliveries d USING(run_id, generation)
                   WHERE l.run_id=? AND l.generation=?""",
                (run.ref.run_id, run.ref.generation),
            ).fetchone()
        card = asdict(run)
        del card["intent"]
        card["ticket_id"] = link["ticket_id"] if link is not None else None
        card["attempt_id"] = link["attempt_id"] if link is not None else None
        card["delivery"] = link["acceptance"] if link is not None else None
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
        config.resolve_profile(member.spec, zone=desired.spec.zone)
        return desired, member.spec

    def reconcile(self) -> bool:
        """Reconcile a bounded page under the project fence shared with MCP attestation."""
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
            if run.state in {RunState.PENDING, RunState.STARTING}:
                changed = self._deliver(run.ref) or changed
        return changed

    def _deliver(self, run: RunRef) -> bool:
        now = self.deps.clock.now()
        with self.deps.records.connect() as db, board_data.transaction(db):
            row = db.execute(
                """SELECT l.attempt_id, s.worker_id, s.project, d.run_id AS receipt,
                          d.acceptance, coalesce(d.tries, 0) AS tries, j.job, j.reason
                   FROM managed_schedule_tickets l JOIN managed_schedule_runs r USING(run_id)
                   JOIN managed_schedules s USING(schedule_id)
                   LEFT JOIN managed_schedule_deliveries d USING(run_id, generation)
                   LEFT JOIN managed_launch_jobs j ON j.attempt_id=l.attempt_id
                   WHERE l.run_id=? AND l.generation=? AND r.generation=l.generation
                   AND r.state='starting' AND (d.run_id IS NULL OR d.retry_at<=?)""",
                (run.run_id, run.generation, now),
            ).fetchone()
            if row is None:
                return False
            ref = AttemptRef(row["worker_id"], row["attempt_id"])
            task = schedule_board.assignment(db, ref)
            if task is None or (task["run_id"], task["generation"]) != (
                run.run_id,
                run.generation,
            ):
                return False
            tries = row["tries"]
            if tries >= _MAX_DELIVERY_TRIES:
                # The last reserved call lost its result. A new delivery ID is unsafe.
                db.execute(
                    """UPDATE managed_schedule_deliveries SET acceptance=?, retry_at=NULL
                       WHERE run_id=? AND generation=?""",
                    (DeliveryAcceptance.UNKNOWN, run.run_id, run.generation),
                )
                return True
            try:
                desired, _ = self._target(db, row["project"], ref.worker_id)
                ready = self.deps.supervisor.ready_for_handoff(
                    row["project"], desired.revision, ref
                )
                if not ready and (
                    not tries
                    or row["job"] != JobState.FAILED
                    or (
                        row["reason"] in _TERMINAL_READINESS_FAILURES
                        and not self.deps.supervisor.observed_readiness_failure(ref, row["reason"])
                    )
                ):
                    return False
            except RelayError as error:
                log.debug("scheduled handoff %s unavailable: %s", run.run_id, error.code)
                return False

            uncertain = row["receipt"] is not None and row["acceptance"] in {
                None,
                DeliveryAcceptance.UNKNOWN,
            }
            tries += 1
            # Reserve before the call so even a crash after sending consumes this try.
            db.execute(
                """INSERT INTO managed_schedule_deliveries
                   (run_id, generation, acceptance, retry_at, tries) VALUES (?, ?, NULL, ?, ?)
                   ON CONFLICT(run_id, generation) DO UPDATE SET
                   acceptance=NULL, retry_at=excluded.retry_at, tries=excluded.tries""",
                (run.run_id, run.generation, now + _DELIVERY_RETRY_S, tries),
            )

        # The stable key lets the same exact Keeper return evidence after a lost reply.
        body = (
            f"Scheduled run {run.run_id}, generation {run.generation}. "
            f"Claim Board ticket {task['id']} and submit the result through Board review."
        )
        # A previously verified route can disappear during its retry window.
        # Count definitive failures without sending to a Keeper that lost readiness.
        retry = True
        acceptance: str = DeliveryAcceptance.UNKNOWN if uncertain else _UNREACHABLE
        if ready:
            try:
                keeper = self.deps.supervisor.deps.keeper(ref)
                acceptance = keeper.deliver(f"{run.run_id}-{run.generation}", body, source="user")
                retry = False
            except KeeperUnavailable:
                log.debug("Keeper unreachable before schedule request %s", run.run_id)
            except (KeeperError, OSError, ValueError):
                acceptance = DeliveryAcceptance.UNKNOWN
        if acceptance == DeliveryAcceptance.UNSUPPORTED and uncertain:
            # Unsupported does not consult the Keeper's prior delivery receipt.
            acceptance = DeliveryAcceptance.UNKNOWN
        now = self.deps.clock.now()
        retry_at = (
            now + _DELIVERY_RETRY_S
            if tries < _MAX_DELIVERY_TRIES and (retry or acceptance == DeliveryAcceptance.REJECTED)
            else None
        )
        with self.deps.records.connect() as db, board_data.transaction(db):
            if not db.execute(
                """UPDATE managed_schedule_deliveries SET acceptance=?, retry_at=?
                   WHERE run_id=? AND generation=? AND tries=? AND acceptance IS NULL""",
                (acceptance, retry_at, run.run_id, run.generation, tries),
            ).rowcount:
                return False
            if retry_at is None and acceptance in _DELIVERY_FAILURES:
                current = _read_run(db, run.run_id)
                if (
                    current is not None
                    and current.ref == run
                    and current.state is RunState.STARTING
                ):
                    self._settle(db, current)
        log.info("scheduled handoff %s generation %d: %s", run.run_id, run.generation, acceptance)
        return True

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
            f"""SELECT l.*, t.state AS ticket_state, t.designated_worker, t.assignee,
                       t.attempt_id AS claim_attempt, t.lease_until, t.version AS ticket_version,
                       {schedule_board.REASSIGNED} AS reassigned,
                       {schedule_board.ORIGINAL_VERSION} AS original_version,
                       {schedule_board.RELEASED_VERSION} AS released_version,
                      a.is_current, a.process_state, a.worker_id AS attempt_worker,
                      j.job, j.reason,
                      d.run_id AS delivery_receipt, d.acceptance, d.retry_at
               FROM managed_schedule_tickets l JOIN tasks t ON t.id=l.ticket_id
               LEFT JOIN managed_schedule_deliveries d USING(run_id, generation)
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
            state == "review"
            and not link["reassigned"]
            and from_worker
            and link["claim_attempt"] == link["attempt_id"]
            and link["outcome"] == "submitted"
        ):
            return False
        if (
            run.state is RunState.STARTING
            and link["delivery_receipt"] is not None
            and link["acceptance"] in {None, DeliveryAcceptance.UNKNOWN}
            and state not in {"done", "cancelled"}
            and link["is_current"]
        ):
            # Keep the slot until exact pickup, an operator closes its ticket, or the
            # current attempt changes. A grant or designation edit proves no outcome.
            return False
        if link["outcome"] == "released":
            reason = link["report"] or "The assigned worker released the scheduled ticket."
        elif (
            state in {"done", "cancelled", "review"}
            or link["reassigned"]
            or link["designated_worker"] != run.worker_id
            or (run.state is RunState.STARTING and not link["original_version"])
            or (state == "open" and run.state is RunState.RUNNING)
            or (state == "in_progress" and link["claim_attempt"] != link["attempt_id"])
        ):
            reason = "The scheduled ticket closed or changed assignment without an approved report."
        elif not link["is_current"] or link["process_state"] in DEAD:
            reason = (
                "The schedule was paused before launch."
                if link["launch_blocked"]
                else link["reason"] or "The assigned managed attempt is no longer active."
            )
        elif (
            run.state is RunState.STARTING
            and state == "open"
            and link["assignee"] is None
            and link["claim_attempt"] is None
            and link["lease_until"] is None
        ):
            if link["retry_at"] is None and link["acceptance"] in _DELIVERY_FAILURES:
                reason = _DELIVERY_FAILURES[link["acceptance"]]
            elif (
                link["delivery_receipt"] is None
                and link["attempt_worker"] == run.worker_id
                and link["process_state"] == ProcessState.RUNNING
                and link["job"] == JobState.FAILED
                and link["reason"] in _TERMINAL_READINESS_FAILURES
                and self.deps.supervisor.observed_readiness_failure(
                    AttemptRef(run.worker_id, link["attempt_id"]), link["reason"]
                )
            ):
                reason = f"The assigned managed attempt did not become ready ({link['reason']})."
            else:
                return False
        else:
            return False
        advance_run(db, run.ref, failure, now, detail=reason)
        if (
            state not in {"done", "cancelled"}
            and link["designated_worker"] == run.worker_id
            and not link["reassigned"]
            and (
                link["ticket_version"] == link["designation_version"]
                or (run.state is RunState.STARTING and link["original_version"])
                or (run.state is RunState.RUNNING and link["released_version"])
                or (
                    run.state is RunState.RUNNING
                    and from_worker
                    and link["claim_attempt"] == link["attempt_id"]
                )
            )
        ):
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
