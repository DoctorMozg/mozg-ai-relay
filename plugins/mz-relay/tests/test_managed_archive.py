"""Portable archives through the authenticated offline relay daemon."""

from __future__ import annotations

import base64
import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import pytest
from mz_relay.client import RelayClient
from mz_relay.errors import RelayError
from mz_relay.managed.compose import ManagedRuntime
from mz_relay.managed.driver import wire_object, wire_text
from mz_relay.roster import Harness
from relay_rig import paths_in, socket_accepts
from test_managed_control import (
    OPERATOR,
    ORCHESTRATOR,
    ManagedFiles,
    call,
    catalog,
    human,
    post,
    rows,
    worker_specs,
)
from test_managed_control import managed_files as managed_files
from test_managed_daemon import OfflineRuntime

PROJECT = "team"
ARCHIVE_LIMIT = 512 * 1024
REPORT = "Durable fixture report"
NATIVE_ID = "native-fixture-123"
TRACKED = "working.txt"
UNTRACKED = "untracked.txt"
ACTIONS = '"create", "team_save", "start", "status", "dispatch"'
ARGS = {"project": PROJECT, "operation_id": "save-project"}
TOOLS = {"project_save", "project_export"}


def git(repo: Path, *args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            *args,
        ],
        input=stdin,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def destination(managed_files: ManagedFiles, relay_home: Path) -> OfflineRuntime:
    paths = paths_in(relay_home / "new")
    paths.ensure_dirs()
    root = paths.config_dir
    runner = root / "runner"
    runner.touch(mode=0o700)
    for filename in ("alice.key", "operator.key"):
        shutil.copy(managed_files.config.with_name(filename), root / filename)
    config = root / "managed.toml"
    config.write_text(
        managed_files.config.read_text().replace(str(managed_files.paths.config_dir), str(root))
    )
    config.chmod(0o600)
    repo = root / "repository"
    git(root, "clone", "--no-local", "-q", str(managed_files.repo), str(repo))
    return OfflineRuntime(ManagedFiles(paths, config, repo))


def create_project(client: RelayClient, slug: str = PROJECT) -> None:
    human(
        client,
        "create",
        slug=slug,
        title="Portable team",
        repo_alias="local",
        operation_id=f"create-{slug}",
    )


def export_id(response: dict[str, object]) -> str:
    value = wire_text(response["export_id"])
    assert 16 <= len(value) <= 64
    assert all(char.isascii() and (char.isalnum() or char in "-_") for char in value)
    return value


def download(client: RelayClient, artifact: str) -> str:
    result = human(client, "download", export_id=artifact)
    content = wire_text(result["archive"])
    assert result["export_id"] == artifact
    assert 0 < len(base64.b64decode(content, validate=True)) <= ARCHIVE_LIMIT
    return content


def read_archive(content: str) -> dict[str, object]:
    return wire_object(json.loads(base64.b64decode(content, validate=True)))


def seal(data: object) -> str:
    return base64.b64encode(json.dumps(data).encode()).decode("ascii")


@dataclass(frozen=True)
class Snapshot:
    worker: str
    ticket: str
    note: object
    head: str
    missing_commit: str


@pytest.fixture
def source_state(managed_files: ManagedFiles, destination: OfflineRuntime) -> Snapshot:
    # The destination clone exists before the second commit and has its own Git storage.
    source = managed_files
    head = git(source.repo, "rev-parse", "HEAD")
    tree = git(source.repo, "rev-parse", "HEAD^{tree}")
    missing = git(source.repo, "commit-tree", tree, "-p", head, stdin="unavailable fixture\n")
    git(source.repo, "update-ref", "refs/heads/unavailable", missing)
    (source.repo / UNTRACKED).write_text("do not transfer these bytes")
    (source.repo / TRACKED).write_text("fixture tracked content")
    git(source.repo, "add", TRACKED)
    (source.repo / TRACKED).write_text("do not transfer dirty bytes")
    (source.paths.state_dir / "raw-worker.log").write_text("private raw fixture log")
    runtime = OfflineRuntime(source)
    with runtime.daemon(), source.client() as client:
        create_project(client)
        human(
            client,
            "team_save",
            project=PROJECT,
            expected_revision=0,
            operation_id="populate-team",
            workers=worker_specs((Harness.OPENCODE,)),
        )
        status = human(client, "status", project=PROJECT)
        (member,) = rows(status, "workers")
        worker = wire_text(member["worker_id"])
        ticket = post(source)
        note = human(client, "notes_add", project=PROJECT, title="Decision", body="Preserve this")
        # Seed existing lifecycle rows without starting a real process or creating credentials.
        db_path = source.paths.state_dir / "ext" / "board.db"
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute(
                "INSERT INTO managed_attempts "
                "(attempt_id,worker_id,revision,process_state,native_state,native_session_id,"
                "workspace_path) VALUES (?, ?, 1, 'lost', 'bound', ?, ?)",
                ("fixture-attempt", worker, NATIVE_ID, str(source.repo)),
            )
            db.execute(
                "UPDATE tasks SET state='in_progress',assignee=?,lease_until=2000000,"
                "attempt_id='fixture-attempt',designated_worker=? WHERE id=?",
                (worker, worker, ticket),
            )
            db.execute(
                "INSERT INTO task_events(task,at,actor,kind,note) VALUES(?,1,?,'note',?)",
                (ticket, worker, REPORT),
            )
    return Snapshot(worker, ticket, note["id"], head, missing)


