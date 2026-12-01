"""Managed records share the board transaction and its principal scope."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest
from mz_relay.errors import RelayError
from mz_relay.ext.board import Board
from mz_relay.managed.config import ControlSelection
from mz_relay.managed.contracts import ProjectSpec
from mz_relay.managed.records import ManagedRecords, MutationScope, migrate_managed

PROJECT = ProjectSpec("managed", "Managed project", "main")


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        yield db


@pytest.fixture
def board_db(tmp_path: Path) -> Path:
    path = tmp_path / "board.db"
    with connect(path) as db:
        Board().migrate(db, 0)
        db.execute("PRAGMA user_version=1")
        db.execute("INSERT INTO projects VALUES ('legacy', 'Old project', 'write', 0, 0)")
    return path


@pytest.fixture
def records(board_db: Path) -> ManagedRecords:
    with connect(board_db) as db:
        migrate_managed(db)
    return ManagedRecords(board_db)


class Authority:
    allowed = True

    def permits(self, selection: ControlSelection) -> bool:
        return self.allowed and selection.repo_alias == PROJECT.repo_alias


@pytest.fixture
def authority() -> Authority:
    return Authority()


@pytest.fixture
def scope(authority: Authority) -> MutationScope:
    return MutationScope("planner", authority.permits)


def test_migration_preserves_legacy_and_managed_uses_board_identity(
    board_db: Path, records: ManagedRecords, scope: MutationScope
) -> None:
    assert records.create_project(PROJECT, scope=scope, operation_id="create-1") == 0
    with connect(board_db) as db:
        migrate_managed(db)
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        projects = db.execute("SELECT name, default_access FROM projects ORDER BY name")
        assert [tuple(row) for row in projects] == [("legacy", "write"), ("managed", "none")]
    project = records.project(PROJECT.slug)
    assert project is not None
    assert project.spec == PROJECT
    assert project.revision == 0
    assert records.project("legacy") is None


def test_creation_rolls_back_board_and_receipt(
    board_db: Path, records: ManagedRecords, scope: MutationScope
) -> None:
    with connect(board_db) as db:
        db.execute(
            "CREATE TRIGGER reject_managed BEFORE INSERT ON managed_projects "
            "BEGIN SELECT RAISE(ABORT, 'fixture failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="fixture failure"):
            records.create_project(PROJECT, scope=scope, operation_id="create-1")
        assert db.execute("SELECT name FROM projects WHERE name = 'managed'").fetchone() is None
        db.execute("DROP TRIGGER reject_managed")
    assert records.create_project(PROJECT, scope=scope, operation_id="create-1") == 0


def test_concurrent_duplicates_and_current_authority(
    records: ManagedRecords, authority: Authority, scope: MutationScope
) -> None:
    barrier = Barrier(2)

    def create() -> int:
        barrier.wait(timeout=5)
        return records.create_project(PROJECT, scope=scope, operation_id="create-1")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = (pool.submit(create) for _ in range(2))
        assert first.result(timeout=10) == second.result(timeout=10) == 0

    with pytest.raises(RelayError, match="operation ID"):
        records.create_project(
            replace(PROJECT, title="Different"), scope=scope, operation_id="create-1"
        )
    with pytest.raises(RelayError, match="exists"):
        records.create_project(
            PROJECT, scope=replace(scope, principal="other"), operation_id="create-1"
        )
    authority.allowed = False
    with pytest.raises(RelayError, match="not authorized"):
        records.create_project(PROJECT, scope=scope, operation_id="create-1")
