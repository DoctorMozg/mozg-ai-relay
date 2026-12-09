"""Preview, approve and apply a Board plan for a managed crew."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from graphlib import CycleError, TopologicalSorter
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, cast

from mz_relay.errors import RelayError
from mz_relay.ext import board_data
from mz_relay.extensions import object_schema
from mz_relay.human_decisions import DecisionQueue, DecisionRequest
from mz_relay.ids import valid_id
from mz_relay.managed.archive_data import decode_worker, worker_definition
from mz_relay.managed.config import ControlSelection, HarnessProfile
from mz_relay.managed.contracts import ControlAction, WorkerAction, WorkerSpec
from mz_relay.managed.crew_preview import TASK_ADVISOR, TASK_WEB_RESEARCHER, CrewPreview
from mz_relay.managed.records import ManagedProject, project_record
from mz_relay.managed.team_data import reserve_team_slots, team_records
from mz_relay.roster import NAME_RE, Harness, ToolMode

if TYPE_CHECKING:
    from mz_relay.managed.supervisor import ManagedSupervisor

log = logging.getLogger(__name__)

_TEXT = {"type": "string", "minLength": 1}
_TEXTS = {"type": "array", "items": _TEXT}
_MAX_TICKETS = 32
_MAX_INTERACTIONS = 32
_MAX_PREVIEW_BYTES = 12 * 1024
_ORCHESTRATOR = "@orchestrator"
_INTERACTION_FIELDS = ("from_slot", "to_slot", "when", "request")
_TICKET_FIELDS = {
    **dict.fromkeys(
        ("key", "slot", "title", "body", "acceptance", "verify", "red_ticket", "reviewer_slot"),
        _TEXT,
    ),
    **dict.fromkeys(("after", "owned_paths", "reviewer_slots"), _TEXTS),
}
_TICKET_REQUIRED = ("key", "slot", "title", "body", "acceptance", "verify", "after")
_PLAN_FIELDS = {
    "crew": {"type": "object", "description": "The exact crew_template_preview arguments."},
    "tickets": {
        "type": "array",
        "minItems": 1,
        "maxItems": _MAX_TICKETS,
        "items": object_schema(_TICKET_FIELDS, _TICKET_REQUIRED),
    },
    "answers": {
        "type": "array",
        "items": object_schema({"question": _TEXT, "answer": _TEXT}, ("question", "answer")),
    },
    "interactions": {
        "type": "array",
        "description": "Planned Relay requests between selected slots or @orchestrator.",
        "maxItems": _MAX_INTERACTIONS,
        "items": object_schema(dict.fromkeys(_INTERACTION_FIELDS, _TEXT), _INTERACTION_FIELDS),
    },
}
_REQUEST_FIELDS = {**_PLAN_FIELDS, "operation_id": _TEXT}
_TEST_TICKET_FIELDS: dict[str, object] = {
    **dict.fromkeys(
        ("project", "operation_id", "implementation_ticket", "title", "body", "acceptance"), _TEXT
    ),
    "request_id": {"type": "integer", "minimum": 1},
}
_FIELDS: dict[str, dict[str, object]] = {
    "project_plan_preview": _PLAN_FIELDS,
    "project_plan_request": _REQUEST_FIELDS,
    "project_plan_apply": {**_REQUEST_FIELDS, "decision_id": {"type": "integer", "minimum": 1}},
    "project_plan_test_ticket": _TEST_TICKET_FIELDS,
}
_DESCRIPTIONS = {
    "project_plan_preview": "Validate an answered Board DAG and preview the exact crew and grants.",
    "project_plan_request": "Ask the operator to approve the exact plan in Held for you.",
    "project_plan_apply": "Apply the approved preview once and queue the approved crew.",
    "project_plan_test_ticket": "Create a linked test ticket for an authenticated coder request.",
}
PLAN_TOOLS = frozenset(_FIELDS)

PLAN_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS managed_plan_applies(
        principal TEXT NOT NULL, operation_id TEXT NOT NULL, project TEXT NOT NULL
        REFERENCES managed_projects(project), input_hash TEXT NOT NULL, profile_ids TEXT NOT NULL,
        result TEXT NOT NULL, PRIMARY KEY(principal, operation_id))""",
    """CREATE TABLE IF NOT EXISTS managed_plan_tickets(
        ticket TEXT PRIMARY KEY REFERENCES tasks(id), worker TEXT NOT NULL,
        principal TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS managed_plan_launches(
        job_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS managed_plan_web_profiles(
        worker_id TEXT PRIMARY KEY REFERENCES managed_workers(worker_id),
        fingerprint TEXT NOT NULL)""",
)


