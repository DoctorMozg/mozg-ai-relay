"""Managed worker identities and desired team data on a board connection."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypedDict, cast

from mz_relay.errors import RelayError
from mz_relay.ext.board_admin import write_grant
from mz_relay.ids import new_id
from mz_relay.managed.contracts import (
    GrantSet,
    SkillMode,
    SkillRef,
    WorkerAction,
    WorkerSpec,
    WorkspaceMode,
    WorkspaceSpec,
)
from mz_relay.roster import Harness

TEAM_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS managed_workers(
        worker_id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES managed_projects(project),
        slot_key TEXT NOT NULL, profile_id TEXT, launch_spec TEXT, limits TEXT,
        UNIQUE(project, slot_key),
        CHECK ((profile_id IS NULL) = (launch_spec IS NULL)),
        CHECK ((profile_id IS NULL) = (limits IS NULL)))""",
)

_WORKER_SELECT = """
    SELECT w.*, COALESCE(g.access, p.default_access) AS board_access
    FROM managed_workers w JOIN projects p ON p.name = w.project
    LEFT JOIN grants g ON g.project = w.project AND g.agent = w.worker_id"""


@dataclass(frozen=True)
class ManagedWorker:
    project: str
    worker_id: str
    slot_key: str
    spec: WorkerSpec | None


class _LaunchData(TypedDict):
    harness: str
    role: str
    workspace_mode: str
    base_ref: str | None
    initial_prompt: str
    guides: list[str]
    skills: list[_SkillData]


class _SkillData(TypedDict):
    skill_id: str
    required: bool
    mode: str


class _Limits(TypedDict):
    actions: list[str]
    send_peers: list[str]


def ordered_workers(workers: Sequence[WorkerSpec]) -> tuple[WorkerSpec, ...]:
    supplied = tuple(workers)
    if not all(isinstance(worker, WorkerSpec) for worker in supplied):
        raise RelayError("invalid_args", "invalid worker specification")
    if len({worker.slot_key for worker in supplied}) != len(supplied):
        raise RelayError("invalid_args", "duplicate worker slot")
    return tuple(sorted(supplied, key=lambda worker: worker.slot_key))


def _launch(worker: WorkerSpec) -> _LaunchData:
    return {
        "harness": worker.harness,
        "role": worker.role,
        "workspace_mode": worker.workspace.mode,
        "base_ref": worker.workspace.base_ref,
        "initial_prompt": worker.initial_prompt,
        "guides": list(worker.guides),
        "skills": [
            {"skill_id": skill.skill_id, "required": skill.required, "mode": skill.mode}
            for skill in worker.skills
        ],
    }


def _limits(grants: GrantSet) -> _Limits:
    return {"actions": sorted(grants.actions), "send_peers": sorted(grants.send_peers)}


def canonical_worker(worker: WorkerSpec) -> object:
    return (
        worker.slot_key,
        worker.profile_id,
        _launch(worker),
        worker.grants.board_read,
        worker.grants.board_write,
        _limits(worker.grants),
    )


def _worker(row: sqlite3.Row) -> ManagedWorker:
    project, worker_id, slot = row["project"], row["worker_id"], row["slot_key"]
    if row["profile_id"] is None:
        return ManagedWorker(project, worker_id, slot, None)
    launch = cast(_LaunchData, json.loads(row["launch_spec"]))
    limits = cast(_Limits, json.loads(row["limits"]))
    access = row["board_access"]
    spec = WorkerSpec(
        slot,
        Harness(launch["harness"]),
        row["profile_id"],
        launch["role"],
        GrantSet(
            access in ("read", "write"),
            access == "write",
            frozenset(WorkerAction(action) for action in limits["actions"]),
            frozenset(limits["send_peers"]),
        ),
        WorkspaceSpec(WorkspaceMode(launch["workspace_mode"]), launch["base_ref"]),
        launch["initial_prompt"],
        tuple(launch["guides"]),
        tuple(
            SkillRef(skill["skill_id"], skill["required"], SkillMode(skill["mode"]))
            for skill in launch["skills"]
        ),
    )
    return ManagedWorker(project, worker_id, slot, spec)


def worker_record(db: sqlite3.Connection, worker_id: str) -> ManagedWorker | None:
    row = db.execute(f"{_WORKER_SELECT} WHERE w.worker_id = ?", (worker_id,)).fetchone()
    return None if row is None else _worker(row)


def team_records(db: sqlite3.Connection, project: str) -> tuple[ManagedWorker, ...]:
    return tuple(
        _worker(row)
        for row in db.execute(
            f"{_WORKER_SELECT} WHERE w.project = ? AND w.profile_id IS NOT NULL "
            "ORDER BY w.slot_key",
            (project,),
        )
    )


def save_workers(db: sqlite3.Connection, project: str, workers: tuple[WorkerSpec, ...]) -> None:
    """Replace desired slots and their board grants in the caller's write transaction."""
    desired_slots = {worker.slot_key for worker in workers}
    identities: dict[str, str] = {}
    for row in db.execute("SELECT * FROM managed_workers WHERE project = ?", (project,)).fetchall():
        slot, worker_id = row["slot_key"], row["worker_id"]
        identities[slot] = worker_id
        if slot not in desired_slots and row["profile_id"] is not None:
            db.execute(
                "UPDATE managed_workers SET profile_id=NULL, launch_spec=NULL, limits=NULL "
                "WHERE worker_id = ?",
                (worker_id,),
            )
            # A revoked identity must stay denied even when board defaults grant access.
            write_grant(db, project, worker_id, "none")

    for worker in workers:
        worker_id = identities.get(worker.slot_key)
        if worker_id is None:
            worker_id = f"mzr-{new_id().lower()}"
            db.execute(
                "INSERT INTO managed_workers(worker_id, project, slot_key) VALUES (?, ?, ?)",
                (worker_id, project, worker.slot_key),
            )
        db.execute(
            "UPDATE managed_workers SET profile_id=?, launch_spec=?, limits=? WHERE worker_id=?",
            (
                worker.profile_id,
                json.dumps(_launch(worker)),
                json.dumps(_limits(worker.grants)),
                worker_id,
            ),
        )
        access = "none"
        if worker.grants.board_write:
            access = "write"
        elif worker.grants.board_read:
            access = "read"
        write_grant(db, project, worker_id, access)
