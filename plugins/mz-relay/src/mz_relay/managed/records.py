"""Durable managed project records in the existing board database."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from mz_relay.errors import RelayError
from mz_relay.ext.board_admin import insert_project
from mz_relay.ext.board_data import transaction
from mz_relay.ids import valid_id
from mz_relay.managed.config import ControlSelection
from mz_relay.managed.contracts import ControlAction, ProjectSpec, WorkerSpec
from mz_relay.managed.team_data import (
    TEAM_SCHEMA,
    ManagedWorker,
    canonical_worker,
    ordered_workers,
    save_workers,
    team_records,
    worker_record,
)
from mz_relay.roster import NAME_RE

log = logging.getLogger(__name__)

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS managed_projects(
        project TEXT PRIMARY KEY REFERENCES projects(name), repo_alias TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0 CHECK(revision >= 0))""",
    """CREATE TABLE IF NOT EXISTS managed_mutations(
        principal TEXT NOT NULL, operation_id TEXT NOT NULL, action TEXT NOT NULL,
        project TEXT NOT NULL REFERENCES managed_projects(project), repo_alias TEXT NOT NULL,
        profile_ids TEXT NOT NULL, input_hash TEXT NOT NULL, revision INTEGER NOT NULL,
        PRIMARY KEY(principal, operation_id))""",
    """CREATE TABLE IF NOT EXISTS board_grant_mutations(
        principal TEXT NOT NULL, operation_id TEXT NOT NULL,
        project TEXT NOT NULL REFERENCES projects(name), input_hash TEXT NOT NULL,
        PRIMARY KEY(principal, operation_id))""",
)