def plan_tool_catalog() -> list[dict[str, object]]:
    return [
        {
            "name": name,
            "description": _DESCRIPTIONS[name],
            "inputSchema": object_schema(fields, [key for key in fields if key != "interactions"]),
        }
        for name, fields in _FIELDS.items()
    ]


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _digest(value: object) -> str:
    return sha256(_json(value).encode()).hexdigest()


def launch_fingerprint(repository: Path, profile: HarnessProfile, worker: WorkerSpec) -> str:
    return _digest(
        (
            str(repository),
            worker_definition(worker),
            str(profile.executable),
            profile.account,
            profile.model,
            sorted(profile.environment),
            profile.label,
            profile.zone,
            profile.local,
            profile.scope,
            profile.tools,
            profile.keep_alive_s,
        )
    )


def _object(value: object, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise RelayError("invalid_args", f"{field} must be an object")
    return cast(dict[str, object], value)


def _text(fields: Mapping[str, object], key: str, limit: int = 2048) -> str:
    value = fields.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\0" in value:
        raise RelayError("invalid_args", f"{key} must be non-empty text within {limit} characters")
    return value


def _name(value: object) -> str:
    if not isinstance(value, str) or not NAME_RE.fullmatch(value):
        raise RelayError("invalid_args", "expected a Relay name")
    return value


def _strings(value: object, field: str) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or len(value) > _MAX_TICKETS
        or not all(isinstance(item, str) and 0 < len(item) <= 240 for item in value)
    ):
        raise RelayError("invalid_args", f"invalid {field}")
    if len(set(value)) != len(value):
        raise RelayError("invalid_args", f"{field} must contain distinct values")
    return tuple(value)


def _owns_path(value: str) -> bool:
    path = PurePosixPath(value)
    return bool(
        path.parts
        and not path.is_absolute()
        and path.as_posix() == value
        and ".." not in path.parts
        and path.parts[0] != ".git"
        and "\\" not in value
        and all(ord(char) >= 32 for char in value)
    )


@dataclass(frozen=True)
class PlanTicket:
    key: str
    slot: str
    title: str
    body: str
    acceptance: str
    verify: str
    after: tuple[str, ...]
    owned_paths: tuple[str, ...]
    red_ticket: str | None
    reviewer_slot: str | None
    reviewer_slots: tuple[str, ...] = ()

    @property
    def reviewers(self) -> tuple[str, ...]:
        return (self.reviewer_slot,) if self.reviewer_slot is not None else self.reviewer_slots

    @classmethod
    def parse(cls, value: object) -> PlanTicket:
        row = _object(value, "ticket")
        if row.keys() - _TICKET_FIELDS.keys() or not set(_TICKET_REQUIRED) <= row.keys():
            raise RelayError("invalid_args", "invalid plan ticket fields")
        paths = _strings(row.get("owned_paths", []), "owned_paths")
        panel = tuple(map(_name, _strings(row.get("reviewer_slots", []), "reviewer_slots")))
        if "reviewer_slots" in row and (len(panel) < 2 or "reviewer_slot" in row):
            raise RelayError(
                "invalid_args", "a panel requires at least two distinct reviewer slots"
            )
        if any(not _owns_path(path) for path in paths):
            raise RelayError(
                "invalid_args", "owned paths must be canonical repository-relative paths"
            )
        return cls(
            _name(row["key"]),
            _name(row["slot"]),
            _text(row, "title", 160),
            _text(row, "body"),
            _text(row, "acceptance", 1000),
            _text(row, "verify", 512),
            tuple(map(_name, _strings(row["after"], "after"))),
            paths,
            _name(row["red_ticket"]) if "red_ticket" in row else None,
            _name(row["reviewer_slot"]) if "reviewer_slot" in row else None,
            panel,
        )


@dataclass(frozen=True)
class PlanPreview:
    project: ManagedProject
    repo: Path
    workers: tuple[WorkerSpec, ...]
    tickets: dict[str, PlanTicket]
    view: dict[str, object]
    digest: str
    contacts: PlanContacts
    web_slots: frozenset[str]


