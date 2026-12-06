"""Exercise the Pi RPC boundary and relay MCP readiness on the same daemon socket."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from threading import Condition
from unittest.mock import Mock

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import pytest
from mz_relay import __version__
from mz_relay.adapters.socket_adapter import SocketAdapter
from mz_relay.identity import ManagedIdentity
from mz_relay.managed import pi_driver
from mz_relay.managed.config import HarnessProfile, ProfileScope
from mz_relay.managed.contracts import AttemptRef, GrantSet, ProjectSpec, SkillMode, WorkerSpec
from mz_relay.managed.driver import (
    DeliveryAcceptance,
    DeliveryRequest,
    ExecutableIdentity,
    LaunchRequest,
    NativeSession,
    ProbeRequest,
    ProbeState,
)
from mz_relay.managed.keeper import _Keeper
from mz_relay.managed.keeper_client import KeeperClient, KeeperPhase, KeeperStatus
from mz_relay.managed.pi_driver import PiDriver, _PiRpc
from mz_relay.managed.resources import ResolvedResources, ResolvedSkill
from mz_relay.managed.workspace import PreparedWorkspace
from mz_relay.presence import MANAGED_AUTH_FILE, ORCHESTRATOR_AUTH_FILE, AttemptAuth
from mz_relay.roster import Harness, Label, ToolMode
from mz_relay.service import RelayService, ServiceDeps
from relay_rig import FakeClock, ServiceRig, wait_until
from test_managed_identity import PROOF, SCOPE, compose_service, launch, set_test_profile
from test_managed_identity import managed_rig as managed_rig
from test_managed_mcp import auth_file, service_wire

BOOTSTRAP_TOOL = "mcp__relay__peers"
SESSION = "00000000-0000-4000-8000-000000000001"


def fake_pi() -> None:
    args = sys.argv[1:]
    if "--help" in args:
        print("--agent-dir --mode --no-approve --no-extensions --extension --skill")
        return

    def send(record: dict[str, object]) -> None:
        print(json.dumps(record), flush=True)

    config = Path(args[args.index("--agent-dir") + 1])
    server = json.loads((config / "mcp.json").read_text())["mcpServers"]["relay"]
    mcp: subprocess.Popen[str] | None = None

    def rpc(method: str, params: dict[str, object], rid: int | None) -> object:
        assert mcp is not None
        assert mcp.stdin is not None
        assert mcp.stdout is not None
        frame = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
            **({"id": rid} if rid else {}),
        }
        mcp.stdin.write(json.dumps(frame) + "\n")
        mcp.stdin.flush()
        with Path("wire").open("a") as log:
            log.write(method + "\n")
        if rid is None:
            return None
        reply = json.loads(mcp.stdout.readline())
        assert reply["id"] == rid
        return reply["result"]

    def connect() -> None:
        nonlocal mcp
        if mcp is not None:
            mcp.terminate()
            mcp.wait(timeout=3)
        mcp = subprocess.Popen(
            [server["command"], *server["args"]],
            env={**os.environ, **server["env"]},
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        init = rpc("initialize", {"protocolVersion": "2025-06-18"}, 1)
        assert isinstance(init, dict)
        assert init["protocolVersion"] == "2025-06-18"
        rpc("notifications/initialized", {}, None)
        listed = rpc("tools/list", {}, 2)
        assert isinstance(listed, dict)
        assert "peers" in {tool["name"] for tool in listed["tools"]}

    Path("argv.json").write_text(json.dumps(args))
    Path("env.json").write_text(json.dumps(sorted(os.environ)))
    try:
        connect()
        for line in sys.stdin:
            request = json.loads(line)
            kind = request["type"]
            data: dict[str, object] = {}
            message = request.get("message", "")
            accepted = True
            if kind == "get_state":
                busy_file = Path("busy-count")
                busy = int(busy_file.read_text()) if busy_file.exists() else 0
                if busy:
                    busy_file.write_text(str(busy - 1))
                data = {
                    "sessionId": SESSION,
                    "model": {"provider": "fixture", "id": "model"},
                    "isStreaming": busy > 0,
                    "isCompacting": False,
                    "pendingMessageCount": 0,
                }
            elif kind == "prompt":
                data["disposition"] = "handled" if message.startswith("/mcp ") else "started"
                if message == "/mcp reconnect relay":
                    connect()
                reject = Path("reject-prompt")
                if reject.exists() and message == reject.read_text():
                    reject.unlink()
                    accepted = False
                with Path("prompts").open("a") as prompts:
                    prompts.write(message.replace("\n", " ") + "\n")
            send(
                {
                    "type": "response",
                    "id": request["id"],
                    "command": kind,
                    "success": accepted,
                    "data": data,
                }
            )
            if kind == "prompt" and BOOTSTRAP_TOOL in message:
                if Path("stall").exists():
                    continue
                outcome = rpc("tools/call", {"name": "peers", "arguments": {}}, 3)
                assert isinstance(outcome, dict)
                send({"type": "agent_start"})
                send(
                    {
                        "type": "tool_execution_end",
                        "toolName": BOOTSTRAP_TOOL,
                        "isError": outcome["isError"],
                    }
                )
                send({"type": "agent_settled", "aborted": False})
    finally:
        if mcp is not None:
            mcp.terminate()
            mcp.wait(timeout=3)


@pytest.fixture
def launch_request(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
    relay_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> LaunchRequest:
    rig, identity = managed_rig
    identity.records.create_project(
        ProjectSpec("pi", "pi", "repo", "personal"),
        scope=SCOPE,
        operation_id="create-pi",
        workers=(WorkerSpec("build", Harness.PI, "test", "builder", GrantSet()),),
    )
    worker = identity.records.team("pi")[0].worker_id
    attempt = launch(identity, worker, rig.home)
    capability = auth_file(rig.home / "attempt.auth", worker, attempt.attempt_id, PROOF)
    exe = rig.home / "pi"
    exe.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(__file__)} "$@"\n')
    exe.chmod(0o700)
    for key, value in relay_env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv(ORCHESTRATOR_AUTH_FILE, "/should-not-leak")
    skill = rig.home / "SKILL.md"
    skill.write_text("---\nname: fixture\ndescription: Test skill\n---\nFixture content.\n")
    request = LaunchRequest(
        attempt,
        HarnessProfile(
            "test",
            Harness.PI,
            exe,
            "fixture",
            "model",
            Label.LOCAL,
            frozenset(),
            ToolMode.FULL,
            ProfileScope.WORKSPACE,
            zone="personal",
        ),
        PreparedWorkspace(rig.home, rig.home / ".git", "a" * 40, None),
        ResolvedResources(
            skills=(ResolvedSkill("fixture", skill, skill.read_text(), SkillMode.PRELOAD, True),)
        ),
        auth_file=capability,
    )
    set_test_profile(identity, request.profile)
    return request


def pi_state(**changes: object) -> dict[str, object]:
    return {
        "success": True,
        "data": {
            "sessionId": SESSION,
            "isStreaming": False,
            "isCompacting": False,
            "pendingMessageCount": 0,
            **changes,
        },
    }


def test_same_local_pi_model_uses_separate_sessions_in_each_zone(
    launch_request: LaunchRequest, tmp_path: Path
) -> None:
    sessions = set()
    for worker, zone in (("mzr-local-a", "company-a"), ("mzr-local-b", "company-b")):
        request = replace(
            launch_request,
            attempt=AttemptRef.fresh(worker),
            profile=replace(launch_request.profile, zone=zone, local=True),
            auth_file=None,
        )
        keeper = KeeperClient(tmp_path / "keeper", request.attempt)
        keeper.prepare(request)
        loaded = keeper.read_launch(keeper.directory)
        assert loaded.profile == request.profile
        args, _ = pi_driver._launch_args(loaded, keeper.auth_file)
        sessions.add(args[args.index("--session-dir") + 1])
        assert args[args.index("--provider") + 1] == launch_request.profile.account
        assert args[args.index("--model") + 1] == launch_request.profile.model
    assert len(sessions) == 2


def test_pi_rejects_replacement_after_keeper_handoff(
    launch_request: LaunchRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = launch_request.profile.executable
    facts = replace(
        launch_request,
        auth_file=None,
        executable_identity=ExecutableIdentity.from_stat(executable.stat()),
    )
    client = KeeperClient(tmp_path / "keeper", facts.attempt)
    client.prepare(facts)
    request = client.read_launch(client.directory)
    assert request.executable_identity == facts.executable_identity
    replacement = executable.with_name("replacement-pi")
    replacement.touch(mode=0o700)
    launch_args = pi_driver._launch_args

    def replace_after_preparation(
        request: LaunchRequest, capability: Path
    ) -> tuple[list[str], dict[str, str]]:
        args = launch_args(request, capability)
        replacement.replace(executable)
        return args

    spawn = Mock()
    monkeypatch.setattr(pi_driver, "_launch_args", replace_after_preparation)
    monkeypatch.setattr(subprocess, "Popen", spawn)
    with pytest.raises(ValueError, match="prepared managed executable changed"):
        PiDriver().start(request)
    assert not replacement.exists()
    spawn.assert_not_called()


def test_pi_rpc_reads_queued_running_and_settled_activity() -> None:
    samples = [
        pi_state(isStreaming=True, pendingMessageCount=1),
        pi_state(isStreaming=True),
        pi_state(),
        {"success": True, "data": {"sessionId": SESSION}},
    ]
    script = """