_POOL_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS managed_worker_pools(
        project TEXT NOT NULL REFERENCES managed_projects(project),
        name TEXT NOT NULL, template_id TEXT NOT NULL REFERENCES managed_workers(worker_id),
        profile_id TEXT NOT NULL, role TEXT NOT NULL,
        minimum INTEGER NOT NULL CHECK (minimum >= 0),
        maximum INTEGER NOT NULL CHECK (maximum >= minimum),
        enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
        PRIMARY KEY (project, name))""",
    """CREATE TABLE IF NOT EXISTS managed_pool_slots(
        project TEXT NOT NULL, pool TEXT NOT NULL, ordinal INTEGER NOT NULL CHECK (ordinal > 0),
        worker_id TEXT NOT NULL UNIQUE REFERENCES managed_workers(worker_id),
        reservation_principal TEXT, reservation_operation TEXT,
        PRIMARY KEY (project, pool, ordinal),
        FOREIGN KEY (project, pool) REFERENCES managed_worker_pools(project, name),
        FOREIGN KEY (reservation_principal, reservation_operation)
            REFERENCES managed_mutations(principal, operation_id),
        CHECK ((reservation_principal IS NULL) = (reservation_operation IS NULL)))""",
    """CREATE TABLE IF NOT EXISTS managed_pool_results(
        principal TEXT NOT NULL, operation_id TEXT NOT NULL, workers TEXT NOT NULL,
        PRIMARY KEY (principal, operation_id),
        FOREIGN KEY (principal, operation_id)
            REFERENCES managed_mutations(principal, operation_id))""",
)


@dataclass(frozen=True)
class ManagedProject:
    spec: ProjectSpec
    revision: int


@dataclass(frozen=True)
class MutationScope:
    """Authenticated principal and a current-authority check for its exact selection."""

    principal: str
    permits: Callable[[ControlSelection], bool]

    def __post_init__(self) -> None:
        if not isinstance(self.principal, str) or not NAME_RE.fullmatch(self.principal):
            raise ValueError("invalid mutation principal")
        if not callable(self.permits):
            raise ValueError("managed mutation requires an authority check")

    def require(self, selection: ControlSelection) -> None:
        if not self.permits(selection):
            log.info(
                "denied managed %s on %s for %s",
                selection.action,
                selection.project,
                self.principal,
            )
            raise RelayError("not_allowed", "managed action is not authorized")


@dataclass(frozen=True)
class _Mutation:
    scope: MutationScope
    operation_id: str
    input_hash: str

    @classmethod
    def from_input(cls, scope: MutationScope, operation_id: str, payload: object) -> _Mutation:
        if not isinstance(scope, MutationScope) or not valid_id(operation_id):
            raise RelayError(
                "invalid_args", "managed mutation requires a scope and valid operation ID"
            )
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return cls(scope, operation_id, sha256(encoded).hexdigest())

    def _replay(self, db: sqlite3.Connection) -> sqlite3.Row | None:
        # A principal's operation IDs are shared across both project kinds.
        key = (self.scope.principal, self.operation_id)
        row: sqlite3.Row | None = db.execute(
            "SELECT action, project, repo_alias, profile_ids, input_hash, revision "
            "FROM managed_mutations WHERE principal=? AND operation_id=? "
            "UNION ALL "
            "SELECT ?, project, NULL, '[]', input_hash, NULL "
            "FROM board_grant_mutations WHERE principal=? AND operation_id=?",
            (*key, ControlAction.SET_ACCESS, *key),
        ).fetchone()
        if row is None:
            return None
        selection = ControlSelection(
            ControlAction(row["action"]),
            row["project"],
            row["repo_alias"],
            frozenset(json.loads(row["profile_ids"])),
        )
        self.scope.require(selection)
        if row["input_hash"] != self.input_hash:
            raise RelayError("conflict", "operation ID already used with different input")
        log.debug("replayed %s on %s", selection.action, selection.project)
        return row

    def replay(self, db: sqlite3.Connection) -> int | None:
        row = self._replay(db)
        if row is None:
            return None
        if row["revision"] is None:
            raise RelayError("conflict", "operation ID belongs to a Board-only project")
        return int(row["revision"])

    def replay_board_grant(self, db: sqlite3.Connection) -> bool:
        row = self._replay(db)
        if row is None:
            return False
        if row["revision"] is not None:
            raise RelayError("conflict", "operation ID belongs to a managed project")
        return True

    def record_board_grant(self, db: sqlite3.Connection, project: str) -> None:
        db.execute(
            "INSERT INTO board_grant_mutations(principal, operation_id, project, input_hash) "
            "VALUES (?, ?, ?, ?)",
            (self.scope.principal, self.operation_id, project, self.input_hash),
        )

    def record(self, db: sqlite3.Connection, selection: ControlSelection, revision: int) -> None:
        db.execute(
            "INSERT INTO managed_mutations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                self.scope.principal,
                self.operation_id,
                selection.action,
                selection.project,
                selection.repo_alias,
                json.dumps(sorted(selection.profile_ids)),
                self.input_hash,
                revision,
            ),
        )


def migrate_managed(db: sqlite3.Connection) -> None:
    """Extend a migrated board without consuming its schema version."""
    with nullcontext() if db.in_transaction else transaction(db):
        db.execute("SELECT name FROM projects LIMIT 0")
        for statement in (*_SCHEMA, *TEAM_SCHEMA, *_POOL_SCHEMA):
            db.execute(statement)


def project_record(db: sqlite3.Connection, slug: str) -> ManagedProject | None:
    """Read the board identity and team revision on the caller's connection."""
    row = db.execute(
        "SELECT p.title, m.repo_alias, m.revision FROM managed_projects m "
        "JOIN projects p ON p.name = m.project WHERE m.project = ?",
        (slug,),
    ).fetchone()
    if row is None:
        return None
    return ManagedProject(ProjectSpec(slug, row["title"], row["repo_alias"]), row["revision"])