def export_source(files: ManagedFiles) -> tuple[str, str]:
    with OfflineRuntime(files).daemon(), files.client() as client:
        args = {"project": PROJECT, "operation_id": "source-export"}
        artifact = export_id(human(client, "export", **args))
        assert export_id(human(client, "export", **args)) == artifact
        return artifact, download(client, artifact)


@pytest.fixture
def portable(destination: OfflineRuntime) -> tuple[Snapshot, str]:
    head = git(destination.files.repo, "rev-parse", "HEAD")
    state = Snapshot("mzr-fixture", "fixture-ticket", 1, head, "f" * len(head))
    archive = {
        "version": 1,
        "project": {
            "slug": PROJECT,
            "title": "Portable team",
            "repo_alias": "local",
            "revision": 1,
            "archived": 0,
            "created_at": 1,
            "default_access": "none",
        },
        "workers": [{"worker_id": state.worker, **worker_specs((Harness.OPENCODE,))[0]}],
        "grants": [
            {"agent": "alice", "access": "write"},
            {"agent": state.worker, "access": "write"},
        ],
        "tickets": [
            {
                "id": state.ticket,
                "n": 1,
                "title": "Implement",
                "body": "Make it work",
                "acceptance": "Tests pass",
                "state": "open",
                "priority": 0,
                "creator": "alice",
                "designated_worker": state.worker,
                "version": 1,
                "created_at": 1,
                "updated_at": 1,
            }
        ],
        "dependencies": [],
        "reports": [
            {"task": state.ticket, "actor": state.worker, "at": 1, "kind": "note", "note": REPORT}
        ],
        "notes": [
            {
                "id": state.note,
                "author": "user",
                "kind": "decision",
                "title": "Decision",
                "body": "Preserve this",
                "created_at": 1,
            }
        ],
        "sessions": [],
        "git": {
            "refs": [{"name": "refs/heads/fixture", "commit": head}],
            "head": head,
            "dirty": False,
            "untracked": False,
            "truncated": False,
        },
    }
    return state, seal(archive)


def restore(
    client: RelayClient, content: str, operation: str = "restore-project"
) -> dict[str, object]:
    return human(client, "restore", archive=content, operation_id=operation)


def assert_restored(client: RelayClient, snapshot: Snapshot) -> None:
    status = human(client, "status", project=PROJECT)
    assert status["project_id"] == PROJECT
    assert status["revision"] == 1
    (worker,) = rows(status, "workers")
    assert worker["worker_id"] == snapshot.worker
    assert worker["profile_id"] == "opencode"
    (ticket,) = rows(status, "tickets")
    assert ticket["id"] == snapshot.ticket
    assert ticket["state"] == "open"
    assert ticket["assignee"] is None
    assert ticket["designated_worker"] == snapshot.worker
    (report,) = rows(status, "reports")
    assert (report["ticket_id"], report["actor"], report["text"]) == (
        snapshot.ticket,
        snapshot.worker,
        REPORT,
    )
    (note,) = rows(human(client, "notes_list", project=PROJECT), "notes")
    assert (note["id"], note["body"]) == (snapshot.note, "Preserve this")
    for attempt in rows(status, "attempts"):
        assert attempt["process_state"] == "lost"
        assert attempt["ready"] is False
        assert attempt["native_session_id"] is None


