"""Admit a managed start only for a current, operator-enrolled inbox batch."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import Callable
from typing import cast

from mz_relay.envelope import Status
from mz_relay.errors import RelayError
from mz_relay.ext import board_watchers
from mz_relay.ext.board_data import transaction
from mz_relay.ids import new_id
from mz_relay.managed.attempts import PreparedLaunch
from mz_relay.managed.config import ControlSelection, ManagedConfig, ManagedConfigError
from mz_relay.managed.contracts import AttemptRef, ControlAction, WorkerSpec
from mz_relay.managed.control import ControlDeps
from mz_relay.managed.records import ManagedProject, MutationScope, project_record
from mz_relay.managed.resources import ResourceRequest, resolve_resources
from mz_relay.managed.team_data import current_attempt, worker_record
from mz_relay.managed.workspace import WorkspaceRequest, verify_prepared_workspace
from mz_relay.roster import BOARD_SIGNAL_SOURCE, USER_NAME, Roster

log = logging.getLogger(__name__)
_BATCH = 8
_RETRY_S = 10
_MAX_TRIES = 3
_PICKUP = frozenset({Status.QUEUED, Status.FALLBACK})

type MessageKey = tuple[str, str]


def _keys(encoded: str) -> set[MessageKey]:
    return {(source, identity) for source, identity in cast(list[list[str]], json.loads(encoded))}


class ManagedInboxWake:
    def __init__(self, deps: ControlDeps, roster: Callable[[ManagedConfig], Roster]) -> None:
        self.deps = deps
        self._roster = roster
        self._after = ""
        with deps.records.connect() as db, transaction(db):
            db.execute("""CREATE TABLE IF NOT EXISTS managed_inbox_wakes(
                worker_id TEXT PRIMARY KEY REFERENCES managed_workers(worker_id),
                attempt_id TEXT UNIQUE REFERENCES managed_attempts(attempt_id),
                batch TEXT NOT NULL, admitted TEXT NOT NULL,
                tries INTEGER NOT NULL, changed_at REAL NOT NULL, reason TEXT
            )""")
            queued = db.execute(
                """SELECT w.worker_id,w.attempt_id FROM managed_inbox_wakes w
                   JOIN managed_launch_jobs j USING(attempt_id) WHERE j.stage='queued'""",
            ).fetchall()
            for row in queued:
                deps.supervisor.adopt_inbox_queue(
                    db, AttemptRef(row["worker_id"], row["attempt_id"])
                )

    def reconcile(self) -> bool:
        """Called under the project fence so changes to worker eligibility serialize with starts."""
        try:
            config = self.deps.config()
        except ManagedConfigError:
            return False
        if not config.operator_configured or not config.inbox_wake_workers:
            return False
        workers = sorted(worker for worker in config.inbox_wake_workers if worker > self._after)
        page = workers[:_BATCH]
        self._after = page[-1] if len(page) == _BATCH else ""
        if not page:
            return False
        roster = self._roster(config)
        changed = False
        for worker in page:
            changed = self._admit(worker, config, roster) or changed
        return changed

    def _authorized_mail(
        self, db: sqlite3.Connection, roster: Roster, worker: str, now: float
    ) -> dict[MessageKey, Status]:
        allowed = {}
        for key, status in self.deps.store.managed_wake_mail(worker, now).items():
            source, identity = key
            if source == BOARD_SIGNAL_SOURCE:
                row = self.deps.store.get(source, identity)
                target = roster.agents.get(worker)
                if (
                    row is not None
                    and target is not None
                    and board_watchers.admits(db, target, row.envelope.body)
                ):
                    allowed[key] = status
                continue
            caller = roster.agents.get(source)
            if roster.allows_inbound(worker, source) and (
                source == USER_NAME or (caller is not None and worker in caller.may_send_to)
            ):
                allowed[key] = status
        return allowed

    def _admit(self, worker: str, config: ManagedConfig, roster: Roster) -> bool:
        now = self.deps.clock.now()
        with self.deps.records.connect() as db, transaction(db):
            mail = self._authorized_mail(db, roster, worker, now)
            eligible = {key for key, status in mail.items() if status in _PICKUP}
            if not eligible:
                return False
            row = db.execute(
                "SELECT * FROM managed_inbox_wakes WHERE worker_id=?", (worker,)
            ).fetchone()
            current = current_attempt(db, worker)
            attempts = self.deps.supervisor.attempts
            retry = (
                current.ref
                if current is not None
                and row is not None
                and row["attempt_id"] == current.ref.attempt_id
                and attempts.failed_before_spawn(db, current)
                else None
            )
            if retry is None and not attempts.can_start_worker(db, worker, current):
                return False

            # Keep the same budget while any original member is still outstanding.
            # A fresh batch can start after the old one drains, even if neither scan saw it empty.
            batch = eligible
            tries = 0
            if row is not None and (outstanding := _keys(row["batch"]) & mail.keys()):
                batch = outstanding
                tries = row["tries"]
                if tries >= _MAX_TRIES or row["changed_at"] + _RETRY_S > now:
                    return False
            project = roster.projects.get(worker)
            if project is None:
                return False
            attempt_id = retry.attempt_id if retry is not None else None
            reason = None
            try:
                desired, spec = self._target(db, config, project, worker)
                config.resolve_repository(desired.spec)
                config.resolve_profile(spec, zone=desired.spec.zone)
                target = ControlSelection(
                    ControlAction.START,
                    project,
                    desired.spec.repo_alias,
                    frozenset({spec.profile_id}),
                    zone=desired.spec.zone,
                )
                scope = MutationScope(USER_NAME, lambda selection: selection == target)
                self.deps.supervisor.start_worker(
                    project,
                    desired.revision,
                    worker_id=worker,
                    operation_id=new_id(),
                    scope=scope,
                    connection=db,
                    retry_unspawned=retry,
                )
                admitted = current_attempt(db, worker)
                assert admitted is not None
                attempt_id = admitted.ref.attempt_id
            except ManagedConfigError as error:
                reason = error.code

            db.execute(
                """INSERT INTO managed_inbox_wakes VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(worker_id) DO UPDATE SET
                   attempt_id=excluded.attempt_id, batch=excluded.batch, admitted=excluded.admitted,
                   tries=excluded.tries, changed_at=excluded.changed_at, reason=excluded.reason""",
                (
                    worker,
                    attempt_id,
                    json.dumps(sorted(batch)),
                    json.dumps(sorted(eligible)),
                    tries + 1,
                    now,
                    reason,
                ),
            )
        log.info("managed inbox wake for %s: %s (try %d)", worker, reason or "admitted", tries + 1)
        return True

    @staticmethod
    def _target(
        db: sqlite3.Connection, config: ManagedConfig, project: str, worker: str
    ) -> tuple[ManagedProject, WorkerSpec]:
        desired = project_record(db, project)
        member = worker_record(db, worker)
        if (
            not config.operator_configured
            or worker not in config.inbox_wake_workers
            or desired is None
            or member is None
            or member.project != project
            or member.spec is None
            or db.execute("SELECT archived FROM projects WHERE name=?", (project,)).fetchone()[0]
        ):
            raise ManagedConfigError("managed inbox wake is no longer enabled for this worker")
        return desired, member.spec

    def check_handoff(
        self, db: sqlite3.Connection, ref: AttemptRef, prepared: PreparedLaunch | None
    ) -> None:
        row = db.execute(
            "SELECT admitted FROM managed_inbox_wakes WHERE attempt_id=? AND worker_id=?",
            (ref.attempt_id, ref.worker_id),
        ).fetchone()
        if row is None:
            return
        config = self.deps.config()
        roster = self._roster(config)
        project = roster.projects.get(ref.worker_id)
        if project is None:
            raise RelayError("conflict", "managed inbox wake no longer has a configured worker")
        desired, spec = self._target(db, config, project, ref.worker_id)
        mail = self._authorized_mail(db, roster, ref.worker_id, self.deps.clock.now())
        if not any(mail.get(key) in _PICKUP for key in _keys(row["admitted"])):
            raise RelayError("conflict", "managed inbox wake no longer has admitted mail")

        if prepared is None or prepared.request.attempt != ref:
            raise RelayError("conflict", "managed inbox wake has no exact prepared launch")
        profile = config.resolve_profile(spec, zone=desired.spec.zone)
        workspace_request = WorkspaceRequest(
            config.resolve_repository(desired.spec),
            spec.workspace,
            ref,
            self.deps.supervisor.deps.worktree_root,
        )
        request = prepared.request
        if (
            profile != request.profile
            or workspace_request != prepared.workspace_request
            or spec.initial_prompt != request.initial_prompt
            or not os.path.samestat(request.workspace.path.stat(), prepared.checkout_stat)
            or resolve_resources(
                ResourceRequest(spec, config.guide_roots, config.skill_roots, True)
            )
            != request.resources
        ):
            raise RelayError("conflict", "prepared managed inbox launch inputs changed")
        verify_prepared_workspace(workspace_request, request.workspace)
        request.check_executable()

    def statuses(self) -> dict[str, str]:
        with self.deps.records.connect() as db:
            return {
                row["worker_id"]: row["status"]
                for row in db.execute(
                    """SELECT w.worker_id, CASE
                         WHEN w.reason IS NOT NULL THEN w.reason
                         WHEN j.job='failed' THEN coalesce(j.reason, 'failed')
                         WHEN j.job='succeeded' THEN 'ready'
                         ELSE 'starting' END AS status
                       FROM managed_inbox_wakes w
                       LEFT JOIN managed_launch_jobs j USING(attempt_id)
                       WHERE w.attempt_id IS NULL OR EXISTS (
                           SELECT 1 FROM managed_attempts a WHERE a.attempt_id=w.attempt_id
                           AND a.is_current=1 AND j.job NOT IN ('stopped','released')
                       )"""
                )
            }
