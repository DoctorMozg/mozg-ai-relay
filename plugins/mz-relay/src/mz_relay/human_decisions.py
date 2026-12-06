"""Durable requests for a human decision, with no message-delivery side effects."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Final, Literal, NotRequired, TypedDict, cast

from mz_relay.clock import iso_utc
from mz_relay.errors import EnvelopeError, NotFound, RelayError
from mz_relay.ids import valid_id
from mz_relay.roster import MANAGED_PREFIX, NAME_RE, USER_NAME

log = logging.getLogger(__name__)

# Even fully escaped text fits the relay frame at this page size.
PAGE_LIMIT = 20
KINDS = ("approval", "choice", "clarification")
FINAL_STATUSES = frozenset({"approved", "denied", "answered"})
REQUEST_FIELDS = {"ticket": 96, "operation_id": 128, "question": 1024, "context": 4096}
WORKFLOW_OPS = frozenset({"decision_request", "decision_result"})
DECISION_EVENT_SOURCE = "decisions"
OPERATOR_ACTIONS = frozenset({"decision_list", "decision_answer", "decision_result"})
ANSWER_TEXT_LIMIT = 4096
PLAN_CONTEXT_LIMIT = 16 * 1024
_OPERATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
_TICKET_NUMBER = re.compile(r"[1-9][0-9]*")
_PLAN_DIGEST = re.compile(r"[a-f0-9]{64}")
DISPATCH_ACTION: Final = "project_dispatch"
STATIC_RESERVATION_ACTION: Final = "static_reservation"

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS human_decisions (
       id INTEGER PRIMARY KEY, requester TEXT NOT NULL, operation_id TEXT NOT NULL,
       project TEXT NOT NULL, request TEXT NOT NULL, created_at REAL NOT NULL,
       status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
           ('pending', 'approved', 'denied', 'answered')),
       answer TEXT, answered_at REAL, operator TEXT, reason TEXT,
       UNIQUE (requester, operation_id))""",
    "CREATE INDEX IF NOT EXISTS human_decisions_pending ON human_decisions(id) "
    "WHERE status = 'pending'",
)


def tool_catalog() -> list[dict[str, object]]:
    from mz_relay.extensions import object_schema

    fields: dict[str, object] = {
        name: {"type": "string", "minLength": 1, "maxLength": length}
        for name, length in REQUEST_FIELDS.items()
    }
    return [
        {
            "name": "decision_request",
            "description": (
                "Ask the operator in Held for you. For dispatch approval, include the dispatch "
                "proposal and reuse its operation ID."
            ),
            "inputSchema": object_schema(
                {
                    **fields,
                    "kind": {"type": "string", "enum": list(KINDS)},
                    "dispatch": object_schema(
                        {
                            "worker_id": {"type": "string", "minLength": 1, "maxLength": 32},
                            "attempt_id": {"type": "string", "minLength": 8, "maxLength": 64},
                            "ready_generation": {"type": "integer", "minimum": 1},
                            "ticket_version": {"type": "integer", "minimum": 1},
                        },
                        ["worker_id"],
                    ),
                    "choices": {
                        "type": "array",
                        "maxItems": 8,
                        "uniqueItems": True,
                        "items": {"type": "string", "minLength": 1, "maxLength": 128},
                    },
                },
                [*fields, "kind"],
            ),
        },
        {
            "name": "decision_result",
            "description": "Read your stored decision by project and operation ID.",
            "inputSchema": object_schema(
                {"project": {"type": "string"}, "operation_id": fields["operation_id"]},
                ["project", "operation_id"],
            ),
        },
    ]


def _invalid(name: str, hint: str) -> EnvelopeError:
    return EnvelopeError(f"{name} {hint}", {"field": name})


def _text(name: str, value: object, limit: int) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= limit or not value.strip():
        raise _invalid(name, f"must contain 1 to {limit} characters of text")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise _invalid(name, "must be valid Unicode text") from None
    if "\x00" in value:
        raise _invalid(name, "must be valid Unicode text")
    return value


