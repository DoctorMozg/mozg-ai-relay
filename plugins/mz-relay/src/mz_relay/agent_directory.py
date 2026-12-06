"""Operator-only Relay identities, labels, and permission updates."""

from __future__ import annotations

import logging
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping, Set
from typing import TypedDict

from mz_relay.errors import RelayError
from mz_relay.ext.board_data import transaction
from mz_relay.managed.config import ControlSelection, ManagedConfig
from mz_relay.managed.contracts import AttemptRef, ControlAction, GrantSet
from mz_relay.managed.records import ManagedRecords, MutationScope, _Mutation, project_record
from mz_relay.managed.team_data import current_attempt, save_worker_grants, worker_record
from mz_relay.roster import MANAGED_PREFIX, NAME_RE, USER_NAME, AgentSpec, Roster

log = logging.getLogger(__name__)
AGENT_PAGE_LIMIT = 64
_PREVIEW_CHARS = 256


class AgentCard(TypedDict):
    id: str
    display_name: str
    role: str
    harness: str
    zone: str
    project: str | None
    team: str | None
    online: bool
    local: bool
    tools: str | None
    slot_key: str | None
    profile_id: str | None
    model: str | None
    process_state: str | None


def _display_stem(slot: str) -> str:
    parts = slot.split("-")
    while len(parts) > 1 and parts[-1].isdigit():
        parts.pop()
    return next((part for part in reversed(parts) if part), slot)


def _managed_cards(
    db: sqlite3.Connection, config: ManagedConfig, online: Set[str]
) -> list[AgentCard]:
    counters: Counter[tuple[str, str]] = Counter()
    managed: list[AgentCard] = []
    # Slots stay in this table when removed from the team. Count them in allocation
    # order so removing, restoring, or adding a slot does not change another name.
    rows = db.execute(
        """SELECT w.worker_id, w.project, w.slot_key, s.pool,
           COALESCE(w.profile_id, m.profile_id) AS profile_id,
           json_extract(COALESCE(w.launch_spec, m.launch_spec), '$.role') AS role,
           json_extract(COALESCE(w.launch_spec, m.launch_spec), '$.harness') AS harness,
           p.title, p.zone, a.process_state
           FROM managed_workers w JOIN projects p ON p.name=w.project
           LEFT JOIN managed_pool_slots s ON s.worker_id=w.worker_id
           LEFT JOIN managed_pool_workers m ON m.worker_id=w.worker_id
           LEFT JOIN managed_attempts a ON a.worker_id=w.worker_id AND a.is_current=1
           ORDER BY w.rowid"""
    )
    for row in rows:
        slot, pool = row["slot_key"], row["pool"]
        stem = f"pool-{pool}" if pool else _display_stem(slot)
        key = (row["project"], stem)
        counters[key] += 1
        if row["profile_id"] is None:
            continue
        profile = config.profiles.get(row["profile_id"])
        managed.append(
            {
                "id": row["worker_id"],
                "display_name": f"{stem}#{counters[key]}",
                "role": row["role"][:_PREVIEW_CHARS],
                "harness": row["harness"],
                "zone": row["zone"],
                "project": row["project"],
                "team": row["title"][:_PREVIEW_CHARS],
                "online": row["worker_id"] in online,
                "local": bool(profile and profile.local),
                "tools": profile.tools if profile else None,
                "slot_key": slot,
                "profile_id": row["profile_id"],
                "model": profile.model[:_PREVIEW_CHARS] if profile else None,
                "process_state": row["process_state"],
            }
        )
    return managed


def _static_card(agent: AgentSpec, online: Set[str]) -> AgentCard:
    return {
        "id": agent.name,
        "display_name": agent.name,
        "role": agent.role[:_PREVIEW_CHARS],
        "harness": agent.harness,
        "zone": agent.zone,
        "project": None,
        "team": None,
        "online": agent.name in online,
        "local": agent.local,
        "tools": agent.tools,
        "slot_key": None,
        "profile_id": None,
        "model": None,
        "process_state": None,
    }


