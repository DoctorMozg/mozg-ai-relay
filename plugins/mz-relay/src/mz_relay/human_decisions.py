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
from typing import cast

from mz_relay.clock import iso_utc
from mz_relay.errors import EnvelopeError, NotFound, RelayError
from mz_relay.roster import NAME_RE, USER_NAME

log = logging.getLogger(__name__)

# Even fully escaped text fits the relay frame at this page size.
PAGE_LIMIT = 20
KINDS = ("approval", "choice", "clarification")
FINAL_STATUSES = frozenset({"approved", "denied", "answered"})
REQUEST_FIELDS = {"ticket": 96, "operation_id": 128, "question": 1024, "context": 4096}
WORKFLOW_OPS = frozenset({"decision_request", "decision_result"})
OPERATOR_ACTIONS = frozenset({"decision_list", "decision_answer"})
_OPERATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
_TICKET_NUMBER = re.compile(r"[1-9][0-9]*")

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS human_decisions (
       id INTEGER PRIMARY KEY, requester TEXT NOT NULL, operation_id TEXT NOT NULL,
       project TEXT NOT NULL, request TEXT NOT NULL, created_at REAL NOT NULL,
       status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
           ('pending', 'approved', 'denied', 'answered')),
       answer TEXT, answered_at REAL, UNIQUE (requester, operation_id))""",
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
            "description": "Ask the operator in Held for you. Reuse the operation ID on retry.",
            "inputSchema": object_schema(
                {
                    **fields,
                    "kind": {"type": "string", "enum": list(KINDS)},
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
            "description": "Read your decision. Only an approved approval grants permission.",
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


@dataclass(frozen=True)
class DecisionRequest:
    operation_id: str
    project: str
    payload: str

    @classmethod
    def parse(cls, fields: Mapping[str, object]) -> DecisionRequest:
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
        payload = json.dumps(
            {
                "ticket": ticket,
                "kind": kind,
                "question": _text("question", fields.get("question"), REQUEST_FIELDS["question"]),
                "context": _text("context", fields.get("context"), REQUEST_FIELDS["context"]),
                "choices": options,
            }
        )
        return cls(key, project, payload)


@dataclass(frozen=True)
class DecisionAnswer:
    status: str
    text: str | None

    @classmethod
    def parse(cls, status: str, answer: object) -> DecisionAnswer:
        if status == "answered":
            return cls(status, _text("answer", answer, 4096))
        if status not in FINAL_STATUSES or answer is not None:
            raise _invalid("answer", "is accepted only for status answered")
        return cls(status, None)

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
        "answered_at": None if row["answered_at"] is None else iso_utc(row["answered_at"]),
    }


def _event(db: sqlite3.Connection, actor: str, now: float) -> None:
    db.execute(
        "INSERT INTO events(at, kind, source, agent) VALUES(?, 'ext', 'decisions', ?)",
        (now, actor),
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
                if row["request"] != request.payload:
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

    def answer(self, id_: int, answer: DecisionAnswer, now: float) -> dict[str, object]:
        with self._transaction() as db:
            lookup = "SELECT * FROM human_decisions WHERE id = ?"
            row = db.execute(lookup, (id_,)).fetchone()
            if row is None:
                raise NotFound("not_found", "decision request not found")
            if row["status"] != "pending":
                if (row["status"], row["answer"]) != (answer.status, answer.text):
                    raise RelayError("conflict", "decision request already answered")
                return _entry(row)
            answer.validate(_entry(row))
            db.execute(
                "UPDATE human_decisions SET status = ?, answer = ?, answered_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (answer.status, answer.text, now, id_),
            )
            _event(db, USER_NAME, now)
            result = _entry(db.execute(lookup, (id_,)).fetchone())
        log.info("operator set decision %d to %s", id_, answer.status)
        return result