def operation_id(value: object) -> str:
    key = _text("operation_id", value, REQUEST_FIELDS["operation_id"])
    if not _OPERATION_ID.fullmatch(key):
        raise _invalid("operation_id", "must be a stable identifier")
    return key


class _DispatchProposal(TypedDict):
    action: Literal["project_dispatch", "static_reservation"]
    worker_id: str
    attempt_id: NotRequired[str]
    ready_generation: NotRequired[int]
    ticket_version: NotRequired[int]


def _dispatch_proposal(value: object) -> _DispatchProposal:
    if not isinstance(value, Mapping) or value.keys() - {
        "worker_id",
        "attempt_id",
        "ready_generation",
        "ticket_version",
    }:
        raise _invalid("dispatch", "must contain a worker and the exact dispatch target fields")
    worker = value.get("worker_id")
    if not isinstance(worker, str) or not NAME_RE.fullmatch(worker) or worker == USER_NAME:
        raise _invalid("worker_id", "must be a roster identity")
    if not worker.startswith(MANAGED_PREFIX):
        generation, version = value.get("ready_generation"), value.get("ticket_version")
        if (
            "attempt_id" in value
            or not isinstance(generation, int)
            or isinstance(generation, bool)
            or not 1 <= generation < 2**63
            or not isinstance(version, int)
            or isinstance(version, bool)
            or not 1 <= version < 2**63
        ):
            raise _invalid(
                "dispatch", "a static reservation requires a ready generation and ticket version"
            )
        return {
            "action": STATIC_RESERVATION_ACTION,
            "worker_id": worker,
            "ready_generation": generation,
            "ticket_version": version,
        }
    if "ready_generation" in value or "ticket_version" in value:
        raise _invalid("dispatch", "a managed dispatch uses an optional exact attempt ID")
    proposal: _DispatchProposal = {"action": DISPATCH_ACTION, "worker_id": worker}
    if "attempt_id" in value:
        attempt = value["attempt_id"]
        if not isinstance(attempt, str) or not valid_id(attempt):
            raise _invalid("attempt_id", "must be a valid attempt ID")
        proposal["attempt_id"] = attempt
    return proposal


@dataclass(frozen=True)
class DispatchApproval:
    requester: str
    project: str
    ticket: str
    operation_id: str
    worker_id: str
    attempt_id: str | None
    ready_generation: int | None = None
    ticket_version: int | None = None


@dataclass(frozen=True)
class DecisionRequest:
    operation_id: str
    project: str
    payload: str

    @classmethod
    def for_plan(cls, project: str, key: str, digest: str, context: str) -> DecisionRequest:
        if not isinstance(project, str) or not NAME_RE.fullmatch(project):
            raise _invalid("project", "must be a Board project name")
        if not isinstance(digest, str) or not _PLAN_DIGEST.fullmatch(digest):
            raise _invalid("plan_digest", "must be a lowercase SHA-256 digest")
        context = _text("context", context, PLAN_CONTEXT_LIMIT)
        if len(context.encode()) > PLAN_CONTEXT_LIMIT:
            raise _invalid("context", "must fit in 16 KiB")
        # Bound expansion from control characters so a full page fits the relay frame.
        if len(json.dumps(context, ensure_ascii=False).encode()) > 2 * PLAN_CONTEXT_LIMIT + 2:
            raise _invalid("context", "contains too many escaped characters")
        payload: dict[str, object] = {
            "kind": "approval",
            "question": "Create these Board tickets and start this crew?",
            "context": context,
            "choices": [],
            "plan_digest": digest,
        }
        return cls(operation_id(key), project, json.dumps(payload))

    @classmethod
    def parse(cls, fields: Mapping[str, object]) -> DecisionRequest:
        if "plan_digest" in fields:
            raise _invalid("plan_digest", "is reserved for a plan proposal")
        key = operation_id(fields.get("operation_id"))
        ticket = _text("ticket", fields.get("ticket"), REQUEST_FIELDS["ticket"])
        project, _, number = ticket.rpartition("-")
        if not NAME_RE.fullmatch(project) or not _TICKET_NUMBER.fullmatch(number):
            raise _invalid("ticket", "must be a Board ticket ID")
        kind = fields.get("kind")
        if kind not in KINDS:
            raise _invalid("kind", "must be approval, choice or clarification")
        choices = fields.get("choices", [])
        if not isinstance(choices, list) or len(choices) > 8:
            raise _invalid("choices", "must be an array of up to eight options")
        options = [_text("choices", option, 128) for option in choices]
        if (kind == "choice") != bool(options) or len(set(options)) != len(options):
            raise _invalid("choices", "must contain distinct options for a choice request only")
        payload: dict[str, object] = {
            "ticket": ticket,
            "kind": kind,
            "question": _text("question", fields.get("question"), REQUEST_FIELDS["question"]),
            "context": _text("context", fields.get("context"), REQUEST_FIELDS["context"]),
            "choices": options,
        }
        if "dispatch" in fields:
            if kind != "approval" or not valid_id(key):
                raise _invalid("dispatch", "requires an approval and a valid dispatch operation ID")
            payload["dispatch"] = _dispatch_proposal(fields["dispatch"])
        return cls(key, project, json.dumps(payload))