import json, sys
for frame in json.loads(sys.argv[1]):
    request = json.loads(sys.stdin.readline())
    assert request['type'] == 'get_state'
    reply = dict(frame, type='response', id=request['id'], command='get_state')
    print(json.dumps(reply), flush=True)
sys.stdin.read()
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, json.dumps(samples)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as child:
        rpc = _PiRpc(child)
        driver = PiDriver()
        session = NativeSession(SESSION, child.pid)
        driver._rpc, driver._session = rpc, session
        try:
            for busy in (True, True, False):
                activity = driver.inspect(session).activity
                assert activity is not None
                assert activity.busy is busy
            assert driver.inspect(session).activity is None
        finally:
            driver.stop(session)


@pytest.fixture
def idle_pi(launch_request: LaunchRequest) -> tuple[PiDriver, _Keeper, Mock, FakeClock]:
    driver = PiDriver()
    session = NativeSession(SESSION)
    rpc = Mock(spec=_PiRpc)
    rpc.closed = False
    rpc.changed = Condition()
    rpc.process = Mock(poll=Mock(return_value=None))
    rpc.events = ()
    rpc.command.return_value = pi_state()
    driver._rpc, driver._session = rpc, session
    clock = FakeClock()
    keeper = _Keeper(
        launch_request.workspace.path,
        KeeperStatus(
            launch_request.attempt,
            KeeperPhase.RUNNING,
            native=session,
            probe=ProbeState.SUCCEEDED,
            capabilities=driver.validate(launch_request.profile),
        ),
        launch_request,
        AttemptAuth(launch_request.attempt, PROOF),
        now=clock.now,
    )
    return driver, keeper, rpc, clock


