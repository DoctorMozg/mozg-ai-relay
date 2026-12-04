"""Inbound policy at the service's peer, operator and dispatch boundaries."""

from dataclasses import replace
from pathlib import Path

import pytest
from mz_relay.cli import EXIT_OK, Terminal, main
from mz_relay.envelope import Status
from mz_relay.errors import PolicyViolation, RelayError, RosterError
from mz_relay.identity import ManagedIdentity
from mz_relay.ids import new_id
from mz_relay.managed.config import load_managed_config
from mz_relay.roster import Harness, parse_roster
from mz_relay.service import ProjectDispatch
from mz_relay.store import StatusChange
from relay_rig import ServiceRig, notified_within, pull_roster, running_daemon
from test_managed_control import ManagedFiles, catalog, post, rows
from test_managed_control import managed_files as managed_files
from test_managed_daemon import (
    OfflineRuntime,
    boot_team,
    dispatch,
    logical_dispatches,
    ticket_designation,
)
from test_managed_daemon import runtime as runtime
from test_managed_identity import SCOPE, WORKER, add_worker, launch, register
from test_managed_identity import managed_rig as managed_rig
from test_managed_routing import configure_dispatch


def test_static_allowlist_requires_the_named_capability(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, _ = managed_rig
    configure_dispatch(rig)
    roster = (
        pull_roster(rig.home)
        .replace('role = "auditor"', 'role = "planner"')
        .replace('may_send_to = ["alice"]', 'may_send_to = ["alice", "bob"]')
    )
    rig.write_roster(roster + '\n[inbound]\nbob = ["alice"]\n')
    alice_conn, alice = rig.connect("alice")
    carol_conn, carol = rig.connect("carol")
    proof = "alice-fixture-proof"
    msg_id = new_id()

    with notified_within(rig.changed, 0.1) as woke:
        with pytest.raises(PolicyViolation, match="inbound"):
            rig.send(carol_conn, carol, "bob", orchestrator_credential=proof)
        with pytest.raises(RelayError, match="capability"):
            rig.send(alice_conn, alice, "bob", id=msg_id)
        with pytest.raises(RelayError, match="registered static MCP"):
            rig.send(rig.hello(), alice, "bob", orchestrator_credential=proof)
    assert not woke.is_set()
    assert sum(rig.store.counts().values()) == 0

    assert (
        rig.send(alice_conn, alice, "bob", id=msg_id, orchestrator_credential=proof)["status"]
        == "queued"
    )
    bob_conn, bob = rig.connect("bob")
    assert rig.store.update(
        "alice", msg_id, StatusChange(Status.DELIVERED), rig.clock.now(), expected=Status.QUEUED
    )
    reply = rig.send(bob_conn, bob, "alice", kind="reply", in_reply_to=msg_id)
    row = rig.store.get("bob", reply["id"])
    assert row is not None
    assert row.envelope.context_id == msg_id

    with pytest.raises(PolicyViolation, match="inbound"):
        rig.send(alice_conn, alice, "carol", id=msg_id)
    without_edge = roster.replace("[agents.alice]", "[agents.alice]\nmay_send_to = []")
    rig.write_roster(without_edge + '\n[inbound]\nbob = ["alice"]\n')
    for request_id in (msg_id, new_id()):
        with pytest.raises(PolicyViolation, match="may not send"):
            rig.send(alice_conn, alice, "bob", id=request_id, orchestrator_credential=proof)
    (rig.paths.config_dir / "alice.key").unlink()
    with pytest.raises(RelayError, match="capability"):
        rig.send(alice_conn, alice, "bob", id=msg_id, orchestrator_credential=proof)


def test_managed_caller_is_bound_to_the_current_attempt(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    configure_dispatch(rig)
    worker = add_worker(identity, "first")
    identity.records.save_team(
        "first",
        (replace(WORKER, grants=replace(WORKER.grants, send_peers=frozenset({"bob"}))),),
        expected_revision=0,
        scope=SCOPE,
        operation_id="grant-bob",
    )
    identity.config = lambda: load_managed_config(rig.paths)
    rig.write_roster(pull_roster(rig.home) + f'\n[inbound]\nbob = ["{worker}"]\n')
    conn = rig.hello()
    token = register(rig, conn, launch(identity, worker, rig.home))
    assert rig.send(conn, token, "bob")["status"] == "queued"
    rig.write_roster(pull_roster(rig.home) + "\n[inbound]\nbob = []\n")
    with pytest.raises(PolicyViolation, match="inbound"):
        rig.send(conn, token, "bob")
    rig.write_roster(pull_roster(rig.home) + f'\n[inbound]\nbob = ["{worker}"]\n')
    launch(identity, worker, rig.home)
    with pytest.raises(RelayError, match="no longer active"):
        rig.send(conn, token, "bob")


def test_operator_proof_is_required_for_restricted_user_send(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, _ = managed_rig
    key = rig.paths.config_dir / "operator.key"
    key.write_text("fixture-operator\n")
    key.chmod(0o600)
    config = key.with_name("managed.toml")
    config.write_text('operator_capability = "operator.key"\n')
    config.chmod(0o600)
    rig.write_roster(pull_roster(rig.home) + "\n[inbound]\nbob = []\n")
    cli = rig.hello(client="cli")
    msg = {"to": "bob", "id": new_id(), "body": "hello", "kind": "request"}
    with pytest.raises(RelayError, match="operator capability"):
        rig.call(cli, "send_as_user", **msg)
    assert rig.store.get("user", msg["id"]) is None
    assert (
        rig.call(cli, "send_as_user", **msg, operator_credential="fixture-operator")["status"]
        == "queued"
    )


def test_project_outbox_drain_obeys_the_current_allowlist(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    configure_dispatch(rig)
    identity.config = lambda: load_managed_config(rig.paths)
    worker = add_worker(identity, "first")
    dispatch = ProjectDispatch("alice", "first", worker, new_id(), "ticket")
    rig.write_roster(pull_roster(rig.home) + f"\n[inbound]\n{worker} = []\n")
    with pytest.raises(PolicyViolation, match="inbound"):
        rig.service.dispatch_to_worker(dispatch)
    assert rig.store.get("alice", dispatch.message_id) is None
    rig.write_roster(pull_roster(rig.home) + f'\n[inbound]\n{worker} = ["alice"]\n')
    assert rig.service.dispatch_to_worker(dispatch)["status"] == "queued"


@pytest.mark.parametrize(
    "rule", ['bob = "alice"', 'bob = ["planner"]', 'user = ["alice"]', 'bob = ["alice", "alice"]']
)
def test_inbound_config_rejects_invalid_bindings(tmp_path: Path, rule: str) -> None:
    with pytest.raises(RosterError, match="inbound"):
        parse_roster(pull_roster(tmp_path) + f"\n[inbound]\n{rule}\n", pw_home=tmp_path)


def test_mcp_send_and_terminal_operator_paths(
    managed_files: ManagedFiles, agent_free_env: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    files = managed_files
    roster = files.roster.replace('label = "personal"', 'label = "corporate"', 1)
    roster += '\n[inbound]\nbob = ["alice"]\n'
    with running_daemon(files.paths, roster_text=roster):
        with files.mcp(agent_free_env) as claimed:
            assert claimed.tool_result("send", to="bob", body="work")["isError"]
        with files.mcp(files.orchestrator(agent_free_env)) as alice:
            sent = alice.tool_result("send", to="bob", body="work")
            assert not sent.get("isError"), sent
        with files.client() as operator:
            (held,) = rows(operator.call("held", {}), "messages")
        msg_id = held["id"]
        assert isinstance(msg_id, str)
        terminal = Terminal(env=agent_free_env, isatty=lambda: True, ask=lambda _: "yes")
        assert main(["approve", msg_id], terminal=terminal) != EXIT_OK
        assert main(["approve", "--operator", msg_id], terminal=terminal) == EXIT_OK
        assert main(["send", "--operator", "bob", "operator request"], terminal=terminal) == EXIT_OK
        assert "bob" in capsys.readouterr().out


def test_denied_dispatch_leaves_no_designation_or_outbox_row(
    runtime: OfflineRuntime, relay_env: dict[str, str]
) -> None:
    files = runtime.files
    with runtime.daemon(), files.mcp(files.orchestrator(relay_env)) as mcp:
        boot_team(runtime, relay_env, (Harness.OPENCODE,))
        assert "project_dispatch" in catalog(mcp)
        (ref,) = runtime.keepers
        ticket = post(files)
        before = ticket_designation(files, ticket)
        path = files.paths.roster
        update = path.with_suffix(".new")
        update.write_text(files.roster + f"\n[inbound]\n{ref.worker_id} = []\n")
        update.replace(path)
        args = {
            "project": "team",
            "worker_id": ref.worker_id,
            "ticket_id": ticket,
            "operation_id": f"send-{ticket}",
        }
        assert mcp.tool_result("project_dispatch", **args)["isError"]
        assert ticket_designation(files, ticket) == before
        assert logical_dispatches(files) == []
        update.write_text(files.roster + f'\n[inbound]\n{ref.worker_id} = ["alice"]\n')
        update.replace(path)
        # The same operation ID can queue once the allowlist permits it.
        assert dispatch(mcp, ref.worker_id, ticket)["message_id"]
