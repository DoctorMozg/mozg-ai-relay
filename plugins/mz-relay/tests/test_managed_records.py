"""Managed records share the board transaction and its principal scope."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Barrier
from typing import cast

import pytest
from mz_relay.errors import RelayError
from mz_relay.ext.board import Board
from mz_relay.ext.board_admin import BoardAdmin
from mz_relay.ext.board_data import access, may_claim
from mz_relay.extensions import HumanCall
from mz_relay.managed.config import ControlSelection
from mz_relay.managed.contracts import (
    AttemptRef,
    GrantSet,
    NativeSessionState,
    ProcessState,
    ProjectSpec,
    SkillRef,
    WorkerAction,
    WorkerSpec,
)
from mz_relay.managed.driver import DriverInspection, NativeSession, UsageSnapshot
from mz_relay.managed.records import ManagedRecords, MutationScope, migrate_managed
from mz_relay.managed.team_data import current_attempt
from mz_relay.roster import NAME_RE, Harness

PROJECT = ProjectSpec("managed", "Managed project", "main")
WORKER = WorkerSpec(
    "build",
    Harness.CODEX,
    "primary",
    "implement",
    GrantSet(True, True, frozenset({WorkerAction.CLAIM, WorkerAction.UPDATE})),
    initial_prompt="Build the feature",
    guides=("development",),
    skills=(SkillRef("build"),),
)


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
    profiles = frozenset({"primary"})

    def permits(self, selection: ControlSelection) -> bool:
        return (
            self.allowed
            and selection.repo_alias == PROJECT.repo_alias
            and selection.profile_ids <= self.profiles
        )


@pytest.fixture
def authority() -> Authority:
    return Authority()


@pytest.fixture
def scope(authority: Authority) -> MutationScope:
    return MutationScope("planner", authority.permits)


@pytest.fixture
def usage_attempts(records: ManagedRecords, scope: MutationScope) -> tuple[AttemptRef, ...]:
    records.create_project(
        PROJECT,
        workers=(WORKER, replace(WORKER, slot_key="review")),
        scope=scope,
        operation_id="create-usage",
    )
    first, second = records.team(PROJECT.slug)
    refs = (
        AttemptRef(first.worker_id, "attempt-1"),
        AttemptRef(first.worker_id, "attempt-2"),
        AttemptRef(first.worker_id, "attempt-3"),
        AttemptRef(second.worker_id, "attempt-4"),
    )
    sessions = ("native-1", "native-1", "native-2", "native-1")
    with records.connect() as db:
        db.executemany(
            "INSERT INTO managed_attempts "
            "(attempt_id,worker_id,revision,is_current,process_state,"
            "native_state,native_session_id) "
            "VALUES (?, ?, 0, 0, 'exited', 'bound', ?)",
            [
                (ref.attempt_id, ref.worker_id, session)
                for ref, session in zip(refs, sessions, strict=True)
            ],
        )
    return refs


def test_usage_lifetime_is_nullable_monotonic_and_scoped_to_worker(
    records: ManagedRecords, usage_attempts: tuple[AttemptRef, ...]
) -> None:
    first, resumed, next_session, other = usage_attempts
    session = NativeSession("native-1")
    assert records.lifetime_usage(first.worker_id) == UsageSnapshot()
    records.record_usage(first, session, UsageSnapshot(context_tokens=7))
    assert records.lifetime_usage(first.worker_id) == UsageSnapshot()
    records.record_usage(first, session, UsageSnapshot(input_tokens=0))
    assert records.lifetime_usage(first.worker_id) == UsageSnapshot(input_tokens=0)
    records.record_usage(first, session, UsageSnapshot(input_tokens=12, output_tokens=4))

    reopened = ManagedRecords(records.board_db)
    reopened.record_usage(resumed, session, UsageSnapshot(input_tokens=12, output_tokens=4))
    reopened.record_usage(resumed, session, UsageSnapshot(input_tokens=10, output_tokens=6))
    reopened.record_usage(resumed, session, UsageSnapshot(input_tokens=15))
    reopened.record_usage(next_session, NativeSession("native-2"), UsageSnapshot(input_tokens=3))
    reopened.record_usage(other, session, UsageSnapshot(output_tokens=9))

    expected = UsageSnapshot(input_tokens=18, output_tokens=6)
    assert reopened.lifetime_usage(first.worker_id) == expected
    assert reopened.lifetime_usage(other.worker_id) == UsageSnapshot(output_tokens=9)
    for ref, native in (
        (AttemptRef(other.worker_id, first.attempt_id), session),
        (first, NativeSession("native-2")),
    ):
        with pytest.raises(RelayError, match="bound native session"):
            reopened.record_usage(ref, native, UsageSnapshot(input_tokens=99))
    assert reopened.lifetime_usage(first.worker_id) == expected


def test_concurrent_usage_writes_keep_the_highest_count_per_field(
    records: ManagedRecords, usage_attempts: tuple[AttemptRef, ...]
) -> None:
    first, resumed, _, _ = usage_attempts
    session = NativeSession("native-1")
    barrier = Barrier(2)

    def record(ref: AttemptRef, snapshot: UsageSnapshot) -> None:
        barrier.wait(timeout=5)
        ManagedRecords(records.board_db).record_usage(ref, session, snapshot)

    with ThreadPoolExecutor(max_workers=2) as pool:
        initial = pool.submit(record, first, UsageSnapshot(input_tokens=9, output_tokens=1))
        replay = pool.submit(record, resumed, UsageSnapshot(input_tokens=3, output_tokens=5))
        initial.result(timeout=10)
        replay.result(timeout=10)

    assert records.lifetime_usage(first.worker_id) == UsageSnapshot(input_tokens=9, output_tokens=5)


def test_usage_rejects_aggregate_overflow_without_committing(
    records: ManagedRecords, usage_attempts: tuple[AttemptRef, ...]
) -> None:
    first, _, next_session, _ = usage_attempts
    largest = UsageSnapshot(input_tokens=2**63 - 1)
    records.record_usage(first, NativeSession("native-1"), largest)
    with pytest.raises(RelayError, match="lifetime usage exceeds"):
        records.record_usage(
            next_session, NativeSession("native-2"), UsageSnapshot(input_tokens=1, output_tokens=7)
        )
    assert records.lifetime_usage(first.worker_id) == largest


@pytest.mark.parametrize("invalid", [True, -1, 0.5, "1", 2**63])
def test_usage_snapshot_rejects_invalid_counts(invalid: object) -> None:
    assert DriverInspection(running=True).usage is None
    with pytest.raises(ValueError, match="usage counts"):
        UsageSnapshot(context_capacity=cast("int", invalid))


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


@pytest.mark.parametrize("bad_team", ["", b"", bytearray(), memoryview(b"")])
def test_malformed_empty_team_cannot_revoke_workers(
    records: ManagedRecords, scope: MutationScope, bad_team: object
) -> None:
    records.create_project(PROJECT, workers=(WORKER,), scope=scope, operation_id="create-1")

    with pytest.raises(RelayError, match="workers must be a sequence"):
        records.save_team(
            PROJECT.slug,
            cast(Sequence[WorkerSpec], bad_team),
            expected_revision=0,
            scope=scope,
            operation_id="save-001",
        )
    assert records.worker_specs(PROJECT.slug) == (WORKER,)


def test_board_write_normalizes_read_access(records: ManagedRecords, scope: MutationScope) -> None:
    writer = replace(WORKER, grants=replace(WORKER.grants, board_read=False))
    records.create_project(PROJECT, workers=(writer,), scope=scope, operation_id="create-1")

    assert records.worker_specs(PROJECT.slug) == (WORKER,)
    assert (
        records.create_project(PROJECT, workers=(WORKER,), scope=scope, operation_id="create-1")
        == 0
    )


def test_human_grant_change_fences_stale_team_save(
    board_db: Path, records: ManagedRecords, scope: MutationScope
) -> None:
    records.create_project(PROJECT, workers=(WORKER,), scope=scope, operation_id="create-1")
    (worker,) = records.team(PROJECT.slug)
    with connect(board_db) as db:
        change = HumanCall(
            {"project": PROJECT.slug, "agent": worker.worker_id, "access": "none"}, 1.0, db
        )
        BoardAdmin().set_access(change)

    with pytest.raises(RelayError, match="revision"):
        records.save_team(
            PROJECT.slug, (WORKER,), expected_revision=0, scope=scope, operation_id="save-001"
        )
    with connect(board_db) as db:
        assert access(db, PROJECT.slug, worker.worker_id) == "none"


def test_team_uses_board_grants_and_preserves_revoked_identity(
    board_db: Path, records: ManagedRecords, scope: MutationScope
) -> None:
    slug = PROJECT.slug
    records.create_project(PROJECT, workers=(WORKER,), scope=scope, operation_id="create-1")
    (worker,) = records.team(slug)
    assert (worker.project, worker.slot_key, worker.spec) == (slug, WORKER.slot_key, WORKER)
    assert worker.worker_id.startswith("mzr-")
    assert NAME_RE.fullmatch(worker.worker_id)
    assert records.worker_specs(slug) == (WORKER,)

    other = replace(PROJECT, slug="other")
    records.create_project(other, workers=(WORKER,), scope=scope, operation_id="create-2")
    (other_worker,) = records.team(other.slug)
    assert other_worker.worker_id != worker.worker_id

    with connect(board_db) as db:
        assert access(db, slug, worker.worker_id) == "write"
        db.execute("UPDATE projects SET default_access = 'write' WHERE name = ?", (slug,))
        assert (
            records.save_team(slug, (), expected_revision=0, scope=scope, operation_id="save-001")
            == 1
        )
        assert access(db, slug, worker.worker_id) == "none"
        assert access(db, other.slug, other_worker.worker_id) == "write"
    assert records.team(slug) == ()
    assert records.worker(worker.worker_id) == replace(worker, spec=None)
    records.save_team(slug, (WORKER,), expected_revision=1, scope=scope, operation_id="save-002")
    assert records.team(slug) == (worker,)


def test_team_patch_preserves_untouched_board_grants(
    board_db: Path, records: ManagedRecords, scope: MutationScope
) -> None:
    slug = PROJECT.slug
    inherited = replace(WORKER, slot_key="inherited")
    explicit = replace(WORKER, slot_key="explicit")
    records.create_project(
        PROJECT, workers=(WORKER, inherited, explicit), scope=scope, operation_id="create-1"
    )
    ids = {worker.slot_key: worker.worker_id for worker in records.team(slug)}
    admin = BoardAdmin()
    with connect(board_db) as db:
        admin.set_access(HumanCall({"project": slug, "access": "write"}, 1.0, db))
        admin.set_access(
            HumanCall({"project": slug, "agent": ids["inherited"], "access": "inherit"}, 2.0, db)
        )
        assert access(db, slug, ids["inherited"]) == access(db, slug, ids["explicit"]) == "write"
        db.executemany(
            "INSERT INTO managed_attempts(attempt_id, worker_id, revision, process_state)"
            " VALUES (?, ?, 2, 'running')",
            [("inherited-attempt", ids["inherited"]), ("explicit-attempt", ids["explicit"])],
        )
        db.executemany(
            "INSERT INTO tasks(id, project, n, title, body, acceptance, state, creator, assignee,"
            " attempt_id, designated_worker, lease_until, created_at, updated_at)"
            " VALUES (?, ?, ?, 'Fixture', 'Body', 'Acceptance', ?, 'planner', ?, ?, ?, ?, 2, 2)",
            [
                (
                    f"{slug}-{n}",
                    slug,
                    n,
                    "in_progress" if claimed else "open",
                    ids[slot] if claimed else None,
                    f"{slot}-attempt" if claimed else None,
                    ids[slot],
                    60 if claimed else None,
                )
                for n, (slot, claimed) in enumerate(
                    [
                        ("inherited", True),
                        ("inherited", False),
                        ("explicit", True),
                        ("explicit", False),
                    ],
                    start=1,
                )
            ],
        )

    changed = replace(WORKER, grants=replace(WORKER.grants, board_write=False))
    assert (
        records.save_team(
            slug,
            (changed,),
            expected_revision=2,
            scope=scope,
            operation_id="patch-001",
            removed_slots=(),
        )
        == 3
    )

    with connect(board_db) as db:
        admin.set_access(HumanCall({"project": slug, "access": "none"}, 3.0, db))
        assert access(db, slug, ids["inherited"]) == "none"
        assert access(db, slug, ids["explicit"]) == "write"
        assert access(db, slug, ids[WORKER.slot_key]) == "read"
        assert not may_claim(db, slug, ids["inherited"])
        assert may_claim(db, slug, ids["explicit"])
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT state, assignee, attempt_id, designated_worker, lease_until "
                "FROM tasks WHERE project=? ORDER BY n",
                (slug,),
            )
        ] == [
            ("open", None, None, None, None),
            ("open", None, None, None, None),
            ("in_progress", ids["explicit"], "explicit-attempt", ids["explicit"], 60),
            ("open", None, None, ids["explicit"], None),
        ]
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT task, actor, at FROM task_events WHERE kind='claim_revoked'"
            )
        ] == [(f"{slug}-1", "user", 3.0)]


def test_team_save_rolls_back_grant_spec_and_revision(
    board_db: Path, records: ManagedRecords, scope: MutationScope
) -> None:
    slug = PROJECT.slug
    records.create_project(PROJECT, workers=(WORKER,), scope=scope, operation_id="create-1")
    (worker,) = records.team(slug)
    with connect(board_db) as db:
        db.execute(
            "CREATE TRIGGER reject_revision BEFORE UPDATE OF revision ON managed_projects "
            "BEGIN SELECT RAISE(ABORT, 'fixture failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="fixture failure"):
            records.save_team(slug, (), expected_revision=0, scope=scope, operation_id="save-001")
        assert records.team(slug) == (worker,)
        assert access(db, slug, worker.worker_id) == "write"
        db.execute("DROP TRIGGER reject_revision")
    assert (
        records.save_team(slug, (), expected_revision=0, scope=scope, operation_id="save-001") == 1
    )


def test_distinct_team_saves_race_on_expected_revision(
    records: ManagedRecords, scope: MutationScope
) -> None:
    records.create_project(PROJECT, scope=scope, operation_id="create-1")
    barrier = Barrier(2)

    def save(slot: str) -> int | str:
        barrier.wait(timeout=5)
        try:
            return records.save_team(
                PROJECT.slug,
                (replace(WORKER, slot_key=slot),),
                expected_revision=0,
                scope=scope,
                operation_id=f"save-{slot}",
            )
        except RelayError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = (pool.submit(save, slot) for slot in ("build", "review"))
        assert {first.result(timeout=10), second.result(timeout=10)} == {1, "conflict"}
    assert len(records.team(PROJECT.slug)) == 1


def test_team_retry_is_canonical_and_rechecks_recorded_profile_scope(
    records: ManagedRecords, scope: MutationScope, authority: Authority
) -> None:
    slug = PROJECT.slug
    records.create_project(PROJECT, scope=scope, operation_id="create-1")
    workers = (WORKER, replace(WORKER, slot_key="review"))
    save = partial(records.save_team, slug, scope=scope)
    barrier = Barrier(2)

    def race(desired: tuple[WorkerSpec, ...]) -> int:
        barrier.wait(timeout=5)
        return save(desired, expected_revision=0, operation_id="save-001")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = (pool.submit(race, order) for order in (workers, workers[::-1]))
        assert first.result(timeout=10) == second.result(timeout=10) == 1

    with pytest.raises(RelayError, match="operation ID"):
        save((), expected_revision=0, operation_id="save-001")
    assert save((), expected_revision=1, operation_id="save-002") == 2
    assert save(workers[::-1], expected_revision=0, operation_id="save-001") == 1
    assert records.team(slug) == ()
    authority.profiles = frozenset()
    with pytest.raises(RelayError, match="not authorized"):
        save((), expected_revision=1, operation_id="save-002")


def test_active_attempt_fences_launch_changes_and_keeps_public_metadata(
    board_db: Path, records: ManagedRecords, scope: MutationScope
) -> None:
    slug = PROJECT.slug
    records.create_project(PROJECT, workers=(WORKER,), scope=scope, operation_id="create-1")
    (worker,) = records.team(slug)
    ref = AttemptRef(worker.worker_id, "attempt-1")
    save = partial(records.save_team, slug, scope=scope)
    changed = replace(WORKER, role="reviewer", grants=GrantSet())
    with connect(board_db) as db:
        db.execute(
            "INSERT INTO managed_attempts"
            "(attempt_id, worker_id, revision, process_state, native_state,"
            " native_session_id, workspace_path) VALUES (?, ?, 0, 'running', 'bound', ?, ?)",
            (ref.attempt_id, ref.worker_id, "native-1", "/work/managed"),
        )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(
                "INSERT INTO managed_attempts (attempt_id, worker_id, revision) VALUES (?, ?, 1)",
                ("attempt-2", ref.worker_id),
            )
        attempt = current_attempt(db, ref.worker_id)
        assert attempt is not None
        assert attempt.ref == ref
        assert attempt.revision == 0
        assert attempt.process_state is ProcessState.RUNNING
        assert attempt.native_state is NativeSessionState.BOUND
        assert attempt.native_session_id == "native-1"
        assert attempt.workspace_path == "/work/managed"
        for workers in ((changed,), ()):
            with pytest.raises(RelayError, match="active attempt"):
                save(workers, expected_revision=0, operation_id="save-001")
        assert records.team(slug) == (worker,)
        assert (
            save(
                (replace(WORKER, grants=GrantSet()),), expected_revision=0, operation_id="revoke-1"
            )
            == 1
        )
        assert access(db, slug, worker.worker_id) == "none"
        db.execute(
            "UPDATE managed_attempts SET process_state='exited' WHERE attempt_id=?",
            (ref.attempt_id,),
        )
        assert save((changed,), expected_revision=1, operation_id="save-001") == 2
        assert save((), expected_revision=2, operation_id="save-002") == 3
        assert current_attempt(db, worker.worker_id) == replace(
            attempt, process_state=ProcessState.EXITED
        )
    assert records.worker(worker.worker_id) == replace(worker, spec=None)
