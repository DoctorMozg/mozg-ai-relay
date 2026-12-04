"""Opt-in Board grant management through managed control and the operator route."""

from __future__ import annotations

import os

import pytest
from mz_relay.errors import RelayError
from mz_relay.ext.board_admin import designate_worker
from mz_relay.ext.board_data import transaction
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.records import ManagedRecords
from mz_relay.roster import Harness
from relay_rig import running_daemon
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

TOOL = "project_set_access"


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
