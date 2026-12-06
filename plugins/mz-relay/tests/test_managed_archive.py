"""Portable archives through the authenticated offline relay daemon."""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import socketserver
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from threading import Event
from typing import Never

import pytest
from mz_relay.client import RelayClient
from mz_relay.clock import SystemClock
from mz_relay.errors import DaemonUnavailable, RelayError
from mz_relay.managed import archive_data
from mz_relay.managed.compose import ManagedRuntime
from mz_relay.managed.contracts import AttemptRef, GrantSet, WorkerAction
from mz_relay.managed.driver import wire_object, wire_text
from mz_relay.managed.records import ManagedRecords
from mz_relay.protocol import Request
from mz_relay.relayd import EXIT_CONFIG, DaemonConfig, RelayDaemon
from mz_relay.roster import Harness
from mz_relay.service import ConnState, RelayService
from relay_rig import PROC_WAIT_S, SRC, FakeClock, InThread, paths_in, socket_accepts, wait_until
from test_managed_control import (
    ATTEMPT_ENV,
    OPERATOR,
    ORCHESTRATOR,
    TICKET,
    ManagedFiles,
    call,
    catalog,
    human,
    post,
    rows,
    worker_specs,
)
from test_managed_control import managed_files as managed_files
from test_managed_daemon import OfflineRuntime, boot_team, is_ready

PROJECT = "team"
ARCHIVE_LIMIT = 512 * 1024
REPORT = "Durable fixture report"
NATIVE_ID = "native-fixture-123"
ATTEMPT_ID = "fixture-attempt"
KEEPER_PID = 774_261_893
TRACKED = "working.txt"
UNTRACKED = "untracked.txt"
RESTORE_OP = "restore-project"
RESTORE_STAGES = ("journal", "board", "notes", "refs", "publish")
PENDING = Path("restore-pending.json")
RESTORE_RECEIPT = Path("restores") / f"{RESTORE_OP}.json"
ACTIONS = '"create", "team_save", "start", "status", "dispatch"'
ARGS = {"project": PROJECT, "operation_id": "save-project"}
TOOLS = {"project_save", "project_export"}
GIT_ENV = {
    "PATH": os.environ.get("PATH", os.defpath),
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
}


