"""Managed worker identities and desired team data on a board connection."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Buffer, Iterable, Sequence
from dataclasses import dataclass
from typing import TypedDict, cast

from mz_relay.errors import RelayError
from mz_relay.ext import board_data
from mz_relay.ids import new_id
from mz_relay.managed.contracts import (
    AttemptRef,
    GrantSet,
    NativeSessionState,
    ProcessState,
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
        worker_id TEXT NOT NULL PRIMARY KEY,
        project TEXT NOT NULL REFERENCES managed_projects(project),
        slot_key TEXT NOT NULL, profile_id TEXT, launch_spec TEXT, limits TEXT,
        UNIQUE(project, slot_key),
        CHECK (worker_id GLOB 'mzr-?*' AND length(worker_id) <= 32
            AND worker_id NOT GLOB '*[^a-z0-9-]*'),
        CHECK ((profile_id IS NULL) = (launch_spec IS NULL)),
        CHECK ((profile_id IS NULL) = (limits IS NULL)))""",
    """CREATE TABLE IF NOT EXISTS managed_attempts(
        attempt_id TEXT NOT NULL PRIMARY KEY,
        worker_id TEXT NOT NULL REFERENCES managed_workers(worker_id),
        revision INTEGER NOT NULL CHECK(revision >= 0),
        is_current INTEGER NOT NULL DEFAULT 1 CHECK(is_current IN (0, 1)),
        process_state TEXT NOT NULL DEFAULT 'starting'
            CHECK(process_state IN ('starting', 'running', 'exited', 'lost')),
        native_state TEXT NOT NULL DEFAULT 'unbound' CHECK(native_state IN ('unbound', 'bound')),
        native_session_id TEXT, workspace_path TEXT,
        CHECK(is_current = 1 OR process_state IN ('exited', 'lost')),
        CHECK((native_state = 'bound') = (native_session_id IS NOT NULL)),
        CHECK(native_session_id IS NULL OR length(trim(native_session_id)) > 0))""",
    """CREATE UNIQUE INDEX IF NOT EXISTS managed_current_attempt
        ON managed_attempts(worker_id) WHERE is_current = 1""",
    """CREATE TABLE IF NOT EXISTS managed_pool_workers(
        worker_id TEXT PRIMARY KEY REFERENCES managed_workers(worker_id),
        profile_id TEXT NOT NULL, launch_spec TEXT NOT NULL, limits TEXT NOT NULL,
        spawn_attempt TEXT REFERENCES managed_attempts(attempt_id))""",
)

_WORKER_SELECT = "SELECT w.* FROM managed_workers w"

EFFECTIVE_WORKER_SELECT = """
    SELECT w.worker_id, w.project, w.slot_key,
           COALESCE(w.profile_id, s.profile_id) AS profile_id,
           COALESCE(w.launch_spec, s.launch_spec) AS launch_spec,
           COALESCE(w.limits, s.limits) AS limits
    FROM managed_workers w
    LEFT JOIN managed_pool_workers s ON s.worker_id = w.worker_id"""


@dataclass(frozen=True)
class ManagedWorker:
    project: str
    worker_id: str
    slot_key: str
    spec: WorkerSpec | None


@dataclass(frozen=True)
class CurrentAttempt:
    """The latest attempt's public identity and independent lifecycle states."""

    ref: AttemptRef
    revision: int
    process_state: ProcessState
    native_state: NativeSessionState
    native_session_id: str | None
    workspace_path: str | None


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
    if not isinstance(workers, Sequence) or isinstance(workers, (str, Buffer)):
        raise RelayError("invalid_args", "workers must be a sequence")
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
        _limits(worker.grants),
    )