def test_checkpoint_and_export_mcp_respect_current_grants(
    managed_files: ManagedFiles,
    relay_env: dict[str, str],
) -> None:
    files = managed_files
    files.edit_config(ACTIONS, f'{ACTIONS}, "save", "export"')
    runtime = OfflineRuntime(files)
    with runtime.daemon(), files.client() as client:
        create_project(client)
        create_project(client, "blocked")
        with files.mcp(relay_env, name="bob") as outsider:
            assert not (catalog(outsider) & TOOLS)
            for action in sorted(TOOLS):
                assert outsider.tool_result(action, **ARGS)["isError"] is True
        with files.mcp(files.orchestrator(relay_env)) as mcp:
            assert catalog(mcp) >= TOOLS
            saved = call(mcp, "project_save", **ARGS)
            checkpoint = wire_text(saved["checkpoint_id"])
            assert saved["project_id"] == PROJECT
            human(client, "notes_add", project=PROJECT, title="Later", body="New content")
            assert call(mcp, "project_save", **ARGS)["checkpoint_id"] == checkpoint
            assert (
                call(mcp, "project_save", **{**ARGS, "operation_id": "next-save"})["checkpoint_id"]
                != checkpoint
            )
            for action in sorted(TOOLS):
                assert mcp.tool_result(action, **{**ARGS, "project": "blocked"})["isError"] is True
            exported = call(mcp, "project_export", project=PROJECT, operation_id="publish-project")
            artifact = export_id(exported)
            assert "archive" not in exported
            assert read_archive(download(client, artifact))["version"] == 1
            files.edit_config(f'{ACTIONS}, "save", "export"', ACTIONS)
            assert not (catalog(mcp) & TOOLS)
            assert mcp.tool_result("project_save", **ARGS)["isError"] is True
        assert human(client, "save", **ARGS)["checkpoint_id"]


def test_restore_preserves_records_refs_and_checkout(
    source_state: Snapshot,
    destination: OfflineRuntime,
    managed_files: ManagedFiles,
) -> None:
    snapshot = source_state
    _, content = export_source(managed_files)
    files = destination.files
    (files.repo / TRACKED).write_text("destination tracked")
    git(files.repo, "add", TRACKED)
    (files.repo / TRACKED).write_text("destination dirty")
    (files.repo / UNTRACKED).write_text("destination untracked")
    before = git(files.repo, "status", "--porcelain=v1")
    with destination.daemon(), files.client() as client:
        restored = restore(client, content)
        assert restored["project_id"] == PROJECT
        assert restore(client, content) == restored
        altered = read_archive(content)
        altered_project = wire_object(altered["project"])
        altered_project["title"] = "Changed payload"
        altered["project"] = altered_project
        with pytest.raises(RelayError) as conflict:
            restore(client, seal(altered))
        assert conflict.value.code == "conflict"
        assert_restored(client, snapshot)
        unresolved = rows(restored, "unresolved_refs")
        assert {entry["commit"] for entry in unresolved} == {snapshot.missing_commit}
        (available,) = [
            entry for entry in rows(restored, "restored_refs") if entry["commit"] == snapshot.head
        ]
        restored_ref = wire_text(available["restored_ref"])
        assert restored_ref.startswith("refs/mz-relay/")
        assert git(files.repo, "rev-parse", restored_ref) == snapshot.head
        # This uses the restored Board grant through the same authenticated posting path.
        assert post(files, grant=False) != snapshot.ticket
    assert not destination.keepers
    assert git(files.repo, "rev-parse", "HEAD") == snapshot.head
    assert git(files.repo, "status", "--porcelain=v1") == before
    assert (files.repo / TRACKED).read_text() == "destination dirty"
    assert (files.repo / UNTRACKED).read_text() == "destination untracked"
    assert (
        subprocess.run(
            ["git", "-C", str(files.repo), "cat-file", "-e", snapshot.missing_commit],
            check=False,
        ).returncode
        != 0
    )


def test_export_excludes_host_data_but_keeps_diagnostics(
    source_state: Snapshot,
    managed_files: ManagedFiles,
) -> None:
    _, content = export_source(managed_files)
    data = read_archive(content)
    assert data["version"] == 1
    git_state = wire_object(data["git"])
    assert git_state["head"] == source_state.head
    assert git_state["dirty"] is True
    assert git_state["untracked"] is True
    raw = base64.b64decode(content).decode()
    assert NATIVE_ID in raw
    assert "fixture-attempt" in raw
    assert REPORT in raw
    for secret in (
        OPERATOR,
        ORCHESTRATOR,
        str(managed_files.paths.config_dir),
        str(managed_files.repo),
        "private raw fixture log",
        "do not transfer",
        "workspace_path",
        "lease_until",
        "operator.key",
        "raw-worker.log",
        "fixture tracked content",
    ):
        assert secret not in raw


