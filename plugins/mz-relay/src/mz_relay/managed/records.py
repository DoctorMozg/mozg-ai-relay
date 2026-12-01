"""Durable managed project records in the existing board database."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from mz_relay.errors import RelayError
from mz_relay.ext.board_admin import insert_project
from mz_relay.ext.board_data import transaction
from mz_relay.ids import valid_id
from mz_relay.managed.config import ControlSelection
from mz_relay.managed.contracts import ControlAction, ProjectSpec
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

    def replay(self, db: sqlite3.Connection) -> int | None:
        row = db.execute(
            "SELECT * FROM managed_mutations WHERE principal = ? AND operation_id = ?",
            (self.scope.principal, self.operation_id),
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
        log.debug("replayed managed %s on %s", selection.action, selection.project)
        return int(row["revision"])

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
        for statement in _SCHEMA:
            db.execute(statement)


def _project(db: sqlite3.Connection, slug: str) -> ManagedProject | None:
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
            return _project(db, slug)

    def create_project(self, spec: ProjectSpec, *, scope: MutationScope, operation_id: str) -> int:
        if not isinstance(spec, ProjectSpec):
            raise RelayError("invalid_args", "invalid managed project specification")
        selection = ControlSelection(ControlAction.CREATE, spec.slug, spec.repo_alias)
        mutation = _Mutation.from_input(
            scope, operation_id, (selection.action, spec.slug, spec.title, spec.repo_alias)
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
            mutation.record(db, selection, 0)
        log.info("created managed project %s", spec.slug)
        return 0