def _plan_tickets(value: object, roles: dict[str, tuple[object, object]]) -> dict[str, PlanTicket]:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_TICKETS:
        raise RelayError("invalid_args", f"a plan requires 1 to {_MAX_TICKETS} tickets")
    tickets: dict[str, PlanTicket] = {}
    for entry in value:
        ticket = PlanTicket.parse(entry)
        if ticket.key in tickets or ticket.slot not in roles:
            raise RelayError(
                "invalid_args", "ticket keys must be unique and use a selected crew slot"
            )
        tickets[ticket.key] = ticket
    try:
        order = tuple(
            TopologicalSorter({key: ticket.after for key, ticket in tickets.items()}).static_order()
        )
    except CycleError:
        raise RelayError("invalid_args", "plan tickets contain a dependency cycle") from None
    if set(order) != tickets.keys():
        raise RelayError("invalid_args", "plan dependencies must refer to tickets in this plan")
    upstream: dict[str, set[str]] = {}
    for key in order:
        parents = tickets[key].after
        upstream[key] = set(parents).union(*(upstream[parent] for parent in parents))
    red_tickets: set[str] = set()
    for ticket in tickets.values():
        if any(reviewer not in roles or reviewer == ticket.slot for reviewer in ticket.reviewers):
            raise RelayError("invalid_args", "reviewers must be different selected crew slots")
        if roles[ticket.slot] != ("development-crew", "code-writer"):
            if ticket.red_ticket is not None or ticket.reviewer_slots:
                raise RelayError(
                    "invalid_args",
                    "only development implementation can declare RED or a review panel",
                )
            continue
        red = tickets.get(ticket.red_ticket or "")
        if (
            red is None
            or red.key not in ticket.after
            or red.key in red_tickets
            or roles[red.slot] != ("development-crew", "test-writer")
            or not ticket.reviewers
            or any(
                roles[reviewer] != ("development-crew", "reviewer")
                and (not ticket.reviewer_slots or roles[reviewer][0] != "review-panel")
                for reviewer in ticket.reviewers
            )
            or not ticket.owned_paths
            or not red.owned_paths
        ):
            raise RelayError(
                "invalid_args",
                "implementation needs owned paths, a dedicated RED prerequisite and a reviewer",
            )
        if any(
            left == right or left.startswith(right + "/") or right.startswith(left + "/")
            for left in ticket.owned_paths
            for right in red.owned_paths
        ):
            raise RelayError("invalid_args", "implementation and test paths must be disjoint")
        if set(ticket.after) - {red.key} - upstream[red.key]:
            raise RelayError(
                "invalid_args", "the RED ticket must wait for the implementation prerequisites"
            )
        red_tickets.add(red.key)
    return {key: tickets[key] for key in order}


def _answers(value: object) -> list[dict[str, str]]:
    if not isinstance(value, list) or len(value) > 24:
        raise RelayError("invalid_args", "answers must list the resolved planning questions")
    answers = []
    for item in value:
        fields = _object(item, "answer")
        if fields.keys() != {"question", "answer"}:
            raise RelayError("invalid_args", "each planning question must have an answer")
        answers.append({key: _text(fields, key, 1000) for key in ("question", "answer")})
    return answers


def _grant_workers(
    crew: dict[str, object],
    tickets: dict[str, PlanTicket],
    routes: Mapping[str, frozenset[str]],
    web_slots: frozenset[str],
) -> tuple[tuple[WorkerSpec, ...], list[dict[str, object]]]:
    specs = cast(list[dict[str, object]], crew["workers"])
    cards = cast(list[dict[str, object]], crew["slots"])
    selected = {str(card["slot_key"]): card for card in cards}
    actions: dict[str, set[WorkerAction]] = {slot: set() for slot in selected}
    for ticket in tickets.values():
        actions[ticket.slot].update((WorkerAction.CLAIM, WorkerAction.UPDATE))
        for reviewer in ticket.reviewers:
            actions[reviewer].add(WorkerAction.REVIEW)
    workers: list[WorkerSpec] = []
    for raw in specs:
        # The existing crew tool returns a wire document, including tuples before encoding.
        spec = decode_worker(json.loads(_json(raw)))
        if spec.slot_key in selected:
            spec = replace(
                spec, grants=replace(spec.grants, actions=frozenset(actions[spec.slot_key]))
            )
            card = selected[spec.slot_key]
            card["role"] = spec.role
            card["grants"] = worker_definition(spec)["grants"]
            card["send_to_slots"] = sorted(routes[spec.slot_key])
            card["web_research"] = spec.slot_key in web_slots
        workers.append(spec)
    return tuple(workers), cards


