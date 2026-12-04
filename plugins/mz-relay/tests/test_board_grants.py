"""Opt-in Board grant management through managed control and the operator route."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator, Mapping

import pytest
from mz_relay.errors import RelayError
from mz_relay.ext.board import Board
from mz_relay.ext.board_admin import designate_worker
from mz_relay.ext.board_data import transaction
from mz_relay.ext.notes import Notes
from mz_relay.managed.compose import ManagedDeps, ManagedRuntime
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.records import ManagedRecords
from mz_relay.roster import Harness
from mz_relay.service import ConnState
from relay_rig import ServiceRig, running_daemon
from test_managed_control import (
    OPERATOR,
    ORCHESTRATOR,
    ManagedFiles,
    call,
    catalog,
    create,
    human,
    post,
    team,
    worker_specs,
)
from test_managed_control import managed_files as managed_files
from test_managed_identity import compose_service

TOOL = "project_set_access"
BOARD_PROJECT = "mozg-ai-relay"


@pytest.fixture
def board_only_grants(managed_files: ManagedFiles) -> Iterator[tuple[ServiceRig, ManagedRecords]]:
    files = managed_files
    files.edit_config('projects = ["team", "demo-*"]', f'projects = ["{BOARD_PROJECT}"]')
    files.edit_config('profiles = ["claude", "codex", "pi", "opencode"]', "profiles = []")
    files.edit_config('repositories = ["local"]', "repositories = []")
    files.edit_config(
        'actions = ["create", "team_save", "start", "status", "dispatch"]',
        'actions = ["set_access", "create", "status"]',
    )
    with ServiceRig(files.paths.config_dir, extensions=(Board(), Notes())) as rig:
        runtime = ManagedRuntime(
            ManagedDeps(rig.paths, rig.store, rig.roster, rig.extensions, rig.clock)
        )
        rig.service = compose_service(rig, runtime.identity, runtime.control)
        cli = rig.hello(client="cli")
        for slug in (BOARD_PROJECT, "outside"):
            rig.call(cli, "ext_human", ext="board", action="create_project", args={"name": slug})
        assert runtime.records.project(BOARD_PROJECT) is None
        yield rig, runtime.records


def set_grant(
    rig: ServiceRig, conn: ConnState, token: str, args: Mapping[str, object]
) -> dict[str, object]:
    return rig.call(
        conn,
        "managed_control",
        action="set_access",
        args=dict(args),
        token=token,
        orchestrator_credential=ORCHESTRATOR,
    )


def test_board_only_access_discovery_mutation_and_replay(
    board_only_grants: tuple[ServiceRig, ManagedRecords],
) -> None:
    rig, records = board_only_grants
    alice, token = rig.connect("alice")
    tools = rig.call(alice, "managed_discover", token=token, orchestrator_credential=ORCHESTRATOR)
    assert {tool["name"] for tool in tools["tools"]} == {TOOL}
    expected = {"project_id": BOARD_PROJECT, "revision": None}
    defaults = {"project": BOARD_PROJECT, "access": "read", "operation_id": "default-read"}
    explicit = {**defaults, "agent": "bob", "access": "write", "operation_id": "bob-write"}
    assert set_grant(rig, alice, token, defaults) == expected
    assert set_grant(rig, alice, token, explicit) == expected
    assert set_grant(rig, alice, token, explicit) == expected
    with pytest.raises(RelayError) as changed:
        set_grant(rig, alice, token, {**explicit, "access": "none"})
    assert changed.value.code == "conflict"

    assert rig.call(
        rig.hello(client="cli"),
        "ext_human",
        ext="board",
        action="set_access",
        args={"project": BOARD_PROJECT, "agent": "bob", "access": "inherit"},
    ) == {"text": f"bob on {BOARD_PROJECT}: inherit"}
    assert set_grant(rig, alice, token, explicit) == expected
    with records.connect() as db:
        assert [
            tuple(row)
            for row in db.execute("SELECT name, default_access FROM projects ORDER BY name")
        ] == [(BOARD_PROJECT, "read"), ("outside", "none")]
        assert db.execute("SELECT 1 FROM grants").fetchone() is None
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT actor, agent, access FROM board_access_changes ORDER BY id"
            )
        ] == [("alice", None, "read"), ("alice", "bob", "write"), ("user", "bob", "inherit")]


def test_board_only_access_rejects_unscoped_or_unbound_callers(
    board_only_grants: tuple[ServiceRig, ManagedRecords], managed_files: ManagedFiles
) -> None:
    rig, records = board_only_grants
    alice, token = rig.connect("alice")
    bob, bob_token = rig.connect("bob")
    args = {"project": BOARD_PROJECT, "access": "write", "operation_id": "grant-write"}
    for caller, proof_token, grant, code in (
        (alice, token, {**args, "project": "outside"}, "not_allowed"),
        (alice, token, {**args, "project": "missing-outside"}, "not_allowed"),
        (alice, token, {**args, "project": "outside", "agent": "stranger"}, "not_allowed"),
        (alice, token, {**args, "agent": "stranger"}, "not_found"),
        (alice, token, {**args, "agent": "mzr-outside"}, "not_found"),
        (bob, bob_token, args, "not_allowed"),
        (bob, bob_token, {**args, "agent": "stranger"}, "not_allowed"),
        (bob, token, args, "bad_token"),
    ):
        with pytest.raises(RelayError) as denied:
            set_grant(rig, caller, proof_token, grant)
        assert denied.value.code == code
    discovered = rig.call(
        bob, "managed_discover", token=bob_token, orchestrator_credential=ORCHESTRATOR
    )
    assert discovered["tools"] == []

    assert set_grant(rig, alice, token, args)["project_id"] == BOARD_PROJECT
    managed_files.edit_config('"set_access", ', "")
    with pytest.raises(RelayError) as revoked:
        set_grant(rig, alice, token, args)
    assert revoked.value.code == "not_allowed"
    with records.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM board_access_changes").fetchone()[0] == 1
        default = db.execute("SELECT default_access FROM projects WHERE name='outside'").fetchone()
        assert default[0] == "none"


def test_board_only_access_rolls_back_grant_and_audit_when_replay_persistence_fails(
    board_only_grants: tuple[ServiceRig, ManagedRecords],
) -> None:
    rig, records = board_only_grants
    alice, token = rig.connect("alice")
    args = {
        "project": BOARD_PROJECT,
        "agent": "bob",
        "access": "write",
        "operation_id": "retry-grant",
    }
    # Use the public path first so the regression catches a missing Board-only access path.
    assert set_grant(rig, alice, token, {**args, "agent": "carol", "operation_id": "baseline"})
    with records.connect() as db:
        db.execute(
            "CREATE TRIGGER fail_grant_replay BEFORE INSERT ON board_grant_mutations "
            "WHEN NEW.operation_id='retry-grant' "
            "BEGIN SELECT RAISE(ABORT, 'fixture replay failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="fixture replay failure"):
        set_grant(rig, alice, token, args)
    with records.connect() as db:
        assert db.execute("SELECT 1 FROM grants WHERE agent='bob'").fetchone() is None
        assert db.execute("SELECT 1 FROM board_access_changes WHERE agent='bob'").fetchone() is None
        assert (
            db.execute(
                "SELECT 1 FROM board_grant_mutations WHERE operation_id='retry-grant'"
            ).fetchone()
            is None
        )
        db.execute("DROP TRIGGER fail_grant_replay")
    committed = set_grant(rig, alice, token, args)
    assert set_grant(rig, alice, token, args) == committed
    with records.connect() as db:
        assert (
            db.execute("SELECT COUNT(*) FROM board_access_changes WHERE agent='bob'").fetchone()[0]
            == 1
        )


def test_board_only_access_shares_operation_ids_with_managed_grants(
    board_only_grants: tuple[ServiceRig, ManagedRecords], managed_files: ManagedFiles
) -> None:
    rig, records = board_only_grants
    managed_files.edit_config(
        f'projects = ["{BOARD_PROJECT}"]', f'projects = ["{BOARD_PROJECT}", "team"]'
    )
    managed_files.edit_config("repositories = []", 'repositories = ["local"]')
    alice, token = rig.connect("alice")
    grant = {"project": BOARD_PROJECT, "access": "read", "operation_id": "board-grant"}
    managed_grant = {**grant, "project": "team", "operation_id": "managed-grant"}
    project = {"slug": "team", "title": "Team", "repo_alias": "local"}
    credentials = {"token": token, "orchestrator_credential": ORCHESTRATOR}
    assert set_grant(rig, alice, token, grant)["project_id"] == BOARD_PROJECT
    with pytest.raises(RelayError) as reused_by_create:
        rig.call(
            alice,
            "managed_control",
            action="create",
            args={**project, "operation_id": grant["operation_id"]},
            **credentials,
        )
    assert reused_by_create.value.code == "not_allowed"
    assert records.project("team") is None
    assert rig.call(
        alice,
        "managed_control",
        action="create",
        args={**project, "operation_id": "create-team"},
        **credentials,
    ) == {"project_id": "team", "revision": 0}
    with pytest.raises(RelayError) as reused_by_managed:
        set_grant(rig, alice, token, {**managed_grant, "operation_id": grant["operation_id"]})
    assert reused_by_managed.value.code == "conflict"

    assert set_grant(rig, alice, token, managed_grant) == {"project_id": "team", "revision": 1}
    with pytest.raises(RelayError) as reused_by_board:
        set_grant(rig, alice, token, {**grant, "operation_id": managed_grant["operation_id"]})
    assert reused_by_board.value.code == "conflict"
    with records.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM board_access_changes").fetchone()[0] == 2


def test_grant_control_enforces_current_proof_and_project_scope(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    files.edit_config(f'local = "{files.repo}"', f'local = "{files.repo}"\nother = "{files.repo}"')
    roster = files.roster.replace('role = "builder"', 'role = "orchestrator"')
    with (
        running_daemon(files.paths, roster_text=roster),
        files.mcp(files.orchestrator(relay_env)) as alice,
        files.client() as cli,
        files.client("mcp") as worker,
        files.client("mcp") as stranger,
    ):
        assert TOOL not in catalog(alice)
        create(alice)
        token = worker.call(
            "register",
            {"name": "bob", "harness": "opencode", "pid": os.getpid(), "cwd": str(files.repo)},
        )["token"]
        args = {"project": "team", "access": "read", "operation_id": "default-read"}
        raw = {"action": "set_access", "args": args, "token": token}
        alice_token = worker.call(
            "register",
            {"name": "alice", "harness": "opencode", "pid": os.getpid(), "cwd": str(files.repo)},
        )["token"]
        alice_raw = {**raw, "token": alice_token}
        with pytest.raises(RelayError) as no_action:
            worker.call("managed_control", {**alice_raw, "orchestrator_credential": ORCHESTRATOR})
        assert no_action.value.code == "not_allowed"
        for slug, alias in (("outside", "local"), ("demo-other", "other")):
            human(
                cli,
                "create",
                slug=slug,
                title=slug,
                repo_alias=alias,
                operation_id=f"create-{slug}",
            )
        human(
            cli,
            "team_save",
            project="outside",
            expected_revision=0,
            operation_id="outside-team",
            workers=worker_specs((Harness.OPENCODE,)),
        )
        board = ManagedRecords(files.paths.state_dir / "ext" / "board.db")
        (foreign_worker,) = board.team("outside")
        files.edit_config('"dispatch"]', '"dispatch", "set_access"]')
        assert TOOL in catalog(alice)
        with pytest.raises(RelayError) as wrong_principal:
            worker.call("managed_control", {**raw, "orchestrator_credential": ORCHESTRATOR})
        assert wrong_principal.value.code == "not_allowed"
        for denied in (
            {**args, "project": "outside"},
            {**args, "project": "demo-other"},
            {**args, "agent": foreign_worker.worker_id},
            {**args, "access": "inherit"},
            {**args, "access": "manage"},
            {**args, "principal": "bob"},
        ):
            assert alice.tool_result(TOOL, **denied)["isError"]
        with pytest.raises(RelayError, match="registered static MCP connection"):
            stranger.call("managed_control", {**raw, "orchestrator_credential": ORCHESTRATOR})
        with pytest.raises(RelayError) as wrong_proof:
            worker.call("managed_control", {**alice_raw, "orchestrator_credential": OPERATOR})
        assert wrong_proof.value.code == "not_allowed"
        assert call(alice, TOOL, **args)["revision"] == 1
        files.edit_config(', "set_access"', "")
        assert TOOL not in catalog(alice)
        with pytest.raises(RelayError) as revoked:
            worker.call("managed_control", {**alice_raw, "orchestrator_credential": ORCHESTRATOR})
        assert revoked.value.code == "not_allowed"
        with board.connect() as db:
            assert [
                tuple(row)
                for row in db.execute("SELECT name, default_access FROM projects ORDER BY name")
            ] == [("demo-other", "none"), ("outside", "none"), ("team", "read")]
            assert tuple(
                db.execute("SELECT actor, agent, access FROM board_access_changes").fetchone()
            ) == ("alice", None, "read")


def test_grant_changes_are_attributed_and_retire_claims(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    board = ManagedRecords(files.paths.state_dir / "ext" / "board.db")
    with (
        running_daemon(files.paths, roster_text=files.roster),
        files.mcp(files.orchestrator(relay_env)) as alice,
        files.client() as cli,
    ):
        assert TOOL not in catalog(alice)
        create(alice)
        team(alice)
        files.edit_config('"dispatch"]', '"dispatch", "set_access"]')
        assert TOOL in catalog(alice)
        assert (
            call(
                alice,
                TOOL,
                project="team",
                agent="alice",
                access="write",
                operation_id="grant-static",
            )["revision"]
            == 2
        )
        claimed = post(files, grant=False)
        designated = post(files, grant=False)
        (worker,) = board.team("team")
        ref = AttemptRef.fresh(worker.worker_id)
        with board.connect() as db, transaction(db):
            db.execute(
                "INSERT INTO managed_attempts(attempt_id, worker_id, revision, process_state)"
                " VALUES (?, ?, 1, 'running')",
                (ref.attempt_id, ref.worker_id),
            )
            db.execute(
                "UPDATE tasks SET state='in_progress', assignee=?, attempt_id=? WHERE id=?",
                (worker.worker_id, ref.attempt_id, claimed),
            )
            designate_worker(db, "team", designated, worker.worker_id)
        grant = {"project": "team", "agent": worker.worker_id, "access": "read"}
        operator_request = {"ext": "board", "action": "set_access", "args": grant}
        with pytest.raises(RelayError, match="operator"):
            cli.call("ext_human", operator_request)
        profiles = 'profiles = ["claude", "codex", "pi", "opencode"]'
        limited = 'profiles = ["claude", "codex", "pi"]'
        files.edit_config(profiles, limited)
        assert alice.tool_result(TOOL, **grant, operation_id="revoke-grant")["isError"]
        assert alice.tool_result(
            TOOL, project="team", access="read", operation_id="revoke-default"
        )["isError"]
        files.edit_config(limited, profiles)
        revocation = call(alice, TOOL, **grant, operation_id="revoke-grant")
        assert revocation["revision"] == 3
        assert call(alice, TOOL, **grant, operation_id="revoke-grant") == revocation
        with pytest.raises(RelayError, match="revision") as stale_team:
            human(
                cli,
                "team_save",
                project="team",
                expected_revision=2,
                operation_id="stale-team-save",
                workers=worker_specs((Harness.OPENCODE,)),
            )
        assert stale_team.value.code == "conflict"
        assert alice.tool_result(TOOL, **{**grant, "access": "write"}, operation_id="revoke-grant")[
            "isError"
        ]
        cli.call(
            "ext_human",
            {
                **operator_request,
                "operator_credential": OPERATOR,
                "args": {**grant, "access": "write"},
            },
        )
        assert (
            call(alice, TOOL, **{**grant, "access": "inherit"}, operation_id="inherit-grant")[
                "revision"
            ]
            == 5
        )

    with board.connect() as db:
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT state, attempt_id, designated_worker FROM tasks ORDER BY n"
            )
        ] == [("open", None, None), ("open", None, None)]
        assert tuple(
            db.execute(
                "SELECT actor, kind FROM task_events WHERE task=? AND kind='claim_revoked'",
                (claimed,),
            ).fetchone()
        ) == ("alice", "claim_revoked")
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT actor, agent, access FROM board_access_changes "
                "WHERE project='team' ORDER BY id"
            )
        ] == [
            ("alice", "alice", "write"),
            ("alice", worker.worker_id, "read"),
            ("user", worker.worker_id, "write"),
            ("alice", worker.worker_id, "inherit"),
        ]
        assert (
            db.execute(
                "SELECT 1 FROM grants WHERE project='team' AND agent=?", (worker.worker_id,)
            ).fetchone()
            is None
        )
