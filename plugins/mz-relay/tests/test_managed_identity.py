"""Managed registration, presence and readiness through the service wire."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from mz_relay import __version__
from mz_relay.errors import RelayError, RosterError
from mz_relay.ext.board import Board
from mz_relay.identity import ManagedIdentity
from mz_relay.managed.config import HarnessProfile, load_managed_config
from mz_relay.managed.contracts import AttemptRef, GrantSet, ProjectSpec, WorkerSpec
from mz_relay.managed.records import ManagedRecords, MutationScope, migrate_managed
from mz_relay.roster import Harness, parse_roster
from mz_relay.service import ConnState, ManagedControl, RelayService, ServiceDeps
from mz_relay.store import Store
from relay_rig import ServiceRig, pull_roster

PROOF = "fixture-managed-credential"
WORKER = WorkerSpec("build", Harness.OPENCODE, "test", "builder", GrantSet())
SCOPE = MutationScope("alice", lambda _: True)


def compose_service(
    rig: ServiceRig, identity: ManagedIdentity, control: ManagedControl | None = None
) -> RelayService:
    return RelayService(
        ServiceDeps(
            rig.store,
            rig.roster,
            rig.clock,
            {Harness.OPENCODE: rig.adapter},
            rig.paths,
            rig.changed,
            __version__,
            rig.extensions,
            managed=identity,
            managed_control=control,
        )
    )


@pytest.fixture
def managed_rig(relay_home: Path) -> Iterator[tuple[ServiceRig, ManagedIdentity]]:
    with ServiceRig(relay_home, extensions=(Board(),)) as rig:
        records = ManagedRecords(rig.paths.state_dir / "ext" / "board.db")
        with records.connect() as db:
            migrate_managed(db)
        config = rig.paths.config_dir / "managed.toml"
        config.write_text(f"""