def test_pi_queued_and_running_followup_delay_idle_until_settled(
    idle_pi: tuple[PiDriver, _Keeper, Mock, FakeClock],
) -> None:
    driver, keeper, rpc, clock = idle_pi
    session = keeper.status.native
    assert session is not None
    keeper.inspect(driver)
    clock.advance(299)
    assert driver.deliver(DeliveryRequest(session, "alice", "message-1", "follow up")) is (
        DeliveryAcceptance.ACCEPTED
    )
    for frame in [
        pi_state(pendingMessageCount=1),
        pi_state(isStreaming=True),
        pi_state(isCompacting=True),
    ]:
        rpc.command.return_value = frame
        clock.advance(300)
        assert keeper.inspect(driver).idle_generation is None
    rpc.command.return_value = pi_state()
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(299)
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(1)
    generation = keeper.inspect(driver).idle_generation
    assert generation is not None
    keeper.release(driver, generation)
    assert keeper.status.phase is KeeperPhase.RELEASED
    rpc.shutdown.assert_called_once_with()


@pytest.mark.parametrize(
    "change",
    [
        {"sessionId": "other"},
        {"isStreaming": 0},
        {"isCompacting": "false"},
        {"pendingMessageCount": False},
        {"pendingMessageCount": -1},
        {"pendingMessageCount": None},
    ],
)
def test_pi_refuses_unverified_activity(
    idle_pi: tuple[PiDriver, _Keeper, Mock, FakeClock], change: dict[str, object]
) -> None:
    driver, keeper, rpc, clock = idle_pi
    session = keeper.status.native
    assert session is not None
    keeper.inspect(driver)
    clock.advance(300)
    rpc.command.return_value = pi_state(**change)
    view = driver.inspect(session)
    assert view.running
    assert view.activity is None
    assert keeper.inspect(driver).idle_generation is None