@dataclass(frozen=True)
class DecisionAnswer:
    status: str
    text: str | None
    reason: str | None

    @classmethod
    def parse(cls, status: str, answer: object, reason: object) -> DecisionAnswer:
        if reason is not None and status != "denied":
            raise _invalid("reason", "is accepted only for status denied")
        if status == "answered":
            return cls(status, _text("answer", answer, ANSWER_TEXT_LIMIT), None)
        if status not in FINAL_STATUSES or answer is not None:
            raise _invalid("answer", "is accepted only for status answered")
        denial_reason = None if reason is None else _text("reason", reason, ANSWER_TEXT_LIMIT)
        return cls(status, None, denial_reason)

    def validate(self, request: Mapping[str, object]) -> None:
        kind = request["kind"]
        if self.status == "approved" and kind != "approval":
            raise _invalid("status", "can approve only approval requests")
        if self.status == "answered" and kind == "approval":
            raise _invalid("status", "must be approved or denied for approval requests")
        if self.status == "answered" and kind == "choice":
            choices = cast(list[str], request["choices"])
            if self.text not in choices:
                raise _invalid("answer", "must match a requested choice")


def _entry(row: sqlite3.Row) -> dict[str, object]:
    request = cast(dict[str, object], json.loads(row["request"]))
    return {
        **request,
        "id": row["id"],
        "requester": row["requester"],
        "operation_id": row["operation_id"],
        "project": row["project"],
        "created_at": iso_utc(row["created_at"]),
        "status": row["status"],
        "answer": row["answer"],
        "operator": row["operator"],
        "reason": row["reason"],
        "answered_at": None if row["answered_at"] is None else iso_utc(row["answered_at"]),
    }


def _event(db: sqlite3.Connection, actor: str, now: float) -> None:
    db.execute(
        "INSERT INTO events(at, kind, source, agent) VALUES(?, 'ext', ?, ?)",
        (now, DECISION_EVENT_SOURCE, actor),
    )


