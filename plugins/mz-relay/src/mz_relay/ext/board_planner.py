"""Scoped planner edits and static Board handoffs."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256

from mz_relay.ext import board_data as data
from mz_relay.ext import board_observation
from mz_relay.ext.board_admin import commit_static_reservation
from mz_relay.extensions import ExtensionError, ToolCall
from mz_relay.roster import NAME_RE, PlannerScope

log = logging.getLogger(__name__)

_TEXT_FIELDS = ("title", "body", "acceptance")
EDIT_FIELDS = frozenset({*_TEXT_FIELDS, "priority", "depends_on"})
EDIT_DEP_LIMIT = 50
_MAX_REVISION = 2**63 - 1


@dataclass(frozen=True)
class Handoff:
    ticket: str
    version: int
    generation: int
    worker: str
    decision_id: int | None

    @classmethod
    def parse(cls, arguments: Mapping[str, object]) -> Handoff:
        args = data.board_args(
            arguments, {"id", "expected_version", "ready_generation", "worker", "decision_id"}
        )
        worker = args.text("worker")
        if NAME_RE.fullmatch(worker) is None:
            raise ExtensionError("invalid_args", "worker must be a roster name")
        return cls(
            args.text("id"),
            args.integer("expected_version", 0, 1, _MAX_REVISION),
            args.integer("ready_generation", 0, 1, _MAX_REVISION),
            worker,
            args.integer("decision_id", 0, 1, _MAX_REVISION)
            if "decision_id" in arguments
            else None,
        )

    @property
    def operation_id(self) -> str:
        return _identity("planner-reservation", self.ticket, self.generation)

    @property
    def approval_id(self) -> str:
        return _identity(
            "planner-approval", self.ticket, self.generation, self.version, self.worker
        )


def _identity(*fields: str | int) -> str:
    return sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def _scope(call: ToolCall) -> PlannerScope:
    scope = call.planner
    if scope is None or not board_observation.allows_feed(
        call.db, scope, call.caller.name, write=True
    ):
        raise ExtensionError(
            "not_allowed", "planner writes require current Board write access to a static project"
        )
    return scope


def _own_ticket(db: sqlite3.Connection, scope: PlannerScope, ticket: str) -> sqlite3.Row:
    task = data.any_task(db, ticket)
    if task["project"] != scope.project:
        raise data.not_found(f"task {ticket}")
    return task


def _require_revision(task: sqlite3.Row, expected: int) -> None:
    if task["version"] != expected:
        raise ExtensionError("conflict", "stale ticket revision")


def _consume_change(db: sqlite3.Connection, scope: PlannerScope, ticket: str) -> None:
    board_observation.flush(db)
    notice = board_observation.current_notice(db, scope, ticket)
    if notice is None or not board_observation.acknowledge(db, scope, ticket, notice["id"]):
        raise ExtensionError("conflict", "could not record the planner's Board change")


def _check_dependencies(
    db: sqlite3.Connection, scope: PlannerScope, ticket: str, dependencies: list[str]
) -> None:
    for dependency in dependencies:
        _own_ticket(db, scope, dependency)
        if (
            db.execute(
                "WITH RECURSIVE upstream(id) AS (SELECT ? UNION "
                "SELECT d.depends_on FROM task_deps d JOIN upstream u ON u.id=d.task) "
                "SELECT 1 FROM upstream WHERE id=?",
                (dependency, ticket),
            ).fetchone()
            is not None
        ):
            raise ExtensionError("conflict", "dependency would create a cycle")


def edit(call: ToolCall) -> dict[str, object]:
    args = data.board_args(call.args, {"id", "expected_version", "reason", *EDIT_FIELDS})
    ticket, reason = args.text("id"), args.text("reason")
    expected = args.integer("expected_version", 0, 1, _MAX_REVISION)
    if not EDIT_FIELDS.intersection(call.args):
        raise ExtensionError("invalid_args", "planner edit requires at least one field")
    requested_dependencies = args.strings("depends_on") if "depends_on" in call.args else None
    db = call.db
    with data.transaction(db):
        scope = _scope(call)
        task = _own_ticket(db, scope, ticket)
        _require_revision(task, expected)
        if task["state"] != "open" or any(
            task[field] is not None
            for field in ("assignee", "attempt_id", "lease_until", "designated_worker")
        ):
            raise ExtensionError("conflict", "planner edits require an open, unheld ticket")
        changes: dict[str, str | int] = {
            field: args.text(field) for field in _TEXT_FIELDS if field in call.args
        }
        if "priority" in call.args:
            changes["priority"] = args.integer("priority", 0, data.PRIORITY_MIN, data.PRIORITY_MAX)
        changes = {field: value for field, value in changes.items() if task[field] != value}
        dependencies = _dependency_changes(db, scope, ticket, requested_dependencies)
        changed = bool(changes) or dependencies is not None
        if changed:
            _write_edit(call, ticket, changes, dependencies)
            data.add_event(db, ticket, call.now, call.caller.name, "planner_edited", reason)
            _consume_change(db, scope, ticket)
            log.info("planner %s edited Board ticket %s", scope.principal, ticket)
        notice = board_observation.current_notice(db, scope, ticket)
        return _reply({"changed": changed, "observation": notice})


def _dependency_changes(
    db: sqlite3.Connection, scope: PlannerScope, ticket: str, dependencies: list[str] | None
) -> list[str] | None:
    if dependencies is None:
        return None
    if len(dependencies) > EDIT_DEP_LIMIT:
        raise ExtensionError("invalid_args", f"at most {EDIT_DEP_LIMIT} dependencies are allowed")
    current = {
        row[0] for row in db.execute("SELECT depends_on FROM task_deps WHERE task=?", (ticket,))
    }
    if current == set(dependencies):
        return None
    _check_dependencies(db, scope, ticket, dependencies)
    return dependencies


def _write_edit(
    call: ToolCall, ticket: str, changes: Mapping[str, str | int], dependencies: list[str] | None
) -> None:
    # Column names come only from the fixed edit field set above.
    fields = [*(f"{field}=?" for field in changes), "version=version+1", "updated_at=?"]
    call.db.execute(
        f"UPDATE tasks SET {', '.join(fields)} WHERE id=?", (*changes.values(), call.now, ticket)
    )
    if dependencies is not None:
        call.db.execute("DELETE FROM task_deps WHERE task=?", (ticket,))
        call.db.executemany(
            "INSERT INTO task_deps(task,depends_on) VALUES (?,?)",
            ((ticket, dependency) for dependency in dependencies),
        )


def handoff(call: ToolCall) -> dict[str, object]:
    request = Handoff.parse(call.args)
    db = call.db
    with data.transaction(db):
        scope = _scope(call)
        task = _own_ticket(db, scope, request.ticket)
        worker = None if call.static_agents is None else call.static_agents.get(request.worker)
        if worker is None or not data.can_reserve_for(db, scope.project, worker):
            raise ExtensionError("not_allowed", "worker is not eligible for a static reservation")
        reservation = data.StaticReservation(
            operation_id=request.operation_id,
            project=scope.project,
            ticket_id=request.ticket,
            worker=request.worker,
        )
        previous = db.execute(
            "SELECT ticket_id, worker FROM static_reservations WHERE operation_id=?",
            (request.operation_id,),
        ).fetchone()
        if previous is not None:
            if (previous["ticket_id"], previous["worker"]) != (request.ticket, request.worker):
                raise ExtensionError("conflict", "ready generation has already been routed")
            return _reply({"reservation": reservation, "replayed": True})
        _require_revision(task, request.version)
        notice = board_observation.current_notice(db, scope, request.ticket)
        if (
            notice is None
            or not notice["ready"]
            or notice["ready_generation"] != request.generation
        ):
            raise ExtensionError("conflict", "ticket is not in the requested ready generation")
        commit_static_reservation(db, task, reservation, actor=scope.principal, now=call.now)
        _consume_change(db, scope, request.ticket)
        log.info("planner %s reserved Board ticket %s", scope.principal, request.ticket)
        return _reply({"reservation": reservation, "replayed": False})


def _reply(result: dict[str, object]) -> dict[str, object]:
    return {**result, "text": json.dumps(result)}