@pytest.fixture(autouse=True)
def isolated_fixture_git(monkeypatch: pytest.MonkeyPatch) -> None:
    # The shared managed_files fixture inherits process environment for its initial commit.
    for key in tuple(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    for key, value in GIT_ENV.items():
        if key.startswith("GIT_"):
            monkeypatch.setenv(key, value)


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
        env=GIT_ENV,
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
        zone="personal",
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
    assert result["archive_sha256"] == sha256(base64.b64decode(content)).hexdigest()
    assert 0 < len(base64.b64decode(content, validate=True)) <= ARCHIVE_LIMIT
    return content


def read_archive(content: str) -> dict[str, object]:
    return wire_object(json.loads(base64.b64decode(content, validate=True)))


def seal(data: object) -> str:
    return base64.b64encode(json.dumps(data).encode()).decode("ascii")


def operator_call(
    client: RelayClient, action: str, proof: str | None, **args: object
) -> dict[str, object]:
    payload: dict[str, object] = {"action": action, "args": args}
    if proof is not None:
        payload["operator_credential"] = proof
    return client.call("managed_human", payload)


def archive_root(files: ManagedFiles) -> Path:
    return files.paths.state_dir / "archives"


def checkpoint_state(files: ManagedFiles, receipt: dict[str, object]) -> dict[str, object]:
    checkpoint = wire_text(receipt["checkpoint_id"])
    assert all(char.isascii() and (char.isalnum() or char == "-") for char in checkpoint)
    path = archive_root(files) / "checkpoints" / f"{checkpoint}.json"
    return wire_object(json.loads(path.read_bytes()))


def git_refs(repo: Path, namespace: str) -> dict[str, str]:
    return dict(
        line.split(" ", 1)
        for line in git(
            repo, "for-each-ref", "--format=%(refname) %(objectname)", namespace
        ).splitlines()
    )


def sql_rows(files: ManagedFiles, store: str, statement: str) -> list[tuple[object, ...]]:
    path = files.paths.state_dir / "ext" / f"{store}.db"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
        return [tuple(row) for row in db.execute(statement)]


def board_and_notes_state(files: ManagedFiles) -> dict[str, list[tuple[object, ...]]]:
    return {
        "projects": sql_rows(
            files,
            "board",
            "SELECT name,title,zone,archived,created_at FROM projects ORDER BY rowid",
        ),
        **{
            table: sql_rows(files, "board", f"SELECT * FROM {table} ORDER BY rowid")
            for table in (
                "managed_projects",
                "managed_workers",
                "tasks",
                "task_deps",
                "task_events",
                "managed_attempts",
                "managed_launch_jobs",
            )
        },
        "notes": sql_rows(files, "notes", "SELECT * FROM notes ORDER BY id"),
    }


def archive_files(files: ManagedFiles) -> dict[Path, bytes]:
    root = archive_root(files)
    return {path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def legacy(client: RelayClient, ext: str, action: str, **args: object) -> dict[str, object]:
    return client.call(
        "ext_human",
        {"ext": ext, "action": action, "args": args, "operator_credential": OPERATOR},
    )


def register(client: RelayClient, files: ManagedFiles, name: str) -> str:
    return wire_text(
        client.call(
            "register",
            {"name": name, "harness": "opencode", "pid": os.getpid(), "cwd": str(files.repo)},
        )["token"]
    )


@dataclass(frozen=True)
class Snapshot:
    worker: str
    ticket: str
    note: object
    head: str
    missing_commit: str
    revision: int = 1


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
        revision = human(client, "status", project=PROJECT)["revision"]
        assert type(revision) is int
        note = human(client, "notes_add", project=PROJECT, title="Decision", body="Preserve this")
        # Seed existing lifecycle rows without starting a real process or creating credentials.
        db_path = source.paths.state_dir / "ext" / "board.db"
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute(
                "INSERT INTO managed_attempts "
                "(attempt_id,worker_id,revision,process_state,native_state,native_session_id,"
                "workspace_path) VALUES (?, ?, 1, 'lost', 'bound', ?, ?)",
                (ATTEMPT_ID, worker, NATIVE_ID, str(source.repo)),
            )
            db.execute(
                "INSERT INTO managed_launch_jobs "
                "(attempt_id,job_id,owner,stage,job,keeper_pid) "
                "VALUES (?, 'fixture-job', 'fixture-owner', 'handed_off', 'failed', ?)",
                (ATTEMPT_ID, KEEPER_PID),
            )
            db.execute(
                "UPDATE tasks SET state='in_progress',assignee=?,lease_until=2000000,"
                "attempt_id=?,designated_worker=? WHERE id=?",
                (worker, ATTEMPT_ID, worker, ticket),
            )
            db.execute(
                "INSERT INTO task_events(task,at,actor,kind,note) VALUES(?,1,?,'note',?)",
                (ticket, worker, REPORT),
            )
    return Snapshot(worker, ticket, note["id"], head, missing, revision=revision)


def export_source(files: ManagedFiles) -> tuple[str, str]:
    with OfflineRuntime(files).daemon(), files.client() as client:
        args = {"project": PROJECT, "operation_id": "source-export"}
        artifact = export_id(human(client, "export", **args))
        assert export_id(human(client, "export", **args)) == artifact
        return artifact, download(client, artifact)


@pytest.fixture
def portable(destination: OfflineRuntime) -> tuple[Snapshot, str]:
    head = git(destination.files.repo, "rev-parse", "HEAD")
    state = Snapshot("mzr-fixture", f"{PROJECT}-1", 1, head, "f" * len(head))
    archive = {
        "version": 2,
        "project": {
            "slug": PROJECT,
            "title": "Portable team",
            "repo_alias": "local",
            "revision": 1,
            "archived": 0,
            "created_at": 1,
            "zone": "personal",
        },
        "workers": [{"worker_id": state.worker, **worker_specs((Harness.OPENCODE,))[0]}],
        "tickets": [
            {
                "id": state.ticket,
                "n": 1,
                **TICKET,
                "state": "open",
                "priority": 0,
                "creator": "alice",
                "designated_worker": state.worker,
                "version": 1,
                "created_at": 1,
                "updated_at": 1,
                "archived": 0,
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
        "sessions": [
            {
                "worker_id": state.worker,
                "attempt_id": ATTEMPT_ID,
                "native_session_id": NATIVE_ID,
                "revision": 1,
                "is_current": 1,
            }
        ],
        "git": {
            "refs": [{"name": "refs/heads/fixture", "commit": head}],
            "head": head,
            "head_ref": "refs/heads/fixture",
            "dirty": False,
            "untracked": False,
            "truncated": False,
        },
    }
    return state, seal(archive)


def test_project_zone_is_part_of_the_current_archive_schema(
    portable: tuple[Snapshot, str],
) -> None:
    _, content = portable
    parsed = archive_data.decode_archive(base64.b64decode(content))
    assert parsed.data["project"]["zone"] == "personal"
    assert "grants" not in parsed.data


def test_item_links_survive_restore_and_export(
    portable: tuple[Snapshot, str], destination: OfflineRuntime
) -> None:
    state, content = portable
    source = read_archive(content)
    (ticket,) = rows(source, "tickets")
    (note,) = rows(source, "notes")
    removed_note = 10
    ticket["links"] = [
        {"kind": "note", "id": state.note},
        {"kind": "note", "id": removed_note},
        {"kind": "file", "path": TRACKED, "line": 1, "revision": state.head},
    ]
    note["links"] = [
        {"kind": "ticket", "id": state.ticket},
        {"kind": "url", "url": "https://example.com/review", "label": "Review"},
    ]
    source["tickets"], source["notes"] = [ticket], [note]
    with destination.daemon(), destination.files.client() as client:
        restore(client, seal(source))
        result = human(client, "notes_add", project=PROJECT, title="New note", body="After restore")
        assert result["id"] == removed_note + 1
        exported = read_archive(download(client, export_id(human(client, "export", **ARGS))))
        assert rows(exported, "tickets") == [ticket]
        assert rows(exported, "notes")[0] == note


def test_archive_does_not_admit_external_board_targets(portable: tuple[Snapshot, str]) -> None:
    _, content = portable
    source = read_archive(content)
    (ticket,) = rows(source, "tickets")
    ticket["links"] = [{"kind": "ticket", "id": "other-1"}]
    source["tickets"] = [ticket]
    with pytest.raises(RelayError, match="invalid portable project archive"):
        archive_data.decode_archive(base64.b64decode(seal(source)))


def restore(client: RelayClient, content: str, operation: str = RESTORE_OP) -> dict[str, object]:
    return human(client, "restore", archive=content, operation_id=operation)


def test_startup_requires_managed_config_for_pending_restore(
    destination: OfflineRuntime,
) -> None:
    files = destination.files
    files.paths.roster.write_text(files.roster)
    files.config.unlink()
    journal = archive_root(files) / PENDING
    journal.parent.mkdir(mode=0o700)
    journal.write_text("{}")
    daemon = RelayDaemon(DaemonConfig(files.paths, SystemClock(), idle_exit_s=0.1), {})
    assert daemon.serve_forever() == EXIT_CONFIG
    assert journal.is_file()
    assert not files.paths.socket.exists()


def test_restore_notifies_watchers_only_when_it_publishes(
    destination: OfflineRuntime, portable: tuple[Snapshot, str]
) -> None:
    _, content = portable
    with destination.daemon(), destination.files.client() as client:
        sequence = client.call("watch", {})["last_seq"]
        receipt = restore(client, content)
        assert restore(client, content) == receipt
        events = rows(client.call("watch", {"since": sequence}), "events")
        assert [e["ext"] for e in events if e["kind"] == "ext"] == ["managed"]


def test_managed_disconnect_retires_registration_during_restore_recovery(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    destination = OfflineRuntime(managed_files)
    files = destination.files
    with destination.daemon(), files.client() as cli:
        boot_team(destination, relay_env, (Harness.OPENCODE,))
        (ref, keeper) = next(iter(destination.keepers.items()))
        assert wait_until(lambda: keeper.state.native is not None, PROC_WAIT_S)

        def retired() -> bool:
            with closing(sqlite3.connect(files.paths.db)) as db:
                flags = db.execute(
                    "SELECT online, mcp_ready FROM registrations WHERE attempt_id=?",
                    (ref.attempt_id,),
                ).fetchall()
            return flags == [(0, 0)]

        journal = archive_root(files) / PENDING
        try:
            with files.mcp(
                relay_env, name=ref.worker_id, **{ATTEMPT_ENV: str(keeper.auth_file)}
            ) as session:
                catalog(session)
                session.tool("peers")
                assert wait_until(lambda: is_ready(cli, ref), PROC_WAIT_S)
                journal.write_text("{}")
                with pytest.raises(RelayError) as stats:
                    cli.call("dashboard_stats", {})
                assert stats.value.code == "restore_pending"
            assert wait_until(retired, PROC_WAIT_S)
        finally:
            journal.unlink(missing_ok=True)


def assert_restored(client: RelayClient, snapshot: Snapshot) -> None:
    status = human(client, "status", project=PROJECT)
    assert status["project_id"] == PROJECT
    assert status["revision"] == snapshot.revision
    (worker,) = rows(status, "workers")
    assert worker["worker_id"] == snapshot.worker
    assert worker["profile_id"] == "opencode"
    assert worker["role"] == "worker"
    (ticket,) = rows(status, "tickets")
    assert ticket["id"] == snapshot.ticket
    assert ticket["state"] == "open"
    assert ticket["assignee"] is None
    assert ticket["designated_worker"] == snapshot.worker
    detail = wire_object(legacy(client, "board", "task", id=snapshot.ticket)["task"])
    assert {field: detail[field] for field in TICKET} == TICKET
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


def assert_restored_zone_and_actions(files: ManagedFiles, snapshot: Snapshot) -> None:
    assert sql_rows(files, "board", "SELECT zone FROM projects WHERE name='team'") == [
        ("personal",)
    ]
    records = ManagedRecords(files.paths.state_dir / "ext" / "board.db")
    worker = records.worker(snapshot.worker)
    assert worker is not None
    assert worker.spec is not None
    assert worker.spec.grants == GrantSet(
        actions=frozenset({WorkerAction.CLAIM, WorkerAction.UPDATE, WorkerAction.NOTE}),
    )


def assert_diagnostic_archive(content: str, snapshot: Snapshot) -> None:
    (session,) = rows(read_archive(content), "sessions")
    assert (
        session["worker_id"],
        session["attempt_id"],
        session["native_session_id"],
        session["revision"],
    ) == (
        snapshot.worker,
        ATTEMPT_ID,
        NATIVE_ID,
        1,
    )


def assert_diagnostic_survived(client: RelayClient, snapshot: Snapshot) -> None:
    card = human(client, "export", project=PROJECT, operation_id="verify-diagnostic")
    assert_diagnostic_archive(download(client, export_id(card)), snapshot)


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
                reply = outsider.request("tools/call", {"name": action, "arguments": ARGS})
                assert wire_object(reply["error"])["code"] == -32602
        with files.mcp(files.orchestrator(relay_env)) as mcp:
            assert catalog(mcp) >= TOOLS
            assert call(mcp, "project_save", **ARGS)["project_id"] == PROJECT
            for action in sorted(TOOLS):
                denied = mcp.tool_result(action, project="blocked", operation_id=f"scope-{action}")
                assert denied["isError"] is True
            export_args = {"project": PROJECT, "operation_id": "publish-project"}
            exported = call(mcp, "project_export", **export_args)
            artifact = export_id(exported)
            assert "archive" not in exported
            assert read_archive(download(client, artifact))["version"] == 2
            action_args = (
                ("save", ARGS),
                ("export", {**ARGS, "operation_id": "operator-export"}),
                ("download", {"export_id": artifact}),
            )
            for action, args in action_args:
                for proof in (None, ORCHESTRATOR):
                    with pytest.raises(RelayError, match="operator"):
                        operator_call(client, action, proof, **args)
            files.edit_config(f'{ACTIONS}, "save", "export"', ACTIONS)
            assert mcp.tool_result("project_save", **ARGS)["isError"] is True
            assert mcp.tool_result("project_export", **export_args)["isError"] is True
            assert not (catalog(mcp) & TOOLS)
            for name, arguments in (("project_save", ARGS), ("project_export", export_args)):
                reply = mcp.request("tools/call", {"name": name, "arguments": arguments})
                assert wire_object(reply["error"])["code"] == -32602


def test_checkpoint_persists_each_saved_board_and_notes_view(managed_files: ManagedFiles) -> None:
    files = managed_files
    with OfflineRuntime(files).daemon(), files.client() as client:
        create_project(client)
        first_ticket = post(files)
        human(client, "notes_add", project=PROJECT, title="First", body="Before save")
        first = human(client, "save", **ARGS)
        second_ticket = post(files)
        human(client, "notes_add", project=PROJECT, title="Second", body="After first save")
        second_args = {**ARGS, "operation_id": "later-save"}
        second = human(client, "save", **second_args)
        assert first["checkpoint_id"] != second["checkpoint_id"]
    with OfflineRuntime(files).daemon(), files.client() as client:
        old_view = checkpoint_state(files, first)
        new_view = checkpoint_state(files, second)
        assert [row["id"] for row in rows(old_view, "tickets")] == [first_ticket]
        assert {row["id"] for row in rows(new_view, "tickets")} == {first_ticket, second_ticket}
        assert [row["title"] for row in rows(old_view, "notes")] == ["First"]
        assert {row["title"] for row in rows(new_view, "notes")} == {"First", "Second"}
        assert human(client, "save", **ARGS) == first
        assert human(client, "save", **second_args) == second
        assert checkpoint_state(files, first) == old_view
        assert checkpoint_state(files, second) == new_view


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
    staged = git(files.repo, "rev-parse", f":{TRACKED}")
    symbolic_head = git(files.repo, "symbolic-ref", "HEAD")
    branches = git_refs(files.repo, "refs/heads/")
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
        assert_restored_zone_and_actions(files, snapshot)
        with files.client("mcp") as outsider:
            token = register(outsider, files, "carol")
            for tool, args in (
                ("board_get", {"id": snapshot.ticket}),
                ("notes_search", {"project": PROJECT}),
            ):
                with pytest.raises(RelayError) as denied:
                    outsider.call("ext_call", {"token": token, "tool": tool, "args": args})
                assert denied.value.code == "not_found"
        unresolved = rows(restored, "unresolved_refs")
        assert {entry["commit"] for entry in unresolved} == {snapshot.missing_commit}
        (available,) = [
            entry for entry in rows(restored, "restored_refs") if entry["commit"] == snapshot.head
        ]
        restored_ref = wire_text(available["restored_ref"])
        assert restored_ref.startswith("refs/mz-relay/")
        assert git(files.repo, "rev-parse", restored_ref) == snapshot.head
        assert post(files) != snapshot.ticket
        assert sql_rows(files, "board", "SELECT assignee, lease_until, attempt_id FROM tasks") == [
            (None, None, None),
            (None, None, None),
        ]
        assert sql_rows(files, "board", "SELECT * FROM managed_launch_jobs") == []
        assert (
            sql_rows(
                files,
                "board",
                "SELECT * FROM managed_attempts WHERE native_state='bound' "
                "OR process_state IN ('starting', 'running')",
            )
            == []
        )
    fresh = OfflineRuntime(files)
    with fresh.daemon(), files.client() as client:
        assert_diagnostic_survived(client, snapshot)
    assert not fresh.keepers
    assert not destination.keepers
    assert git(files.repo, "rev-parse", "HEAD") == snapshot.head
    assert git(files.repo, "status", "--porcelain=v1") == before
    assert git(files.repo, "rev-parse", f":{TRACKED}") == staged
    assert git(files.repo, "symbolic-ref", "HEAD") == symbolic_head
    assert git_refs(files.repo, "refs/heads/") == branches
    assert (files.repo / TRACKED).read_text() == "destination dirty"
    assert (files.repo / UNTRACKED).read_text() == "destination untracked"
    assert (
        subprocess.run(
            ["git", "-C", str(files.repo), "cat-file", "-e", snapshot.missing_commit],
            check=False,
            env=GIT_ENV,
        ).returncode
        != 0
    )


def test_export_excludes_host_data_but_keeps_diagnostics(
    source_state: Snapshot,
    managed_files: ManagedFiles,
) -> None:
    assert sql_rows(managed_files, "board", "SELECT keeper_pid FROM managed_launch_jobs") == [
        (KEEPER_PID,),
    ]
    _, content = export_source(managed_files)
    data = read_archive(content)
    assert data["version"] == 2
    assert wire_object(data["project"])["zone"] == "personal"
    git_state = wire_object(data["git"])
    assert git_state["head"] == source_state.head
    assert git_state["dirty"] is True
    assert git_state["untracked"] is True
    head_name = git(managed_files.repo, "symbolic-ref", "HEAD")
    assert {row["name"]: row["commit"] for row in rows(git_state, "refs")} == {
        head_name: source_state.head,
        "refs/heads/unavailable": source_state.missing_commit,
    }
    assert_diagnostic_archive(content, source_state)
    raw = base64.b64decode(content).decode()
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
        "keeper_pid",
        str(KEEPER_PID),
        "operator.key",
        "raw-worker.log",
        "fixture tracked content",
    ):
        assert secret not in raw


@dataclass
class ObservedRequest:
    outcome: str | None = None
    decided: Event = field(default_factory=Event)

    def mark(self, outcome: str) -> None:
        if self.outcome is None:
            self.outcome = outcome
            self.decided.set()

    def wait(self) -> str:
        assert self.decided.wait(PROC_WAIT_S)
        assert self.outcome is not None
        return self.outcome


def observe_dispatch(
    patch: pytest.MonkeyPatch,
    observed: dict[str, ObservedRequest],
) -> None:
    original = RelayService.dispatch
    current: ContextVar[ObservedRequest | None] = ContextVar("observed_request", default=None)

    def waiting(_runtime: ManagedRuntime) -> None:
        if (request := current.get()) is not None:
            request.mark("waiting")

    def watch(service: RelayService, conn: ConnState, request: Request) -> dict[str, object]:
        action = str(request.args.get("action", request.args.get("tool", "")))
        selected = observed.get(action)
        marker = current.set(selected)
        try:
            return original(service, conn, request)
        finally:
            if selected is not None:
                selected.mark("returned")
            current.reset(marker)

    patch.setattr(RelayService, "dispatch", watch)
    patch.setattr(ManagedRuntime, "_archive_fence_wait", waiting, raising=False)


def test_export_holds_project_writes_through_snapshot_capture(
    managed_files: ManagedFiles,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = managed_files
    paused, release = Event(), Event()

    def pause(_runtime: ManagedRuntime, stage: str, boundary: str) -> None:
        if (stage, boundary) == ("snapshot_board", "after"):
            paused.set()
            assert release.wait(PROC_WAIT_S)

    with (
        OfflineRuntime(files).daemon(),
        files.client() as client,
        files.client() as notes_client,
        files.client("mcp") as board_client,
    ):
        create_project(client)
        first = post(files)
        human(client, "notes_add", project=PROJECT, title="First", body="Before snapshot")
        token = register(board_client, files, "alice")
        monkeypatch.setattr(ManagedRuntime, "_archive_stage", pause, raising=False)
        observed = {action: ObservedRequest() for action in ("board_post", "notes_add")}
        observe_dispatch(monkeypatch, observed)
        exporter = InThread(lambda: human(client, "export", **ARGS))
        try:
            assert wait_until(lambda: paused.is_set() or exporter.done(), PROC_WAIT_S)
            if exporter.done():
                pytest.fail(f"export returned before the snapshot boundary: {exporter.result()}")
            board_writer = InThread(
                lambda: board_client.call(
                    "ext_call",
                    {
                        "token": token,
                        "tool": "board_post",
                        "args": {"project": PROJECT, **TICKET},
                    },
                )
            )
            notes_writer = InThread(
                lambda: human(
                    notes_client,
                    "notes_add",
                    project=PROJECT,
                    title="Later",
                    body="After snapshot",
                )
            )
            assert all(request.wait() == "waiting" for request in observed.values())
            assert sql_rows(files, "board", "SELECT id FROM tasks") == [(first,)]
            assert sql_rows(files, "notes", "SELECT title FROM notes") == [("First",)]
        finally:
            release.set()
        artifact = export_id(exporter.result())
        second = board_writer.result()["id"]
        later_note = notes_writer.result()["id"]
        snapshot = read_archive(download(client, artifact))
        assert [row["id"] for row in rows(snapshot, "tickets")] == [first]
        assert [row["title"] for row in rows(snapshot, "notes")] == ["First"]
        current = human(client, "status", project=PROJECT)
        assert {row["id"] for row in rows(current, "tickets")} == {first, second}
        notes = human(client, "notes_list", project=PROJECT)
        assert {row["title"] for row in rows(notes, "notes")} == {"First", "Later"}
        assert later_note in {row["id"] for row in rows(notes, "notes")}


def published_exports(files: ManagedFiles) -> dict[str, bytes]:
    exports = archive_root(files) / "exports"
    return {path.stem: path.read_bytes() for path in exports.glob("*.json")}


def test_export_refuses_a_project_that_exceeds_the_outbound_archive_limit(
    managed_files: ManagedFiles,
) -> None:
    files = managed_files
    body = "x" * 8_000
    note_count = ARCHIVE_LIMIT // len(body) + 1
    with OfflineRuntime(files).daemon(), files.client() as client:
        create_project(client)
        small_id = export_id(human(client, "export", **ARGS))
        small_content = download(client, small_id)
        for n in range(note_count):
            human(client, "notes_add", project=PROJECT, title=f"Note {n}", body=body)
        assert sql_rows(
            files,
            "notes",
            "SELECT count(*), sum(length(CAST(body AS BLOB))) FROM notes WHERE project='team'",
        ) == [(note_count, note_count * len(body))]
        with pytest.raises(RelayError, match=r"size|limit|large"):
            human(client, "export", project=PROJECT, operation_id="oversized-export")
        assert published_exports(files) == {small_id: base64.b64decode(small_content)}
        assert download(client, small_id) == small_content


@pytest.mark.parametrize("damage", ["oversized", "incomplete-note"])
def test_download_refuses_a_damaged_stored_archive(
    managed_files: ManagedFiles, damage: str
) -> None:
    files = managed_files
    with OfflineRuntime(files).daemon(), files.client() as client:
        title = "\ufeff"
        human(
            client,
            "create",
            slug=PROJECT,
            title=title,
            repo_alias="local",
            zone="personal",
            operation_id="create-team",
        )
        artifact = export_id(human(client, "export", **ARGS))
        encoded = human(client, "download", export_id=artifact)["archive"]
        original = base64.b64decode(wire_text(encoded))
        manifest = wire_object(json.loads(original))
        assert wire_object(manifest["project"])["title"] == title
        path = archive_root(files) / "exports" / f"{artifact}.json"
        if damage == "oversized":
            invalid = original.ljust(ARCHIVE_LIMIT + 1, b" ")
            assert json.loads(invalid) == json.loads(original)
        else:
            invalid = json.dumps({**manifest, "notes": [{}]}).encode()
        path.write_bytes(invalid)
        try:
            with pytest.raises(RelayError):
                human(client, "download", export_id=artifact)
        finally:
            path.write_bytes(original)
        assert base64.b64decode(download(client, artifact)) == original


@pytest.mark.parametrize("when", ["before", "after"])
def test_export_publication_fault_preserves_complete_artifacts(
    managed_files: ManagedFiles,
    monkeypatch: pytest.MonkeyPatch,
    when: str,
) -> None:
    files = managed_files
    interrupted = Event()

    def prevent_reply(_runtime: ManagedRuntime, stage: str, boundary: str) -> None:
        if (stage, boundary) == ("archive_replace", when):
            interrupted.set()
            raise OSError("interrupted archive publication")

    with OfflineRuntime(files).daemon(), files.client() as client:
        create_project(client)
        old_id = export_id(human(client, "export", **ARGS))
        old_content = download(client, old_id)
        assert published_exports(files) == {old_id: base64.b64decode(old_content)}
        human(client, "notes_add", project=PROJECT, title="Later", body="Updated snapshot")
        new_args = {**ARGS, "operation_id": "later-export"}
        with monkeypatch.context() as patch:
            patch.setattr(ManagedRuntime, "_archive_stage", prevent_reply, raising=False)
            with pytest.raises(RelayError):
                human(client, "export", **new_args)
        assert interrupted.is_set()
        published = published_exports(files)
        assert published.pop(old_id) == base64.b64decode(old_content)
        if when == "before":
            assert published == {}
            published_id = None
        else:
            (published_id,) = published
            expected = read_archive(download(client, published_id))
            assert [row["title"] for row in rows(expected, "notes")] == ["Later"]
            assert published[published_id] == base64.b64decode(download(client, published_id))
        assert download(client, old_id) == old_content

    with OfflineRuntime(files).daemon(), files.client() as client:
        receipt = human(client, "export", **new_args)
        identifier = export_id(receipt)
        if published_id is not None:
            assert identifier == published_id
        assert human(client, "export", **new_args) == receipt
        artifact = read_archive(download(client, identifier))
        assert [row["title"] for row in rows(artifact, "notes")] == ["Later"]
        assert download(client, old_id) == old_content
        assert set(published_exports(files)) == {old_id, identifier}


type FilePath = str | bytes | os.PathLike[str] | os.PathLike[bytes]
PUBLICATION_ORDER = ("file_sync", "replace", "directory_sync")


@pytest.mark.parametrize("fault", [None, *PUBLICATION_ORDER])
def test_export_replaces_only_after_file_sync_and_receipts_follow_directory_sync(
    managed_files: ManagedFiles,
    monkeypatch: pytest.MonkeyPatch,
    fault: str | None,
) -> None:
    files = managed_files
    exports = archive_root(files) / "exports"
    calls: list[str] = []
    synced_files: set[tuple[int, int]] = set()
    fsync, replace = os.fsync, os.replace

    def observe(step: str) -> None:
        calls.append(step)
        if fault == step:
            raise OSError(f"fixture {step} failure")

    def sync_file(fd: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        if path == exports:
            observe("directory_sync")
        elif path.parent == exports:
            observe("file_sync")
            fsync(fd)
            info = os.fstat(fd)
            synced_files.add((info.st_dev, info.st_ino))
            return
        fsync(fd)

    def replace_file(
        src: FilePath,
        dst: FilePath,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
    ) -> None:
        path = Path(os.fsdecode(dst))
        if dst_dir_fd is not None and not path.is_absolute():
            path = Path(os.readlink(f"/proc/self/fd/{dst_dir_fd}")) / path
        if path.parent == exports and path.suffix == ".json":
            source = os.stat(src, dir_fd=src_dir_fd, follow_symlinks=False)
            assert (source.st_dev, source.st_ino) in synced_files
            synced_files.clear()
            observe("replace")
        replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    with OfflineRuntime(files).daemon(), files.client() as client:
        create_project(client)
        original = export_id(human(client, "export", **ARGS))
        original_bytes = download(client, original)
        human(client, "notes_add", project=PROJECT, title="Later", body="Durable bytes")
        args = {**ARGS, "operation_id": "sync-export"}
        with monkeypatch.context() as patch:
            patch.setattr(os, "fsync", sync_file)
            patch.setattr(os, "replace", replace_file)
            if fault is None:
                receipt = human(client, "export", **args)
                assert tuple(calls) == PUBLICATION_ORDER
            else:
                with pytest.raises(RelayError):
                    human(client, "export", **args)
                assert tuple(calls) == PUBLICATION_ORDER[: PUBLICATION_ORDER.index(fault) + 1]
                calls.clear()
                with pytest.raises(RelayError):
                    human(client, "export", **args)
                assert fault in calls
        assert download(client, original) == original_bytes
        recovered = human(client, "export", **args)
        if fault is None:
            assert recovered == receipt
        archived = read_archive(download(client, export_id(recovered)))
        assert [note["title"] for note in rows(archived, "notes")] == ["Later"]


def crash_daemon(home: str, stage: str, when: str) -> int:
    """Subprocess entry point. Stop at the boundary so the parent can kill the daemon."""
    paths = paths_in(Path(home))

    def pause(_runtime: ManagedRuntime, name: str, boundary: str) -> None:
        if (name, boundary) == (stage, when):
            (paths.runtime_dir / "archive-paused").touch()
            os.kill(os.getpid(), signal.SIGSTOP)
            # Signal delivery can lag the marker. This stage must never advance before the kill.
            Event().wait()

    def no_keeper(_root: Path, _ref: AttemptRef) -> Never:
        (paths.runtime_dir / "archive-keeper-called").touch()
        raise AssertionError("restore must not request a keeper")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ManagedRuntime, "_archive_stage", pause, raising=False)
        return RelayDaemon(
            DaemonConfig(paths, FakeClock(), keeper_factory=no_keeper), {}
        ).serve_forever()


@contextmanager
def crashing_daemon(
    files: ManagedFiles, stage: str, when: str
) -> Iterator[subprocess.Popen[bytes]]:
    paths = files.paths
    paths.roster.write_text(files.roster)
    env = {**GIT_ENV, "PYTHONPATH": os.pathsep.join((str(SRC), str(Path(__file__).parent)))}
    with (
        (paths.runtime_dir / "archive-child.log").open("w+b") as log,
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; from test_managed_archive import crash_daemon; "
                "sys.exit(crash_daemon(*sys.argv[1:]))",
                str(paths.pw_home),
                stage,
                when,
            ],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        ) as process,
    ):
        try:
            assert wait_until(
                lambda: process.poll() is not None or socket_accepts(paths.socket), PROC_WAIT_S
            )
            if process.poll() is not None:
                log.seek(0)
                pytest.fail(log.read().decode(errors="replace"))
            yield process
        finally:
            if process.poll() is None:
                process.kill()
                assert process.wait(PROC_WAIT_S) == -signal.SIGKILL


def assert_archive_progress(
    files: ManagedFiles,
    snapshot: Snapshot,
    content: str,
    cursor: int,
    effects: int,
) -> None:
    state = board_and_notes_state(files)
    artifacts = archive_files(files)
    project = wire_object(read_archive(content)["project"])
    fields = ("slug", "title", "zone", "archived", "created_at")
    assert state["projects"] == ([tuple(project[key] for key in fields)] if effects >= 2 else [])
    for table, count in (
        ("managed_projects", 1),
        ("managed_workers", 1),
        ("tasks", 1),
        ("task_events", 1),
    ):
        assert len(state[table]) == (count if effects >= 2 else 0)
    assert len(state["notes"]) == (1 if effects >= 3 else 0)
    assert state["managed_launch_jobs"] == []
    refs = git_refs(files.repo, "refs/mz-relay/")
    assert list(refs.values()) == ([snapshot.head] if effects >= 4 else [])
    assert (PENDING in artifacts) == (0 < cursor < len(RESTORE_STAGES))
    assert (RESTORE_RECEIPT in artifacts) == (effects == len(RESTORE_STAGES))
    if PENDING in artifacts:
        pending = wire_object(json.loads(artifacts[PENDING]))
        assert pending["operation_id"] == RESTORE_OP
        assert pending["archive_sha256"] == sha256(base64.b64decode(content)).hexdigest()
        assert pending["next_stage"] == RESTORE_STAGES[cursor]


@pytest.mark.parametrize(
    ("stage", "when"),
    [(stage, when) for stage in RESTORE_STAGES for when in ("before", "after")]
    + [(stage, "effect") for stage in RESTORE_STAGES[1:]],
)
def test_restore_recovers_each_durable_boundary(
    portable: tuple[Snapshot, str],
    destination: OfflineRuntime,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    when: str,
) -> None:
    snapshot, content = portable
    files = destination.files
    marker = files.paths.runtime_dir / "archive-paused"
    index = RESTORE_STAGES.index(stage)
    cursor = index + (when == "after")
    effects = index + (when != "before")
    with crashing_daemon(files, stage, when) as process, files.client() as client:
        attempt = InThread(lambda: restore(client, content))
        assert wait_until(lambda: marker.exists() or attempt.done(), PROC_WAIT_S)
        if attempt.done():
            pytest.fail(
                f"restore returned before the {stage}/{when} interruption: {attempt.result()}"
            )
        assert_archive_progress(files, snapshot, content, cursor, effects)
        process.kill()
        assert process.wait(PROC_WAIT_S) == -signal.SIGKILL
        with pytest.raises(DaemonUnavailable):
            attempt.result()
    assert not (files.paths.runtime_dir / "archive-keeper-called").exists()

    bind = socketserver.UnixStreamServer.server_bind
    checked = Event()

    def check_before_bind(server: socketserver.UnixStreamServer) -> None:
        expected = len(RESTORE_STAGES) if cursor else 0
        assert_archive_progress(files, snapshot, content, expected, expected)
        checked.set()
        bind(server)

    monkeypatch.setattr(socketserver.UnixStreamServer, "server_bind", check_before_bind)
    fresh = OfflineRuntime(files)
    with fresh.daemon(), files.client() as client:
        assert checked.is_set()
        if cursor == 0:
            assert rows(human(client, "list"), "projects") == []
            overview = legacy(client, "board", "overview")
            assert overview["projects"] == []
            assert overview["tasks"] == []
            assert_archive_progress(files, snapshot, content, 0, 0)
            receipt = restore(client, content)
        else:
            assert_restored(client, snapshot)
            receipt = wire_object(
                wire_object(json.loads(archive_files(files)[RESTORE_RECEIPT]))["result"]
            )
        assert_diagnostic_survived(client, snapshot)
        refs_before_retry = git_refs(files.repo, "refs/mz-relay/")
        assert restore(client, content) == receipt
        assert git_refs(files.repo, "refs/mz-relay/") == refs_before_retry
        assert list(refs_before_retry.values()) == [snapshot.head]
        assert_restored(client, snapshot)
    assert not fresh.keepers


@dataclass(frozen=True)
class Reader:
    client: RelayClient
    op: str
    args: dict[str, object]

    def read(self) -> dict[str, object]:
        return self.client.call(self.op, self.args)


def project_readers(stack: ExitStack, files: ManagedFiles) -> dict[str, Reader]:
    readers: dict[str, Reader] = {}
    for action in ("status", "notes_list"):
        readers[action] = Reader(
            stack.enter_context(files.client()),
            "managed_human",
            {
                "action": action,
                "operator_credential": OPERATOR,
                "args": {"project": PROJECT},
            },
        )
    for ext, action, args in (
        ("board", "overview", {}),
        ("notes", "list", {"project": PROJECT}),
    ):
        readers[action] = Reader(
            stack.enter_context(files.client()),
            "ext_human",
            {
                "ext": ext,
                "action": action,
                "operator_credential": OPERATOR,
                "args": args,
            },
        )
    for tool in ("board_list", "notes_search"):
        client = stack.enter_context(files.client("mcp"))
        readers[tool] = Reader(
            client,
            "ext_call",
            {
                "tool": tool,
                "token": register(client, files, "alice"),
                "args": {"project": PROJECT},
            },
        )
    return readers


def assert_no_staged_read(name: str, response: InThread[dict[str, object]]) -> None:
    try:
        result = response.result()
    except RelayError as error:
        if error.code not in {"restore_pending", "not_found"}:
            raise
    else:
        if name == "overview":
            assert result["projects"] == []
            assert result["tasks"] == []
        elif name in {"notes_list", "list"}:
            assert result["projects"] == []
            assert result["notes"] == []
        else:
            pytest.fail(f"{name} exposed a staged project")


def assert_published_reads(
    results: dict[str, dict[str, object]],
    snapshot: Snapshot,
) -> None:
    assert [row["id"] for row in rows(results["status"], "tickets")] == [snapshot.ticket]
    overview = results["overview"]
    assert [row["name"] for row in rows(overview, "projects")] == [PROJECT]
    assert [row["id"] for row in rows(overview, "tasks")] == [snapshot.ticket]
    for name in ("list", "notes_list"):
        notes = results[name]
        assert notes["projects"] == [PROJECT]
        assert [row["id"] for row in rows(notes, "notes")] == [snapshot.note]
    assert snapshot.ticket in wire_text(results["board_list"]["text"])
    assert "Preserve this" in wire_text(results["notes_search"]["text"])


def test_restore_hides_partial_project_from_managed_board_and_notes_reads(
    portable: tuple[Snapshot, str],
    destination: OfflineRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot, content = portable
    files = destination.files
    paused, release = Event(), Event()

    def pause(_runtime: ManagedRuntime, stage: str, boundary: str) -> None:
        if (stage, boundary) == ("board", "after"):
            paused.set()
            assert release.wait(PROC_WAIT_S)

    with destination.daemon(), files.client() as client, ExitStack() as stack:
        readers = project_readers(stack, files)
        observed = {name: ObservedRequest() for name in readers}
        observe_dispatch(monkeypatch, observed)
        monkeypatch.setattr(ManagedRuntime, "_archive_stage", pause, raising=False)
        writer = InThread(lambda: restore(client, content))
        try:
            assert wait_until(lambda: paused.is_set() or writer.done(), PROC_WAIT_S)
            if writer.done():
                pytest.fail(f"restore returned before Board publication barrier: {writer.result()}")
            assert sql_rows(files, "board", "SELECT project FROM managed_projects") == [(PROJECT,)]
            assert sql_rows(files, "notes", "SELECT id FROM notes") == []
            pending = {name: InThread(reader.read) for name, reader in readers.items()}
            outcomes = {name: request.wait() for name, request in observed.items()}
            for name, outcome in outcomes.items():
                if outcome == "returned":
                    assert_no_staged_read(name, pending[name])
                else:
                    assert outcome == "waiting"
        finally:
            release.set()
        assert writer.result()["project_id"] == PROJECT
        published = {
            name: pending[name].result() if outcome == "waiting" else readers[name].read()
            for name, outcome in outcomes.items()
        }
        assert_published_reads(published, snapshot)
    assert not destination.keepers


@pytest.mark.parametrize(
    ("problem", "code"),
    [
        ("bad_format", "invalid_args"),
        ("malformed_json", "invalid_args"),
        ("unknown_version", "invalid_args"),
        ("unknown_resource", "invalid_args"),
        ("invalid_ref", "invalid_args"),
        ("stale_alias", "invalid_args"),
        ("stale_profile", "invalid_args"),
        ("revoked_principal", "not_allowed"),
        ("legacy_grant", "invalid_args"),
        ("missing_zone", "invalid_args"),
        ("wrong_zone_worker", "invalid_args"),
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
        elif problem == "malformed_json":
            content = base64.b64encode(b'{"version": 1,').decode("ascii")
        elif problem in {"missing_zone", "wrong_zone_worker"}:
            data = read_archive(content)
            project = wire_object(data["project"])
            if problem == "missing_zone":
                project.pop("zone")
            else:
                project["zone"] = "company-a"
            data["project"] = project
            content = seal(data)
        elif problem == "legacy_grant":
            data = read_archive(content)
            data["grants"] = []
            content = seal(data)
        elif problem in {"unknown_version", "unknown_resource", "revoked_principal", "invalid_ref"}:
            data = read_archive(content)
            if problem == "revoked_principal":
                (worker,) = rows(data, "workers")
                worker["grants"] = {**wire_object(worker["grants"]), "send_peers": ["missing"]}
                data["workers"] = [worker]
            elif problem == "unknown_resource":
                data["files"] = [{"path": "../../operator.key"}]
            elif problem == "invalid_ref":
                refs = wire_object(data["git"])
                refs["refs"] = [{"name": "refs/heads/../operator.key", "commit": snapshot.head}]
                data["git"] = refs
            else:
                data["version"] = 1
            content = seal(data)
        elif problem == "project_collision":
            create_project(client)
            expected = [PROJECT]
        elif problem == "note_collision":
            create_project(client, "blocked")
            note = human(client, "notes_add", project="blocked", title="Local", body="Local body")
            assert note["id"] == snapshot.note
            expected = ["blocked"]
        stores_before = board_and_notes_state(files)
        archive_before = archive_files(files)
        refs_before = git_refs(files.repo, "refs/")
        with pytest.raises(RelayError) as rejected:
            restore(client, content)
        assert rejected.value.code == code
        assert "unknown managed operator action" not in rejected.value.message
        assert [row["project_id"] for row in rows(human(client, "list"), "projects")] == expected
        if problem == "note_collision":
            (original,) = rows(human(client, "notes_list", project="blocked"), "notes")
            assert original["body"] == "Local body"
        assert board_and_notes_state(files) == stores_before
        assert git_refs(files.repo, "refs/") == refs_before
        assert archive_files(files) == archive_before
    with OfflineRuntime(files).daemon(), files.client() as client:
        assert board_and_notes_state(files) == stores_before
        assert git_refs(files.repo, "refs/") == refs_before
        assert archive_files(files) == archive_before
        assert [row["project_id"] for row in rows(human(client, "list"), "projects")] == expected
    assert not destination.keepers


def test_restore_checks_decoded_size_of_valid_json(
    portable: tuple[Snapshot, str],
    destination: OfflineRuntime,
) -> None:
    snapshot, content = portable
    raw = base64.b64decode(content)
    at_limit = raw.ljust(ARCHIVE_LIMIT, b" ")
    over_limit = at_limit + b" "
    assert len(at_limit) == ARCHIVE_LIMIT
    assert json.loads(over_limit) == json.loads(raw)
    files = destination.files
    with destination.daemon(), files.client() as client:
        before = board_and_notes_state(files), archive_files(files), git_refs(files.repo, "refs/")
        with pytest.raises(RelayError, match=r"size|limit|large") as refused:
            restore(client, base64.b64encode(over_limit).decode(), "excessive-archive")
        assert refused.value.code == "invalid_args"
        assert (
            board_and_notes_state(files),
            archive_files(files),
            git_refs(files.repo, "refs/"),
        ) == before
        restore(client, base64.b64encode(at_limit).decode(), "at-limit-archive")
        assert_restored(client, snapshot)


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


def test_archive_refuses_cross_project_board_dependency(managed_files: ManagedFiles) -> None:
    files = managed_files
    with OfflineRuntime(files).daemon(), files.client() as operator, files.client("mcp") as agent:
        create_project(operator)
        create_project(operator, "prerequisites")
        token = register(agent, files, "alice")
        prereq = agent.call(
            "ext_call",
            {
                "token": token,
                "tool": "board_post",
                "args": {"project": "prerequisites", **TICKET},
            },
        )
        ticket = agent.call(
            "ext_call",
            {
                "token": token,
                "tool": "board_post",
                "args": {"project": PROJECT, "depends_on": [prereq["id"]], **TICKET},
            },
        )
        before = archive_files(files)
        blocker = legacy(operator, "board", "task", id=ticket["id"])["deps"]
        assert blocker == [{"id": prereq["id"], "state": "open"}]
        for action in ("save", "export"):
            with pytest.raises(RelayError, match="another project") as refused:
                human(operator, action, project=PROJECT, operation_id=f"dependent-{action}")
            assert refused.value.code == "invalid_args"
        assert archive_files(files) == before


def test_restore_rejects_ticket_with_inconsistent_identity(
    destination: OfflineRuntime,
    portable: tuple[Snapshot, str],
) -> None:
    _, content = portable
    data = read_archive(content)
    tickets = rows(data, "tickets")
    tickets[0]["id"] = f"{PROJECT}-2"
    data["tickets"] = tickets
    reports = rows(data, "reports")
    reports[0]["task"] = tickets[0]["id"]
    data["reports"] = reports
    files = destination.files
    with destination.daemon(), files.client() as client:
        with pytest.raises(RelayError) as refused:
            restore(client, seal(data))
        assert refused.value.code == "invalid_args"
        assert rows(legacy(client, "board", "overview"), "projects") == []
        assert archive_files(files) == {}


@pytest.mark.parametrize("state", ["done", "cancelled"])
def test_restore_and_reexport_preserve_archived_ticket_history(
    destination: OfflineRuntime,
    portable: tuple[Snapshot, str],
    state: str,
) -> None:
    snapshot, content = portable
    source = read_archive(content)
    (ticket,) = rows(source, "tickets")
    archived = {**ticket, "state": state, "archived": 1, "designated_worker": None}
    dependent_id = f"{PROJECT}-2"
    dependent = {**ticket, "id": dependent_id, "n": 2}
    source["tickets"] = [archived, dependent]
    source["dependencies"] = [{"task": dependent_id, "depends_on": snapshot.ticket}]
    source["reports"] = [
        *rows(source, "reports"),
        {"task": snapshot.ticket, "actor": "user", "at": 2, "kind": "archived", "note": None},
    ]
    files = destination.files
    with destination.daemon(), files.client() as client:
        assert restore(client, seal(source))["project_id"] == PROJECT
        exported = human(client, "export", **ARGS)
        reexported = read_archive(download(client, export_id(exported)))
        assert reexported["tickets"] == [archived, dependent]
        assert reexported["dependencies"] == source["dependencies"]
        assert reexported["reports"] == source["reports"]
    assert sql_rows(files, "board", "SELECT id,state,archived FROM tasks ORDER BY n") == [
        (snapshot.ticket, state, 1),
        (dependent_id, "open", 0),
    ]


@pytest.mark.parametrize(
    ("state", "flag"), [("open", 1), ("in_progress", 1), ("review", 1), ("done", 2), ("done", True)]
)
def test_restore_rejects_invalid_archived_ticket(
    destination: OfflineRuntime,
    portable: tuple[Snapshot, str],
    state: str,
    flag: object,
) -> None:
    _, content = portable
    source = read_archive(content)
    (ticket,) = rows(source, "tickets")
    source["tickets"] = [{**ticket, "state": state, "archived": flag}]
    files = destination.files
    with destination.daemon(), files.client() as client:
        with pytest.raises(RelayError) as refused:
            restore(client, seal(source))
        assert refused.value.code == "invalid_args"
        assert rows(legacy(client, "board", "overview"), "projects") == []
    assert archive_files(files) == {}


def test_archive_preserves_exact_current_attempt_at_same_revision(
    destination: OfflineRuntime,
    portable: tuple[Snapshot, str],
) -> None:
    snapshot, content = portable
    data = read_archive(content)
    (current,) = rows(data, "sessions")
    retired = {
        **current,
        "attempt_id": "zz-superseded-attempt",
        "native_session_id": "old-session",
        "is_current": 0,
    }
    data["sessions"] = [retired, current]
    files = destination.files
    with destination.daemon(), files.client() as client:
        restore(client, seal(data))
        (attempt,) = rows(human(client, "status", project=PROJECT), "attempts")
        assert attempt["worker_id"] == snapshot.worker
        assert attempt["attempt_id"] == ATTEMPT_ID
        assert attempt["process_state"] == "lost"
        assert attempt["native_session_id"] is None
        artifact = export_id(
            human(client, "export", project=PROJECT, operation_id="attempt-export")
        )
        sessions = rows(read_archive(download(client, artifact)), "sessions")
        assert {row["attempt_id"]: row["is_current"] for row in sessions} == {
            ATTEMPT_ID: 1,
            "zz-superseded-attempt": 0,
        }
    assert not destination.keepers


def test_archive_carries_detached_head_and_named_refs_across_exports(
    managed_files: ManagedFiles,
    destination: OfflineRuntime,
) -> None:
    source, target = managed_files, destination.files
    base = git(source.repo, "rev-parse", "HEAD")
    tree = git(source.repo, "rev-parse", "HEAD^{tree}")
    detached = git(source.repo, "commit-tree", tree, "-p", base, stdin="detached fixture\n")
    assert git(target.repo, "commit-tree", tree, "-p", base, stdin="detached fixture\n") == detached
    absent = git(source.repo, "commit-tree", tree, "-p", base, stdin="unavailable fixture\n")
    git(source.repo, "checkout", "--detach", detached)
    git(source.repo, "update-ref", "refs/heads/source-only", absent)
    git(target.repo, "update-ref", "refs/heads/source-only", base)
    git(target.repo, "update-ref", "refs/heads/target-only", base)
    with OfflineRuntime(source).daemon(), source.client() as client:
        create_project(client)
        identifier = export_id(human(client, "export", **ARGS))
        content = download(client, identifier)
        manifest = wire_object(read_archive(content)["git"])
        assert manifest["head_ref"] is None
        assert manifest["head"] == detached
    target_head = git(target.repo, "symbolic-ref", "HEAD")
    with destination.daemon(), target.client() as client:
        receipt = restore(client, content)
        (head,) = [row for row in rows(receipt, "restored_refs") if row["name"] == "HEAD"]
        assert git(target.repo, "rev-parse", wire_text(head["restored_ref"])) == detached
        assert {row["name"]: row["commit"] for row in rows(receipt, "unresolved_refs")} == {
            "refs/heads/source-only": absent,
        }
    with OfflineRuntime(target).daemon(), target.client() as client:
        identifier = export_id(human(client, "export", **ARGS))
        manifest = wire_object(read_archive(download(client, identifier))["git"])
        assert manifest["head_ref"] is None
        assert manifest["head"] == detached
        refs = {row["name"]: row["commit"] for row in rows(manifest, "refs")}
        assert refs["refs/heads/source-only"] == absent
        assert refs["refs/heads/target-only"] == base
        assert all(str(name).startswith("refs/heads/") for name in refs)
    assert git(target.repo, "symbolic-ref", "HEAD") == target_head
    assert git(target.repo, "rev-parse", "HEAD") == base


@pytest.mark.parametrize("relative", ["ancestor", "descendant"])
def test_restore_keeps_existing_git_ref_namespace(
    portable: tuple[Snapshot, str],
    destination: OfflineRuntime,
    relative: str,
) -> None:
    snapshot, content = portable
    files = destination.files
    root = f"refs/mz-relay/restored/{PROJECT}"
    target = f"{root}/{sha256(b'refs/heads/fixture').hexdigest()}"
    existing = root if relative == "ancestor" else f"{target}/local"
    git(files.repo, "update-ref", existing, snapshot.head)
    before = git_refs(files.repo, "refs/")
    with destination.daemon(), files.client() as client:
        receipt = restore(client, content)
        assert receipt["restored_refs"] == []
        (entry,) = rows(receipt, "unresolved_refs")
        assert entry["name"] == "refs/heads/fixture"
        assert entry["reason"] == "ref_conflict"
        assert_restored(client, snapshot)
        assert restore(client, content) == receipt
    assert git_refs(files.repo, "refs/") == before


def test_restore_syncs_ref_and_directories_before_advancing(
    portable: tuple[Snapshot, str],
    destination: OfflineRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, content = portable
    files = destination.files
    common = files.repo / ".git"
    root = common / "refs" / "mz-relay" / "restored" / PROJECT
    leaf = root / sha256(b"refs/heads/fixture").hexdigest()
    fsync = os.fsync
    synced: set[Path] = set()
    reached_effect = Event()

    def observe(fd: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{fd}"))
        fsync(fd)
        synced.add(path)

    def effect(_runtime: ManagedRuntime, stage: str, boundary: str) -> None:
        if (stage, boundary) == ("refs", "effect"):
            assert {leaf, root, common / "refs", common} <= synced
            reached_effect.set()

    with destination.daemon(), files.client() as client:
        monkeypatch.setattr(os, "fsync", observe)
        monkeypatch.setattr(ManagedRuntime, "_archive_stage", effect)
        restore(client, content)
        assert reached_effect.is_set()


def interrupt_restore(files: ManagedFiles, content: str, stage: str, when: str) -> None:
    marker = files.paths.runtime_dir / "archive-paused"
    with crashing_daemon(files, stage, when) as process, files.client() as client:
        request = InThread(lambda: restore(client, content))
        assert wait_until(lambda: marker.exists() or request.done(), PROC_WAIT_S)
        assert marker.exists()
        assert PENDING in archive_files(files)
        process.kill()
        assert process.wait(PROC_WAIT_S) == -signal.SIGKILL
        with pytest.raises(DaemonUnavailable):
            request.result()


def test_restore_ref_plan_stays_local_and_stable_after_missing_object_arrives(
    managed_files: ManagedFiles,
    destination: OfflineRuntime,
    portable: tuple[Snapshot, str],
) -> None:
    snapshot, content = portable
    files = destination.files
    tree = git(files.repo, "rev-parse", "HEAD^{tree}")
    missing = git(managed_files.repo, "commit-tree", tree, "-p", snapshot.head, stdin="later\n")
    git(managed_files.repo, "update-ref", "refs/heads/source-object", missing)
    git(files.repo, "config", "remote.fixture.url", str(managed_files.repo))
    git(files.repo, "config", "remote.fixture.promisor", "true")
    data = read_archive(content)
    manifest = wire_object(data["git"])
    manifest["refs"] = [
        *rows(manifest, "refs"),
        {"name": "refs/heads/source-object", "commit": missing},
    ]
    data["git"] = manifest
    content = seal(data)
    interrupt_restore(files, content, "refs", "effect")
    assert list(git_refs(files.repo, "refs/mz-relay/").values()) == [snapshot.head]
    assert git(files.repo, "commit-tree", tree, "-p", snapshot.head, stdin="later\n") == missing
    with destination.daemon(), files.client() as client:
        receipt = restore(client, content)
        assert rows(receipt, "unresolved_refs") == [
            {"name": "refs/heads/source-object", "commit": missing, "reason": "object_missing"},
        ]
        assert list(git_refs(files.repo, "refs/mz-relay/").values()) == [snapshot.head]
        assert_restored(client, snapshot)


def test_restore_recovery_handles_new_namespace_conflict(
    destination: OfflineRuntime,
    portable: tuple[Snapshot, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot, content = portable
    files = destination.files
    interrupt_restore(files, content, "refs", "before")
    existing = f"refs/mz-relay/restored/{PROJECT}"
    git(files.repo, "update-ref", existing, snapshot.head)

    def reject_full_scan(_repository: Path) -> Never:
        raise RelayError("invalid_args", "fixture namespace exceeds planning budget")

    monkeypatch.setattr(archive_data, "_namespace", reject_full_scan)
    with destination.daemon(), files.client() as client:
        assert_restored(client, snapshot)
        receipt = restore(client, content)
        assert receipt["restored_refs"] == []
        assert rows(receipt, "unresolved_refs")[0]["reason"] == "ref_conflict"
        assert PENDING not in archive_files(files)
    assert git_refs(files.repo, "refs/mz-relay/") == {existing: snapshot.head}


def test_restore_blocks_recovery_when_git_repository_at_same_path_is_replaced(
    destination: OfflineRuntime,
    portable: tuple[Snapshot, str],
) -> None:
    _, content = portable
    files = destination.files
    interrupt_restore(files, content, "notes", "before")
    (files.repo / ".git").rename(files.repo / ".git-preserved")
    git(files.repo, "init", "-q")
    git(files.repo, "commit", "--allow-empty", "-qm", "replacement")
    daemon = RelayDaemon(DaemonConfig(files.paths, destination.clock), {})
    runner = InThread(daemon.serve_forever)
    try:
        assert wait_until(lambda: runner.done() or socket_accepts(files.paths.socket), PROC_WAIT_S)
        assert runner.done()
        assert runner.result() == EXIT_CONFIG
        assert not socket_accepts(files.paths.socket)
    finally:
        if not runner.done():
            daemon.request_stop()
            runner.result()
    assert PENDING in archive_files(files)
    assert sql_rows(files, "notes", "SELECT id FROM notes") == []
    assert git_refs(files.repo, "refs/mz-relay/") == {}


@pytest.mark.parametrize("when", ["before", "effect"])
def test_restore_cleans_completed_intent_despite_repository_remap(
    destination: OfflineRuntime,
    portable: tuple[Snapshot, str],
    when: str,
) -> None:
    snapshot, content = portable
    files = destination.files
    interrupt_restore(files, content, "publish", when)
    durable = archive_files(files)
    expected = (
        wire_object(json.loads(durable[RESTORE_RECEIPT]))["result"] if when == "effect" else None
    )
    other = files.repo.with_name("alternate-repository")
    other.mkdir()
    git(other, "init", "-q")
    files.edit_config(str(files.repo), str(other))
    with destination.daemon(), files.client() as client:
        assert_restored(client, snapshot)
        stored = wire_object(json.loads(archive_files(files)[RESTORE_RECEIPT]))["result"]
        if expected is not None:
            assert stored == expected
        result = restore(client, content)
        assert result == stored
        (ref,) = rows(result, "restored_refs")
        assert git(files.repo, "rev-parse", wire_text(ref["restored_ref"])) == snapshot.head
        assert PENDING not in archive_files(files)
    assert git_refs(other, "refs/mz-relay/") == {}


def test_reftable_restore_syncs_the_current_stack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    common = tmp_path.resolve()
    directory = common / "reftable"
    directory.mkdir()
    table = directory / "0x000000000001-0x000000000001-1234abcd.ref"
    table.write_bytes(b"fixture")
    pointer = directory / "tables.list"
    pointer.write_text(f"{table.name}\n")
    synced: list[Path] = []
    real_sync = os.fsync

    def observe(fd: int) -> None:
        real_sync(fd)
        synced.append(Path(os.readlink(f"/proc/self/fd/{fd}")))

    monkeypatch.setattr(os, "fsync", observe)
    binding = archive_data.RepositoryBinding(common, common, 0, 0, ref_storage="reftable")
    archive_data._sync_ref(binding, "refs/mz-relay/restored/test")
    assert synced == [table, pointer, directory, common]


def test_restore_ref_plan_bound_keeps_large_replies_readable(
    destination: OfflineRuntime,
    portable: tuple[Snapshot, str],
) -> None:
    snapshot, content = portable
    files = destination.files
    data = read_archive(content)
    manifest = wire_object(data["git"])
    data["git"] = manifest
    missing = {
        "commit": snapshot.missing_commit,
    }
    refs = rows(manifest, "refs") + [
        {**missing, "name": f"refs/heads/archived-{n:03d}/" + "illustration-" * 25}
        for n in range(511)
    ]
    manifest["refs"] = [*refs, {**missing, "name": "refs/heads/over-limit"}]
    over_limit = seal(data)
    assert len(base64.b64decode(over_limit)) < ARCHIVE_LIMIT
    manifest["refs"] = refs
    content = seal(data)
    with destination.daemon(), files.client() as client:
        with pytest.raises(RelayError, match="reference limit"):
            restore(client, over_limit)
        assert archive_files(files) == {}
        assert rows(legacy(client, "board", "overview"), "projects") == []
        receipt = restore(client, content)
        assert len(rows(receipt, "restored_refs")) == 1
        assert len(rows(receipt, "unresolved_refs")) == 511
    with OfflineRuntime(files).daemon(), files.client() as client:
        assert restore(client, content) == receipt
        assert PENDING not in archive_files(files)


def test_restored_manifest_reexports_with_an_unborn_destination_head(
    destination: OfflineRuntime,
    portable: tuple[Snapshot, str],
) -> None:
    snapshot, content = portable
    files = destination.files
    empty = files.repo.with_name("empty-repository")
    empty.mkdir()
    git(empty, "init", "-q")
    local_head = git(empty, "symbolic-ref", "HEAD")
    files.edit_config(str(files.repo), str(empty))
    with destination.daemon(), files.client() as client:
        receipt = restore(client, content)
        assert rows(receipt, "unresolved_refs") == [
            {"name": "refs/heads/fixture", "commit": snapshot.head, "reason": "object_missing"},
        ]
        card = human(client, "export", **ARGS)
        reexport = read_archive(download(client, export_id(card)))
        assert wire_object(reexport["git"]) == wire_object(read_archive(content)["git"])
    assert git(empty, "symbolic-ref", "HEAD") == local_head
    assert git_refs(empty, "refs/") == {}