class DecisionQueue:
    """Shares the relay store's connection, locking and commit notifications."""

    def __init__(
        self,
        db: sqlite3.Connection,
        lock: threading.RLock,
        transaction: Callable[[], AbstractContextManager[sqlite3.Connection]],
    ) -> None:
        self._db = db
        self._lock = lock
        self._transaction = transaction

    def submit(self, requester: str, request: DecisionRequest, now: float) -> dict[str, object]:
        with self._transaction() as db:
            lookup = "SELECT * FROM human_decisions WHERE requester = ? AND operation_id = ?"
            key = (requester, request.operation_id)
            row = db.execute(lookup, key).fetchone()
            if row is not None:
                if row["project"] != request.project or row["request"] != request.payload:
                    raise RelayError("conflict", "operation ID belongs to a different request")
                return _entry(row)
            db.execute(
                "INSERT INTO human_decisions(requester, operation_id, project, request, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (*key, request.project, request.payload, now),
            )
            _event(db, requester, now)
            result = _entry(db.execute(lookup, key).fetchone())
        log.info("decision %s requested by %s", result["id"], requester)
        return result

    def result(self, requester: str, project: str, key: str) -> dict[str, object]:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM human_decisions WHERE requester = ? AND project = ? "
                "AND operation_id = ?",
                (requester, project, key),
            ).fetchone()
        if row is None:
            raise NotFound("not_found", "decision request not found")
        return _entry(row)

    def approves_dispatch(
        self, approval: DispatchApproval, *, decision_id: int | None = None
    ) -> bool:
        try:
            record = self.result(approval.requester, approval.project, approval.operation_id)
        except NotFound:
            return False
        proposal = record.get("dispatch")
        static = approval.ready_generation is not None
        return (
            record["kind"] == "approval"
            and record["status"] == "approved"
            and record["operator"] == USER_NAME
            and record.get("ticket") == approval.ticket
            and (decision_id is None or record["id"] == decision_id)
            and isinstance(proposal, Mapping)
            and proposal.get("action") == (STATIC_RESERVATION_ACTION if static else DISPATCH_ACTION)
            and proposal.get("worker_id") == approval.worker_id
            and ("attempt_id" not in proposal or proposal["attempt_id"] == approval.attempt_id)
            and (
                not static
                or (
                    proposal.get("ready_generation") == approval.ready_generation
                    and proposal.get("ticket_version") == approval.ticket_version
                )
            )
        )

    def approves_plan(
        self, requester: str, project: str, key: str, digest: str, *, decision_id: int
    ) -> bool:
        try:
            record = self.result(requester, project, key)
        except NotFound:
            return False
        return (
            record["kind"] == "approval"
            and record["status"] == "approved"
            and record["operator"] == USER_NAME
            and record["id"] == decision_id
            and record.get("plan_digest") == digest
        )

    @staticmethod
    def _by_id(db: sqlite3.Connection, id_: int) -> sqlite3.Row:
        row: sqlite3.Row | None = db.execute(
            "SELECT * FROM human_decisions WHERE id = ?", (id_,)
        ).fetchone()
        if row is None:
            raise NotFound("not_found", "decision request not found")
        return row

    def result_by_id(self, id_: int) -> dict[str, object]:
        with self._lock:
            return _entry(self._by_id(self._db, id_))

    def pending(self, after: int, limit: int) -> dict[str, object]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM human_decisions WHERE status = 'pending' AND id > ? "
                "ORDER BY id LIMIT ?",
                (after, limit + 1),
            ).fetchall()
        return {
            "decisions": [_entry(row) for row in rows[:limit]],
            "next_after": rows[limit - 1]["id"] if len(rows) > limit else None,
        }

    def answer(
        self, id_: int, answer: DecisionAnswer, now: float, *, operator: str
    ) -> dict[str, object]:
        with self._transaction() as db:
            row = self._by_id(db, id_)
            if row["status"] != "pending":
                saved = DecisionAnswer(row["status"], row["answer"], row["reason"])
                if saved != answer:
                    raise RelayError("conflict", "decision request already answered")
                return _entry(row)
            answer.validate(_entry(row))
            db.execute(
                "UPDATE human_decisions SET status = ?, answer = ?, answered_at = ?, "
                "operator = ?, reason = ? "
                "WHERE id = ? AND status = 'pending'",
                (answer.status, answer.text, now, operator, answer.reason, id_),
            )
            _event(db, operator, now)
            result = _entry(self._by_id(db, id_))
        log.info("operator %s set decision %d to %s", operator, id_, answer.status)
        return result
