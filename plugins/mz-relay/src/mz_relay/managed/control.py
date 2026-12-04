"""Managed project controls and durable ticket dispatch."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from mz_relay.clock import Clock
from mz_relay.envelope import Kind, Status
from mz_relay.errors import RelayError
from mz_relay.ext import board_data
from mz_relay.ext.board_admin import GRANT_LEVELS, BoardGrant, designate_worker
from mz_relay.extensions import ExtArgs, Extensions, object_schema
from mz_relay.human_decisions import DispatchApproval
from mz_relay.ids import new_id
from mz_relay.managed.archive import ProjectArchive
from mz_relay.managed.archive_data import decode_worker, worker_definition
from mz_relay.managed.attempts import STATUS_PAGE_LIMIT, AttemptStatus, RestartApproval
from mz_relay.managed.board_wakes import BoardWakes
from mz_relay.managed.config import ControlSelection, ManagedConfig, ManagedConfigError
from mz_relay.managed.contracts import (
    AttemptRef,
    ControlAction,
    ProcessState,
    ProjectSpec,
    WorkerSpec,
)
from mz_relay.managed.driver import DriverEvent, wire_items, wire_text
from mz_relay.managed.pool_records import MAX_POOL_SLOTS, PoolKey, PoolRecords, PoolSpec
from mz_relay.managed.records import (
    ManagedProject,
    ManagedRecords,
    MutationScope,
    _Mutation,
    project_record,
)
from mz_relay.managed.supervisor import ManagedSupervisor
from mz_relay.managed.team_data import (
    _WORKER_SELECT,
    EFFECTIVE_WORKER_SELECT,
    _worker,
    current_attempt,
    team_records,
    worker_record,
)
from mz_relay.managed.usage_view import USAGE_PAGE_LIMIT, UsageCard
from mz_relay.protocol import MAX_LINE_BYTES, Response, encode
from mz_relay.roster import MANAGED_PREFIX, NAME_RE, RosterCache
from mz_relay.service import ManagedControlCall, ProjectDispatch, _Args
from mz_relay.store import Store, StoredMessage

log = logging.getLogger(__name__)
_MAX_REVISION = 2**63 - 1
_PAGE = 32
_STATUS_PREVIEW_CHARS = 256
# Allow room for the wire envelope and MCP text encoding.
_STATUS_PAGE_BYTES = MAX_LINE_BYTES // 2
_STRING = {"type": "string", "minLength": 1}
_PAGE_FIELDS = {"after": _STRING, "limit": {"type": "integer", "minimum": 1, "maximum": 64}}
_PROJECT = {"project": _STRING}
_WRITE = {"operation_id": _STRING}
_REVISION = {"expected_revision": {"type": "integer", "minimum": 0}}
_FIELDS: dict[ControlAction, dict[str, object]] = {
    ControlAction.CREATE: {"slug": _STRING, "title": _STRING, "repo_alias": _STRING, **_WRITE},
    ControlAction.TEAM_SAVE: {
        **_PROJECT,
        **_REVISION,
        **_WRITE,
        "workers": {"type": "array", "items": {"type": "object"}},
    },
    ControlAction.START: {**_PROJECT, **_REVISION, **_WRITE},
    ControlAction.POOL_SCALE: {
        **_PROJECT,
        **_WRITE,
        "pool": _STRING,
        "count": {"type": "integer", "minimum": 1, "maximum": MAX_POOL_SLOTS},
    },
    ControlAction.STATUS: {**_PROJECT, **_PAGE_FIELDS},
    ControlAction.DISPATCH: {
        **_PROJECT,
        **_WRITE,
        "worker_id": _STRING,
        "ticket_id": _STRING,
        "decision_id": {"type": "integer", "minimum": 1},
    },
    ControlAction.SAVE: {**_PROJECT, **_WRITE},
    ControlAction.EXPORT: {**_PROJECT, **_WRITE},
    ControlAction.SET_ACCESS: {
        **_PROJECT,
        **_WRITE,
        "agent": _STRING,
        "access": {"enum": list(GRANT_LEVELS)},
    },
}
_REQUIRED = {
    ControlAction.STATUS: ("project",),
    ControlAction.DISPATCH: ("project", "operation_id", "worker_id", "ticket_id"),
    ControlAction.SET_ACCESS: ("project", "operation_id", "access"),
}
_DESCRIPTIONS = {
    ControlAction.CREATE: "Create a managed project using an authorized local repository alias.",
    ControlAction.TEAM_SAVE: "Replace the desired worker team at the specified revision.",
    ControlAction.START: "Queue missing worker attempts for the authorized project revision.",
    ControlAction.POOL_SCALE: "Start additional exact workers in a configured project pool.",
    ControlAction.STATUS: "Read a bounded snapshot of a managed project.",
    ControlAction.DISPATCH: "Designate an eligible worker and queue a durable ticket handoff.",
    ControlAction.SAVE: "Save a durable checkpoint of an authorized project.",
    ControlAction.EXPORT: "Create a portable export and return its opaque artifact ID.",
    ControlAction.SET_ACCESS: (
        "Set Board access for an agent or, if agent is omitted, the project default. "
        "Use inherit to clear an agent override."
    ),
}


def tool_catalog(actions: frozenset[ControlAction]) -> list[dict[str, object]]:
    return [
        {
            "name": f"project_{action.value}",
            "description": _DESCRIPTIONS[action],
            "inputSchema": object_schema(fields, _REQUIRED.get(action, tuple(fields))),
        }
        for action, fields in _FIELDS.items()
        if action in actions
    ]


def _workers(args: Mapping[str, object]) -> tuple[WorkerSpec, ...]:
    try:
        return tuple(map(decode_worker, wire_items(args.get("workers"))))
    except (ValueError, KeyError) as exc:
        raise RelayError("invalid_args", "invalid managed worker specification") from exc


@dataclass(frozen=True)
class ControlDeps:
    records: ManagedRecords
    supervisor: ManagedSupervisor
    config: Callable[[], ManagedConfig]
    roster: RosterCache
    store: Store
    clock: Clock
    extensions: Extensions
    activity: Callable[[AttemptStatus], tuple[DriverEvent, ...]]
    attestation_live: Callable[[AttemptRef], bool]
    archive: ProjectArchive
    usage: Callable[[tuple[str, ...]], dict[str, UsageCard]]


class ProjectControl:
    def __init__(self, deps: ControlDeps) -> None:
        self.deps = deps
        self.records = deps.records
        self.board_wakes = BoardWakes(deps)
        self.pools = PoolRecords(self.records)
        with self.records.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS managed_dispatch_outbox(
                message_id TEXT PRIMARY KEY, principal TEXT NOT NULL, operation_id TEXT NOT NULL,
                project TEXT NOT NULL, ticket_id TEXT NOT NULL, worker_id TEXT NOT NULL,
                attempt_id TEXT NOT NULL, designation_version INTEGER NOT NULL,
                repo_alias TEXT NOT NULL, profile_id TEXT NOT NULL, body TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending', retry_at REAL, reason TEXT,
                retries INTEGER NOT NULL DEFAULT 0, UNIQUE(principal, operation_id),
                FOREIGN KEY(principal, operation_id)
                  REFERENCES managed_mutations(principal, operation_id))""")
            db.execute(
                "CREATE INDEX IF NOT EXISTS managed_dispatch_due "
                "ON managed_dispatch_outbox(state, retry_at, message_id)"
            )

    def _project(self, slug: str) -> ManagedProject:
        if NAME_RE.fullmatch(slug) is None:
            raise RelayError("invalid_args", "invalid project slug")
        project = self.records.project(slug)
        if project is None:
            raise RelayError("not_found", "no managed project")
        return project

    def has_pending_handoff(self, ref: AttemptRef) -> bool:
        with self.records.connect() as db:
            return (
                self.board_wakes.has_pending(db, ref)
                or db.execute(
                    "SELECT 1 FROM managed_dispatch_outbox WHERE attempt_id=? AND state='pending' "
                    "LIMIT 1",
                    (ref.attempt_id,),
                ).fetchone()
                is not None
            )

    def select(self, action: ControlAction, arguments: Mapping[str, object]) -> ControlSelection:
        fields = _FIELDS.get(action)
        if fields is None or arguments.keys() - fields.keys():
            raise RelayError("invalid_args", "unsupported managed action or arguments")
        if action is ControlAction.SET_ACCESS:
            with self.records.connect() as db:
                return self._grant_selection(db, self._grant(arguments))
        args = _Args(action, arguments)
        if action is ControlAction.CREATE:
            try:
                spec = ProjectSpec(args.text("slug"), args.text("title"), args.text("repo_alias"))
            except ValueError as exc:
                raise RelayError("invalid_args", str(exc)) from exc
            return ControlSelection(action, spec.slug, spec.repo_alias)
        slug = args.text("project")
        if action is ControlAction.POOL_SCALE:
            return self.pools.selection(PoolKey(slug, args.text("pool")))
        project = self._project(slug)
        if action in {ControlAction.STATUS, ControlAction.SAVE, ControlAction.EXPORT}:
            with self.records.connect() as db:
                profiles = frozenset(
                    row["profile_id"]
                    for row in db.execute(
                        f"SELECT DISTINCT profile_id FROM ({EFFECTIVE_WORKER_SELECT}) "
                        "WHERE project=? AND profile_id IS NOT NULL",
                        (slug,),
                    )
                )
            return ControlSelection(action, slug, project.spec.repo_alias, profiles)
        specs: tuple[WorkerSpec, ...]
        if action is ControlAction.DISPATCH:
            member = self.records.worker(args.text("worker_id"))
            if member is None or member.project != slug or member.spec is None:
                raise RelayError("not_found", "no desired worker in project")
            specs = (member.spec,)
        else:
            specs = self.records.worker_specs(slug)
            if action is ControlAction.TEAM_SAVE:
                specs += _workers(arguments)
        return ControlSelection(
            action, slug, project.spec.repo_alias, frozenset(spec.profile_id for spec in specs)
        )

    def dispatch(
        self, call: ManagedControlCall, *, removed_slots: tuple[str, ...] | None = None
    ) -> dict[str, object]:
        action, slug = call.selection.action, call.selection.project
        args = _Args(action, call.arguments)
        config = self.deps.config()
        if action is ControlAction.STATUS:
            return self.status(slug, args)
        operation = args.message_id("operation_id")
        if action in {ControlAction.SAVE, ControlAction.EXPORT}:
            return self.deps.archive.save(call, operation)
        if action is ControlAction.SET_ACCESS:
            return self._set_access(call, operation)
        if action is ControlAction.POOL_SCALE:
            key = PoolKey(slug, args.text("pool"))
            count = args.integer("count", 1, MAX_POOL_SLOTS)
            jobs = self.deps.supervisor.scale_pool(
                key, operation_id=operation, scope=call.scope, count=count
            )
            return {
                "project_id": slug,
                "pool": key.name,
                "jobs": list(jobs),
                "revision": self._project(slug).revision,
            }
        if action is ControlAction.CREATE:
            assert call.selection.repo_alias is not None
            spec = ProjectSpec(slug, args.text("title"), call.selection.repo_alias)
            config.resolve_repository(spec)
            revision = self.records.create_project(spec, scope=call.scope, operation_id=operation)
        elif action is ControlAction.TEAM_SAVE:
            workers = _workers(call.arguments)
            for worker in workers:
                config.resolve_profile(worker)
            revision = self.records.save_team(
                slug,
                workers,
                expected_revision=args.integer("expected_revision", 0, _MAX_REVISION),
                scope=call.scope,
                operation_id=operation,
                removed_slots=removed_slots,
            )
        elif action is ControlAction.START:
            config.resolve_repository(self._project(slug).spec)
            for worker in self.records.worker_specs(slug):
                config.resolve_profile(worker)
            revision = args.integer("expected_revision", 0, _MAX_REVISION)
            jobs = self.deps.supervisor.start_team(
                slug, revision, scope=call.scope, operation_id=operation
            )
            return {"project_id": slug, "revision": revision, "jobs": list(jobs)}
        else:
            return self._enqueue_dispatch(call, args, operation)
        return {"project_id": slug, "revision": revision}

    @staticmethod
    def _grant(arguments: Mapping[str, object]) -> BoardGrant:
        grant = BoardGrant.parse(
            {key: value for key, value in arguments.items() if key != "operation_id"}
        )
        if not NAME_RE.fullmatch(grant.project) or (
            grant.agent is not None and not NAME_RE.fullmatch(grant.agent)
        ):
            raise RelayError("invalid_args", "invalid project or agent name")
        return grant

    def _grant_selection(self, db: sqlite3.Connection, grant: BoardGrant) -> ControlSelection:
        project = project_record(db, grant.project)
        if (
            project is None
            and not db.execute("SELECT 1 FROM projects WHERE name=?", (grant.project,)).fetchone()
        ):
            raise board_data.not_found(f"project {grant.project}")
        agent = grant.agent
        profiles: frozenset[str] = frozenset()
        if agent is None:
            profiles = frozenset(
                worker.spec.profile_id
                for worker in team_records(db, grant.project)
                if worker.spec is not None
            )
        elif agent.startswith(MANAGED_PREFIX):
            worker = worker_record(db, agent)
            if worker is None or worker.project != grant.project or worker.spec is None:
                raise RelayError("not_found", "no desired worker in project")
            profiles = frozenset({worker.spec.profile_id})
        elif agent not in self.deps.roster.current().agents:
            raise RelayError("not_found", "no static agent")
        return ControlSelection(
            ControlAction.SET_ACCESS,
            grant.project,
            None if project is None else project.spec.repo_alias,
            profiles,
        )

    def _set_access(self, call: ManagedControlCall, operation: str) -> dict[str, object]:
        grant = self._grant(call.arguments)
        payload = (ControlAction.SET_ACCESS, grant.project, grant.agent, grant.access)
        mutation = _Mutation.from_input(call.scope, operation, payload)
        with self.records.connect() as db, board_data.transaction(db):
            selection = self._grant_selection(db, grant)
            call.scope.require(selection)
            board_only = selection.repo_alias is None
            revision = None if board_only else mutation.replay(db)
            replayed = mutation.replay_board_grant(db) if board_only else revision is not None
            if not replayed:
                revision = grant.apply(db, actor=call.scope.principal, now=self.deps.clock.now())
                if revision is None:
                    mutation.record_board_grant(db, grant.project)
                else:
                    mutation.record(db, selection, revision)
                log.info("updated Board access on %s for %s", grant.project, call.scope.principal)
        return {"project_id": grant.project, "revision": revision}

    def _enqueue_dispatch(
        self, call: ManagedControlCall, args: _Args, operation: str
    ) -> dict[str, object]:
        selection = call.selection
        slug = selection.project
        ticket, worker = args.text("ticket_id"), args.text("worker_id")
        decision_id = args.optional_integer("decision_id", 1, _MAX_REVISION)
        principal = call.scope.principal
        mutation = _Mutation.from_input(
            call.scope, operation, (selection.action, slug, ticket, worker)
        )
        with self.records.connect() as db, board_data.transaction(db):
            self.deps.roster.current().require_inbound(worker, principal)
            row = db.execute(
                "SELECT * FROM managed_dispatch_outbox WHERE principal=? AND operation_id=?",
                (principal, operation),
            ).fetchone()
            wake = db.execute(
                "SELECT * FROM managed_board_wakes WHERE principal=? AND operation_id=?",
                (principal, operation),
            ).fetchone()
            current = current_attempt(db, worker) if row is None and wake is None else None
            # An approval tied to an old attempt cannot authorize a new session.
            if row is not None:
                attempt = row["attempt_id"]
            elif current is not None and current.process_state in {
                ProcessState.STARTING,
                ProcessState.RUNNING,
            }:
                attempt = current.ref.attempt_id
            else:
                attempt = None
            approval = DispatchApproval(principal, slug, ticket, operation, worker, attempt)
            if (
                decision_id is not None or self.deps.config().requires_dispatch_approval(principal)
            ) and not self.deps.store.decisions.approves_dispatch(
                approval, decision_id=decision_id
            ):
                raise RelayError("not_allowed", "dispatch requires a matching approved decision")
            if mutation.replay(db) is None:
                call.scope.require(selection)
                previous = board_data.any_task(db, ticket)
                if previous["project"] == slug and previous["designated_worker"] is not None:
                    raise RelayError("conflict", "ticket already has a designated worker")
                project = project_record(db, slug)
                assert project is not None
                if attempt is None:
                    mutation.record(db, selection, project.revision)
                    wake = self.board_wakes.reserve(
                        db, approval, selection, project.revision, decision_id
                    )
                    return self.board_wakes.card(wake)
                admitted_attempt = designate_worker(
                    db, slug, ticket, worker, admit=self._admit_dispatch
                )
                version = board_data.any_task(db, ticket)["version"]
                msg_id = new_id()
                mutation.record(db, selection, project.revision)
                row = db.execute(
                    """INSERT INTO managed_dispatch_outbox
                    (message_id, principal, operation_id, project, ticket_id, worker_id,
                     attempt_id, designation_version, repo_alias, profile_id, body)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *""",
                    (
                        msg_id,
                        call.scope.principal,
                        operation,
                        slug,
                        ticket,
                        worker,
                        admitted_attempt.attempt_id,
                        version,
                        selection.repo_alias,
                        next(iter(selection.profile_ids)),
                        f"Ticket: {ticket}",
                    ),
                ).fetchone()
                log.info("queued managed dispatch %s for %s", msg_id, ticket)
            elif wake is not None:
                return self.board_wakes.card(wake)
            elif row is None:
                raise RelayError("conflict", "operation ID already used")
        return self._dispatch_card(row)

    def _admit_dispatch(self, attempt: AttemptRef) -> None:
        # The service holds the project lock shared by dispatch and close reservation.
        if self.deps.store.managed_closing(attempt):
            raise RelayError("conflict", "managed session is closing")

    def _committed_dispatch(self, row: sqlite3.Row) -> StoredMessage | None:
        stored = self.deps.store.get(row["principal"], row["message_id"])
        if stored is None:
            return None
        env = stored.envelope
        if (
            env.to,
            env.kind,
            env.body,
            env.in_reply_to,
            env.context_id,
            env.hop,
        ) != (row["worker_id"], Kind.REQUEST, row["body"], None, row["message_id"], 0):
            return None
        return stored

    def dispatch_is_admitted(self, row: sqlite3.Row) -> bool:
        # Processing the outbox also succeeds for a message still awaiting human approval.
        stored = self._committed_dispatch(row)
        return stored is not None and stored.status in {
            Status.QUEUED,
            Status.DELIVERING,
            Status.HANDED_OFF,
            Status.DELIVERED,
            Status.FALLBACK,
            Status.LEASED,
            Status.ACKED,
        }

    def _dispatch_card(self, row: sqlite3.Row, *, operator: bool = False) -> dict[str, object]:
        stored = self._committed_dispatch(row)
        status = None if stored is None else stored.status
        card: dict[str, object] = {
            "project_id": row["project"],
            "ticket_id": row["ticket_id"],
            "worker_id": row["worker_id"],
            "attempt_id": row["attempt_id"],
            "message_id": row["message_id"],
            "state": row["state"],
            "retry_at": row["retry_at"],
            "reason": row["reason"],
            "delivery_status": status,
            "delivered": bool(stored and (status is Status.DELIVERED or stored.via is not None)),
            "acknowledged": status is Status.ACKED,
        }
        if operator:
            via = None if stored is None else stored.via
            card["source"] = row["principal"]
            card["pull_received"] = None if via is None else via == "inbox"
        return card

    def _dispatch_refusal(self, db: sqlite3.Connection, row: sqlite3.Row) -> str | None:
        project, worker = row["project"], row["worker_id"]
        selection = ControlSelection(
            ControlAction.DISPATCH, project, row["repo_alias"], frozenset({row["profile_id"]})
        )
        try:
            config = self.deps.config()
        except ManagedConfigError:
            return "dispatch_authority_unavailable"
        principal: str = row["principal"]
        if principal not in self.deps.roster.current().agents or not config.allows_orchestrator(
            principal, selection
        ):
            return "dispatch_authority_revoked"
        if config.requires_dispatch_approval(principal):
            approval = DispatchApproval(
                principal,
                project,
                row["ticket_id"],
                row["operation_id"],
                worker,
                row["attempt_id"],
            )
            if not self.deps.store.decisions.approves_dispatch(approval):
                return "dispatch_approval_required"
        desired = project_record(db, project)
        if desired is None or desired.spec.repo_alias != selection.repo_alias:
            return "dispatch_project_changed"
        member = worker_record(db, worker)
        active = current_attempt(db, worker)
        if (
            member is None
            or member.spec is None
            or member.spec.profile_id != row["profile_id"]
            or active is None
            or active.ref.attempt_id != row["attempt_id"]
            or active.process_state not in {ProcessState.STARTING, ProcessState.RUNNING}
            or not board_data.may_claim(db, project, worker)
        ):
            return "dispatch_recipient_ineligible"
        try:
            config.resolve_profile(member.spec)
        except ManagedConfigError:
            return "dispatch_recipient_ineligible"
        task = db.execute(
            "SELECT 1 FROM tasks WHERE project=? AND id=? AND state='open' "
            "AND designated_worker=? AND version=?",
            (project, row["ticket_id"], worker, row["designation_version"]),
        ).fetchone()
        return None if task is not None else "dispatch_designation_changed"

    def drain(self, send: Callable[[ProjectDispatch], dict[str, object]]) -> bool:
        """Called under the project lock, outside any open Board writer transaction."""
        now = self.deps.clock.now()
        with self.records.connect() as db:
            pending = db.execute(
                "SELECT * FROM managed_dispatch_outbox WHERE state='pending' "
                "AND (retry_at IS NULL OR retry_at<=?) ORDER BY retry_at, message_id LIMIT ?",
                (now, _PAGE),
            ).fetchall()
            for row in pending:
                self._drain_one(db, row, send, now)
            return bool(pending)

    def _drain_one(
        self,
        db: sqlite3.Connection,
        row: sqlite3.Row,
        send: Callable[[ProjectDispatch], dict[str, object]],
        now: float,
    ) -> None:
        reason = self._dispatch_refusal(db, row)
        message_id: str = row["message_id"]
        if reason is None:
            try:
                send(
                    ProjectDispatch(
                        row["principal"],
                        row["project"],
                        row["worker_id"],
                        message_id,
                        row["body"],
                        attempt_id=row["attempt_id"],
                    )
                )
            except (OSError, sqlite3.OperationalError) as exc:
                log.warning("managed dispatch %s deferred: %s", message_id, type(exc).__name__)
                self._retry(db, row, now, "dispatch_io_retry")
                return
            except RelayError as exc:
                if exc.code in {
                    "inbox_full",
                    "store_error",
                    "daemon_unavailable",
                }:
                    self._retry(db, row, now, exc.code)
                    return
                reason = exc.code
        # A matching relay commit can settle an earlier, authorized enqueue.
        if reason is not None and self._committed_dispatch(row) is not None:
            reason = None
        self._finish_dispatch(db, row, reason)

    @staticmethod
    def _finish_dispatch(db: sqlite3.Connection, row: sqlite3.Row, reason: str | None) -> None:
        message_id: str = row["message_id"]
        with board_data.transaction(db):
            if reason is not None:
                db.execute(
                    "UPDATE tasks SET designated_worker=NULL, version=version+1 "
                    "WHERE project=? AND id=? AND state='open' "
                    "AND designated_worker=? AND version=?",
                    (
                        row["project"],
                        row["ticket_id"],
                        row["worker_id"],
                        row["designation_version"],
                    ),
                )
                log.info("managed dispatch %s terminated: %s", message_id, reason)
            db.execute(
                "UPDATE managed_dispatch_outbox SET state=?, reason=?, retry_at=NULL "
                "WHERE message_id=?",
                ("processed" if reason is None else "terminal", reason, message_id),
            )

    @staticmethod
    def _retry(db: sqlite3.Connection, row: sqlite3.Row, now: float, reason: str) -> None:
        db.execute(
            "UPDATE managed_dispatch_outbox SET retries=retries+1, reason=?, retry_at=? "
            "WHERE message_id=?",
            (reason, now + min(2 ** min(row["retries"], 6), 60), row["message_id"]),
        )

    def status(self, slug: str, args: _Args, *, operator: bool = False) -> dict[str, object]:
        project = self._project(slug)
        limit = args.integer("limit", 1, STATUS_PAGE_LIMIT, _PAGE)
        after = _worker_page_after(args.optional_text("after"), project.revision)
        with self.records.connect() as db:
            workers = db.execute(
                "SELECT worker_id,slot_key,profile_id,"
                "json_extract(launch_spec,'$.harness') AS harness,"
                "substr(json_extract(launch_spec,'$.role'),1,?) AS role "
                f"FROM ({EFFECTIVE_WORKER_SELECT}) "
                "WHERE project=? AND profile_id IS NOT NULL AND worker_id>? "
                "ORDER BY worker_id LIMIT ?",
                (_STATUS_PREVIEW_CHARS, slug, after or "", limit + 1),
            ).fetchall()
            tickets = db.execute(
                "SELECT id,title,state,priority,assignee,designated_worker FROM tasks "
                "WHERE project=? AND archived=0 ORDER BY n DESC LIMIT ?",
                (slug, limit),
            ).fetchall()
            reports = db.execute(
                "SELECT e.task AS ticket_id,e.at,e.actor,substr(e.note,1,?) AS text "
                "FROM task_events e "
                "JOIN tasks t ON t.id=e.task WHERE t.project=? AND e.kind='note' "
                "ORDER BY e.id DESC LIMIT ?",
                (_STATUS_PREVIEW_CHARS, slug, limit),
            ).fetchall()
            dispatches = db.execute(
                "SELECT * FROM managed_dispatch_outbox WHERE project=? "
                "ORDER BY message_id DESC LIMIT ?",
                (slug, limit),
            ).fetchall()
        attempts = {
            row.attempt.ref.worker_id: self._attempt_card(row)
            for row in self.deps.supervisor.status(slug, after=after, limit=limit)
        }
        result: dict[str, object] = {
            **asdict(project.spec),
            "title": project.spec.title[:_STATUS_PREVIEW_CHARS],
            "project_id": slug,
            "revision": project.revision,
            "tickets": [dict(row) for row in tickets],
            "reports": [dict(row) for row in reports],
            "dispatches": [self._dispatch_card(row, operator=operator) for row in dispatches],
            "watch_seq": self.deps.store.events_after(None, 1).last_seq,
        }
        count = min(limit, len(workers))
        worker_cards = [dict(row) for row in workers[:count]]
        while True:
            page = workers[:count]
            result["workers"] = worker_cards[:count]
            result["attempts"] = [
                attempts[row["worker_id"]] for row in page if row["worker_id"] in attempts
            ]
            result["next_cursor"] = (
                f"{project.revision}:{page[-1]['worker_id']}" if len(workers) > count else None
            )
            if len(encode(Response(0, True, result=result))) <= _STATUS_PAGE_BYTES:
                return result
            if count <= 1:
                raise RelayError("invalid_request", "managed status exceeds its response budget")
            count //= 2

    def _saved_team_page(self, slug: str, args: _Args) -> dict[str, object]:
        limit = args.integer("limit", 1, STATUS_PAGE_LIMIT, _PAGE)
        cards: list[dict[str, object]] = []
        with self.records.connect() as db:
            # The revision and worker definitions must describe the same committed team.
            db.execute("BEGIN")
            project = project_record(db, slug)
            if project is None:
                raise RelayError("not_found", "no managed project")
            after = _worker_page_after(args.optional_text("after"), project.revision)
            result: dict[str, object] = {
                "project_id": slug,
                "revision": project.revision,
                "workers": cards,
                "next_cursor": None,
            }
            for row in db.execute(
                f"{_WORKER_SELECT} WHERE w.project=? AND w.profile_id IS NOT NULL "
                "AND w.worker_id>? "
                "ORDER BY w.worker_id LIMIT ?",
                (slug, after or "", limit + 1),
            ):
                if len(cards) == limit:
                    return result
                worker = _worker(row)
                if worker.spec is None:
                    raise RelayError("invalid_request", "saved worker definition is unavailable")
                previous_cursor = result["next_cursor"]
                cards.append(
                    {"worker_id": worker.worker_id, "definition": worker_definition(worker.spec)}
                )
                result["next_cursor"] = f"{project.revision}:{worker.worker_id}"
                if len(encode(Response(0, True, result=result))) > _STATUS_PAGE_BYTES:
                    cards.pop()
                    if not cards:
                        raise RelayError(
                            "invalid_request", "saved worker definition exceeds its response budget"
                        )
                    result["next_cursor"] = previous_cursor
                    return result
        result["next_cursor"] = None
        return result

    def _attempt_card(self, row: AttemptStatus) -> dict[str, object]:
        attempt = row.attempt
        return {
            "worker_id": attempt.ref.worker_id,
            "attempt_id": attempt.ref.attempt_id,
            "revision": attempt.revision,
            "process_state": attempt.process_state,
            "native_state": attempt.native_state,
            "native_session_id": attempt.native_session_id,
            "workspace_path": attempt.workspace_path,
            "job_id": row.job_id,
            "job": row.job,
            "stage": row.stage,
            "reason": row.reason,
            "probe": row.probe,
            "ready": row.ready and self.deps.attestation_live(attempt.ref),
            "presence": row.presence,
            "activity": [asdict(event) for event in self.deps.activity(row)],
        }

    def operator(
        self,
        action: str,
        arguments: Mapping[str, object],
        config: ManagedConfig,
        restart: Callable[[RestartApproval], str],
    ) -> dict[str, object]:
        args = _Args(action, arguments)
        if action == "usage":
            if arguments.keys() != {"worker_ids"}:
                raise RelayError("invalid_args", "usage requires worker IDs")
            try:
                worker_ids = tuple(map(wire_text, wire_items(arguments["worker_ids"])))
            except ValueError as exc:
                raise RelayError("invalid_args", "invalid usage worker IDs") from exc
            if len(worker_ids) > USAGE_PAGE_LIMIT or any(
                not worker_id.startswith(MANAGED_PREFIX) or not NAME_RE.fullmatch(worker_id)
                for worker_id in worker_ids
            ):
                raise RelayError("invalid_args", "invalid usage worker IDs")
            return {"usage": self.deps.usage(worker_ids)}
        if action == "pool_list":
            if arguments.keys() - {"project", "after", "limit"}:
                raise RelayError("invalid_args", "invalid pool list arguments")
            project = self._project(args.text("project"))
            limit = args.integer("limit", 1, STATUS_PAGE_LIMIT, _PAGE)
            after = args.optional_text("after") or ""
            pools = self.pools.overview(project.spec.slug, after, limit + 1)
            return {
                "project_id": project.spec.slug,
                "pools": [asdict(pool) for pool in pools[:limit]],
                "next_cursor": pools[limit - 1].name if len(pools) > limit else None,
            }
        if action in {"pool_configure", "pool_status"}:
            key = PoolKey(args.text("project"), args.text("pool"))
            project = self._project(key.project)
            saved_revision = None
            if action == "pool_configure":
                if arguments.keys() != {
                    "project",
                    "pool",
                    "template_slot",
                    "minimum",
                    "maximum",
                    "enabled",
                    "operation_id",
                    "expected_revision",
                } or not isinstance(arguments["enabled"], bool):
                    raise RelayError("invalid_args", "pool configuration requires exact settings")
                spec = PoolSpec(
                    args.text("template_slot"),
                    args.integer("minimum", 0, MAX_POOL_SLOTS),
                    args.integer("maximum", 0, MAX_POOL_SLOTS),
                    arguments["enabled"],
                )
                scope = MutationScope(
                    "user",
                    lambda selection: (
                        selection.action is ControlAction.TEAM_SAVE
                        and selection.project == key.project
                        and selection.repo_alias == project.spec.repo_alias
                    ),
                )
                saved_revision = self.pools.configure(
                    key,
                    spec,
                    scope=scope,
                    operation_id=args.message_id("operation_id"),
                    expected_revision=args.integer("expected_revision", 0, _MAX_REVISION),
                )
            elif arguments.keys() != {"project", "pool"}:
                raise RelayError("invalid_args", "pool status requires a project and pool")
            status = self.deps.supervisor.pool_status(key)
            return {
                "project_id": key.project,
                "revision": project.revision,
                "pool": key.name,
                "settings": asdict(status.settings),
                "slots": [asdict(slot) for slot in status.slots],
                "availability": asdict(status.availability),
                **({"settings_revision": saved_revision} if saved_revision is not None else {}),
            }
        if action == "list":
            limit = args.integer("limit", 1, STATUS_PAGE_LIMIT, _PAGE)
            after = args.optional_text("after") or ""
            with self.records.connect() as db:
                rows = db.execute(
                    "SELECT p.name AS project_id,substr(p.title,1,?) AS title,"
                    "p.archived,m.repo_alias,m.revision "
                    "FROM managed_projects m JOIN projects p ON p.name=m.project "
                    "WHERE p.name>? ORDER BY p.name LIMIT ?",
                    (_STATUS_PREVIEW_CHARS, after, limit + 1),
                ).fetchall()
            return {
                "projects": [dict(row) for row in rows[:limit]],
                "next_cursor": rows[limit - 1]["project_id"] if len(rows) > limit else None,
                "watch_seq": self.deps.store.events_after(None, 1).last_seq,
            }
        if action == "profiles":
            return {
                "profiles": [
                    {
                        "id": profile.id,
                        "harness": profile.harness,
                        "model": profile.model,
                        "label": profile.label,
                        "scope": profile.scope,
                        "tools": profile.tools,
                    }
                    for profile in config.profiles.values()
                ]
            }
        if action == "repositories":
            return {
                "repositories": [
                    {"alias": alias, "path": str(path)}
                    for alias, path in config.repositories.items()
                ]
            }
        if action in {"notes_add", "notes_list", "notes_delete"}:
            return self.deps.extensions.human(
                "notes", action.removeprefix("notes_"), arguments, self.deps.clock.now()
            )
        if action == "download":
            if arguments.keys() != {"export_id"}:
                raise RelayError("invalid_args", "download requires only an export ID")
            return self.deps.archive.download(args.message_id("export_id"))
        if action == "restore":
            if arguments.keys() != {"archive", "operation_id"}:
                raise RelayError("invalid_args", "restore requires an archive and operation ID")
            return self.deps.archive.restore(args.text("archive"), args.message_id("operation_id"))
        if action == "restart":
            slug = args.text("project")
            revision = args.integer("expected_revision", 0, _MAX_REVISION)
            try:
                approval = RestartApproval(
                    args.message_id("approval_id"),
                    slug,
                    AttemptRef(args.text("worker_id"), args.message_id("attempt_id")),
                    revision,
                )
            except ValueError as exc:
                raise RelayError("invalid_args", "invalid restart approval") from exc
            return {"project_id": slug, "job_id": restart(approval), "revision": revision}
        try:
            control = ControlAction(action)
        except ValueError as exc:
            raise RelayError("invalid_args", "unknown managed operator action") from exc
        if control not in _FIELDS or control in {ControlAction.DISPATCH, ControlAction.SET_ACCESS}:
            raise RelayError("invalid_args", "unknown managed operator action")
        if control is ControlAction.STATUS and "definitions" in arguments:
            if arguments["definitions"] is not True:
                raise RelayError("invalid_args", "invalid saved team definition request")
            status_args = {key: value for key, value in arguments.items() if key != "definitions"}
            selection = self.select(control, status_args)
            return self._saved_team_page(selection.project, _Args(action, status_args))
        if control is ControlAction.TEAM_SAVE and "removed_slots" in arguments:
            if arguments.keys() != _FIELDS[control].keys() | {"removed_slots"}:
                raise RelayError("invalid_args", "invalid managed team edit arguments")
            try:
                removed_slots = tuple(map(wire_text, wire_items(arguments["removed_slots"])))
            except ValueError as exc:
                raise RelayError("invalid_args", "invalid removed worker slots") from exc
            slug = args.text("project")
            repo = self._project(slug).spec.repo_alias
            selection = ControlSelection(control, slug, repo)
            # Operators are authorized for the project even if a replay removed a profile.
            scope = MutationScope(
                "user",
                lambda selected: (
                    selected.action is control
                    and selected.project == slug
                    and selected.repo_alias == repo
                ),
            )
            return self.dispatch(
                ManagedControlCall(selection, arguments, scope), removed_slots=removed_slots
            )
        selection = self.select(control, arguments)
        if control is ControlAction.STATUS:
            return self.status(selection.project, args, operator=True)
        scope = MutationScope("user", lambda selected: selected == selection)
        return self.dispatch(ManagedControlCall(selection, arguments, scope))