def test_pi_release_rechecks_generation_after_an_accepted_followup(
    idle_pi: tuple[PiDriver, _Keeper, Mock, FakeClock], monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, keeper, rpc, clock = idle_pi
    session = keeper.status.native
    assert session is not None
    keeper.inspect(driver)
    clock.advance(300)
    generation = keeper.inspect(driver).idle_generation
    assert generation is not None
    inspect = keeper.inspect

    def inspect_with_arrival(driver: PiDriver) -> KeeperStatus:
        observed = inspect(driver)
        delivery = DeliveryRequest(session, "alice", "message-1", "follow up")
        assert driver.deliver(delivery) is DeliveryAcceptance.ACCEPTED
        return observed

    monkeypatch.setattr(keeper, "inspect", inspect_with_arrival)
    keeper.release(driver, generation)
    assert keeper.status.phase is KeeperPhase.RUNNING
    assert keeper.status.idle_generation is None
    rpc.shutdown.assert_not_called()


def test_pi_release_holds_input_fence_through_native_stop(
    idle_pi: tuple[PiDriver, _Keeper, Mock, FakeClock], monkeypatch: pytest.MonkeyPatch
) -> None:
    driver, keeper, rpc, clock = idle_pi
    session = keeper.status.native
    assert session is not None
    keeper.inspect(driver)
    clock.advance(300)
    generation = keeper.inspect(driver).idle_generation
    assert generation is not None
    stop = driver.stop

    def stop_with_arrival(reference: NativeSession) -> None:
        delivery = DeliveryRequest(session, "alice", "message-1", "follow up")
        assert driver.deliver(delivery) is DeliveryAcceptance.REJECTED
        stop(reference)

    monkeypatch.setattr(driver, "stop", stop_with_arrival)
    keeper.release(driver, generation)
    assert keeper.status.phase is KeeperPhase.RELEASED
    rpc.shutdown.assert_called_once_with()


def test_explicit_stop_can_close_pi_while_the_input_channel_is_busy(
    idle_pi: tuple[PiDriver, _Keeper, Mock, FakeClock],
) -> None:
    driver, keeper, rpc, _ = idle_pi
    rpc.command.return_value = pi_state(isStreaming=True)
    with driver._operations:
        keeper.dispatch(
            driver, {"operation": "stop", "proof": PROOF, "attempt": asdict(keeper.auth.attempt)}
        )
    assert keeper.status.phase is KeeperPhase.STOPPED
    rpc.shutdown.assert_called_once_with()


@pytest.mark.parametrize("initial", ["", "Summarize the workspace."])
def test_scoped_rpc_probe_and_refresh(
    launch_request: LaunchRequest,
    managed_rig: tuple[ServiceRig, ManagedIdentity],
    initial: str,
) -> None:
    rig, identity = managed_rig
    request = replace(launch_request, initial_prompt=initial)
    driver = PiDriver()
    assert driver.validate(request.profile).readiness_probe
    with service_wire(rig):
        session = driver.start(request)
        try:
            assert driver.attach(session)
            assert session.reference == SESSION
            assert not driver.attach(replace(session, reference="wrong-session"))
            args = json.loads((rig.home / "argv.json").read_text())
            assert {"--no-approve", "--no-extensions", "--no-skills"} <= set(args)
            assert args[args.index("--extension") + 1] == "builtin:mcp"
            config = Path(args[args.index("--agent-dir") + 1])
            assert config.stat().st_mode & 0o777 == 0o700
            server = json.loads((config / "mcp.json").read_text())["mcpServers"]["relay"]
            assert server["args"][-3:] == ["mcp", "--harness", "pi"]
            assert server["env"][MANAGED_AUTH_FILE] == str(request.auth_file)
            assert ORCHESTRATOR_AUTH_FILE not in json.loads((rig.home / "env.json").read_text())
            assert "--append-system-prompt" in args

            assert driver.probe(ProbeRequest(session, time.monotonic() + 5, refresh=False))
            worker = request.attempt.worker_id
            assert worker in rig.store.ready_names({worker: request.attempt.attempt_id})
            assert driver.deliver(DeliveryRequest(session, "alice", "message-1", "/mcp")) is (
                DeliveryAcceptance.ACCEPTED
            )
            activity = driver.inspect(session).activity
            assert activity is not None
            assert not activity.busy
            assert activity.generation == (3 if initial else 2)
            prompts = (rig.home / "prompts").read_text().splitlines()
            assert BOOTSTRAP_TOOL in prompts[0]
            assert len(prompts) == (3 if initial else 2)
            if initial:
                assert prompts[1] == initial
            assert prompts[-1] != "/mcp"
            assert prompts[-1].endswith("/mcp")
        except BaseException:
            driver.stop(session)
            raise
    try:
        rig.service = compose_service(rig, identity)
        with service_wire(rig):
            assert worker not in rig.store.ready_names({worker: request.attempt.attempt_id})
            (rig.home / "busy-count").write_text("2")
            assert driver.probe(ProbeRequest(session, time.monotonic() + 5, refresh=True))
            assert (rig.home / "busy-count").read_text() == "0"
            assert worker in rig.store.ready_names({worker: request.attempt.attempt_id})
            assert driver.attach(session)
            assert (rig.home / "wire").read_text().splitlines() == [
                "initialize",
                "notifications/initialized",
                "tools/list",
                "tools/call",
            ] * 2
            assert any(event.tool == BOOTSTRAP_TOOL for event in driver.inspect(session).events)
    finally:
        driver.stop(session)
    assert not driver.attach(session)


def test_initial_prompt_retries_after_explicit_rejection(
    launch_request: LaunchRequest, managed_rig: tuple[ServiceRig, ManagedIdentity]
) -> None:
    rig, _ = managed_rig
    prompt = "Summarize the workspace."
    (rig.home / "reject-prompt").write_text(prompt)
    driver = PiDriver()
    with service_wire(rig):
        session = driver.start(replace(launch_request, initial_prompt=prompt))
        try:
            assert not driver.probe(ProbeRequest(session, time.monotonic() + 5, refresh=False))
            assert driver.probe(ProbeRequest(session, time.monotonic() + 5, refresh=True))
            assert (rig.home / "prompts").read_text().splitlines().count(prompt) == 2
        finally:
            driver.stop(session)


def test_busy_probe_timeout_leaves_transport_available(
    launch_request: LaunchRequest, managed_rig: tuple[ServiceRig, ManagedIdentity]
) -> None:
    rig, _ = managed_rig
    driver = PiDriver()
    with service_wire(rig):
        session = driver.start(launch_request)
        try:
            busy = rig.home / "busy-count"
            busy.write_text("100")
            with pytest.raises(TimeoutError):
                driver.probe(ProbeRequest(session, time.monotonic() + 0.2, refresh=True))
            busy.write_text("0")
            assert driver.attach(session)
            assert driver.probe(ProbeRequest(session, time.monotonic() + 5, refresh=True))
        finally:
            driver.stop(session)


def test_probe_deadline_and_concurrent_delivery(
    launch_request: LaunchRequest, managed_rig: tuple[ServiceRig, ManagedIdentity]
) -> None:
    rig, _ = managed_rig
    (rig.home / "stall").touch()
    driver = PiDriver()
    with service_wire(rig):
        session = driver.start(launch_request)
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(
                    driver.probe, ProbeRequest(session, time.monotonic() + 2, False)
                )
                assert wait_until(lambda: (rig.home / "prompts").exists(), 1)
                assert driver.inspect(session).running
                assert driver.deliver(DeliveryRequest(session, "alice", "message-2", "later")) is (
                    DeliveryAcceptance.REJECTED
                )
                with pytest.raises(TimeoutError):
                    future.result(timeout=3)
            worker = launch_request.attempt.worker_id
            assert worker not in rig.store.ready_names({worker: launch_request.attempt.attempt_id})
        finally:
            driver.stop(session)


@pytest.mark.parametrize(
    ("scope", "tools"),
    [(ProfileScope.READ_ONLY, ToolMode.FULL), (ProfileScope.WORKSPACE, ToolMode.READ_ONLY)],
)
def test_refuses_read_only_profiles(
    launch_request: LaunchRequest, scope: ProfileScope, tools: ToolMode
) -> None:
    driver = PiDriver()
    profile = replace(launch_request.profile, scope=scope, tools=tools)
    with pytest.raises(ValueError, match="read-only"):
        driver.validate(profile)
    with pytest.raises(ValueError, match="read-only"):
        driver.start(replace(launch_request, profile=profile))


@pytest.mark.live_pi
def test_live_scoped_pi(
    launch_request: LaunchRequest, managed_rig: tuple[ServiceRig, ManagedIdentity]
) -> None:
    """Opt in with MZ_RELAY_TEST_PI_{EXECUTABLE,PROVIDER,MODEL,ENV} and -m live_pi."""
    executable = os.environ.get("MZ_RELAY_TEST_PI_EXECUTABLE")
    provider = os.environ.get("MZ_RELAY_TEST_PI_PROVIDER")
    model = os.environ.get("MZ_RELAY_TEST_PI_MODEL")
    if not executable or not provider or not model:
        pytest.skip("select an authorized scoped Pi executable, provider and model")
    env_names = frozenset(os.environ.get("MZ_RELAY_TEST_PI_ENV", "").split())
    request = replace(
        launch_request,
        profile=replace(
            launch_request.profile,
            executable=Path(executable).resolve(strict=True),
            account=provider,
            model=model,
            environment=env_names,
        ),
    )
    rig, identity = managed_rig
    rig.service = RelayService(
        ServiceDeps(
            rig.store,
            rig.roster,
            rig.clock,
            {Harness.PI: SocketAdapter(Harness.PI, rig.paths)},
            rig.paths,
            rig.changed,
            __version__,
            rig.extensions,
            managed=identity,
        )
    )
    worker, attempt = request.attempt.worker_id, request.attempt.attempt_id
    driver = PiDriver()
    with service_wire(rig):
        session = driver.start(request)
        try:
            for refresh in (False, True):
                before = rig.store._registrations("client='mcp' AND name=?", (worker,))
                assert driver.probe(ProbeRequest(session, time.monotonic() + 45, refresh))
                assert worker in rig.store.ready_names({worker: attempt})
                after = rig.store._registrations("client='mcp' AND name=?", (worker,))
                assert {row.token for row in after if row.online} - {
                    row.token for row in before if row.online
                } or not refresh
                assert driver.attach(session)
                print(f"Pi relay MCP ready, refresh={refresh}, session={session.reference}")
            assert rig.store.latest_delivery_registration(worker, attempt) is not None
        finally:
            driver.stop(session)


if __name__ == "__main__":
    fake_pi()
