"""Durable Board reservations for exact managed worker starts."""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING

from mz_relay.errors import RelayError
from mz_relay.ext import board_data
from mz_relay.human_decisions import DispatchApproval
from mz_relay.ids import new_id
from mz_relay.managed.config import ControlSelection
from mz_relay.managed.contracts import AttemptRef, ControlAction
from mz_relay.managed.records import MutationScope, project_record
from mz_relay.managed.team_data import current_attempt, worker_record
from mz_relay.roster import ZoneAction

if TYPE_CHECKING:
    from mz_relay.managed.control import ControlDeps

log = logging.getLogger(__name__)
_PAGE = 32


class BoardWakes:
    def __init__(self, deps: ControlDeps) -> None:
        self.deps = deps
        with deps.records.connect() as db, board_data.transaction(db):
            db.execute("""CREATE TABLE IF NOT EXISTS managed_board_wakes(
                reservation_id TEXT PRIMARY KEY, principal TEXT NOT NULL,
                operation_id TEXT NOT NULL,
                project TEXT NOT NULL, revision INTEGER NOT NULL, repo_alias TEXT NOT NULL,
                profile_id TEXT NOT NULL, ticket_id TEXT NOT NULL, worker_id TEXT NOT NULL,
                designation_version INTEGER NOT NULL, predecessor TEXT, decision_id INTEGER,
                attempt_id TEXT UNIQUE REFERENCES managed_attempts(attempt_id),
                state TEXT NOT NULL DEFAULT 'pending'
                    CHECK(state IN ('pending', 'admitted', 'claimed', 'failed')),
                reason TEXT, UNIQUE(principal, operation_id),
                CHECK (state != 'admitted' OR attempt_id IS NOT NULL),
                FOREIGN KEY(principal, operation_id)
                    REFERENCES managed_mutations(principal, operation_id))""")
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS managed_board_wake_worker "
                "ON managed_board_wakes(worker_id) WHERE state IN ('pending', 'admitted')"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS managed_board_wake_queue "
                "ON managed_board_wakes(state, reservation_id)"
            )
            migrate_owners = not board_data.wake_owners_available(db)
            db.execute("""CREATE TABLE IF NOT EXISTS managed_board_wake_owners(
                ticket_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
                reservation_id TEXT NOT NULL UNIQUE REFERENCES managed_board_wakes(reservation_id))
            """)
            # An assignment or workflow state write retires the previous owner, even when
            # the operator selects the same worker. Ordinary priority edits leave it intact.
            db.execute("""CREATE TRIGGER IF NOT EXISTS managed_board_wake_replaced
                AFTER UPDATE OF designated_worker, state ON tasks
                BEGIN
                    DELETE FROM managed_board_wake_owners WHERE ticket_id=NEW.id;
                END""")
            if migrate_owners:
                # Earlier receipts can only prove ownership at their exact original version.
                db.execute("""INSERT INTO managed_board_wake_owners(ticket_id, reservation_id)
                    SELECT w.ticket_id, w.reservation_id FROM managed_board_wakes w
                    JOIN tasks t ON t.id=w.ticket_id AND t.project=w.project
                    WHERE w.state IN ('pending','admitted')
                    AND t.state='open' AND t.assignee IS NULL
                    AND t.designated_worker=w.worker_id AND t.version=w.designation_version""")
            # The previous implementation could already have failed these orphaned receipts.
            retired = db.execute("""SELECT w.* FROM managed_board_wakes w
                JOIN tasks t ON t.id=w.ticket_id AND t.project=w.project
                WHERE w.state='failed' AND t.state='open' AND t.assignee IS NULL
                AND t.designated_worker=w.worker_id AND t.version>w.designation_version
                AND NOT EXISTS (
                    SELECT 1 FROM managed_board_wake_owners o WHERE o.ticket_id=t.id)
                """).fetchall()
            for row in retired:
                if board_data.recover_legacy_wake_owner(db, row["reservation_id"]):
                    self._fail(db, row, row["reason"] or "board_start_ticket_changed")

    @staticmethod
    def card(row: sqlite3.Row) -> dict[str, object]:
        return {
            "project_id": row["project"],
            "ticket_id": row["ticket_id"],
            "worker_id": row["worker_id"],
            "attempt_id": row["attempt_id"],
            "reservation_id": row["reservation_id"],
            "message_id": None,
            "state": row["state"],
            "reason": row["reason"],
        }

    def reserve(
        self,
        db: sqlite3.Connection,
        request: DispatchApproval,
        selection: ControlSelection,
        revision: int,
        decision_id: int | None,
    ) -> sqlite3.Row:
        task = board_data.any_task(db, request.ticket)
        if task["project"] != request.project:
            raise board_data.not_found(f"task {request.ticket}")
        if (
            task["state"] != "open"
            or task["assignee"] is not None
            or task["designated_worker"] is not None
            or not board_data.ready(db, request.ticket)
        ):
            raise RelayError("conflict", "managed worker start requires an unheld ready ticket")
        if db.execute(
            "SELECT 1 FROM managed_board_wakes "
            "WHERE worker_id=? AND state IN ('pending','admitted')",
            (request.worker_id,),
        ).fetchone():
            raise RelayError("conflict", "managed worker already has a pending Board assignment")
        attempt = current_attempt(db, request.worker_id)
        if not self.deps.supervisor.attempts.can_start_worker(db, request.worker_id, attempt):
            raise RelayError("conflict", "managed worker is not eligible for a Board start")
        db.execute(
            "UPDATE tasks SET designated_worker=?, version=version+1 WHERE id=?",
            (request.worker_id, request.ticket),
        )
        row: sqlite3.Row | None = db.execute(
            """INSERT INTO managed_board_wakes
               (reservation_id,principal,operation_id,project,revision,repo_alias,profile_id,
                ticket_id,worker_id,designation_version,predecessor,decision_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *""",
            (
                new_id(),
                request.requester,
                request.operation_id,
                request.project,
                revision,
                selection.repo_alias,
                next(iter(selection.profile_ids)),
                request.ticket,
                request.worker_id,
                task["version"] + 1,
                None if attempt is None else attempt.ref.attempt_id,
                decision_id,
            ),
        ).fetchone()
        assert row is not None
        db.execute(
            "INSERT INTO managed_board_wake_owners(ticket_id, reservation_id) VALUES (?,?)",
            (request.ticket, row["reservation_id"]),
        )
        if (reason := self._refusal(db, row)) is not None:
            raise RelayError("not_allowed", reason)
        board_data.add_event(
            db,
            request.ticket,
            self.deps.clock.now(),
            request.requester,
            "managed_start_reserved",
            request.worker_id,
        )
        return row

    def _refusal(self, db: sqlite3.Connection, row: sqlite3.Row) -> str | None:
        project, worker, principal = row["project"], row["worker_id"], row["principal"]
        repository, profiles = row["repo_alias"], frozenset({row["profile_id"]})
        desired = project_record(db, project)
        member = worker_record(db, worker)
        if (
            desired is None
            or desired.revision != row["revision"]
            or desired.spec.repo_alias != repository
            or member is None
            or member.project != project
            or member.spec is None
            or member.spec.profile_id not in profiles
            or not board_data.may_claim(db, project, worker)
        ):
            return "board_start_worker_or_project_changed"
        try:
            config = self.deps.config()
            roster = self.deps.roster.current()
            roster.require_inbound(worker, principal)
            sender = roster.agents.get(principal)
            if (
                sender is None
                or sender.zone != desired.spec.zone
                or not all(
                    config.allows_orchestrator(
                        principal,
                        ControlSelection(
                            action, project, repository, profiles, zone=desired.spec.zone
                        ),
                    )
                    for action in (ControlAction.DISPATCH, ControlAction.START)
                )
            ):
                return "board_start_authority_revoked"
            config.resolve_repository(desired.spec)
            profile = config.resolve_profile(member.spec, zone=desired.spec.zone)
        except RelayError:
            return "board_start_authority_unavailable"
        zone_action = roster.zone_action_to_zone(principal, profile.zone)
        if zone_action is ZoneAction.DENY:
            return "board_start_zone_denied"
        if (
            zone_action is ZoneAction.HOLD
            or row["decision_id"] is not None
            or config.requires_dispatch_approval(principal)
        ):
            approval = DispatchApproval(
                principal,
                project,
                row["ticket_id"],
                row["operation_id"],
                worker,
                None,
            )
            if not self.deps.store.decisions.approves_dispatch(
                approval, decision_id=row["decision_id"]
            ):
                return "board_start_approval_required"
        task = db.execute(
            "SELECT 1 FROM tasks t JOIN managed_board_wake_owners o ON o.ticket_id=t.id "
            "WHERE t.project=? AND t.id=? AND t.state='open' AND t.assignee IS NULL "
            "AND t.designated_worker=? AND t.version=? AND o.reservation_id=?",
            (project, row["ticket_id"], worker, row["designation_version"], row["reservation_id"]),
        ).fetchone()
        if task is None or not board_data.ready(db, row["ticket_id"]):
            return "board_start_ticket_changed"
        current = current_attempt(db, worker)
        expected = row["attempt_id"] if row["state"] == "admitted" else row["predecessor"]
        if (None if current is None else current.ref.attempt_id) != expected:
            return "board_start_attempt_changed"
        return None

    def check_handoff(self, db: sqlite3.Connection, ref: AttemptRef) -> None:
        row = db.execute(
            "SELECT * FROM managed_board_wakes WHERE attempt_id=?", (ref.attempt_id,)
        ).fetchone()
        if row is not None:
            reason = self._refusal(db, row) if row["state"] == "admitted" else row["state"]
            if reason is not None:
                raise RelayError("conflict", reason)

    def drain(self) -> bool:
        with self.deps.records.connect() as db, board_data.transaction(db):
            completed = db.execute(
                """SELECT w.*, a.process_state, j.reason AS job_reason,
                          (t.assignee=w.worker_id AND t.attempt_id=w.attempt_id) AS claimed
                   FROM managed_board_wakes w
                   JOIN managed_attempts a ON a.attempt_id=w.attempt_id
                   JOIN managed_launch_jobs j ON j.attempt_id=a.attempt_id
                   LEFT JOIN tasks t ON t.id=w.ticket_id
                   LEFT JOIN managed_board_wake_owners o
                        ON o.ticket_id=w.ticket_id AND o.reservation_id=w.reservation_id
                   WHERE w.state='admitted' AND
                       (a.is_current=0 OR a.process_state IN ('exited','lost')
                        OR o.reservation_id IS NULL OR t.id IS NULL
                        OR t.state!='open' OR t.version!=w.designation_version)
                   ORDER BY w.reservation_id LIMIT ?""",
                (_PAGE,),
            ).fetchall()
            for row in completed:
                if row["claimed"]:
                    db.execute(
                        "UPDATE managed_board_wakes SET state='claimed' WHERE reservation_id=?",
                        (row["reservation_id"],),
                    )
                else:
                    self._fail(db, row, row["job_reason"] or "board_start_no_longer_pending")
            pending = db.execute(
                "SELECT * FROM managed_board_wakes WHERE state='pending' "
                "ORDER BY reservation_id LIMIT ?",
                (_PAGE,),
            ).fetchall()
            for row in pending:
                self._admit(db, row)
            return bool(completed or pending)

    def _admit(self, db: sqlite3.Connection, row: sqlite3.Row) -> None:
        if (reason := self._refusal(db, row)) is not None:
            self._fail(db, row, reason)
            return
        principal = row["principal"]
        scope = MutationScope(
            principal,
            lambda selection: self.deps.config().allows_orchestrator(principal, selection),
        )
        try:
            job = self.deps.supervisor.start_worker(
                row["project"],
                row["revision"],
                worker_id=row["worker_id"],
                operation_id=row["reservation_id"],
                scope=scope,
                connection=db,
            )
        except RelayError as error:
            self._fail(db, row, error.code)
            return
        db.execute(
            "UPDATE managed_board_wakes SET state='admitted', attempt_id="
            "(SELECT attempt_id FROM managed_launch_jobs WHERE job_id=?) WHERE reservation_id=?",
            (job, row["reservation_id"]),
        )

    def _fail(self, db: sqlite3.Connection, row: sqlite3.Row, reason: str) -> None:
        reservation = row["reservation_id"]
        board_data.recover_legacy_wake_owner(db, reservation)
        if board_data.clear_wake_designation(db, row["ticket_id"], reservation):
            board_data.add_event(
                db,
                row["ticket_id"],
                self.deps.clock.now(),
                row["principal"],
                "managed_start_failed",
                reason,
            )
        elif db.execute(
            "SELECT 1 FROM tasks WHERE id=? AND project=? AND state='open' "
            "AND assignee IS NULL AND designated_worker=?",
            (row["ticket_id"], row["project"], row["worker_id"]),
        ).fetchone():
            reason = "board_start_ownership_unproven"
        db.execute(
            "UPDATE managed_board_wakes SET state='failed', reason=? WHERE reservation_id=?",
            (reason, row["reservation_id"]),
        )
        log.info("managed Board start %s failed: %s", row["reservation_id"], reason)

    @staticmethod
    def has_pending(db: sqlite3.Connection, ref: AttemptRef) -> bool:
        return board_data.live_wake_ticket(db, ref) is not None