@dataclass(frozen=True)
class PlanInteraction:
    from_slot: str
    to_slot: str
    when: str
    request: str


def _interactions(value: object, slots: set[str]) -> tuple[PlanInteraction, ...]:
    if not isinstance(value, list) or len(value) > _MAX_INTERACTIONS:
        raise RelayError("invalid_args", "interactions must be a list of planned requests")
    result = []
    endpoints = slots | {_ORCHESTRATOR}
    for item in value:
        fields = _object(item, "interaction")
        if fields.keys() != set(_INTERACTION_FIELDS):
            raise RelayError("invalid_args", "invalid interaction fields")
        source, target = (_text(fields, key, 240) for key in ("from_slot", "to_slot"))
        if source not in endpoints or target not in endpoints or source == target:
            raise RelayError("invalid_args", "interaction must connect two different crew contacts")
        result.append(
            PlanInteraction(
                source, target, _text(fields, "when", 240), _text(fields, "request", 512)
            )
        )
    if len(set(result)) != len(result):
        raise RelayError("invalid_args", "duplicate planned interaction")
    return tuple(result)


@dataclass(frozen=True)
class PlanContacts:
    orchestrator: str
    interactions: tuple[PlanInteraction, ...]
    routes: dict[str, frozenset[str]]
    board_only: frozenset[str]
    panel_reviewers: frozenset[str]

    def brief_workers(
        self, workers: tuple[WorkerSpec, ...], ids: Mapping[str, str]
    ) -> tuple[WorkerSpec, ...]:
        entries = {peer.slot_key: f"{peer.slot_key} ({ids[peer.slot_key]})" for peer in workers}
        entries[_ORCHESTRATOR] = f"orchestrator ({self.orchestrator})"
        directory = sorted(workers, key=lambda peer: peer.slot_key)
        briefed = []
        for worker in workers:
            slot = worker.slot_key
            allowed = self.routes[slot]
            lines = [
                "## Relay crew directory",
                f"- {entries[_ORCHESTRATOR]}: assigns tickets and coordinates handoffs.",
            ]
            for peer in directory:
                key = peer.slot_key
                route = "through the orchestrator"
                if key == slot:
                    route = "you"
                elif key in allowed:
                    route = "direct Relay"
                lines.append(f"- {entries[key]}: {peer.role}, {route}.")
            lines.append("")
            if slot in self.board_only:
                lines.append(
                    "Report your results or blockers through the Relay Board tools available "
                    "for your role."
                )
            else:
                lines.append(
                    "Send ticket reports to the orchestrator through Relay and keep required "
                    "Board evidence on the ticket. Use the Relay ID in parentheses for direct "
                    "requests. Include the relevant ticket and artifact or commit when available. "
                    "Ask approved advisors and web researchers directly for on-demand help. "
                    "Route other unplanned requests, Board assignments and ownership changes "
                    "through the orchestrator. Delegate crew work through Relay."
                )
            if slot in self.panel_reviewers:
                lines.extend(
                    (
                        "",
                        "For panel reviews, inspect the candidate commit named in the request. "
                        "Submit your independent verdict and complete notes on its Board ticket "
                        "with board_review, candidate_commit, and review_round. Keep the verdict "
                        "and findings in that submission until the panel closes. After submitting, "
                        "finish the Relay request with ack(id, finished=true).",
                    )
                )
            exchanges = []
            for item in self.interactions:
                if item.from_slot == slot:
                    exchanges.append(
                        f"- When {item.when}: Ask {entries[item.to_slot]}: {item.request}"
                    )
                elif item.to_slot == slot:
                    exchanges.append(
                        f'- When {entries[item.from_slot]} asks about "{item.when}": '
                        f"{item.request} Reply to the requester through Relay."
                    )
            if exchanges:
                lines.extend(("", "## Planned Relay requests", *exchanges))
            grants = replace(
                worker.grants, send_peers=worker.grants.send_peers | {ids[key] for key in allowed}
            )
            briefed.append(
                replace(
                    worker,
                    grants=grants,
                    initial_prompt=f"{worker.initial_prompt}\n\n" + "\n".join(lines),
                )
            )
        return tuple(briefed)