def agent_directory(
    static: Mapping[str, AgentSpec],
    online: Set[str],
    config: ManagedConfig,
    records: ManagedRecords | None,
    *,
    after: str | None,
) -> dict[str, object]:
    cards = [_static_card(agent, online) for agent in static.values()]
    if records is not None:
        with records.connect() as db:
            cards.extend(_managed_cards(db, config, online))
    ordered = sorted(
        (card for card in cards if not after or card["id"] > after), key=lambda card: card["id"]
    )
    agents = ordered[:AGENT_PAGE_LIMIT]
    return {
        "agents": agents,
        "next_cursor": agents[-1]["id"] if len(ordered) > AGENT_PAGE_LIMIT else None,
    }


def agent_detail(
    agent_id: str,
    roster: Roster,
    online: Set[str],
    config: ManagedConfig,
    records: ManagedRecords | None,
    load_attempt: Callable[[str, int, AttemptRef], dict[str, object] | None] | None,
) -> dict[str, object]:
    if (agent := roster.agents.get(agent_id)) is not None:
        inbound = roster.inbound.get(agent_id)
        return {
            "agent": _static_card(agent, online),
            "permissions": {
                "actions": [],
                "send_peers": sorted(agent.may_send_to),
                "editable": False,
                **({"inbound": sorted(inbound)} if inbound is not None else {}),
            },
            "description": agent.description,
            "revision": None,
            "attempt": None,
        }
    if records is None or load_attempt is None:
        raise RelayError("not_found", "agent not found")
    with records.connect() as db:
        db.execute("BEGIN")
        cards = _managed_cards(db, config, online)
        card = next((card for card in cards if card["id"] == agent_id), None)
        worker = worker_record(db, agent_id) if card else None
        if worker is None or worker.spec is None or card is None:
            raise RelayError("not_found", "agent not found")
        project = project_record(db, worker.project)
        assert project is not None
        attempt = current_attempt(db, agent_id)
    return {
        "agent": card,
        "permissions": {
            "actions": sorted(worker.spec.grants.actions),
            "send_peers": sorted(worker.spec.grants.send_peers),
            "editable": True,
        },
        "revision": project.revision,
        "attempt": load_attempt(worker.project, project.revision, attempt.ref) if attempt else None,
    }


def save_agent_permissions(
    records: ManagedRecords,
    agent_id: str,
    grants: GrantSet,
    *,
    expected_revision: int,
    operation_id: str,
) -> dict[str, object]:
    if not agent_id.startswith(MANAGED_PREFIX) or not NAME_RE.fullmatch(agent_id):
        raise RelayError("not_allowed", "only managed agent permissions can be edited")
    if type(expected_revision) is not int or not 0 <= expected_revision < 2**63 - 1:
        raise RelayError("invalid_args", "invalid managed team revision")
    scope = MutationScope(USER_NAME, lambda selection: selection.action is ControlAction.TEAM_SAVE)
    mutation = _Mutation.from_input(
        scope,
        operation_id,
        (
            "agent_permissions",
            agent_id,
            expected_revision,
            sorted(grants.actions),
            sorted(grants.send_peers),
        ),
    )
    with records.connect() as db, transaction(db):
        worker = worker_record(db, agent_id)
        if worker is None:
            raise RelayError("not_found", "managed agent not found")
        replay = mutation.replay(db)
        if replay is not None:
            return {"project_id": worker.project, "revision": replay}
        if worker.spec is None:
            raise RelayError("not_found", "managed agent not found")
        project = project_record(db, worker.project)
        assert project is not None
        selection = ControlSelection(
            ControlAction.TEAM_SAVE,
            worker.project,
            project.spec.repo_alias,
            frozenset({worker.spec.profile_id}),
            zone=project.spec.zone,
        )
        scope.require(selection)
        if project.revision != expected_revision:
            raise RelayError("conflict", f"managed team revision is {project.revision}")
        save_worker_grants(db, worker, grants)
        revision = expected_revision + 1
        db.execute(
            "UPDATE managed_projects SET revision=? WHERE project=?", (revision, worker.project)
        )
        mutation.record(db, selection, revision)
    log.info("saved managed agent %s permissions at team revision %d", agent_id, revision)
    return {"project_id": worker.project, "revision": revision}
