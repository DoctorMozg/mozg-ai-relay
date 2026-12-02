"""Portable archives through the authenticated offline relay daemon."""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Never

import pytest
from mz_relay.client import RelayClient
from mz_relay.errors import DaemonUnavailable, RelayError
from mz_relay.managed.compose import ManagedRuntime
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.driver import wire_object, wire_text
from mz_relay.relayd import DaemonConfig, RelayDaemon
from mz_relay.roster import Harness
from relay_rig import PROC_WAIT_S, SRC, FakeClock, InThread, paths_in, socket_accepts, wait_until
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
RESTORE_OP = "restore-project"
RESTORE_STAGES = ("journal", "board", "notes", "refs", "publish")
PENDING = Path("restore-pending.json")
RESTORE_RECEIPT = Path("restores") / f"{RESTORE_OP}.json"
ACTIONS = '"create", "team_save", "start", "status", "dispatch"'
ARGS = {"project": PROJECT, "operation_id": "save-project"}
TOOLS = {"project_save", "project_export"}
GIT_ENV = {
    **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
}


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
        **{
            table: sql_rows(files, "board", f"SELECT * FROM {table} ORDER BY rowid")
            for table in (
                "projects",
                "managed_projects",
                "managed_workers",
                "grants",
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


def restore(client: RelayClient, content: str, operation: str = RESTORE_OP) -> dict[str, object]:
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
            assert call(mcp, "project_save", **ARGS)["project_id"] == PROJECT
            for action in sorted(TOOLS):
                assert mcp.tool_result(action, **{**ARGS, "project": "blocked"})["isError"] is True
            exported = call(mcp, "project_export", project=PROJECT, operation_id="publish-project")
            artifact = export_id(exported)
            assert "archive" not in exported
            assert read_archive(download(client, artifact))["version"] == 1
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
            assert not (catalog(mcp) & TOOLS)
            for name in sorted(TOOLS):
                denied = mcp.tool_result(name, **{**ARGS, "operation_id": f"denied-{name}"})
                assert denied["isError"] is True


def test_checkpoint_persists_each_saved_board_and_notes_view(managed_files: ManagedFiles) -> None:
    files = managed_files
    with OfflineRuntime(files).daemon(), files.client() as client:
        create_project(client)
        first_ticket = post(files)
        human(client, "notes_add", project=PROJECT, title="First", body="Before save")
        first = human(client, "save", **ARGS)
        second_ticket = post(files, grant=False)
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
        assert sql_rows(files, "board", "SELECT assignee, lease_until, attempt_id FROM tasks") == [
            (None, None, None),
            (None, None, None),
        ]
        assert sql_rows(files, "board", "SELECT * FROM managed_launch_jobs") == []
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
    _, content = export_source(managed_files)
    data = read_archive(content)
    assert data["version"] == 1
    git_state = wire_object(data["git"])
    assert git_state["head"] == source_state.head
    assert git_state["dirty"] is True
    assert git_state["untracked"] is True
    head_name = git(managed_files.repo, "symbolic-ref", "HEAD")
    assert {row["name"]: row["commit"] for row in rows(git_state, "refs")} == {
        head_name: source_state.head,
        "refs/heads/unavailable": source_state.missing_commit,
    }
    (session,) = rows(data, "sessions")
    assert (session["worker_id"], session["attempt_id"], session["native_session_id"]) == (
        source_state.worker,
        "fixture-attempt",
        NATIVE_ID,
    )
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
        "operator.key",
        "raw-worker.log",
        "fixture tracked content",
    ):
        assert secret not in raw


def crash_daemon(home: str, stage: str, when: str) -> int:
    """Subprocess entry point. Stop at the boundary so the parent can kill the daemon."""
    paths = paths_in(Path(home))

    def pause(_runtime: ManagedRuntime, name: str, boundary: str) -> None:
        if (name, boundary) == (stage, when):
            (paths.runtime_dir / "archive-paused").touch()
            os.kill(os.getpid(), signal.SIGSTOP)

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
    completed: int,
) -> None:
    state = board_and_notes_state(files)
    artifacts = archive_files(files)
    assert bool(state["managed_projects"]) == (completed >= 2)
    assert bool(state["managed_workers"]) == (completed >= 2)
    assert bool(state["grants"]) == (completed >= 2)
    assert bool(state["tasks"]) == (completed >= 2)
    assert bool(state["task_events"]) == (completed >= 2)
    assert bool(state["notes"]) == (completed >= 3)
    refs = git_refs(files.repo, "refs/mz-relay/")
    assert list(refs.values()) == ([snapshot.head] if completed >= 4 else [])
    assert (PENDING in artifacts) == (0 < completed < len(RESTORE_STAGES))
    assert (RESTORE_RECEIPT in artifacts) == (completed == len(RESTORE_STAGES))
    if PENDING in artifacts:
        pending = wire_object(json.loads(artifacts[PENDING]))
        assert pending["operation_id"] == RESTORE_OP
        assert pending["archive_sha256"] == sha256(base64.b64decode(content)).hexdigest()
        assert pending["next_stage"] == RESTORE_STAGES[completed]