executable_roots = ["{rig.home}"]
[profiles.test]
harness = "opencode"
executable = "{rig.home / "runner"}"
account = "fixture"
model = "fixture"
label = "personal"
zone = "personal"
tools = "full"
scope = "workspace"
""")
        config.chmod(0o600)
        identity = ManagedIdentity(records, lambda: load_managed_config(rig.paths))
        rig.service = compose_service(rig, identity)
        yield rig, identity


def set_test_profile(identity: ManagedIdentity, profile: HarnessProfile) -> None:
    config = identity.config()
    assert config is not None
    updated = replace(config, profiles={**config.profiles, profile.id: profile})
    identity.config = lambda: updated


def add_worker(identity: ManagedIdentity, project: str, *, zone: str = "personal") -> str:
    identity.records.create_project(
        ProjectSpec(project, project, "repo", zone),
        scope=SCOPE,
        operation_id=f"create-{project}",
        workers=(WORKER,),
    )
    return identity.records.team(project)[0].worker_id


def launch(
    identity: ManagedIdentity,
    worker: str,
    path: Path,
    *,
    proof: str = PROOF,
    zone: str = "personal",
) -> AttemptRef:
    attempt = AttemptRef.fresh(worker)
    with identity.records.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE managed_attempts SET is_current=0, process_state='exited' WHERE worker_id=?",
            (worker,),
        )
        db.execute(
            "INSERT INTO managed_attempts"
            "(attempt_id, worker_id, revision, process_state, workspace_path) "
            "VALUES (?, ?, 0, 'running', ?)",
            (attempt.attempt_id, worker, str(path)),
        )
        db.commit()
    identity.set_credential(attempt, proof, zone=zone)
    return attempt


def register(rig: ServiceRig, conn: ConnState, attempt: AttemptRef, **overrides: object) -> str:
    args: dict[str, object] = {
        "managed_attempt": attempt.attempt_id,
        "managed_credential": PROOF,
        **overrides,
    }
    token = rig.register(conn, attempt.worker_id, **args)["token"]
    assert isinstance(token, str)
    return token


def test_reserved_static_names_are_rejected(tmp_path: Path) -> None:
    source = pull_roster(tmp_path).replace("agents.alice", "agents.mzr-fake")
    with pytest.raises(RosterError, match="reserved"):
        parse_roster(source, pw_home=tmp_path)


def test_explicit_identity_and_registration_proof(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    first = add_worker(identity, "first")
    second = add_worker(identity, "second")
    assert first != second
    assert {first, second} <= rig.service.effective_roster().agents.keys()
    attempt = launch(identity, first, rig.home)
    second_attempt = launch(identity, second, rig.home, proof="other-managed-credential")
    conn = rig.hello()

    for kwargs in (
        {"managed_credential": "wrong-proof"},
        {"managed_credential": None},
        {"managed_attempt": second_attempt.attempt_id},
        {"harness": "pi"},
        {"cwd": str(rig.home / "elsewhere")},
        {"delivery": {"socket": "sidecar"}},
    ):
        with pytest.raises(RelayError, match="managed"):
            register(rig, conn, attempt, **kwargs)
    with pytest.raises(RelayError, match="credential"):
        register(rig, conn, second_attempt)
    with pytest.raises(RelayError, match="managed"):
        register(rig, rig.hello(client="cli"), attempt)
    assert rig.register(conn, None, cwd=str(rig.home / "alice"))["agent"]["name"] == "alice"
    assert register(rig, conn, attempt)


def test_current_presence_and_ready_are_connection_and_attempt_scoped(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    worker = add_worker(identity, "first")
    attempt = launch(identity, worker, rig.home)
    mcp, native = rig.hello(), rig.hello(client="opencode")
    token = register(rig, mcp, attempt)
    native_token = register(rig, native, attempt, delivery={"socket": "native"})

    with pytest.raises(RelayError, match="probe"):
        rig.call(mcp, "mcp_ready", token=token)
    rig.call(mcp, "peers", token=token)
    with pytest.raises(RelayError, match="MCP connection"):
        rig.call(rig.hello(), "mcp_ready", token=token)
    with pytest.raises(RelayError, match="MCP connection"):
        rig.call(native, "mcp_ready", token=native_token)
    ready = rig.call(mcp, "mcp_ready", token=token)
    assert ready["ready"] is True
    assert worker in rig.store.ready_names({worker: attempt.attempt_id})

    rig.service.connection_closed(mcp)
    assert worker in rig.store.online_names({worker: attempt.attempt_id})
    assert worker not in rig.store.ready_names({worker: attempt.attempt_id})

    fresh = launch(identity, worker, rig.home)
    assert worker not in rig.store.online_names({worker: fresh.attempt_id})
    with pytest.raises(RelayError, match="attempt"):
        rig.call(native, "inbox", token=native_token)
    with pytest.raises(RelayError, match="attempt"):
        register(rig, rig.hello(), attempt)
    reconnect = rig.hello()
    assert register(rig, reconnect, fresh)
    since = rig.call(reconnect, "watch")["last_seq"]
    rig.service.connection_closed(reconnect)
    changes = rig.call(rig.hello(), "watch", since=since)["events"]
    assert [(event["agent"], event["online"]) for event in changes] == [(worker, False)]
    since = changes[-1]["seq"]
    rig.service.connection_closed(native)
    assert rig.call(rig.hello(), "watch", since=since)["events"] == []


def test_restart_requires_a_fresh_mcp_probe_and_fences_old_tool_tokens(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    worker = add_worker(identity, "first")
    add_worker(identity, "second")
    attempt = launch(identity, worker, rig.home)
    mcp = rig.hello()
    token = register(rig, mcp, attempt)
    listed = rig.call(mcp, "ext_call", token=token, tool="board_list", args={})
    assert "first" in str(listed)
    assert "second" not in str(listed)
    rig.call(mcp, "peers", token=token)
    rig.call(mcp, "mcp_ready", token=token)

    rig.store.close()
    rig.store = Store(rig.paths.db)
    rig.store.mark_all_offline()
    rig.service = compose_service(rig, ManagedIdentity(identity.records, identity.config))
    assert worker not in rig.store.ready_names({worker: attempt.attempt_id})
    with pytest.raises(RelayError, match="attempt"):
        rig.call(rig.hello(), "ext_call", token=token, tool="board_list", args={})
    mcp = rig.hello()
    fresh_token = register(rig, mcp, attempt)
    assert fresh_token != token
    with pytest.raises(RelayError, match="probe"):
        rig.call(mcp, "mcp_ready", token=fresh_token)
    rig.call(mcp, "peers", token=fresh_token)
    assert rig.call(mcp, "mcp_ready", token=fresh_token) == {"ready": True}
