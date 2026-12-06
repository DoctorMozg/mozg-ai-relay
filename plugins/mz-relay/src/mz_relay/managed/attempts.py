"""Durable jobs and current-attempt transitions on the managed board."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from enum import StrEnum
from os import stat_result
from typing import cast

from mz_relay.errors import RelayError
from mz_relay.ext.board_data import release_attempt_claims, transaction
from mz_relay.ids import new_id, valid_id
from mz_relay.managed.config import ControlSelection
from mz_relay.managed.contracts import (
    AttemptRef,
    ControlAction,
    JobState,
    PresenceState,
    ProcessState,
)
from mz_relay.managed.driver import LaunchRequest, ProbeState
from mz_relay.managed.records import (
    ManagedProject,
    ManagedRecords,
    MutationScope,
    _Mutation,
    project_record,
)
from mz_relay.managed.team_data import (
    CurrentAttempt,
    current_attempt,
    pool_allows_work,
    team_records,
    worker_record,
)
from mz_relay.managed.workspace import WorkspaceRequest
from mz_relay.roster import NAME_RE

log = logging.getLogger(__name__)
DEAD = frozenset({ProcessState.EXITED, ProcessState.LOST})
STATUS_PAGE_LIMIT = 64


class LaunchStage(StrEnum):
    QUEUED = "queued"
    PREPARING = "preparing"
    HANDED_OFF = "handed_off"


@dataclass(frozen=True)
class RestartApproval:
    """Exact receipt from the operator authorization boundary."""

    receipt_id: str
    project: str
    old: AttemptRef
    revision: int

    def __post_init__(self) -> None:
        if not valid_id(self.receipt_id) or not isinstance(self.old, AttemptRef):
            raise ValueError("invalid restart approval")
        _validate(self.project, self.revision)


@dataclass(frozen=True)
class StartResult:
    jobs: tuple[str, ...]
    created: bool


@dataclass(frozen=True)
class AttemptStatus:
    attempt: CurrentAttempt
    job_id: str | None
    job: JobState
    reason: str | None
    stage: LaunchStage | None
    owner: str | None
    deadline: float | None
    keeper_pid: int | None
    probe: ProbeState
    ready_epoch: str | None
    ready: bool = False
    presence: PresenceState = PresenceState.OFFLINE


@dataclass(frozen=True)
class PreparedLaunch:
    request: LaunchRequest
    workspace_request: WorkspaceRequest
    checkout_stat: stat_result


def _validate(project: str, revision: int) -> None:
    if not isinstance(project, str) or not NAME_RE.fullmatch(project):
        raise RelayError("invalid_args", "invalid managed project")
    if type(revision) is not int or revision < 0:
        raise RelayError("invalid_args", "invalid managed team revision")


def _project(db: sqlite3.Connection, name: str, revision: int | None = None) -> ManagedProject:
    project = project_record(db, name)
    if project is None:
        raise RelayError("not_found", "managed project does not exist")
    if revision is not None and project.revision != revision:
        raise RelayError("conflict", "managed team revision changed")
    return project


class AttemptRecords:
    def __init__(self, records: ManagedRecords) -> None:
        self.records = records
        with records.connect() as db, transaction(db):
            db.execute("""CREATE TABLE IF NOT EXISTS managed_launch_jobs(
                attempt_id TEXT PRIMARY KEY REFERENCES managed_attempts(attempt_id),
                job_id TEXT NOT NULL UNIQUE, owner TEXT NOT NULL, stage TEXT NOT NULL,
                job TEXT NOT NULL DEFAULT 'pending', reason TEXT, deadline REAL,
                keeper_pid INTEGER, probe TEXT NOT NULL DEFAULT 'unsupported', ready_epoch TEXT)""")
            db.execute("""CREATE TABLE IF NOT EXISTS managed_start_results(
                principal TEXT NOT NULL, operation_id TEXT NOT NULL, jobs TEXT NOT NULL,
                PRIMARY KEY(principal, operation_id),
                FOREIGN KEY (principal, operation_id)
                    REFERENCES managed_mutations(principal, operation_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS managed_restart_receipts(
                receipt_id TEXT PRIMARY KEY, old_attempt TEXT NOT NULL UNIQUE
                    REFERENCES managed_attempts(attempt_id))""")

    @staticmethod
    def _queue(db: sqlite3.Connection, worker: str, revision: int, owner: str) -> str:
        ref = AttemptRef.fresh(worker)
        job_id = new_id()
        db.execute(
            "INSERT INTO managed_attempts (attempt_id, worker_id, revision) VALUES (?, ?, ?)",
            (ref.attempt_id, worker, revision),
        )
        db.execute(
            "INSERT INTO managed_launch_jobs (attempt_id, job_id, owner, stage) "
            "VALUES (?, ?, ?, ?)",
            (ref.attempt_id, job_id, owner, LaunchStage.QUEUED),
        )
        return job_id

    @classmethod
    def _queue_pool(cls, db: sqlite3.Connection, worker: str, revision: int, owner: str) -> str:
        job = cls._queue(db, worker, revision, owner)
        db.execute(
            """UPDATE managed_pool_workers SET spawn_attempt=(
                   SELECT attempt_id FROM managed_launch_jobs WHERE job_id=?
               ) WHERE worker_id=?""",
            (job, worker),
        )
        return job

    @contextmanager
    def spawn_admission(self, ref: AttemptRef) -> Iterator[bool]:
        """Keep a pool cancellation or disable ordered against the actual keeper spawn."""
        with self.records.connect() as db:
            pooled = db.execute(
                "SELECT 1 FROM managed_pool_workers WHERE worker_id=?", (ref.worker_id,)
            ).fetchone()
            if pooled is None:
                yield True
                return
            with transaction(db):
                allowed = db.execute(
                    """SELECT 1 FROM managed_pool_workers s
                       JOIN managed_launch_jobs j ON j.attempt_id=s.spawn_attempt
                       JOIN managed_attempts a USING(attempt_id)
                       JOIN managed_workers w ON w.worker_id=s.worker_id
                       JOIN managed_projects p USING(project)
                       WHERE s.worker_id=? AND s.spawn_attempt=? AND a.is_current=1
                         AND a.process_state=? AND p.revision=a.revision AND j.stage=?""",
                    (ref.worker_id, ref.attempt_id, ProcessState.STARTING, LaunchStage.HANDED_OFF),
                ).fetchone()
                if allowed is None or not pool_allows_work(db, ref.worker_id):
                    yield False
                    return
                yield True
                db.execute(
                    "UPDATE managed_pool_workers SET spawn_attempt=NULL WHERE worker_id=?",
                    (ref.worker_id,),
                )

    def adopt_queued_pool(self, row: AttemptStatus, owner: str) -> AttemptStatus | None:
        """A queued pool intent has never reached keeper preparation."""
        ref = row.attempt.ref
        with self.records.connect() as db, transaction(db):
            if not db.execute(
                """UPDATE managed_launch_jobs SET owner=? WHERE attempt_id=? AND owner=? AND stage=?
                   AND EXISTS (SELECT 1 FROM managed_pool_workers w
                     JOIN managed_attempts a ON a.worker_id=w.worker_id
                     WHERE a.attempt_id=? AND a.is_current=1 AND a.process_state=?)""",
                (
                    owner,
                    ref.attempt_id,
                    row.owner,
                    LaunchStage.QUEUED,
                    ref.attempt_id,
                    ProcessState.STARTING,
                ),
            ).rowcount:
                return None
            return self._hydrate(db, row.attempt)

    def start(
        self,
        project: str,
        revision: int,
        *,
        operation_id: str,
        scope: MutationScope,
        owner: str,
        connection: sqlite3.Connection | None = None,
    ) -> StartResult:
        return self._start(
            project,
            revision,
            None,
            operation_id=operation_id,
            scope=scope,
            owner=owner,
            connection=connection,
        )

    def start_worker(
        self,
        project: str,
        revision: int,
        *,
        worker_id: str,
        operation_id: str,
        scope: MutationScope,
        owner: str,
        connection: sqlite3.Connection | None = None,
        retry_unspawned: AttemptRef | None = None,
    ) -> StartResult:
        """Queue one exact worker under the same revision and operation fence as a team start."""
        if not isinstance(worker_id, str) or not NAME_RE.fullmatch(worker_id):
            raise RelayError("invalid_args", "invalid managed worker identity")
        return self._start(
            project,
            revision,
            worker_id,
            operation_id=operation_id,
            scope=scope,
            owner=owner,
            connection=connection,
            retry_unspawned=retry_unspawned,
        )

    def _start(
        self,
        project: str,
        revision: int,
        worker_id: str | None,
        *,
        operation_id: str,
        scope: MutationScope,
        owner: str,
        connection: sqlite3.Connection | None = None,
        retry_unspawned: AttemptRef | None = None,
    ) -> StartResult:
        _validate(project, revision)
        payload = (ControlAction.START, project, revision)
        mutation = _Mutation.from_input(
            scope, operation_id, payload if worker_id is None else (*payload, worker_id)
        )
        if connection is not None and not connection.in_transaction:
            raise ValueError("exact start admission requires a Board write transaction")
        with (
            self.records.connect() if connection is None else nullcontext(connection) as db,
            transaction(db) if connection is None else nullcontext(),
        ):
            if mutation.replay(db) is not None:
                row = db.execute(
                    "SELECT jobs FROM managed_start_results WHERE principal=? AND operation_id=?",
                    (scope.principal, operation_id),
                ).fetchone()
                return StartResult(tuple(cast(list[str], json.loads(row["jobs"]))), False)
            current = _project(db, project, revision)
            if worker_id is None:
                team = team_records(db, project)
            else:
                exact = worker_record(db, worker_id)
                if (
                    exact is None
                    or exact.project != project
                    or exact.spec is None
                    or db.execute(
                        "SELECT 1 FROM managed_pool_slots WHERE worker_id=?", (worker_id,)
                    ).fetchone()
                ):
                    raise RelayError("not_found", "no configured worker in the managed project")
                team = (exact,)
            selection = ControlSelection(
                ControlAction.START,
                project,
                current.spec.repo_alias,
                frozenset(worker.spec.profile_id for worker in team if worker.spec is not None),
                zone=current.spec.zone,
            )
            scope.require(selection)
            if (
                worker_id is not None
                and db.execute(
                    "SELECT 1 FROM projects WHERE name=? AND archived=1", (project,)
                ).fetchone()
            ):
                raise RelayError("conflict", "managed project is archived")
            jobs = []
            for worker in team:
                attempt = current_attempt(db, worker.worker_id)
                if worker_id is not None:
                    if not (
                        self.can_start_worker(db, worker_id, attempt)
                        or (
                            attempt is not None
                            and attempt.ref == retry_unspawned
                            and self.failed_before_spawn(db, attempt)
                        )
                    ):
                        continue
                elif (
                    attempt is not None and self._hydrate(db, attempt).job is not JobState.RELEASED
                ):
                    continue
                if attempt is not None:
                    db.execute(
                        "UPDATE managed_attempts SET is_current=0 WHERE attempt_id=?",
                        (attempt.ref.attempt_id,),
                    )
                jobs.append(self._queue(db, worker.worker_id, revision, owner))
            if team and not jobs:
                if worker_id is not None:
                    raise RelayError(
                        "conflict", "managed worker is not eligible for an exact start"
                    )
                raise RelayError("conflict", "team already has attempts; use operator restart")
            mutation.record(db, selection, revision)
            db.execute(
                "INSERT INTO managed_start_results VALUES (?, ?, ?)",
                (scope.principal, operation_id, json.dumps(jobs)),
            )
        log.info("queued %d managed starts for %s at revision %d", len(jobs), project, revision)
        return StartResult(tuple(jobs), True)

    def can_start_worker(
        self, db: sqlite3.Connection, worker_id: str, attempt: CurrentAttempt | None
    ) -> bool:
        if attempt is None:
            return (
                db.execute(
                    "SELECT 1 FROM managed_attempts WHERE worker_id=? LIMIT 1", (worker_id,)
                ).fetchone()
                is None
            )
        if (
            attempt.process_state is not ProcessState.EXITED
            or self._hydrate(db, attempt).job is not JobState.RELEASED
        ):
            return False
        # A normal idle release settles these claims in the same transaction as its receipt.
        return (
            db.execute(
                "SELECT 1 FROM tasks WHERE attempt_id=? AND assignee=? "
                "AND state='in_progress' LIMIT 1",
                (attempt.ref.attempt_id, worker_id),
            ).fetchone()
            is None
        )

    def failed_before_spawn(self, db: sqlite3.Connection, attempt: CurrentAttempt) -> bool:
        row = self._hydrate(db, attempt)
        return (
            attempt.process_state is ProcessState.EXITED
            and row.job is JobState.FAILED
            and (
                row.stage is LaunchStage.PREPARING
                or (row.stage is LaunchStage.QUEUED and attempt.workspace_path is None)
            )
            and row.reason == "launch_preparation_failed"
            and db.execute(
                "SELECT 1 FROM tasks WHERE attempt_id=? AND assignee=? "
                "AND state='in_progress' LIMIT 1",
                (attempt.ref.attempt_id, attempt.ref.worker_id),
            ).fetchone()
            is None
        )

    def restart(self, approval: RestartApproval, *, owner: str, now: float) -> str:
        with self.records.connect() as db, transaction(db):
            _project(db, approval.project, approval.revision)
            if (
                db.execute(
                    "SELECT 1 FROM managed_restart_receipts WHERE receipt_id=? OR old_attempt=?",
                    (approval.receipt_id, approval.old.attempt_id),
                ).fetchone()
                is not None
            ):
                raise RelayError("conflict", "restart approval already consumed")
            worker = worker_record(db, approval.old.worker_id)
            current = current_attempt(db, approval.old.worker_id)
            if (
                worker is None
                or worker.project != approval.project
                or worker.spec is None
                or current is None
                or current.ref != approval.old
                or current.process_state not in DEAD
            ):
                raise RelayError(
                    "conflict", "restart requires the exact current confirmed dead attempt"
                )
            db.execute(
                "UPDATE managed_attempts SET is_current=0 WHERE attempt_id=?",
                (current.ref.attempt_id,),
            )
            release_attempt_claims(db, approval.old, now)
            pool = db.execute(
                """SELECT p.maximum,
                          (SELECT count(*) FROM managed_pool_slots peers
                           LEFT JOIN managed_attempts a
                             ON a.worker_id=peers.worker_id AND a.is_current=1
                           WHERE (peers.project,peers.pool)=(s.project,s.pool)
                             AND (a.process_state IN ('starting','running')
                                  OR peers.reservation_operation IS NOT NULL
                                  OR (peers.ordinal>p.maximum AND EXISTS (
                                      SELECT 1 FROM tasks t WHERE t.project=peers.project
                                        AND t.assignee=peers.worker_id
                                        AND t.state IN ('in_progress','review')
                                  )))) AS occupied
                   FROM managed_pool_slots s JOIN managed_worker_pools p
                     ON (p.project,p.name)=(s.project,s.pool) WHERE s.worker_id=?""",
                (worker.worker_id,),
            ).fetchone()
            if pool is not None:
                if (
                    not pool_allows_work(db, worker.worker_id)
                    or pool["occupied"] >= pool["maximum"]
                ):
                    raise RelayError("conflict", "managed pool cannot admit an approved restart")
                job = self._queue_pool(db, worker.worker_id, approval.revision, owner)
            else:
                job = self._queue(db, worker.worker_id, approval.revision, owner)
            db.execute(
                "INSERT INTO managed_restart_receipts VALUES (?, ?)",
                (approval.receipt_id, approval.old.attempt_id),
            )
        log.info("queued approved restart for %s", approval.old.worker_id)
        return job

    @staticmethod
    def _hydrate(db: sqlite3.Connection, attempt: CurrentAttempt) -> AttemptStatus:
        row = db.execute(
            "SELECT * FROM managed_launch_jobs WHERE attempt_id=?", (attempt.ref.attempt_id,)
        ).fetchone()
        if row is None:
            return AttemptStatus(
                attempt,
                None,
                JobState.FAILED,
                "no_launch_record",
                None,
                None,
                None,
                None,
                ProbeState.UNSUPPORTED,
                None,
            )
        return AttemptStatus(
            attempt,
            row["job_id"],
            JobState(row["job"]),
            row["reason"],
            LaunchStage(row["stage"]),
            row["owner"],
            row["deadline"],
            row["keeper_pid"],
            ProbeState(row["probe"]),
            row["ready_epoch"],
        )

    def status(
        self, project: str, *, after: str | None = None, limit: int = STATUS_PAGE_LIMIT
    ) -> tuple[AttemptStatus, ...]:
        """Read one page of desired current attempts in stable worker ID order."""
        if type(limit) is not int or not 1 <= limit <= STATUS_PAGE_LIMIT:
            raise RelayError("invalid_args", "invalid attempt status limit")
        if after is not None and (not isinstance(after, str) or not NAME_RE.fullmatch(after)):
            raise RelayError("invalid_args", "invalid attempt status cursor")
        with self.records.connect() as db:
            db.execute("BEGIN")
            _project(db, project)
            workers = db.execute(
                "SELECT w.worker_id FROM managed_workers w "
                "JOIN managed_attempts a ON a.worker_id=w.worker_id AND a.is_current=1 "
                "LEFT JOIN managed_pool_workers s ON s.worker_id=w.worker_id "
                "WHERE w.project=? AND COALESCE(w.profile_id,s.profile_id) IS NOT NULL "
                "AND w.worker_id>? "
                "ORDER BY w.worker_id LIMIT ?",
                (project, after or "", limit),
            )
            return tuple(
                self._hydrate(db, attempt)
                for row in workers
                if (attempt := current_attempt(db, row["worker_id"])) is not None
            )

    def exact(self, project: str, revision: int, ref: AttemptRef) -> AttemptStatus:
        with self.records.connect() as db:
            db.execute("BEGIN")
            _project(db, project, revision)
            worker = worker_record(db, ref.worker_id)
            current = current_attempt(db, ref.worker_id)
            if worker is None or worker.project != project or current is None or current.ref != ref:
                raise RelayError("conflict", "managed attempt is no longer current")
            return self._hydrate(db, current)

    def has_live_claim(self, ref: AttemptRef, now: float) -> bool:
        with self.records.connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM tasks WHERE attempt_id=? AND assignee=? "
                    "AND state='in_progress' AND lease_until>? LIMIT 1",
                    (ref.attempt_id, ref.worker_id, now),
                ).fetchone()
                is not None
            )

    def _check_handoff(
        self, db: sqlite3.Connection, attempt: CurrentAttempt, prepared: PreparedLaunch | None
    ) -> None:
        """Runtime hook for checking the durable source of a queued start."""

    def transition(
        self,
        previous: AttemptStatus,
        update: AttemptStatus,
        now: float,
        *,
        prepared: PreparedLaunch | None = None,
    ) -> bool:
        """Share the board's BEGIN IMMEDIATE fence with identity and delivery settlement."""
        ref = previous.attempt.ref
        with self.records.connect() as db, transaction(db):
            attempt = current_attempt(db, ref.worker_id)
            if attempt is None or attempt.ref != ref or self._hydrate(db, attempt) != previous:
                return False
            if update.attempt.ref != ref or update.job_id != previous.job_id:
                raise ValueError("transition cannot change attempt or job identity")
            if (
                update.job is JobState.RELEASED
                and previous.job is JobState.FAILED
                and db.execute(
                    "SELECT 1 FROM managed_pool_slots WHERE worker_id=?", (ref.worker_id,)
                ).fetchone()
                is not None
            ):
                # Close the process without turning the failure into an automatic retry.
                update = replace(update, job=JobState.FAILED, reason=previous.reason)
            updated = update.attempt
            if previous.stage is LaunchStage.PREPARING and update.stage is LaunchStage.HANDED_OFF:
                worker = worker_record(db, ref.worker_id)
                assert worker is not None
                _project(db, worker.project, attempt.revision)
                self._check_handoff(db, attempt, prepared)
            if update != previous:
                db.execute(
                    "UPDATE managed_attempts SET process_state=?, native_state=?, "
                    "native_session_id=?, workspace_path=? WHERE attempt_id=?",
                    (
                        updated.process_state,
                        updated.native_state,
                        updated.native_session_id,
                        updated.workspace_path,
                        ref.attempt_id,
                    ),
                )
                db.execute(
                    "UPDATE managed_launch_jobs SET job=?, reason=?, stage=?, deadline=?, "
                    "keeper_pid=?, probe=?, ready_epoch=? WHERE attempt_id=?",
                    (
                        update.job,
                        update.reason,
                        update.stage,
                        update.deadline,
                        update.keeper_pid,
                        update.probe,
                        update.ready_epoch,
                        ref.attempt_id,
                    ),
                )
            changed = db.total_changes
            if update.job in {JobState.FAILED, JobState.RELEASED, JobState.STOPPED}:
                release_attempt_claims(db, ref, now)
            if update.attempt.process_state is not ProcessState.STARTING:
                db.execute(
                    "UPDATE managed_pool_slots SET reservation_principal=NULL,"
                    "reservation_operation=NULL WHERE worker_id=? "
                    "AND reservation_operation IS NOT NULL",
                    (ref.worker_id,),
                )
                db.execute(
                    "UPDATE managed_pool_workers SET spawn_attempt=NULL "
                    "WHERE worker_id=? AND spawn_attempt=?",
                    (ref.worker_id, ref.attempt_id),
                )
            return update != previous or db.total_changes != changed