@pytest.mark.parametrize("stage", RESTORE_STAGES)
@pytest.mark.parametrize("when", ["before", "after"])
def test_restore_recovers_each_durable_boundary(
    portable: tuple[Snapshot, str],
    destination: OfflineRuntime,
    stage: str,
    when: str,
) -> None:
    snapshot, content = portable
    files = destination.files
    marker = files.paths.runtime_dir / "archive-paused"
    completed = RESTORE_STAGES.index(stage) + (when == "after")
    with crashing_daemon(files, stage, when) as process, files.client() as client:
        attempt = InThread(lambda: restore(client, content))
        assert wait_until(lambda: marker.exists() or attempt.done(), PROC_WAIT_S)
        if attempt.done():
            pytest.fail(
                f"restore returned before the {stage}/{when} interruption: {attempt.result()}"
            )
        assert_archive_progress(files, snapshot, content, completed)
        process.kill()
        assert process.wait(PROC_WAIT_S) == -signal.SIGKILL
        with pytest.raises(DaemonUnavailable):
            attempt.result()
    assert not (files.paths.runtime_dir / "archive-keeper-called").exists()

    fresh = OfflineRuntime(files)
    with fresh.daemon(), files.client() as client:
        if completed == 0:
            assert rows(human(client, "list"), "projects") == []
            assert_archive_progress(files, snapshot, content, 0)
            receipt = restore(client, content)
        else:
            assert_archive_progress(files, snapshot, content, len(RESTORE_STAGES))
            assert_restored(client, snapshot)
            receipt = wire_object(
                wire_object(json.loads(archive_files(files)[RESTORE_RECEIPT]))["result"]
            )
        refs_before_retry = git_refs(files.repo, "refs/mz-relay/")
        assert restore(client, content) == receipt
        assert git_refs(files.repo, "refs/mz-relay/") == refs_before_retry
        assert list(refs_before_retry.values()) == [snapshot.head]
        assert_restored(client, snapshot)
    assert not fresh.keepers


@pytest.mark.parametrize(
    ("problem", "code"),
    [
        ("bad_format", "invalid_args"),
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
        elif problem in {"unknown_version", "unknown_resource", "revoked_principal", "invalid_ref"}:
            data = read_archive(content)
            if problem == "revoked_principal":
                create_project(client, "control")
                legacy(
                    client, "board", "set_access", project="control", agent="carol", access="read"
                )
                with files.client("mcp") as reader:
                    token = register(reader, files, "carol")
                    reader.call(
                        "ext_call",
                        {"token": token, "tool": "board_list", "args": {"project": "control"}},
                    )
                data["grants"] = [*rows(data, "grants"), {"agent": "carol", "access": "read"}]
                roster = files.paths.roster.read_text()
                assert "[agents.carol]" in roster
                files.paths.roster.write_text(
                    roster.partition("[agents.carol]")[0]
                    + "[extensions]\n"
                    + roster.partition("[extensions]\n")[2]
                )
                expected = ["control"]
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
