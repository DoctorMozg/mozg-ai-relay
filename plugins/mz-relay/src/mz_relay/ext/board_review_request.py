"""Request an independent review of a submitted Board ticket."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from hashlib import sha256

from mz_relay.ext import board_data as data
from mz_relay.ext import board_handoff
from mz_relay.extensions import ExtensionError, ToolCall
from mz_relay.managed.contracts import WorkerAction
from mz_relay.managed.team_data import worker_record
from mz_relay.roster import NAME_RE, ToolMode

REVIEWER_ROLE = "reviewer"


@dataclass(frozen=True)
class ReviewRequest:
    message_id: str
    worker: str
    ticket: str
    panel: tuple[int, str] | None = None

    @property
    def body(self) -> str:
        if self.panel is not None:
            review_round, candidate = self.panel
            return (
                f"Ticket: {self.ticket}\n"
                f"Review round: {review_round}\nCandidate commit: {candidate}\n"
                "Acknowledge the request on receipt. Read the ticket with board_get. "
                "If this round and candidate are still in review, inspect the exact commit "
                "independently. Record your verdict and findings only through board_review. "
                f"Set review_round={review_round}, candidate_commit={candidate}, "
                "decision=approve for PASS or decision=reject for changes, and include a note. "
                "When you're done, finish the Relay request with ack(id, finished=true). "
                "If the submission is stale, finish this request without voting."
            )
        return (
            f"Ticket: {self.ticket}\n"
            "Read this submission with board_get. If it is still in review, use board_review "
            "and reply with the verdict and supporting evidence."
        )


def request_review(call: ToolCall) -> dict[str, object]:
    scope, send_review = call.planner, call.send_review
    if scope is None or scope.principal != call.caller.name or send_review is None:
        raise ExtensionError("not_allowed", "review handoff requires planner authority")
    args = data.board_args(call.args, {"id", "expected_version", "worker"})
    ticket, worker = args.text("id"), args.text("worker")
    version = args.integer("expected_version", 0, 1, 2**63 - 1)
    if NAME_RE.fullmatch(worker) is None:
        raise ExtensionError("invalid_args", "worker must be a roster name")
    with data.transaction(call.db):
        task = data.task_for(call, ticket, "write")
        if task["project"] != scope.project:
            raise data.not_found(f"task {ticket}")
        if task["state"] != "review":
            raise ExtensionError("conflict", f"{ticket} is not in review")
        if task["version"] != version:
            raise ExtensionError("conflict", f"{ticket} version changed")
        if not _eligible(call, task, worker):
            raise ExtensionError("not_allowed", f"{worker} is not an eligible reviewer")
        panel = board_handoff.panel_review_target(call.db, ticket, worker)
        if panel is not None:
            review_round, _ = panel
            identity = sha256(f"board-review:{ticket}:{review_round}:{worker}".encode()).hexdigest()
            return send_review(ReviewRequest(identity, worker, ticket, panel))

        # The submission event survives comments and metadata edits to the ticket.
        submitted = call.db.execute(
            "SELECT max(id) FROM task_events WHERE task=? "
            "AND kind IN ('to_review', 'moved_review')",
            (ticket,),
        ).fetchone()[0]
        if submitted is None:
            raise ExtensionError("conflict", f"{ticket} has no review submission")
        identity = sha256(f"board-review:{ticket}:{submitted}".encode()).hexdigest()
        return send_review(ReviewRequest(identity, worker, ticket))


def _eligible(call: ToolCall, task: sqlite3.Row, worker: str) -> bool:
    if worker == call.caller.name or not data.reviewer_is_independent(call.db, task, worker):
        return False
    if data.managed_schema(call.db):
        member = worker_record(call.db, worker)
        if member is not None:
            return (
                member.project == task["project"]
                and member.spec is not None
                and WorkerAction.REVIEW in member.spec.grants.actions
            )
    static = None if call.static_agents is None else call.static_agents.get(worker)
    return (
        static is not None
        and static.zone == call.caller.zone
        and static.tools is ToolMode.FULL
        and static.role == REVIEWER_ROLE
    )