@pytest.mark.parametrize("stage", ["journal", "board", "notes", "refs", "publish"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_restore_recovers_each_durable_boundary(
    portable: tuple[Snapshot, str],
    destination: OfflineRuntime,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    when: str,
) -> None:
    snapshot, content = portable
    files = destination.files
    failure: list[tuple[str, str]] = []

    def interrupt(_runtime: ManagedRuntime, name: str, boundary: str) -> None:
        if (name, boundary) == (stage, when):
            failure.append((name, boundary))
            raise OSError("injected archive interruption")

    with destination.daemon(), files.client() as client:
        with monkeypatch.context() as patch:
            patch.setattr(ManagedRuntime, "_archive_stage", interrupt, raising=False)
            with pytest.raises(RelayError):
                restore(client, content)
            assert failure
            if (stage, when) != ("publish", "after"):
                # During interruption, a reader may fail closed or see the old view.
                try:
                    projects = rows(human(client, "list"), "projects")
                except RelayError as error:
                    if error.code not in {"internal", "restore_pending"}:
                        raise
                else:
                    assert projects == []
                try:
                    notes = human(client, "notes_list", project=PROJECT)
                except RelayError as error:
                    if error.code not in {"internal", "restore_pending"}:
                        raise
                else:
                    assert notes["notes"] == []
            else:
                assert_restored(client, snapshot)
        assert socket_accepts(files.paths.socket)
    with destination.daemon(), files.client() as client:
        if (stage, when) == ("journal", "before"):
            assert rows(human(client, "list"), "projects") == []
            restore(client, content)
        else:
            assert_restored(client, snapshot)
        receipt = restore(client, content)
        assert restore(client, content) == receipt
        assert_restored(client, snapshot)
    assert not destination.keepers


@pytest.mark.parametrize(
    ("problem", "code"),
    [
        ("bad_format", "invalid_args"),
        ("too_large", "invalid_args"),
        ("unknown_version", "invalid_args"),
        ("unknown_resource", "invalid_args"),
        ("invalid_ref", "invalid_args"),
        ("stale_alias", "invalid_args"),
        ("stale_profile", "invalid_args"),
        ("revoked_principal", "not_allowed"),
        ("project_collision", "conflict"),
        ("note_collision", "conflict"),
    ],
)
def test_restore_rejects_invalid_archive_before_publishing(
    portable: tuple[Snapshot, str],
    destination: OfflineRuntime,
    problem: str,
    code: str,
) -> None:
    snapshot, content = portable
    files = destination.files
    if problem == "stale_alias":
        files.edit_config("local =", "other =")
        files.edit_config('repositories = ["local"]', 'repositories = ["other"]')
    if problem == "stale_profile":
        files.edit_config("[profiles.opencode]", "[profiles.replacement]")
        files.edit_config('"pi", "opencode"', '"pi", "replacement"')
    with destination.daemon(), files.client() as client:
        expected: list[object] = []
        if problem == "bad_format":
            content = "%%%not-base64"
        elif problem == "too_large":
            content = base64.b64encode(b"x" * (ARCHIVE_LIMIT + 1)).decode()
        elif problem in {"unknown_version", "unknown_resource", "revoked_principal", "invalid_ref"}:
            data = read_archive(content)
            if problem == "revoked_principal":
                (grant,) = [row for row in rows(data, "grants") if row["agent"] == "alice"]
                grant["agent"] = "revoked-user"
                data["grants"] = [
                    grant if row["agent"] == "alice" else row for row in rows(data, "grants")
                ]
            elif problem == "unknown_resource":
                data["files"] = [{"path": "../../operator.key"}]
            elif problem == "invalid_ref":
                refs = wire_object(data["git"])
                refs["refs"] = [{"name": "refs/heads/../operator.key", "commit": snapshot.head}]
                data["git"] = refs
            else:
                data["version"] = 2
            content = seal(data)
        elif problem == "project_collision":
            create_project(client)
            expected = [PROJECT]
        elif problem == "note_collision":
            create_project(client, "blocked")
            note = human(client, "notes_add", project="blocked", title="Local", body="Local body")
            assert note["id"] == snapshot.note
            expected = ["blocked"]
        with pytest.raises(RelayError) as rejected:
            restore(client, content)
        assert rejected.value.code == code
        assert "unknown managed operator action" not in rejected.value.message
        assert [row["project_id"] for row in rows(human(client, "list"), "projects")] == expected
        if problem == "note_collision":
            (original,) = rows(human(client, "notes_list", project="blocked"), "notes")
            assert original["body"] == "Local body"
    assert not destination.keepers


def test_archive_transfer_requires_operator_and_rejects_paths(
    portable: tuple[Snapshot, str],
    destination: OfflineRuntime,
) -> None:
    _, content = portable
    files = destination.files
    with destination.daemon(), files.client() as client:
        for action, args in (
            ("download", {"export_id": "01HX0QC8T241RG2FT2TQTXNVZH"}),
            ("restore", {"archive": content, "operation_id": "unauthorized"}),
        ):
            with pytest.raises(RelayError, match="operator"):
                client.call(
                    "managed_human",
                    {"action": action, "args": args, "operator_credential": ORCHESTRATOR},
                )
        for action, args in (
            ("download", {"export_id": "../operator.key"}),
            ("restore", {"path": str(files.config), "operation_id": "refuse-path"}),
        ):
            with pytest.raises(RelayError) as error:
                human(client, action, **args)
            assert error.value.code == "invalid_args"
            assert "unknown managed operator action" not in error.value.message
        assert rows(human(client, "list"), "projects") == []