class ManagedRecords:
    def __init__(self, board_db: Path) -> None:
        self.board_db = board_db

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        # Read/write mode keeps a missing board from turning into a second empty board.
        with closing(
            sqlite3.connect(
                f"{self.board_db.resolve().as_uri()}?mode=rw", uri=True, isolation_level=None
            )
        ) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    def project(self, slug: str) -> ManagedProject | None:
        with self.connect() as db:
            return project_record(db, slug)

    def team(self, project: str) -> tuple[ManagedWorker, ...]:
        with self.connect() as db:
            return team_records(db, project)

    def worker(self, worker_id: str) -> ManagedWorker | None:
        with self.connect() as db:
            return worker_record(db, worker_id)

    def worker_specs(self, project: str) -> tuple[WorkerSpec, ...]:
        return tuple(worker.spec for worker in self.team(project) if worker.spec is not None)

    def create_project(
        self,
        spec: ProjectSpec,
        *,
        scope: MutationScope,
        operation_id: str,
        workers: Sequence[WorkerSpec] = (),
    ) -> int:
        if not isinstance(spec, ProjectSpec):
            raise RelayError("invalid_args", "invalid managed project specification")
        ordered = ordered_workers(workers)
        selection = ControlSelection(
            ControlAction.CREATE,
            spec.slug,
            spec.repo_alias,
            frozenset(worker.profile_id for worker in ordered),
        )
        desired = tuple(map(canonical_worker, ordered))
        mutation = _Mutation.from_input(
            scope, operation_id, (selection.action, spec.slug, spec.title, spec.repo_alias, desired)
        )
        with self.connect() as db, transaction(db):
            replay = mutation.replay(db)
            if replay is not None:
                return replay
            scope.require(selection)
            insert_project(db, spec.slug, spec.title, time.time())
            db.execute(
                "INSERT INTO managed_projects(project, repo_alias) VALUES (?, ?)",
                (spec.slug, spec.repo_alias),
            )
            save_workers(db, spec.slug, ordered)
            mutation.record(db, selection, 0)
        log.info("created managed project %s", spec.slug)
        return 0

    def save_team(
        self,
        project: str,
        workers: Sequence[WorkerSpec],
        *,
        expected_revision: int,
        scope: MutationScope,
        operation_id: str,
        removed_slots: Sequence[str] | None = None,
    ) -> int:
        if not isinstance(project, str) or not NAME_RE.fullmatch(project):
            raise RelayError("invalid_args", "invalid managed project slug")
        if type(expected_revision) is not int or expected_revision < 0:
            raise RelayError("invalid_args", "expected revision must be a non-negative integer")
        ordered = ordered_workers(workers)
        desired = tuple(map(canonical_worker, ordered))
        payload: tuple[object, ...] = (ControlAction.TEAM_SAVE, project, expected_revision, desired)
        if removed_slots is not None:
            if any(
                not isinstance(slot, str) or not NAME_RE.fullmatch(slot) for slot in removed_slots
            ):
                raise RelayError("invalid_args", "invalid removed worker slot")
            removed = frozenset(removed_slots)
            changed = {worker.slot_key for worker in ordered}
            if len(removed) != len(removed_slots) or removed & changed:
                raise RelayError("invalid_args", "duplicate or conflicting worker slot change")
            payload += (tuple(sorted(removed)),)
        mutation = _Mutation.from_input(scope, operation_id, payload)
        with self.connect() as db, transaction(db):
            replay = mutation.replay(db)
            if replay is not None:
                return replay
            current = project_record(db, project)
            if current is None:
                raise RelayError("not_found", f"no managed project {project}")
            profiles = {worker.profile_id for worker in ordered}
            previous_profiles = db.execute(
                "SELECT profile_id FROM managed_workers WHERE project=? AND profile_id IS NOT NULL",
                (project,),
            )
            profiles.update(row["profile_id"] for row in previous_profiles)
            selection = ControlSelection(
                ControlAction.TEAM_SAVE, project, current.spec.repo_alias, frozenset(profiles)
            )
            scope.require(selection)
            if current.revision != expected_revision:
                raise RelayError("conflict", f"managed team revision is {current.revision}")
            preserve_grants: frozenset[str] = frozenset()
            if removed_slots is not None:
                # Match the patch against the same revision and transaction that commits it.
                existing = {
                    worker.slot_key: worker.spec
                    for worker in team_records(db, project)
                    if worker.spec is not None
                }
                if not removed <= existing.keys():
                    raise RelayError("invalid_args", "cannot remove an unknown worker slot")
                kept = [spec for slot, spec in existing.items() if slot not in removed | changed]
                ordered = ordered_workers([*kept, *ordered])
                preserve_grants = frozenset(worker.slot_key for worker in kept)
            save_workers(db, project, ordered, preserve_board_grants_for=preserve_grants)
            revision = expected_revision + 1
            db.execute(
                "UPDATE managed_projects SET revision=? WHERE project=?", (revision, project)
            )
            mutation.record(db, selection, revision)
        log.info("saved managed team %s at revision %d", project, revision)
        return revision
