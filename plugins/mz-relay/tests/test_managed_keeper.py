"""U7 acceptance through a detached keeper and a separate fake native process."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import create_autospec

import pytest
from fakes.managed_keeper_harness import FakeDriver
from mz_relay.envelope import Status
from mz_relay.identity import ManagedIdentity
from mz_relay.launcher import relay_command
from mz_relay.managed import claude_driver, codex_driver
from mz_relay.managed import keeper as keeper_module
from mz_relay.managed.config import HarnessProfile, ProfileScope
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.driver import (
    DeliveryAcceptance,
    DriverCapabilities,
    DriverInspection,
    HarnessDriver,
    LaunchRequest,
    NativeSession,
    ProbeRequest,
    ProbeState,
    UsageSnapshot,
)
from mz_relay.managed.keeper import _Keeper
from mz_relay.managed.keeper_client import (
    KEEPER_COMMAND,
    KeeperClient,
    KeeperError,
    KeeperPhase,
    KeeperStatus,
    ProcessIdentity,
)
from mz_relay.managed.resources import ResolvedResources
from mz_relay.managed.workspace import PreparedWorkspace
from mz_relay.presence import (
    MANAGED_AUTH_FILE,
    ORCHESTRATOR_AUTH_FILE,
    AttemptAuth,
    read_attempt_auth,
)
from mz_relay.roster import Harness, Label, ToolMode
from relay_rig import ServiceRig, envelope, wait_until
from test_managed_identity import add_worker, compose_service
from test_managed_identity import managed_rig as managed_rig
from test_managed_mcp import service_wire

FAKE = Path(__file__).with_name("fakes") / "managed_keeper_harness.py"
WAIT = 8.0


@pytest.fixture
def keeper(relay_home: Path, relay_env: dict[str, str]) -> Iterator[KeeperClient]:
    # The durable root can exceed sockaddr_un's path limit.
    root = relay_home / ("long" * 28)
    client = KeeperClient(
        root,
        AttemptRef.fresh("mzr-keeper-test"),
        command=lambda *args: [sys.executable, "-I", str(FAKE), *args],
        env=relay_env,
    )
    yield client
    for directory in root.glob("*"):
        state = directory / "status.json"
        if state.exists():
            owner = KeeperClient.read_status(state).keeper
            if owner is not None and owner.is_current():
                os.killpg(owner.pid, signal.SIGKILL)


def request_for(client: KeeperClient, workspace: Path, *, account: str = "ok") -> LaunchRequest:
    return LaunchRequest(
        attempt=client.attempt,
        profile=HarnessProfile(
            "test",
            Harness.OPENCODE,
            Path(sys.executable),
            account,
            "fake",
            Label.LOCAL,
            frozenset({MANAGED_AUTH_FILE, ORCHESTRATOR_AUTH_FILE}),
            ToolMode.FULL,
            ProfileScope.WORKSPACE,
            zone="personal",
        ),
        workspace=PreparedWorkspace(workspace, workspace / ".git", "a" * 40, None),
        resources=ResolvedResources(),
        initial_prompt="",
        probe_timeout_s=3.0,
    )


@pytest.mark.parametrize("enabled", [False, True])
def test_keeper_preserves_optional_launch_grants(
    keeper: KeeperClient, tmp_path: Path, enabled: bool
) -> None:
    request = request_for(keeper, tmp_path)
    request = replace(
        request,
        profile=replace(request.profile, harness=Harness.CLAUDE),
        peer_requests=enabled,
        web_research=enabled,
    )
    auth = keeper.prepare(request)
    with keeper.open_directory() as directory:
        record = json.loads((directory / "launch.json").read_text())
        assert ("peer_requests" in record) is enabled
        assert ("web_research" in record) is enabled
        assert keeper.read_launch(directory) == replace(request, auth_file=keeper.auth_file)
    assert keeper.prepare(request) == auth


@pytest.fixture
def native_child() -> Iterator[subprocess.Popen[bytes]]:
    with subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as child:
        yield child


@pytest.mark.parametrize("harness", [Harness.CODEX, Harness.CLAUDE, Harness.OPENCODE])
@pytest.mark.parametrize("operation", ["inspect", "attach", "stop", "clean-stop", "exited-stop"])
def test_keeper_captures_cached_usage_on_terminal_write(
    tmp_path: Path, native_child: subprocess.Popen[bytes], harness: Harness, operation: str
) -> None:
    client = KeeperClient(tmp_path, AttemptRef.fresh("mzr-keeper-test"))
    request = request_for(client, tmp_path)
    request = replace(request, profile=replace(request.profile, harness=harness))
    auth = AttemptAuth(client.attempt, "test-proof")
    process = ProcessIdentity.capture(native_child.pid)
    assert process is not None
    native = NativeSession("owned-session", process.pid)
    clean_stop = operation == "clean-stop"
    usage = UsageSnapshot(input_tokens=42, output_tokens=3)
    cached = harness in (Harness.CODEX, Harness.CLAUDE)
    state = KeeperStatus(
        client.attempt,
        KeeperPhase.EXITED if operation == "exited-stop" else KeeperPhase.RUNNING,
        native=native,
        native_process=process,
        capabilities=DriverCapabilities(inspection=True),
        usage=usage if operation == "exited-stop" and cached else None,
    )
    keeper = _Keeper(tmp_path, state, request, auth)
    driver = create_autospec(codex_driver.CodexDriver if cached else HarnessDriver, instance=True)
    if cached:
        driver.drain_usage.return_value = True
    driver.inspect.return_value = DriverInspection(True, usage=None if clean_stop else usage)
    driver.attach.return_value = True

    def exit_child() -> None:
        assert native_child.stdin is not None
        native_child.stdin.close()
        native_child.wait(timeout=2)

    def stop(reference: NativeSession) -> None:
        assert reference == native
        exit_child()
        driver.inspect.return_value = DriverInspection(False, usage=usage)

    driver.stop.side_effect = stop
    if not clean_stop:
        exit_child()

    control = "stop" if operation.endswith("stop") else operation
    message: dict[str, object] = {
        "attempt": asdict(client.attempt),
        "proof": auth.credential,
        "operation": control,
    }
    rejected = operation == "attach" or (operation == "stop" and harness == Harness.OPENCODE)
    if rejected:
        with pytest.raises(KeeperError, match="identity"):
            keeper.dispatch(driver, message)
    else:
        keeper.dispatch(driver, message)

    if clean_stop:
        driver.attach.assert_called_once_with(native)
        driver.stop.assert_called_once_with(native)
    else:
        driver.attach.assert_not_called()
        driver.stop.assert_not_called()
    persisted = KeeperClient.read_status(tmp_path / "status.json")
    assert persisted.phase is (
        KeeperPhase.STOPPED if control == "stop" and not rejected else KeeperPhase.EXITED
    )
    assert persisted.native_process == process
    if cached and operation != "exited-stop":
        driver.drain_usage.assert_called_once()
        driver.inspect.assert_called_once_with(native)
    else:
        driver.inspect.assert_not_called()
    assert persisted.usage == (usage if cached else None)


@pytest.mark.parametrize("harness", [Harness.CODEX, Harness.CLAUDE])
@pytest.mark.parametrize("time_out", [False, True])
def test_terminal_usage_waits_for_frame_buffered_at_native_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: Harness, time_out: bool
) -> None:
    client = KeeperClient(tmp_path, AttemptRef.fresh("mzr-keeper-drain"))
    request = request_for(client, tmp_path)
    request = replace(request, profile=replace(request.profile, harness=harness))
    frame: dict[str, object]
    if harness is Harness.CODEX:
        frame = {
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": "owned",
                "tokenUsage": {"total": {"inputTokens": 42, "outputTokens": 3}},
            },
        }
    else:
        frame = {
            "type": "result",
            "session_id": "owned",
            "user_message_uuid": "turn",
            "result_index": 0,
            "subtype": "success",
            "is_error": False,
            "model_usage_since_last_result": {
                "model": {
                    "inputTokens": 42,
                    "cacheReadInputTokens": 0,
                    "cacheCreationInputTokens": 0,
                    "outputTokens": 3,
                }
            },
        }
    command = [sys.executable, "-c", "import sys; sys.stdin.read(1); print(sys.argv[1])"]
    blocked, release = threading.Event(), threading.Event()
    loads = json.loads

    def gated_loads(data: bytes | str) -> object:
        if threading.current_thread().name in {"codex-app-server", "claude-native-reader"}:
            blocked.set()
            assert release.wait(5)
        return loads(data)

    monkeypatch.setattr(json, "loads", gated_loads)
    monkeypatch.setattr(keeper_module, "_TERMINAL_USAGE_DRAIN_S", 0.03 if time_out else 1)
    command.append(json.dumps(frame))
    with (
        subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        process = ProcessIdentity.capture(child.pid)
        assert process is not None
        native = NativeSession("owned", child.pid)
        if harness is Harness.CODEX:
            with monkeypatch.context() as spawn:
                spawn.setattr(subprocess, "Popen", lambda *a, **kw: child)
                app = codex_driver._AppServer(request, {})
            app.register_thread(native.reference, "model")
            codex = codex_driver.CodexDriver()
            codex._session = codex_driver._Session(
                app, native, {}, request.profile.scope, tmp_path / "native.json"
            )
            driver: codex_driver.CodexDriver | claude_driver.ClaudeDriver = codex
        else:
            stream = claude_driver._Stream(child, native)
            stream.identity_verified = True
            stream.turn = claude_driver._Turn("turn", replayed=True)
            claude = claude_driver.ClaudeDriver()
            claude._stream = stream
            driver = claude
        keeper = _Keeper(
            tmp_path,
            KeeperStatus(
                client.attempt,
                KeeperPhase.RUNNING,
                native=native,
                native_process=process,
                capabilities=DriverCapabilities(inspection=True),
                usage=UsageSnapshot(input_tokens=1),
            ),
            request,
            AttemptAuth(client.attempt, "fixture-proof"),
        )
        try:
            assert child.stdin is not None
            os.write(child.stdin.fileno(), b"x")
            assert blocked.wait(2)
            assert child.wait(timeout=2) == 0
            assert not driver.drain_usage(NativeSession("foreign", child.pid), 0)
            terminal = pool.submit(keeper.inspect, driver)
            if time_out:
                usage = UsageSnapshot(input_incomplete=True, output_incomplete=True)
                assert terminal.result(timeout=1).usage == usage
            else:
                with pytest.raises(TimeoutError):
                    terminal.result(timeout=0.1)
                release.set()
                usage = UsageSnapshot(input_tokens=42, output_tokens=3)
            frozen = terminal.result(timeout=2)
            assert frozen.phase is KeeperPhase.EXITED
            assert frozen.usage == usage
            assert KeeperClient.read_status(tmp_path / "status.json") == frozen
        finally:
            release.set()
            assert driver.drain_usage(native, 2)
        assert keeper.inspect(driver) == frozen
        keeper.dispatch(
            driver,
            {"attempt": asdict(client.attempt), "proof": "fixture-proof", "operation": "stop"},
        )
        assert KeeperClient.read_status(tmp_path / "status.json") == replace(
            frozen, phase=KeeperPhase.STOPPED
        )


@pytest.mark.parametrize("prompt", ["", "Summarize this repository."])
def test_detached_start_attach_deliver_and_refresh_real_stdio(
    keeper: KeeperClient,
    managed_rig: tuple[ServiceRig, ManagedIdentity],
    relay_env: dict[str, str],
    prompt: str,
) -> None:
    rig, identity = managed_rig
    worker = add_worker(identity, "keeper")
    keeper = KeeperClient(
        keeper.root, AttemptRef.fresh(worker), command=keeper.command, env=relay_env
    )
    request = replace(request_for(keeper, rig.home), initial_prompt=prompt)
    auth = keeper.prepare(request)
    assert keeper.prepare(request) == auth
    assert read_attempt_auth(keeper.auth_file) == auth
    assert keeper.auth_file.stat().st_mode & 0o777 == 0o600
    assert auth.credential.isascii()
    assert len(auth.credential) >= 32
    with identity.records.connect() as db:
        db.execute(
            "INSERT INTO managed_attempts"
            "(attempt_id, worker_id, revision, process_state, workspace_path) "
            "VALUES (?, ?, 0, 'running', ?)",
            (keeper.attempt.attempt_id, worker, str(rig.home)),
        )
    identity.set_credential(keeper.attempt, auth.credential, zone=request.profile.zone)

    def ready() -> bool:
        return worker in rig.store.ready_names({worker: keeper.attempt.attempt_id})

    with service_wire(rig):
        # This client creates the keeper and exits before any attach. Repeating it concurrently
        # exercises the durable intent under independent processes, not a thread-local lock.
        with ThreadPoolExecutor(max_workers=4) as pool:
            runs = [
                pool.submit(
                    subprocess.run,
                    [
                        sys.executable,
                        "-I",
                        str(FAKE),
                        "launch",
                        str(keeper.root),
                        worker,
                        keeper.attempt.attempt_id,
                    ],
                    env={
                        **relay_env,
                        MANAGED_AUTH_FILE: "/wrong/attempt.auth",
                        ORCHESTRATOR_AUTH_FILE: "/wrong/operator.auth",
                    },
                    capture_output=True,
                    check=True,
                    timeout=WAIT,
                )
                for _ in range(4)
            ]
            assert sorted(run.result().stdout for run in runs) == [b"0\n"] * 3 + [b"1\n"]
        assert wait_until(ready, WAIT)
        with ThreadPoolExecutor(max_workers=4) as pool:
            attached = list(pool.map(lambda _: keeper.attach(), range(4)))
        first = attached[0]
        assert first.native is not None
        assert first.native.pid is not None
        assert first.keeper is not None
        assert first.keeper.is_current()
        assert os.getpgid(first.native.pid) == first.keeper.pid
        assert all(
            state.native == first.native and state.keeper == first.keeper for state in attached
        )
        assert wait_until(lambda: keeper.inspect().probe is ProbeState.SUCCEEDED, WAIT)
        env = envelope("message-1", to=worker, body="native delivery")
        rig.store.insert_message(env, Status.QUEUED, rig.clock.now(), next_attempt_at=None)
        assert keeper.deliver(env.id, env.body, source=env.source) is DeliveryAcceptance.ACCEPTED
        assert keeper.deliver(env.id, env.body, source=env.source) is DeliveryAcceptance.ACCEPTED
        with pytest.raises(KeeperError, match="rejected"):
            keeper.deliver(env.id, "conflicting body", source=env.source)
        stored = rig.store.get(env.source, env.id)
        assert stored is not None
        assert stored.status is Status.QUEUED
        assert (rig.home / "deliveries").read_text() == "native delivery\n"
        assert (rig.home / "starts").read_text() == "start\n"
        events = keeper.inspect().events
        assert 0 < len(events) <= 32
        assert any(event.tool == "peers" for event in events)
        assert all(event.tool != auth.credential for event in events)
        assert "\x1b" not in repr(events)
        assert auth.credential not in keeper.status_file.read_text()

    assert not ready()
    rig.service = compose_service(rig, identity)
    with service_wire(rig):
        assert not ready()
        assert keeper.attach().native == first.native
        assert not ready()
        assert keeper.probe() is ProbeState.PENDING
        assert wait_until(ready, WAIT)
        assert wait_until(lambda: keeper.inspect().probe is ProbeState.SUCCEEDED, WAIT)
        assert keeper.inspect().native == first.native
        assert keeper.stop().phase is KeeperPhase.STOPPED
    assert not keeper.start()


def test_probe_timeout_is_explicit_and_preserves_session(
    keeper: KeeperClient, relay_home: Path
) -> None:
    keeper.prepare(replace(request_for(keeper, relay_home, account="stall"), probe_timeout_s=0.1))
    assert keeper.start()
    assert wait_until(lambda: keeper.snapshot().phase is KeeperPhase.RUNNING, WAIT)
    session = keeper.attach().native
    assert session is not None
    witness = relay_home / "stalled-probe-started"
    assert wait_until(lambda: witness.exists() and witness.read_text() == "startup", WAIT)
    assert wait_until(lambda: keeper.inspect().probe is ProbeState.TIMED_OUT, WAIT)
    assert keeper.probe() is ProbeState.BUSY
    assert keeper.inspect().probe is ProbeState.TIMED_OUT
    assert keeper.inspect().native == session
    assert not keeper.start()
    assert keeper.stop().phase is KeeperPhase.STOPPED


def test_stall_fake_sends_probe_even_if_its_worker_starts_after_deadline(
    keeper: KeeperClient, relay_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(MANAGED_AUTH_FILE, raising=False)
    monkeypatch.delenv(ORCHESTRATOR_AUTH_FILE, raising=False)
    driver = FakeDriver()
    request = replace(request_for(keeper, relay_home, account="stall"), auth_file=keeper.auth_file)
    driver.validate(request.profile)
    session = driver.start(request)
    witness = relay_home / "stalled-probe-started"
    with ThreadPoolExecutor(max_workers=1) as pool:
        probe = pool.submit(driver.probe, ProbeRequest(session, time.monotonic() - 1, False))
        try:
            assert wait_until(lambda: probe.done() or witness.exists(), WAIT)
            assert not probe.done()
            assert wait_until(lambda: witness.read_text() == "startup", WAIT)
            assert driver.attach(session)
        finally:
            driver.stop(session)
        assert not probe.result(timeout=WAIT)


def test_fences_identity_and_rejects_unknown_owner(keeper: KeeperClient, relay_home: Path) -> None:
    request = request_for(keeper, relay_home, account="no-probe")
    auth = keeper.prepare(request)
    with pytest.raises(KeeperError, match="different launch"):
        keeper.prepare(replace(request, initial_prompt="changed"))
    unknown = KeeperClient(keeper.root, AttemptRef.fresh(keeper.attempt.worker_id))
    with pytest.raises(KeeperError):
        unknown.attach()
    assert unknown.prepare(replace(request, attempt=unknown.attempt)).credential != auth.credential
    assert keeper.start()
    assert wait_until(lambda: keeper.snapshot().phase is KeeperPhase.RUNNING, WAIT)
    snapshot = keeper.attach()
    owner = snapshot.keeper
    assert owner is not None
    assert snapshot.native is not None
    assert snapshot.probe is ProbeState.UNSUPPORTED
    assert snapshot.capabilities is not None
    assert not snapshot.capabilities.readiness_probe
    assert not ProcessIdentity(owner.pid, owner.birth_ticks + 1, owner.boot_id).is_current()
    raw = keeper.status_file.read_text()
    keeper.status_file.write_text(
        raw.replace(
            f'"birth_ticks": {owner.birth_ticks}',
            f'"birth_ticks": {owner.birth_ticks + 1}',
            1,
        )
    )
    with pytest.raises(KeeperError, match="identity"):
        keeper.attach()
    keeper.status_file.write_text(raw)
    keeper.auth_file.chmod(0o644)
    with pytest.raises(KeeperError):
        keeper.attach()
    keeper.auth_file.chmod(0o600)
    original_capability = keeper.auth_file.read_text()
    credential = read_attempt_auth(keeper.auth_file).credential
    keeper.auth_file.write_text(original_capability.replace(credential, "wrong-opaque-proof"))
    with pytest.raises(KeeperError):
        keeper.deliver("denied-1", "must never reach native", source="alice")
    keeper.auth_file.write_text(original_capability)
    assert not (relay_home / "deliveries").exists()
    assert keeper.attach().native == snapshot.native
    assert keeper.stop().phase is KeeperPhase.STOPPED


def test_failed_spawn_is_durable_and_never_retried(keeper: KeeperClient, relay_home: Path) -> None:
    broken = KeeperClient(keeper.root, keeper.attempt, command=lambda *_: ["/no/such/keeper"])
    broken.prepare(request_for(broken, relay_home))
    with pytest.raises(KeeperError, match="spawn"):
        broken.start()
    assert broken.snapshot().phase is KeeperPhase.SPAWN_FAILED
    assert not keeper.start()
    assert not (relay_home / "starts").exists()


@pytest.mark.parametrize(
    ("account", "phase"),
    [("invalid-profile", "start_failed"), ("spawn-error", "start_unknown")],
)
def test_failed_native_start_is_durable(
    keeper: KeeperClient, relay_home: Path, account: str, phase: str
) -> None:
    keeper.prepare(request_for(keeper, relay_home, account=account))
    assert keeper.start()
    assert wait_until(lambda: keeper.snapshot().phase.value == phase, 2.0)
    assert not keeper.start()
    assert not (relay_home / "starts").exists()


def test_delivery_receipt_survives_native_exit(keeper: KeeperClient, relay_home: Path) -> None:
    keeper.prepare(request_for(keeper, relay_home, account="exit-after-delivery"))
    assert keeper.start()
    assert wait_until(lambda: keeper.snapshot().phase is KeeperPhase.RUNNING, WAIT)
    assert keeper.deliver("message-1", "work", source="alice") is DeliveryAcceptance.ACCEPTED
    assert wait_until(lambda: keeper.inspect().phase is KeeperPhase.EXITED, WAIT)
    assert keeper.deliver("message-1", "work", source="alice") is DeliveryAcceptance.ACCEPTED
    assert (relay_home / "deliveries").read_text() == "work\n"
    assert keeper.stop().phase is KeeperPhase.STOPPED


def test_stop_cannot_abandon_live_transport(keeper: KeeperClient, relay_home: Path) -> None:
    keeper.prepare(request_for(keeper, relay_home, account="session-only-exit"))
    assert keeper.start()
    assert wait_until(lambda: keeper.snapshot().phase is KeeperPhase.RUNNING, WAIT)
    status = keeper.inspect()
    assert status.phase is KeeperPhase.EXITED
    assert status.native_process is not None
    assert status.native_process.is_current()
    with pytest.raises(KeeperError, match="rejected"):
        keeper.stop()
    assert keeper.inspect().phase is KeeperPhase.EXITED


def test_source_cli_rejects_unclaimed_attempt_directory(
    keeper: KeeperClient, relay_home: Path
) -> None:
    keeper.prepare(request_for(keeper, relay_home))
    result = subprocess.run(
        relay_command(
            KEEPER_COMMAND,
            str(keeper.root),
            keeper.attempt.worker_id,
            keeper.attempt.attempt_id,
        ),
        start_new_session=True,
        capture_output=True,
        check=False,
        timeout=WAIT,
    )
    assert result.returncode == 1
    assert b"could not claim the launch intent" in result.stderr
    assert not keeper.status_file.exists()
    assert not (relay_home / "starts").exists()


def test_lost_keeper_preserves_native_work(keeper: KeeperClient, relay_home: Path) -> None:
    keeper.prepare(request_for(keeper, relay_home, account="no-probe"))
    assert keeper.start()
    assert wait_until(lambda: keeper.snapshot().phase is KeeperPhase.RUNNING, WAIT)
    state = keeper.attach()
    assert state.keeper is not None
    assert state.native is not None
    assert state.native.pid is not None
    try:
        os.kill(state.keeper.pid, signal.SIGKILL)
        assert wait_until(lambda: state.keeper is not None and not state.keeper.is_current(), WAIT)
        with pytest.raises(KeeperError, match="identity"):
            keeper.stop()
        assert not keeper.start()
        assert (relay_home / "starts").read_text() == "start\n"
        os.kill(state.native.pid, 0)
    finally:
        os.killpg(state.keeper.pid, signal.SIGKILL)