def _worker_page_after(cursor: str | None, revision: int) -> str | None:
    if cursor is None:
        return None
    cursor_revision, _, worker = cursor.partition(":")
    if not NAME_RE.fullmatch(worker) or not cursor_revision.isdecimal():
        raise RelayError("invalid_args", "invalid worker cursor")
    if cursor_revision != str(revision):
        raise RelayError("conflict", "project revision changed; restart pagination")
    return worker


def legacy_managed_target(
    ext: str, action: str, arguments: Mapping[str, object], state_dir: Path
) -> bool:
    """Resolve project names from the same records the legacy mutation will address."""
    board = state_dir / "ext" / "board.db"
    if ext not in {"board", "notes"} or not board.is_file():
        return False
    args = ExtArgs(arguments, set(arguments))
    project: str | None = None
    records = ManagedRecords(board)
    with records.connect() as db:
        if not board_data.managed_schema(db):
            return False
        if ext == "board" and action in {"create_project", "archive_project"}:
            project = args.optional_text("name")
        elif ext == "board" and action != "set_access":
            ticket = args.optional_text("id")
            if ticket is None:
                return False
            found = db.execute("SELECT project FROM tasks WHERE id=?", (ticket,)).fetchone()
            project = None if found is None else found["project"]
        elif ext == "notes" and action == "delete":
            note_id = arguments.get("id")
            if type(note_id) is not int:
                return False
            path = state_dir / "ext" / "notes.db"
            notes = ManagedRecords(path)
            with notes.connect() as connection:
                found = connection.execute(
                    "SELECT project FROM notes WHERE id=?", (note_id,)
                ).fetchone()
                project = None if found is None else found["project"]
        else:
            project = args.optional_text("project")
        return project is not None and board_data.managed_project(db, project)