def _worker(row: sqlite3.Row) -> ManagedWorker:
    project, worker_id, slot = row["project"], row["worker_id"], row["slot_key"]
    if row["profile_id"] is None:
        return ManagedWorker(project, worker_id, slot, None)
    launch = cast(_LaunchData, json.loads(row["launch_spec"]))
    limits = cast(_Limits, json.loads(row["limits"]))
    spec = WorkerSpec(
        slot,
        Harness(launch["harness"]),
        row["profile_id"],
        launch["role"],
        GrantSet(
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
    row = db.execute(f"{EFFECTIVE_WORKER_SELECT} WHERE w.worker_id = ?", (worker_id,)).fetchone()
    return None if row is None else _worker(row)


def project_peers(db: sqlite3.Connection, project: str) -> tuple[ManagedWorker, ...]:
    return tuple(
        _worker(row)
        for row in db.execute(
            f"SELECT * FROM ({EFFECTIVE_WORKER_SELECT}) "
            "WHERE project=? AND profile_id IS NOT NULL ORDER BY slot_key",
            (project,),
        )
    )


def pool_allows_work(db: sqlite3.Connection, worker_id: str) -> bool:
    """Pool reductions block new work while the existing attempt can still report."""
    row = db.execute(
        """SELECT p.enabled AND NOT b.archived AND s.ordinal<=p.maximum AS active
           FROM managed_pool_slots s
           JOIN managed_worker_pools p ON (p.project,p.name)=(s.project,s.pool)
           JOIN projects b ON b.name=s.project WHERE s.worker_id=?""",
        (worker_id,),
    ).fetchone()
    return row is None or bool(row["active"])


def team_records(db: sqlite3.Connection, project: str) -> tuple[ManagedWorker, ...]:
    """Read the project's desired workers."""
    return tuple(
        _worker(row)
        for row in db.execute(
            f"{_WORKER_SELECT} WHERE w.project = ? AND w.profile_id IS NOT NULL "
            "ORDER BY w.slot_key",
            (project,),
        )
    )


def current_attempt(db: sqlite3.Connection, worker_id: str) -> CurrentAttempt | None:
    """Read the current fence and public metadata on the caller's board connection."""
    row = db.execute(
        "SELECT * FROM managed_attempts WHERE worker_id = ? AND is_current = 1", (worker_id,)
    ).fetchone()
    if row is None:
        return None
    return CurrentAttempt(
        AttemptRef(worker_id, row["attempt_id"]),
        row["revision"],
        ProcessState(row["process_state"]),
        NativeSessionState(row["native_state"]),
        row["native_session_id"],
        row["workspace_path"],
    )


def _reserve_worker(db: sqlite3.Connection, project: str, slot: str) -> str:
    worker_id = f"mzr-{new_id().lower()}"
    db.execute(
        "INSERT INTO managed_workers(worker_id, project, slot_key) VALUES (?, ?, ?)",
        (worker_id, project, slot),
    )
    return worker_id


def reserve_team_slots(
    db: sqlite3.Connection, project: str, slots: Iterable[str]
) -> dict[str, str]:
    """Resolve stable worker IDs before saving a team that references its members."""
    if not db.in_transaction:
        raise ValueError("reserving slots requires a Board write transaction")
    existing = {
        row["slot_key"]: row["worker_id"]
        for row in db.execute(
            "SELECT slot_key, worker_id FROM managed_workers WHERE project = ?", (project,)
        )
    }
    return {slot: existing.get(slot) or _reserve_worker(db, project, slot) for slot in slots}


def save_workers(
    db: sqlite3.Connection,
    project: str,
    workers: tuple[WorkerSpec, ...],
) -> None:
    """Replace desired slots in the caller's write transaction."""
    desired = {worker.slot_key: worker for worker in workers}
    identities: dict[str, str] = {}
    rows = db.execute(
        "SELECT w.*, a.process_state, s.worker_id IS NOT NULL AS pooled "
        "FROM managed_workers w LEFT JOIN managed_attempts a "
        "ON a.worker_id = w.worker_id AND a.is_current = 1 "
        "LEFT JOIN managed_pool_slots s ON s.worker_id=w.worker_id WHERE w.project = ?",
        (project,),
    ).fetchall()
    for row in rows:
        slot, worker_id = row["slot_key"], row["worker_id"]
        if row["pooled"]:
            if slot in desired:
                raise RelayError("conflict", f"{slot} is reserved for a managed pool")
            continue
        identities[slot] = worker_id
        worker = desired.get(slot)
        if row["process_state"] in (ProcessState.STARTING, ProcessState.RUNNING) and (
            worker is None
            or row["profile_id"] != worker.profile_id
            or json.loads(row["launch_spec"]) != _launch(worker)
        ):
            raise RelayError(
                "conflict", f"resolve the active attempt for {slot} before changing it"
            )
        if worker is None and row["profile_id"] is not None:
            db.execute(
                "UPDATE managed_workers SET profile_id=NULL, launch_spec=NULL, limits=NULL "
                "WHERE worker_id = ?",
                (worker_id,),
            )
        if row["limits"] is not None and (
            worker is None or WorkerAction.CLAIM not in worker.grants.actions
        ):
            previous = cast(_Limits, json.loads(row["limits"]))
            if WorkerAction.CLAIM in previous["actions"]:
                _retire_worker_claims(db, project, worker_id)

    for worker in workers:
        worker_id = identities.get(worker.slot_key)
        if worker_id is None:
            worker_id = _reserve_worker(db, project, worker.slot_key)
        db.execute(
            "UPDATE managed_workers SET profile_id=?, launch_spec=?, limits=? WHERE worker_id=?",
            (
                worker.profile_id,
                json.dumps(_launch(worker)),
                json.dumps(_limits(worker.grants)),
                worker_id,
            ),
        )


def save_worker_grants(db: sqlite3.Connection, worker: ManagedWorker, grants: GrantSet) -> None:
    if not db.in_transaction or worker.spec is None:
        raise ValueError("updating permissions requires a defined worker and a transaction")
    limits = json.dumps(_limits(grants))
    if db.execute(
        "UPDATE managed_pool_workers SET limits=? WHERE worker_id=?", (limits, worker.worker_id)
    ).rowcount:
        db.execute(
            """INSERT INTO managed_pool_grants(worker_id,limits) VALUES (?,?)
               ON CONFLICT(worker_id) DO UPDATE SET limits=excluded.limits""",
            (worker.worker_id, limits),
        )
    else:
        db.execute(
            "UPDATE managed_workers SET limits=? WHERE worker_id=?", (limits, worker.worker_id)
        )
    if WorkerAction.CLAIM in worker.spec.grants.actions - grants.actions:
        _retire_worker_claims(db, worker.project, worker.worker_id)


def _retire_worker_claims(db: sqlite3.Connection, project: str, worker_id: str) -> None:
    now = time.time()
    rows = db.execute(
        "SELECT id,state FROM tasks WHERE project=? AND assignee=? "
        "AND attempt_id IS NOT NULL AND state IN ('in_progress','review')",
        (project, worker_id),
    ).fetchall()
    for row in rows:
        in_review = row["state"] == "review"
        board_data.set_state(
            db, row["id"], "review" if in_review else "open", now, keep_assignee=in_review
        )
        board_data.add_event(db, row["id"], now, "user", "claim_revoked")
    db.execute(
        "UPDATE tasks SET designated_worker=NULL,version=version+1 WHERE project=? "
        "AND designated_worker=? AND state IN ('open','in_progress','review')",
        (project, worker_id),
    )
