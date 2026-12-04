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
    TICKET,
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


def operator_grant(rig: ServiceRig, project: str, access: str, *, agent: str | None = None) -> None:
    rig.call(
        rig.hello(client="cli"),
        "ext_human",
        ext="board",
        action="set_access",
        args={"project": project, "agent": agent, "access": access},
    )


def post_board_ticket(rig: ServiceRig, connection: ConnState, token: str, project: str) -> str:
    task_id = rig.call(
        connection,
        "ext_call",
        token=token,
        tool="board_post",
        args={"project": project, **TICKET},
    )["id"]
    assert isinstance(task_id, str)
    return task_id


def claim_board_ticket(rig: ServiceRig, connection: ConnState, token: str, task_id: str) -> None:
    assert (
        rig.call(connection, "ext_call", token=token, tool="board_claim", args={"id": task_id})[
            "id"
        ]
        == task_id
    )


def task_state(records: ManagedRecords, task_id: str) -> tuple[object, ...]:
    with records.connect() as db:
        result = db.execute(
            "SELECT state, assignee, attempt_id, lease_until, designated_worker, version "
            "FROM tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        assert result is not None
        return tuple(result)


@pytest.mark.parametrize("via_operator", [False, True], ids=["delegated", "operator"])
def test_board_only_default_demotion_retires_only_inherited_claims_and_designations(
    board_only_grants: tuple[ServiceRig, ManagedRecords], via_operator: bool
) -> None:
    rig, records = board_only_grants
    alice, alice_token = rig.connect("alice")
    bob, bob_token = rig.connect("bob")
    carol, carol_token = rig.connect("carol")
    for project in (BOARD_PROJECT, "outside"):
        operator_grant(rig, project, "write")
    operator_grant(rig, BOARD_PROJECT, "write", agent="carol")
    inherited = post_board_ticket(rig, alice, alice_token, BOARD_PROJECT)
    explicit = post_board_ticket(rig, alice, alice_token, BOARD_PROJECT)
    outside = post_board_ticket(rig, alice, alice_token, "outside")
    designated = post_board_ticket(rig, alice, alice_token, BOARD_PROJECT)
    retained_designation = post_board_ticket(rig, alice, alice_token, BOARD_PROJECT)
    claim_board_ticket(rig, bob, bob_token, inherited)
    claim_board_ticket(rig, carol, carol_token, explicit)
    claim_board_ticket(rig, bob, bob_token, outside)
    with records.connect() as db:
        db.executemany(
            "UPDATE tasks SET designated_worker=? WHERE id=?",
            [("bob", designated), ("carol", retained_designation)],
        )
    unaffected = {
        task: task_state(records, task) for task in (explicit, outside, retained_designation)
    }
    claimed = task_state(records, inherited)
    assert claimed[:3] == ("in_progress", "bob", None)
    assert claimed[3] is not None
    if via_operator:
        operator_grant(rig, BOARD_PROJECT, "read")
    else:
        set_grant(
            rig,
            alice,
            alice_token,
            {"project": BOARD_PROJECT, "access": "read", "operation_id": "demote-default"},
        )

    assert task_state(records, inherited)[:5] == ("open", None, None, None, None)
    assert task_state(records, designated)[:5] == ("open", None, None, None, None)
    assert {task: task_state(records, task) for task in unaffected} == unaffected
    with records.connect() as db:
        assert [
            tuple(row)
            for row in db.execute("SELECT task, actor FROM task_events WHERE kind='claim_revoked'")
        ] == [(inherited, "user" if via_operator else "alice")]
        assert tuple(
            db.execute(
                "SELECT actor, agent, access FROM board_access_changes "
                "WHERE project=? ORDER BY id DESC LIMIT 1",
                (BOARD_PROJECT,),
            ).fetchone()
        ) == ("user" if via_operator else "alice", None, "read")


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


def test_board_only_explicit_revocation_and_replay_are_atomic_with_the_lease(
    board_only_grants: tuple[ServiceRig, ManagedRecords],
) -> None:
    rig, records = board_only_grants
    alice, token = rig.connect("alice")
    bob, bob_token = rig.connect("bob")
    operator_grant(rig, BOARD_PROJECT, "write", agent="alice")
    operator_grant(rig, BOARD_PROJECT, "write", agent="bob")
    operator_grant(rig, "outside", "write")
    affected = post_board_ticket(rig, alice, token, BOARD_PROJECT)
    designated = post_board_ticket(rig, alice, token, BOARD_PROJECT)
    outside = post_board_ticket(rig, alice, token, "outside")
    claim_board_ticket(rig, bob, bob_token, affected)
    claim_board_ticket(rig, bob, bob_token, outside)
    before = task_state(records, affected)
    other_lease = task_state(records, outside)
    assert before[:3] == ("in_progress", "bob", None)
    assert before[3] is not None
    args = {
        "project": BOARD_PROJECT,
        "agent": "bob",
        "access": "read",
        "operation_id": "retry-grant",
    }
    with records.connect() as db:
        db.execute("UPDATE tasks SET designated_worker='bob' WHERE id=?", (designated,))
        db.execute(
            "CREATE TRIGGER fail_grant_replay BEFORE INSERT ON board_grant_mutations "
            "WHEN NEW.operation_id='retry-grant' "
            "BEGIN SELECT RAISE(ABORT, 'fixture replay failure'); END"
        )
    old_designation = task_state(records, designated)
    assert old_designation[4] == "bob"
    with pytest.raises(sqlite3.IntegrityError, match="fixture replay failure"):
        set_grant(rig, alice, token, args)
    assert task_state(records, affected) == before
    assert task_state(records, designated) == old_designation
    assert task_state(records, outside) == other_lease
    with records.connect() as db:
        assert (
            db.execute(
                "SELECT access FROM grants WHERE project=? AND agent='bob'", (BOARD_PROJECT,)
            ).fetchone()[0]
            == "write"
        )
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT actor, access FROM board_access_changes WHERE project=? AND agent='bob'",
                (BOARD_PROJECT,),
            )
        ] == [("user", "write")]
        assert (
            db.execute(
                "SELECT 1 FROM task_events WHERE task=? AND kind='claim_revoked'", (affected,)
            ).fetchone()
            is None
        )
        assert (
            db.execute(
                "SELECT 1 FROM board_grant_mutations WHERE operation_id='retry-grant'"
            ).fetchone()
            is None
        )
        db.execute("DROP TRIGGER fail_grant_replay")

    committed = set_grant(rig, alice, token, args)
    assert task_state(records, affected)[:5] == ("open", None, None, None, None)
    assert task_state(records, designated)[:5] == ("open", None, None, None, None)
    assert task_state(records, outside) == other_lease
    operator_grant(rig, BOARD_PROJECT, "write", agent="bob")
    claim_board_ticket(rig, bob, bob_token, affected)
    fresh = task_state(records, affected)
    assert fresh[:3] == ("in_progress", "bob", None)
    assert set_grant(rig, alice, token, args) == committed
    with pytest.raises(RelayError) as changed:
        set_grant(rig, alice, token, {**args, "access": "none"})
    assert changed.value.code == "conflict"
    assert task_state(records, affected) == fresh
    assert task_state(records, outside) == other_lease
    with records.connect() as db:
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT actor, access FROM board_access_changes "
                "WHERE project=? AND agent='bob' ORDER BY id",
                (BOARD_PROJECT,),
            )
        ] == [("user", "write"), ("alice", "read"), ("user", "write")]
        assert [
            row["actor"]
            for row in db.execute(
                "SELECT actor FROM task_events WHERE task=? AND kind='claim_revoked'", (affected,)
            )
        ] == ["alice"]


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