def _post(
    db: sqlite3.Connection,
    project: str,
    principal: str,
    ticket: PlanTicket,
    worker: str,
    now: float,
) -> str:
    n = db.execute("SELECT coalesce(max(n),0)+1 FROM tasks WHERE project=?", (project,)).fetchone()[
        0
    ]
    ticket_id = f"{project}-{n}"
    db.execute(
        """INSERT INTO tasks(id,project,n,title,body,acceptance,state,creator,
                            created_at,updated_at) VALUES(?,?,?,?,?,?,'open',?,?,?)""",
        (
            ticket_id,
            project,
            n,
            ticket.title,
            f"{ticket.body}\n\nVerify: {ticket.verify}",
            ticket.acceptance,
            principal,
            now,
            now,
        ),
    )
    db.execute("INSERT INTO managed_plan_tickets VALUES(?,?,?)", (ticket_id, worker, principal))
    board_data.add_event(db, ticket_id, now, principal, "posted")
    return ticket_id


def _review_vendor(profile: HarnessProfile) -> str:
    if profile.harness is Harness.CLAUDE:
        return "anthropic"
    if profile.harness is Harness.CODEX:
        return "openai"
    if profile.harness is Harness.AGY:
        base_model = profile.model.partition("#")[0].lower()
        if base_model.startswith("claude-"):
            return "anthropic"
        if "/" in base_model:
            vendor, _, _ = base_model.partition("/")
            if vendor:
                return vendor
        return "google"
    vendor, separator, model = profile.model.partition("/")
    if profile.harness is Harness.OPENCODE and vendor == "openrouter":
        vendor, separator, model = model.partition("/")
    if not separator or not vendor or not model:
        raise RelayError(
            "invalid_args", f"panel profile {profile.id} needs a vendor-qualified model"
        )
    return vendor.lower()


class ProjectPlan:
    def __init__(
        self, crew: CrewPreview, decisions: DecisionQueue, supervisor: ManagedSupervisor
    ) -> None:
        self.crew = crew
        self.decisions = decisions
        self.supervisor = supervisor

    def _preview(self, args: dict[str, object]) -> PlanPreview:
        crew_args = _object(args["crew"], "crew")
        selected = self.crew.query("crew_template_preview", crew_args, plan=True)
        project = self.crew._project(_name(selected["project"]))
        if project.revision != selected["revision"]:
            raise RelayError("conflict", "project revision changed")
        roles = {
            str(card["slot_key"]): (card["template_id"], card["source_slot"])
            for card in cast(list[dict[str, object]], selected["slots"])
        }
        tickets = _plan_tickets(args["tickets"], roles)
        web_slots = frozenset(slot for slot, role in roles.items() if role == TASK_WEB_RESEARCHER)
        helpers = web_slots | {slot for slot, role in roles.items() if role == TASK_ADVISOR}
        interactions = _interactions(args.get("interactions", []), set(roles))
        peers = {slot: set(roles if slot in helpers else helpers) - {slot} for slot in roles}
        for interaction in interactions:
            if interaction.from_slot != _ORCHESTRATOR and interaction.to_slot != _ORCHESTRATOR:
                peers[interaction.from_slot].add(interaction.to_slot)
                peers[interaction.to_slot].add(interaction.from_slot)
        routes = {slot: frozenset(targets) for slot, targets in peers.items()}
        with self.crew.records.connect() as db:
            existing = {worker.slot_key: worker for worker in team_records(db, project.spec.slug)}
        workers, cards = _grant_workers(selected, tickets, routes, web_slots)
        if {worker.slot_key for worker in workers} != roles.keys():
            raise RelayError("conflict", "include every existing worker when previewing the launch")
        profiles = {
            worker.slot_key: self.crew.config.resolve_profile(worker, zone=project.spec.zone)
            for worker in workers
        }
        panel_vendors: dict[str, str] = {}
        for ticket in tickets.values():
            if ticket.reviewer_slots:
                vendors = {
                    reviewer: _review_vendor(profiles[reviewer])
                    for reviewer in ticket.reviewer_slots
                }
                if len(set(vendors.values())) != len(vendors):
                    raise RelayError(
                        "invalid_args", f"{ticket.key}: panel requires distinct model vendors"
                    )
                panel_vendors.update(vendors)
        board_only = frozenset(
            slot
            for slot, profile in profiles.items()
            if profile.harness is Harness.CODEX
            and profile.tools is ToolMode.READ_ONLY
            and not routes[slot]
        )
        orchestrated_slots = {
            item.to_slot if item.from_slot == _ORCHESTRATOR else item.from_slot
            for item in interactions
            if _ORCHESTRATOR in (item.from_slot, item.to_slot)
        }
        direct_reports = helpers | {
            slot
            for slot, (template, _) in roles.items()
            if template == "review-panel" and slot not in panel_vendors
        }
        unavailable = board_only & (orchestrated_slots | direct_reports)
        if unavailable:
            slots = ", ".join(sorted(unavailable))
            raise RelayError(
                "invalid_args",
                f"read-only Codex cannot send Relay messages for {slots} without an approved "
                "managed peer; choose a profile that can send",
            )
        for card in cards:
            slot = str(card["slot_key"])
            card["relay_send"] = slot not in board_only
            if slot in panel_vendors:
                card["model_vendor"] = panel_vendors[slot]
        contacts = PlanContacts(
            self.crew.scope.principal, interactions, routes, board_only, frozenset(panel_vendors)
        )
        preview_ids = {
            slot: existing[slot].worker_id if slot in existing else slot for slot in roles
        }
        kept = {card["slot_key"] for card in cards if card["change"] == "keep"}
        briefed_workers = contacts.brief_workers(workers, preview_ids)
        for worker in briefed_workers:
            if worker.slot_key in kept and existing[worker.slot_key].spec != worker:
                raise RelayError(
                    "conflict", f"keeping {worker.slot_key} would change its brief or grants"
                )
        self._require(project, frozenset(worker.profile_id for worker in workers))
        repo = self.crew.config.resolve_repository(project.spec)
        view: dict[str, object] = {
            "project": project.spec.slug,
            "revision": project.revision,
            "base_ref": selected["base_ref"],
            "slots": cards,
            "tickets": [asdict(ticket) for ticket in tickets.values()],
            "order": list(tickets),
            "answers": _answers(args["answers"]),
            "interactions": [asdict(interaction) for interaction in interactions],
        }
        if len(json.dumps(view, indent=2, ensure_ascii=False).encode()) > _MAX_PREVIEW_BYTES:
            raise RelayError("invalid_args", "plan exceeds the operator preview size limit")
        launches = {
            worker.slot_key: launch_fingerprint(repo, profiles[worker.slot_key], worker)
            for worker in briefed_workers
        }
        return PlanPreview(
            project, repo, workers, tickets, view, _digest((view, launches)), contacts, web_slots
        )

    def _require(self, project: ManagedProject, profiles: frozenset[str]) -> None:
        for action in (ControlAction.TEAM_SAVE, ControlAction.START, ControlAction.DISPATCH):
            self.crew.scope.require(
                ControlSelection(
                    action,
                    project.spec.slug,
                    project.spec.repo_alias,
                    profiles,
                    zone=project.spec.zone,
                )
            )

    def run(self, tool: str, arguments: dict[str, object], now: float) -> dict[str, object]:
        fields = _FIELDS.get(tool)
        if (
            fields is None
            or arguments.keys() - fields.keys()
            or fields.keys() - arguments.keys() - {"interactions"}
        ):
            raise RelayError("invalid_args", "invalid project plan fields")
        if tool == "project_plan_preview":
            plan = self._preview(arguments)
            return {**plan.view, "digest": plan.digest}
        operation = arguments["operation_id"]
        if not isinstance(operation, str) or not valid_id(operation):
            raise RelayError("invalid_args", "project plan requires a valid operation ID")
        if tool == "project_plan_test_ticket":
            return self._followup(arguments, operation, now)
        principal = self.crew.scope.principal
        if tool == "project_plan_request":
            plan = self._preview(arguments)
            request = DecisionRequest.for_plan(
                plan.project.spec.slug,
                operation,
                plan.digest,
                json.dumps(plan.view, indent=2, ensure_ascii=False),
            )
            return self.decisions.submit(principal, request, now)
        decision = arguments["decision_id"]
        if type(decision) is not int or not 1 <= decision < 2**63:
            raise RelayError("invalid_args", "plan requires a valid operator decision ID")
        return self._apply(arguments, operation, decision, now)

    def _receipt(
        self, db: sqlite3.Connection, operation: str, input_hash: str
    ) -> dict[str, object] | None:
        row = db.execute(
            "SELECT * FROM managed_plan_applies WHERE principal=? AND operation_id=?",
            (self.crew.scope.principal, operation),
        ).fetchone()
        if row is None:
            return None
        project = project_record(db, row["project"])
        if project is None:
            raise RelayError("not_found", "managed project is unavailable")
        profiles = frozenset(cast(list[str], json.loads(row["profile_ids"])))
        self._require(project, profiles)
        if row["input_hash"] != input_hash:
            raise RelayError("conflict", "operation ID belongs to a different plan")
        return cast(dict[str, object], json.loads(row["result"]))

    def _apply(
        self, args: dict[str, object], operation: str, decision: int, now: float
    ) -> dict[str, object]:
        records, scope = self.crew.records, self.crew.scope
        input_hash = _digest(args)
        with records.connect() as db:
            receipt = self._receipt(db, operation, input_hash)
        if receipt is not None:
            return receipt
        plan = self._preview(args)
        project = plan.project.spec.slug
        if not self.decisions.approves_plan(
            scope.principal, project, operation, plan.digest, decision_id=decision
        ):
            raise RelayError(
                "not_allowed", "the exact plan needs operator approval in Held for you"
            )
        profiles = frozenset(worker.profile_id for worker in plan.workers)
        with records.connect() as db, board_data.transaction(db):
            receipt = self._receipt(db, operation, input_hash)
            if receipt is not None:
                return receipt
            if not board_data.project_open(db, project):
                raise RelayError("conflict", "managed project is archived")
            worker_ids = reserve_team_slots(
                db, project, (worker.slot_key for worker in plan.workers)
            )
            workers = plan.contacts.brief_workers(plan.workers, worker_ids)
            revision = records.save_team(
                project,
                workers,
                expected_revision=plan.project.revision,
                scope=scope,
                operation_id="plan-save-" + _digest(operation)[:32],
                connection=db,
            )
            launches = self._save_launch_fingerprints(db, plan, workers, worker_ids)
            ids = self._post_plan(db, plan, worker_ids, now)
            jobs = self.supervisor.start_team(
                project,
                revision,
                scope=scope,
                operation_id="plan-start-" + _digest(operation)[:32],
                connection=db,
            )
            for job in jobs:
                slot = db.execute(
                    "SELECT w.slot_key FROM managed_launch_jobs j JOIN managed_attempts a "
                    "ON a.attempt_id=j.attempt_id "
                    "JOIN managed_workers w ON w.worker_id=a.worker_id "
                    "WHERE j.job_id=?",
                    (job,),
                ).fetchone()[0]
                db.execute("INSERT INTO managed_plan_launches VALUES(?,?)", (job, launches[slot]))
            result: dict[str, object] = {
                "project": project,
                "digest": plan.digest,
                "revision": revision,
                "ticket_ids": ids,
                "worker_ids": worker_ids,
                "jobs": list(jobs),
            }
            db.execute(
                "INSERT INTO managed_plan_applies VALUES(?,?,?,?,?,?)",
                (
                    scope.principal,
                    operation,
                    project,
                    input_hash,
                    _json(sorted(profiles)),
                    _json(result),
                ),
            )
        if jobs:
            self.supervisor.deps.notify(project)
        log.info("applied Relay plan to %s with %d tickets", project, len(ids))
        return result

    def _save_launch_fingerprints(
        self,
        db: sqlite3.Connection,
        plan: PlanPreview,
        workers: tuple[WorkerSpec, ...],
        worker_ids: Mapping[str, str],
    ) -> dict[str, str]:
        launches = {}
        for worker in workers:
            slot = worker.slot_key
            fingerprint = launch_fingerprint(
                plan.repo, self.crew.config.profiles[worker.profile_id], worker
            )
            launches[slot] = fingerprint
            if slot in plan.web_slots:
                db.execute(
                    "INSERT INTO managed_plan_web_profiles VALUES(?,?) "
                    "ON CONFLICT(worker_id) DO UPDATE SET fingerprint=excluded.fingerprint",
                    (worker_ids[slot], fingerprint),
                )
            else:
                db.execute(
                    "DELETE FROM managed_plan_web_profiles WHERE worker_id=?", (worker_ids[slot],)
                )
        return launches

    def _post_plan(
        self, db: sqlite3.Connection, plan: PlanPreview, workers: Mapping[str, str], now: float
    ) -> dict[str, str]:
        project = plan.project.spec.slug
        ticket_ids: dict[str, str] = {}
        for ticket in plan.tickets.values():
            task_id = _post(
                db, project, self.crew.scope.principal, ticket, workers[ticket.slot], now
            )
            db.executemany(
                "INSERT INTO task_deps VALUES(?, ?)",
                [(task_id, ticket_ids[dep]) for dep in ticket.after],
            )
            ticket_ids[ticket.key] = task_id
            if ticket.red_ticket is not None:
                from mz_relay.ext.board_handoff import AcceptancePolicy, install_policy

                red = plan.tickets[ticket.red_ticket]
                install_policy(
                    db,
                    task_id,
                    AcceptancePolicy(
                        repository=plan.repo,
                        base_commit=str(plan.view["base_ref"]),
                        owned_paths=ticket.owned_paths,
                        test_paths=red.owned_paths,
                        coder=workers[ticket.slot],
                        test_writer=workers[red.slot],
                        reviewer=workers[ticket.reviewers[0]],
                        red_ticket=ticket_ids[red.key],
                        panel_reviewers=tuple(workers[slot] for slot in ticket.reviewer_slots),
                    ),
                )
        return ticket_ids

    def _followup(
        self, arguments: dict[str, object], operation: str, now: float
    ) -> dict[str, object]:
        from mz_relay.ext.board_handoff import attach_test, get_test_request

        project = _name(arguments["project"])
        implementation = _text(arguments, "implementation_ticket", 64)
        request_id = arguments["request_id"]
        if type(request_id) is not int or not 1 <= request_id < 2**63:
            raise RelayError("invalid_args", "a test handoff needs a valid request ID")
        input_hash = _digest(arguments)
        principal = self.crew.scope.principal
        with self.crew.records.connect() as db, board_data.transaction(db):
            receipt = self._receipt(db, operation, input_hash)
            if receipt is not None:
                return receipt
            current = project_record(db, project)
            if current is None or not board_data.project_open(db, project):
                raise RelayError("not_found", "open managed project is unavailable")
            target = db.execute(
                "SELECT p.test_writer FROM board_acceptance_policy p "
                "JOIN tasks t ON t.id=p.ticket JOIN managed_plan_tickets m ON m.ticket=p.ticket "
                "WHERE t.project=? AND t.id=? AND m.principal=? AND t.archived=0",
                (project, implementation, principal),
            ).fetchone()
            if target is None:
                raise RelayError("not_found", "implementation ticket is outside this plan")
            writer = next(
                (row for row in team_records(db, project) if row.worker_id == target[0]), None
            )
            if writer is None or writer.spec is None:
                raise RelayError("conflict", "the approved test writer is unavailable")
            profiles = frozenset({writer.spec.profile_id})
            self._require(current, profiles)
            self.crew.scope.require(
                ControlSelection(
                    ControlAction.DISPATCH,
                    project,
                    current.spec.repo_alias,
                    profiles,
                    zone=current.spec.zone,
                )
            )
            request = get_test_request(db, implementation, request_id)
            ticket_id = request["test_ticket"]
            if ticket_id is None:
                body = _text(arguments, "body")
                body += (
                    f"\n\nCandidate: {request['candidate_commit']}"
                    f"\nExpected behavior: {request['expected_behavior']}"
                )
                ticket = PlanTicket(
                    "test-handoff",
                    writer.slot_key,
                    _text(arguments, "title", 160),
                    body,
                    _text(arguments, "acceptance", 1000),
                    "Report the test commit, command and observed result.",
                    (),
                    (),
                    None,
                    None,
                )
                ticket_id = _post(db, project, principal, ticket, writer.worker_id, now)
                attach_test(db, implementation, request_id, ticket_id)
            result = {"project": project, "ticket_id": ticket_id, "worker_id": writer.worker_id}
            db.execute(
                "INSERT INTO managed_plan_applies VALUES(?,?,?,?,?,?)",
                (principal, operation, project, input_hash, _json(sorted(profiles)), _json(result)),
            )
        return result
