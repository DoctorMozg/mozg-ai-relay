"""Managed Claude headless protocol, real relay bridge, and opt-in provider compatibility."""

from __future__ import annotations

import json
import os
import select
import shlex
import shutil
import signal
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

import pytest
from mz_relay import __version__
from mz_relay.adapters.claude import ClaudeAdapter
from mz_relay.delivery import DeliveryEngine, EngineDeps
from mz_relay.envelope import Status, render_text
from mz_relay.identity import ManagedIdentity
from mz_relay.managed import claude_driver
from mz_relay.managed.config import HarnessProfile, ProfileScope
from mz_relay.managed.contracts import AttemptRef, ProjectSpec, SkillMode, WorkerSpec
from mz_relay.managed.driver import (
    DeliveryAcceptance,
    DriverEvent,
    LaunchRequest,
    NativeSession,
    ProbeState,
    UsageSnapshot,
    safe_identifier,
)
from mz_relay.managed.keeper_client import KeeperClient, KeeperError, KeeperPhase
from mz_relay.managed.resources import ResolvedResources, ResolvedSkill
from mz_relay.managed.workspace import PreparedWorkspace
from mz_relay.roster import Harness, Label, ToolMode
from mz_relay.service import RelayService, ServiceDeps
from relay_rig import SRC, ServiceRig, envelope, mid, wait_until
from test_managed_identity import SCOPE, set_test_profile
from test_managed_identity import managed_rig as managed_rig
from test_managed_mcp import service_wire

# This executable models Claude's side of the stream. Only the provider process opens MCP.
_WIRE = """import json
import os
import pathlib
import subprocess
import sys
import time
from uuid import uuid4

if sys.argv[1:] == ["--version"]:
    print("2.1.332 (Claude Code)")
    raise SystemExit(0)

if sys.argv[1:] == ["--setting-sources", "", "auth", "status"]:
    mode = pathlib.Path("probe-mode").read_text()
    scope = os.environ["CLAUDE_CONFIG_DIR"]
    assert "ANTHROPIC_API_KEY" not in os.environ
    assert "MZ_RELAY_MANAGED_AUTH_FILE" not in os.environ
    print(json.dumps({
        "loggedIn": mode != "logged-out",
        "authMethod": "claude.ai",
        "apiProvider": "firstParty",
        "email": "test@example.invalid",
        "orgName": "Test Org",
        "configDirectory": scope if mode != "wrong-home" else "/wrong-home",
    }))
    raise SystemExit(mode == "logged-out")

def arg(flag):
    return sys.argv[sys.argv.index(flag) + 1]

def emit(**frame):
    print(json.dumps(frame), flush=True)

def exchange(method, params, request_id=None):
    frame = dict(jsonrpc="2.0", method=method, params=params)
    if request_id is not None:
        frame["id"] = request_id
    mcp.stdin.write(json.dumps(frame) + chr(10))
    mcp.stdin.flush()
    if request_id is not None:
        reply = json.loads(mcp.stdout.readline())
        assert reply["id"] == request_id and "error" not in reply
        return reply["result"]

def connect():
    global mcp
    mcp = subprocess.Popen([relay["command"], *relay["args"]], env={
        **os.environ, **relay.get("env", {})
    }, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    exchange("initialize", {"protocolVersion": "2025-06-18"}, 1)
    exchange("notifications/initialized", {})
    assert "peers" in {tool["name"] for tool in exchange("tools/list", {}, 2)["tools"]}
    with pathlib.Path("connections").open("a") as log:
        log.write("initialize/list" + chr(10))

def disconnect():
    mcp.stdin.close()
    mcp.wait(timeout=3)

mode = pathlib.Path("probe-mode").read_text()
home_login = mode.startswith("home-")
config = arg("--mcp-config")
servers = json.loads(config if config.startswith("{") else pathlib.Path(config).read_text())
assert "-p" in sys.argv or "--print" in sys.argv
assert {"--verbose", "--strict-mcp-config", "--replay-user-messages"} <= set(sys.argv)
assert ("--bare" in sys.argv) != home_login
assert arg("--input-format") == arg("--output-format") == "stream-json"
assert arg("--permission-mode") == "dontAsk"
assert arg("--setting-sources") == ""
assert set(arg("--tools").split(",")) == {"Read", "Glob", "Grep"}
unsafe_flags = {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"}
assert not unsafe_flags.intersection(sys.argv)
scope = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"])
attempt_dir = pathlib.Path(os.environ["MZ_RELAY_MANAGED_AUTH_FILE"]).parent
if home_login:
    assert scope == pathlib.Path.cwd() / "personal-claude"
    assert "ANTHROPIC_API_KEY" not in os.environ
    assert "--no-session-persistence" in sys.argv
else:
    assert scope.is_relative_to(attempt_dir) and scope.stat().st_mode & 0o077 == 0
settings = arg("--settings")
settings = json.loads(settings if settings.startswith("{") else pathlib.Path(settings).read_text())
permissions = settings["permissions"]
assert permissions.get("defaultMode", "dontAsk") == "dontAsk"
assert all(rule in {"Read", "Glob", "Grep"} or rule.startswith("mcp__relay")
           for rule in permissions.get("allow", []))
assert not settings.get("hooks") and not settings.get("env")
assert not settings.get("apiKeyHelper")
if home_login:
    assert settings.get("disableAllHooks") is True
assert set(servers["mcpServers"]) == {"relay"}
relay = servers["mcpServers"]["relay"]
assert relay["args"][-3:] == ["mcp", "--harness", "claude"]
session = arg("--session-id")
pathlib.Path("argv.json").write_text(json.dumps(sys.argv[1:]))
plugin = pathlib.Path(arg("--plugin-dir"))
assert plugin.is_relative_to(attempt_dir)
manifest = json.loads((plugin / ".claude-plugin/plugin.json").read_text())
skill = plugin / "skills/relay-check/SKILL.md"
assert "isolated skill body" in skill.read_text()
initialized = False
result_index = 0
model = "other-model" if mode == "model" else "test-model"
connect()
try:
    for line in sys.stdin:
        frame = json.loads(line)
        if frame["type"] == "control_request":
            req = frame["request"]
            command = req["subtype"]
            data = {}
            assert isinstance(frame["request_id"], str)
            if command == "initialize" and not initialized:
                initialized = True
                account = {} if mode == "account" else {
                    "apiProvider": "firstParty", "apiKeySource": "ANTHROPIC_API_KEY",
                }
                if home_login and mode != "home-key":
                    account = {
                        "apiProvider": "firstParty",
                        "subscriptionType": "Claude Enterprise",
                        "email": "test@example.invalid",
                        "organization": "Wrong Org" if mode == "home-wrong-org" else "Test Org",
                    }
                commands = [{"name": manifest["name"] + ":relay-check"}]
                models = [{"value": "sonnet", "resolvedModel": model}]
                data = dict(commands=commands, models=models,
                            account=account, claude_code_version="2.1.332",
                            current_permission_mode=arg("--permission-mode"))
            elif initialized and command == "mcp_toggle":
                assert req["serverName"] == "relay"
                connect() if req["enabled"] else disconnect()
            elif initialized and command == "mcp_status":
                data = {"mcpServers": [{"name": "relay", "status": "connected",
                        "tools": [{"name": "mcp__relay__peers"}]}]}
                if mode == "home-extra-mcp":
                    data["mcpServers"].append({"name": "desktop", "status": "connected"})
            else:
                emit(type="control_response", response=dict(
                     subtype="error", request_id=frame["request_id"], error="unsupported control"))
                continue
            emit(type="control_response", response=dict(
                 subtype="success", request_id=frame["request_id"], response=data))
            continue
        assert initialized and frame["type"] == "user" and frame["message"]["role"] == "user"
        assert isinstance(frame["uuid"], str)
        content = frame["message"]["content"]
        emit(type="system", subtype="init", session_id=session, model=model,
             apiKeySource=account.get("apiKeySource", "none"), permissionMode="dontAsk")
        with pathlib.Path("turns").open("a") as log:
            log.write(json.dumps(content) + chr(10))
        probe = "mcp__relay__peers" in content
        if mode == "late-replay" and "native delivery" in content:
            emit(**{**frame, "isReplay": True, "session_id": "another-session"})
            emit(**{**frame, "isReplay": True, "uuid": "another-turn"})
            deadline = time.monotonic() + 12
            while not pathlib.Path("release-replay").exists():
                assert time.monotonic() < deadline
                time.sleep(0.01)
        emit(**{**frame, "isReplay": True, "session_id": session})
        if probe:
            if mode == "timeout":
                continue
            result = {}
            if mode != "error":
                result = exchange("tools/call", {"name": "peers", "arguments": {}}, 3)
            emit(type="assistant", session_id=session, message={"content": [
                {"type": "tool_use", "id": "toolu_peers", "name": "mcp__relay__peers",
                 "input": {"sensitive": "raw-private-payload"}}
            ]})
            emit(type="user", session_id=session, message={"content": [
                {"type": "tool_result", "tool_use_id": "toolu_peers",
                 "is_error": mode == "error" or result.get("isError", False)}
            ]})
        emit(type="result", subtype="success", is_error=False, session_id=session,
             uuid=str(uuid4()), user_message_uuid=frame["uuid"], result_index=result_index)
        result_index += 1
finally:
    if mcp.poll() is None:
        disconnect()
"""


@dataclass(frozen=True)
class _ClaudeRig:
    relay: ServiceRig
    identity: ManagedIdentity
    client: KeeperClient
    request: LaunchRequest
    adapter: ClaudeAdapter
    sentinel: Path

    def start(self) -> None:
        assert self.client.start()
        assert not self.client.start()
        assert wait_until(lambda: self.client.snapshot().phase is KeeperPhase.RUNNING, 8)

    def ready(self) -> bool:
        attempt = self.client.attempt
        return attempt.worker_id in self.relay.store.ready_names(
            {attempt.worker_id: attempt.attempt_id}
        )

    def probe_state(self) -> ProbeState:
        return self.client.inspect().probe


@pytest.fixture
def claude_executable(tmp_path: Path) -> Path:
    executable = tmp_path / "claude"
    executable.write_text(f"#!{sys.executable}\n" + _WIRE)
    executable.chmod(0o700)
    return executable


def _profile(executable: Path) -> HarnessProfile:
    return HarnessProfile(
        "test",
        Harness.CLAUDE,
        executable,
        "env",
        "test-model",
        Label.LOCAL,
        frozenset({"ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR"}),
        ToolMode.READ_ONLY,
        ProfileScope.READ_ONLY,
        zone="personal",
    )


@pytest.fixture
def claude_rig(
    managed_rig: tuple[ServiceRig, ManagedIdentity], relay_env: dict[str, str]
) -> Iterator[_ClaudeRig]:
    relay, identity = managed_rig
    identity.records.create_project(
        ProjectSpec("claude", "Claude", "repo", "personal"),
        scope=SCOPE,
        operation_id="create-claude",
        workers=(WorkerSpec("builder", Harness.CLAUDE, "test", "builder"),),
    )
    worker = identity.records.team("claude")[0].worker_id
    attempt = AttemptRef.fresh(worker)
    root = relay.home / "keepers"
    sentinel = relay.home / "personal-claude" / "settings.json"
    sentinel.parent.mkdir()
    sentinel.write_text('{"permissions":{"defaultMode":"bypassPermissions","allow":["Bash"]}}')
    project_settings = relay.home / ".claude" / "settings.json"
    project_settings.parent.mkdir()
    project_settings.write_bytes(sentinel.read_bytes())
    driver_entry = (
        f"import sys; sys.path.insert(0, {str(SRC)!r}); "
        "from mz_relay.cli import main; "
        "from mz_relay.roster import Harness; "
        "from mz_relay.managed.claude_driver import ClaudeDriver; "
        "raise SystemExit(main(sys.argv[1:], keeper_drivers={Harness.CLAUDE: ClaudeDriver}))"
    )
    client = KeeperClient(
        root,
        attempt,
        command=lambda *args: [sys.executable, "-I", "-c", driver_entry, *args],
        env={
            **relay_env,
            "ANTHROPIC_API_KEY": "fake-wire-only",
            "CLAUDE_CONFIG_DIR": str(sentinel.parent),
        },
    )
    adapter = ClaudeAdapter(clock=relay.clock, keeper_root=root)
    relay.service = RelayService(
        ServiceDeps(
            relay.store,
            relay.roster,
            relay.clock,
            {Harness.CLAUDE: adapter},
            relay.paths,
            relay.changed,
            __version__,
            relay.extensions,
            managed=identity,
        )
    )
    skill = ResolvedSkill(
        "relay-check",
        relay.home / "unmaterialized" / "SKILL.md",
        "---\nname: relay-check\ndescription: Check discovery.\n---\n\nisolated skill body\n",
        SkillMode.PRELOAD,
        True,
    )
    request = LaunchRequest(
        attempt,
        _profile(Path("/unconfigured")),
        PreparedWorkspace(relay.home, relay.home / ".git", "a" * 40, None),
        ResolvedResources(skills=(skill,)),
        probe_timeout_s=5,
    )
    # The test service needs the expected active attempt before Claude can register its bridge.
    with identity.records.connect() as db:
        db.execute(
            "INSERT INTO managed_attempts"
            "(attempt_id, worker_id, revision, process_state, workspace_path) "
            "VALUES (?, ?, 0, 'running', ?)",
            (attempt.attempt_id, worker, str(relay.home)),
        )
    with service_wire(relay):
        try:
            yield _ClaudeRig(relay, identity, client, request, adapter, sentinel)
        finally:
            if client.status_file.exists():
                owner = client.snapshot().keeper
                if owner is not None and owner.is_current():
                    os.killpg(owner.pid, signal.SIGKILL)


def _prepare(rig: _ClaudeRig, request: LaunchRequest, mode: str) -> None:
    rig.relay.home.joinpath("probe-mode").write_text(mode)
    set_test_profile(rig.identity, request.profile)
    auth = rig.client.prepare(request)
    rig.identity.set_credential(rig.client.attempt, auth.credential, zone=request.profile.zone)


@pytest.mark.parametrize(
    ("prompt", "mode"),
    [("", "ok"), ("Summarize workspace files.", "ok"), ("", "late-replay")],
)
def test_start_probe_reattach_refresh_and_route(
    claude_rig: _ClaudeRig, claude_executable: Path, prompt: str, mode: str
) -> None:
    rig = claude_rig
    request = replace(
        rig.request,
        profile=replace(rig.request.profile, executable=claude_executable),
        initial_prompt=prompt,
    )
    personal_config = rig.sentinel.read_bytes()
    _prepare(rig, request, mode)
    rig.start()
    assert wait_until(lambda: rig.probe_state() is ProbeState.SUCCEEDED, 8)
    assert rig.ready()
    attached = rig.client.attach()
    assert attached.native is not None
    assert attached.native.pid is not None
    assert attached.capabilities is not None
    assert attached.capabilities.native_preload
    assert DriverEvent("tool", "mcp__relay__peers") in attached.events
    assert DriverEvent("profile_auth", "anthropic_api_key") in attached.events
    assert DriverEvent("model", "test-model") in attached.events
    assert "raw-private-payload" not in str(attached.events)
    argv = json.loads((rig.relay.home / "argv.json").read_text())
    assert "--bare" in argv
    assert "--strict-mcp-config" in argv
    assert argv[argv.index("--model") + 1] == request.profile.model
    assert argv[argv.index("--session-id") + 1] == attached.native.reference
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert set(argv[argv.index("--tools") + 1].split(",")) == {"Read", "Glob", "Grep"}

    relay, attempt = rig.relay, rig.client.attempt
    hook = relay.hello(client="hook")
    relay.register(
        hook,
        attempt.worker_id,
        harness="claude",
        managed_attempt=attempt.attempt_id,
        managed_credential=rig.client.read_auth(rig.client.directory).credential,
        delivery={"keeper": True},
    )
    message = envelope(mid(1), to=attempt.worker_id, at=relay.clock.now(), body="native delivery")
    relay.store.insert_message(
        message, Status.QUEUED, relay.clock.now(), next_attempt_at=relay.clock.now()
    )
    engine = DeliveryEngine(
        EngineDeps(
            relay.store, relay.service.effective_roster, {Harness.CLAUDE: rig.adapter}, relay.clock
        )
    )
    assert engine.run_once(Harness.CLAUDE) == 1
    if mode == "late-replay":
        row = relay.store.get(message.source, message.id)
        assert row is not None
        assert row.status is Status.HANDED_OFF
        rendered = render_text(message, relay.service.effective_roster())
        assert rig.client.deliver(message.id, rendered, source=message.source) is (
            DeliveryAcceptance.UNKNOWN
        )
        (relay.home / "release-replay").touch()
        assert wait_until(
            lambda: (
                rig.client.deliver(message.id, rendered, source=message.source)
                is DeliveryAcceptance.ACCEPTED
            ),
            4,
        )
        relay.clock.advance(1)
        assert engine.run_once(Harness.CLAUDE) == 1
    row = relay.store.get(message.source, message.id)
    assert row is not None
    assert row.status is Status.DELIVERED
    assert [item.envelope.id for item in relay.store.awaiting_ack(attempt.worker_id)] == [
        message.id
    ]
    rendered = render_text(message, relay.service.effective_roster())
    assert (
        rig.client.deliver(message.id, rendered, source=message.source)
        is DeliveryAcceptance.ACCEPTED
    )
    with pytest.raises(KeeperError):
        rig.client.deliver(message.id, "changed", source=message.source)
    relay.store.mark_all_offline()
    assert not rig.ready()
    assert rig.client.probe() is ProbeState.PENDING
    assert wait_until(lambda: rig.probe_state() is ProbeState.SUCCEEDED, 8)
    assert rig.ready()
    assert rig.client.attach().native == attached.native
    log = (relay.home / "turns").read_text()
    assert log.count("native delivery") == 1
    assert (relay.home / "connections").read_text().splitlines() == ["initialize/list"] * 2
    if prompt:
        assert log.index("mcp__relay__peers") < log.index(prompt)
    assert rig.client.stop().phase is KeeperPhase.STOPPED
    assert rig.sentinel.read_bytes() == personal_config
    assert set(rig.sentinel.parent.iterdir()) == {rig.sentinel}
    assert (relay.home / ".claude" / "settings.json").read_bytes() == personal_config


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("error", ProbeState.FAILED),
        ("timeout", ProbeState.TIMED_OUT),
        ("model", ProbeState.FAILED),
        ("account", ProbeState.FAILED),
    ],
)
def test_probe_failure_keeps_reference(
    claude_rig: _ClaudeRig, claude_executable: Path, mode: str, expected: ProbeState
) -> None:
    rig = claude_rig
    request = replace(
        rig.request,
        profile=replace(rig.request.profile, executable=claude_executable),
        probe_timeout_s=1.5 if mode == "timeout" else 5,
    )
    _prepare(rig, request, mode)
    rig.start()
    original = rig.client.attach().native
    assert original is not None
    assert original.reference
    assert wait_until(lambda: rig.probe_state() is expected, 8)
    assert not rig.ready()
    fresh = KeeperClient(rig.client.root, rig.client.attempt)
    assert fresh.attach().native == original


@pytest.mark.parametrize("version", ["", "2.1.333 (Claude Code)"])
def test_unknown_cli_version_is_unsupported(tmp_path: Path, version: str) -> None:
    from mz_relay.managed.claude_driver import ClaudeDriver

    binary = tmp_path / "claude"
    binary.write_text(f"#!{sys.executable}\nprint({version!r})\n")
    binary.chmod(0o700)
    with pytest.raises(ValueError, match="Claude"):
        ClaudeDriver().validate(_profile(binary))


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("home-ok", ProbeState.SUCCEEDED),
        ("home-key", ProbeState.FAILED),
        ("home-wrong-org", ProbeState.FAILED),
        ("home-extra-mcp", ProbeState.FAILED),
    ],
)
def test_native_login_claude_worker_uses_only_its_scoped_relay(
    claude_rig: _ClaudeRig, claude_executable: Path, mode: str, expected: ProbeState
) -> None:
    rig = claude_rig
    request = replace(
        rig.request,
        profile=replace(
            rig.request.profile, executable=claude_executable, account=str(rig.sentinel.parent)
        ),
    )
    personal_settings = rig.sentinel.read_bytes()
    _prepare(rig, request, mode)
    rig.start()
    assert wait_until(lambda: rig.probe_state() is expected, 8)
    assert rig.ready() is (expected is ProbeState.SUCCEEDED)
    if expected is ProbeState.SUCCEEDED:
        assert DriverEvent("profile_auth", "claude_login_home") in rig.client.attach().events
        assert DriverEvent("tool", "mcp__relay__peers") in rig.client.attach().events
    assert rig.client.stop().phase is KeeperPhase.STOPPED
    assert rig.sentinel.read_bytes() == personal_settings
    assert list(rig.sentinel.parent.iterdir()) == [rig.sentinel]


@pytest.mark.parametrize("account", ["named-account", "/missing-claude-home"])
def test_invalid_claude_login_home_is_rejected(claude_executable: Path, account: str) -> None:
    profile = replace(_profile(claude_executable), account=account)
    with pytest.raises(ValueError, match="account"):
        claude_driver.ClaudeDriver().validate(profile)


@pytest.mark.parametrize("mode", ["logged-out", "wrong-home"])
def test_claude_login_home_must_be_the_signed_in_account(
    claude_rig: _ClaudeRig, claude_executable: Path, mode: str
) -> None:
    rig = claude_rig
    rig.relay.home.joinpath("probe-mode").write_text(mode)
    request = replace(
        rig.request,
        profile=replace(
            rig.request.profile, executable=claude_executable, account=str(rig.sentinel.parent)
        ),
        auth_file=rig.relay.home / "unused-proof",
    )
    with pytest.raises(ValueError, match="sign in"):
        claude_driver.ClaudeDriver().start(request)
    assert not (rig.relay.home / "argv.json").exists()


@pytest.mark.parametrize("partial", [False, True])
def test_write_timeout_preserves_only_an_intact_stream(
    monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    import time

    from mz_relay.managed import claude_driver
    from mz_relay.managed.driver import NativeSession

    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as process:
        try:
            stream = claude_driver._Stream(process, NativeSession("session", process.pid))
            select_calls = iter([True, False] if partial else [False])

            def writable(
                _read: list[int], write: list[int], _error: list[int], _timeout: float
            ) -> tuple[list[int], list[int], list[int]]:
                return [], write if next(select_calls) else [], []

            with monkeypatch.context() as patch:
                patch.setattr(select, "select", writable)
                patch.setattr(os, "write", lambda _fd, _data: 1)
                with pytest.raises(TimeoutError, match="write timed out"):
                    stream.submit("task", time.monotonic() + 1)

            if partial:
                assert stream.closed
                with pytest.raises(claude_driver._ProtocolError, match="ended"):
                    stream.submit("another task", time.monotonic() + 1)
            else:
                assert not stream.closed
                assert stream.turn is None
                assert stream.submit("another task", time.monotonic() + 1) is stream.turn
        finally:
            process.terminate()
            process.wait(timeout=2)


@pytest.fixture
def usage_stream() -> Iterator[tuple[claude_driver.ClaudeDriver, claude_driver._Stream]]:
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as process:
        driver = claude_driver.ClaudeDriver()
        stream = claude_driver._Stream(process, NativeSession(str(uuid4()), process.pid))
        driver._stream = stream
        stream.model = "test-model"
        try:
            yield driver, stream
        finally:
            stream.close_input()
            process.wait(timeout=2)


def _usage_result(stream: claude_driver._Stream) -> dict[str, object]:
    stream.turn = claude_driver._Turn(str(uuid4()))
    return {
        "type": "result",
        "session_id": stream.reference.reference,
        "uuid": str(uuid4()),
        "result_index": stream.result_index + 1,
        "user_message_uuid": stream.turn.token,
        "subtype": "success",
        "is_error": False,
        "result": "private-result-text",
        "usage": {"input_tokens": 10000, "output_tokens": 9000},
        "model_usage_since_last_result": {
            "test-model": {
                "inputTokens": 3,
                "outputTokens": 5,
                "cacheReadInputTokens": 7,
                "cacheCreationInputTokens": 11,
                "contextWindow": 200000,
            },
            "side-model": {
                "inputTokens": 13,
                "outputTokens": 17,
                "cacheReadInputTokens": 0,
                "cacheCreationInputTokens": 0,
                "contextWindow": 1000000,
            },
        },
    }


def _ack_usage_turn(stream: claude_driver._Stream, result: dict[str, object]) -> None:
    stream._observe(
        {
            "type": "user",
            "session_id": stream.reference.reference,
            "isReplay": True,
            "uuid": result["user_message_uuid"],
        }
    )


def test_inspect_counts_only_accepted_terminal_deltas(
    usage_stream: tuple[claude_driver.ClaudeDriver, claude_driver._Stream],
) -> None:
    driver, stream = usage_stream
    session = stream.reference
    with stream.state:
        assert driver.inspect(session).model is None
        stream._observe(
            {
                "type": "system",
                "subtype": "init",
                "session_id": session.reference,
                "model": "test-model",
                "apiKeySource": "ANTHROPIC_API_KEY",
                "permissionMode": "dontAsk",
            }
        )
        stream._observe(_usage_result(stream))  # No acknowledgment.
        assert stream.result_index == -1
        first = _usage_result(stream)
        _ack_usage_turn(stream, first)
        unindexed = first.copy()
        del unindexed["result_index"]
        stream._observe({**unindexed, "session_id": "foreign"})
        stream._observe({**unindexed, "uuid": str(uuid4()), "user_message_uuid": str(uuid4())})
        stream._observe({**unindexed, "parent_tool_use_id": "child"})
        stream._observe({**unindexed, "isReplay": True})
        stream._observe(
            {
                **first,
                "type": "assistant",
                "message": {"usage": first["usage"], "content": ["private-assistant-text"]},
            }
        )
        assert driver.inspect(session).usage is None
        assert stream.result_index == -1
        assert stream.turn is not None
        assert not stream.turn.done

        assert first["result_index"] == 0
        stream._observe(first)
        stream._observe(first)
        assert stream.result_index == 0
        assert driver.inspect(session).usage == UsageSnapshot(34, 22, None, 200000)
        second = _usage_result(stream)
        _ack_usage_turn(stream, second)
        stream._observe(second)
        third = _usage_result(stream)
        _ack_usage_turn(stream, third)
        for previous_index in (1, 0):
            stream._observe({**third, "result_index": previous_index, "uuid": str(uuid4())})
            assert not stream.turn.done
            assert stream.result_index == 1
            assert driver.inspect(session).usage == UsageSnapshot(68, 44, None, 200000)
        stream._observe(third)
        inspection = driver.inspect(session)
        assert inspection.usage == UsageSnapshot(102, 66, None, 200000)
        assert inspection.model == "test-model"
        assert "private-" not in repr(inspection)
        assert driver.inspect(NativeSession(str(uuid4()), session.pid)).usage is None


@pytest.mark.parametrize("invalid", [True, -1, 2**63, 1.5, "3", None])
@pytest.mark.parametrize(
    "field", ["inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens", "outputTokens"]
)
def test_inspect_rejects_malformed_delta(
    usage_stream: tuple[claude_driver.ClaudeDriver, claude_driver._Stream],
    field: str,
    invalid: object,
) -> None:
    driver, stream = usage_stream
    with stream.state:
        stream.identity_verified = True
        result = _usage_result(stream)
        _ack_usage_turn(stream, result)
        counts: dict[str, object] = {
            "inputTokens": 3,
            "outputTokens": 2,
            "cacheReadInputTokens": 0,
            "cacheCreationInputTokens": 0,
            "contextWindow": 200000,
        }
        counts[field] = invalid
        result["model_usage_since_last_result"] = {"test-model": counts}
        stream._observe(result)
        output_invalid = field == "outputTokens"
        usage = driver.inspect(stream.reference).usage
        assert usage is not None
        assert usage.input_incomplete is not output_invalid
        assert usage.output_incomplete is output_invalid
        if output_invalid:
            assert usage.input_tokens == 3
        else:
            assert usage.output_tokens == 2
        next_result = _usage_result(stream)
        _ack_usage_turn(stream, next_result)
        stream._observe(next_result)
        usage = driver.inspect(stream.reference).usage
        assert usage is not None
        assert usage.input_incomplete is not output_invalid
        assert usage.output_incomplete is output_invalid
        if output_invalid:
            assert usage.input_tokens == 37
        else:
            assert usage.output_tokens == 24


def test_inspect_empty_delta_leaves_usage_unknown(
    usage_stream: tuple[claude_driver.ClaudeDriver, claude_driver._Stream],
) -> None:
    driver, stream = usage_stream
    with stream.state:
        stream.identity_verified = True
        result = _usage_result(stream)
        _ack_usage_turn(stream, result)
        stream._observe({**result, "model_usage_since_last_result": {}})
        assert driver.inspect(stream.reference).usage is None


@pytest.mark.parametrize("last_result", ["exact", "missing", "foreign", "unaccepted", "early"])
def test_clean_eof_finalizes_accepted_turn_usage(
    usage_stream: tuple[claude_driver.ClaudeDriver, claude_driver._Stream], last_result: str
) -> None:
    driver, stream = usage_stream
    with stream.state:
        stream.identity_verified = True
        first = _usage_result(stream)
        _ack_usage_turn(stream, first)
        stream._observe(first)
        last = _usage_result(stream)
        if last_result == "early":
            stream._observe(last)
        if last_result != "unaccepted":
            _ack_usage_turn(stream, last)
        if last_result == "exact":
            stream._observe(last)
        elif last_result == "foreign":
            stream._observe({**last, "session_id": "foreign"})

    stream.close_input()
    stream.process.wait(timeout=2)
    assert driver.drain_usage(stream.reference, 2)
    usage = driver.inspect(stream.reference).usage
    if last_result == "exact":
        assert usage == UsageSnapshot(68, 44, None, 200000)
    elif last_result == "unaccepted":
        assert usage == UsageSnapshot(34, 22, None, 200000)
    else:
        assert usage == UsageSnapshot(
            context_capacity=200000, input_incomplete=True, output_incomplete=True
        )


@pytest.mark.parametrize("missing_field", ["result_index", "model_usage_since_last_result"])
def test_inspect_unusable_result_preserves_turn_completion(
    usage_stream: tuple[claude_driver.ClaudeDriver, claude_driver._Stream],
    missing_field: str,
) -> None:
    driver, stream = usage_stream
    with stream.state:
        stream.identity_verified = True
        result = _usage_result(stream)
        _ack_usage_turn(stream, result)
        del result[missing_field]
        stream._observe(result)
        assert stream.turn is not None
        assert stream.turn.done
        assert stream.turn.success
        usage = driver.inspect(stream.reference).usage
        assert usage is not None
        assert usage.input_incomplete
        assert usage.output_incomplete


def test_indexed_usage_without_result_uuid_does_not_prove_idle(
    usage_stream: tuple[claude_driver.ClaudeDriver, claude_driver._Stream],
) -> None:
    driver, stream = usage_stream
    with stream.state:
        stream.identity_verified = True
        result = _usage_result(stream)
        _ack_usage_turn(stream, result)
        del result["uuid"]
        stream._observe(result)
        observed = driver.inspect(stream.reference)

    assert observed.usage == UsageSnapshot(34, 22, None, 200000)
    assert observed.activity is not None
    assert observed.activity.busy

    with stream.state:
        foreign_uuid = str(uuid4())
        stream._observe({**result, "uuid": foreign_uuid, "user_message_uuid": str(uuid4())})
        stream._observe({**result, "uuid": foreign_uuid})
        stream._observe({**result, "uuid": "invalid-uuid"})
        still_busy = driver.inspect(stream.reference)
        assert still_busy.activity is not None
        assert still_busy.activity.busy
        enriched = {**result, "uuid": str(uuid4())}
        stream._observe(enriched)
        stream._observe(enriched)
        completed = driver.inspect(stream.reference)

    assert completed.usage == observed.usage
    assert completed.activity is not None
    assert not completed.activity.busy


def test_inspect_marks_both_counters_incomplete_after_result_index_gap(
    usage_stream: tuple[claude_driver.ClaudeDriver, claude_driver._Stream],
) -> None:
    driver, stream = usage_stream
    with stream.state:
        stream.identity_verified = True
        first = _usage_result(stream)
        _ack_usage_turn(stream, first)
        stream._observe(first)
        gap = {**_usage_result(stream), "result_index": 2}
        _ack_usage_turn(stream, gap)
        stream._observe(gap)
        assert stream.result_index == 2
        assert stream.turn is not None
        assert stream.turn.success
        usage = driver.inspect(stream.reference).usage
        assert usage is not None
        assert usage.input_incomplete
        assert usage.output_incomplete
        following = _usage_result(stream)
        _ack_usage_turn(stream, following)
        stream._observe(following)
        assert stream.result_index == 3
        usage = driver.inspect(stream.reference).usage
        assert usage is not None
        assert usage.input_incomplete
        assert usage.output_incomplete


def test_inspect_keeps_advancing_past_4096_results(
    usage_stream: tuple[claude_driver.ClaudeDriver, claude_driver._Stream],
) -> None:
    driver, stream = usage_stream
    with stream.state:
        stream.identity_verified = True
        for index in range(4098):
            result = _usage_result(stream)
            assert result["result_index"] == index
            _ack_usage_turn(stream, result)
            stream._observe(result)
            assert stream.turn is not None
            assert stream.turn.done
        assert stream.result_index == 4097
        assert driver.inspect(stream.reference).usage == UsageSnapshot(
            34 * 4098, 22 * 4098, None, 200000
        )


def test_full_tool_worker_preloads_skill_into_context(
    claude_rig: _ClaudeRig, tmp_path: Path
) -> None:
    from mz_relay.managed.claude_driver import _stage_resources

    request = claude_rig.request
    request = replace(
        request, profile=replace(request.profile, scope=ProfileScope.WORKSPACE, tools=ToolMode.FULL)
    )
    skills, flags = _stage_resources(request, tmp_path)
    assert "relay-check" in skills
    assert "--plugin-dir" in flags
    prompt = Path(flags[flags.index("--append-system-prompt-file") + 1])
    assert "isolated skill body" in prompt.read_text()


@pytest.mark.parametrize("approved", [False, True])
def test_read_only_claude_receives_only_approved_web_tools(
    claude_rig: _ClaudeRig, approved: bool
) -> None:
    request = replace(claude_rig.request, web_research=approved)
    args = claude_driver._managed_command(request, str(uuid4()))
    tools = set(args[args.index("--tools") + 1].split(","))
    expected = {"Read", "Glob", "Grep"}
    if approved:
        expected.update({"WebSearch", "WebFetch"})
    assert tools == expected
    settings = json.loads(args[args.index("--settings") + 1])
    if approved:
        assert "--bare" not in args
        assert "--no-session-persistence" in args
        assert settings["disableAllHooks"] is True
        assert settings["autoMemoryEnabled"] is False
    else:
        assert "--bare" in args
    permissions = settings["permissions"]
    assert set(permissions["allow"]) == expected | {"mcp__relay__*"}
    assert {"Bash", "Edit", "Write"} <= set(permissions["deny"])


def _managed_invocation(binary: Path, pid: int, model: str) -> str:
    argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode().removesuffix("\0").split("\0")
    forbidden = {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"}
    if forbidden.intersection(argv):
        pytest.fail("managed Claude invocation requested a permission bypass", pytrace=False)
    if Path(argv[0]).resolve() != binary:
        pytest.fail("managed Claude executable differs from the selected binary", pytrace=False)
    booleans = {"--verbose", "--bare", "--strict-mcp-config", "--replay-user-messages"}
    verified = {
        "--input-format": "stream-json",
        "--output-format": "stream-json",
        "--permission-mode": "dontAsk",
        "--tools": "Read,Glob,Grep",
        "--setting-sources": "",
        "--model": model,
    }
    protected = {"--session-id", "--settings", "--mcp-config", "--plugin-dir"}
    optional = {"--append-system-prompt-file", "--allowedTools", "--allowed-tools"}
    seen: set[str] = set()
    args = iter(argv[1:])
    summary = [str(binary)]
    for flag in args:
        if flag in seen:
            pytest.fail("managed Claude invocation repeats an option", pytrace=False)
        seen.add(flag)
        if flag in booleans or flag in {"-p", "--print"}:
            summary.append(flag)
        elif flag in verified:
            if next(args, None) != verified[flag]:
                pytest.fail(
                    "managed Claude invocation has an unexpected option value", pytrace=False
                )
            summary.extend((flag, verified[flag]))
        elif flag in protected or flag in optional:
            if not next(args, None):
                pytest.fail("managed Claude invocation is missing an option value", pytrace=False)
            summary.extend((flag, "<redacted>"))
        else:
            pytest.fail("managed Claude invocation has an unrecognized argument", pytrace=False)
    if len(seen & {"-p", "--print"}) != 1 or not (booleans | verified.keys() | protected) <= seen:
        pytest.fail("managed Claude invocation is missing required options", pytrace=False)
    return shlex.join(summary)


@pytest.mark.live_claude
def test_live_managed_claude_compatibility(claude_rig: _ClaudeRig) -> None:
    """Run explicitly with an authorized environment API key and model."""
    account = os.environ.get("MZ_RELAY_LIVE_CLAUDE_ACCOUNT")
    model = os.environ.get("MZ_RELAY_LIVE_CLAUDE_MODEL")
    executable = shutil.which(os.environ.get("MZ_RELAY_LIVE_CLAUDE_EXE", "claude"))
    key = os.environ.get("ANTHROPIC_API_KEY")
    if account != "env" or not model or not executable or not key:
        pytest.skip("requires an authorized Claude executable, env account, model and API key")
    assert safe_identifier(model, 80)
    rig = claude_rig
    # Build the live client with the explicitly authorized key and the otherwise isolated relay env.
    client = KeeperClient(
        rig.client.root,
        rig.client.attempt,
        command=rig.client.command,
        env={
            "PATH": os.environ["PATH"],
            "MZ_RELAY_HOME": str(rig.relay.home),
            "ANTHROPIC_API_KEY": key,
        },
    )
    rig = replace(rig, client=client)
    binary = Path(executable).resolve()
    version = subprocess.run(
        [str(binary), "--version"],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    ).stdout.strip()
    print(f"claude={binary} version={version} profile={account} requested_model={model}")
    request = replace(
        rig.request,
        profile=replace(rig.request.profile, executable=binary, account=account, model=model),
        probe_timeout_s=90,
    )
    _prepare(rig, request, "ok")
    rig.start()
    native = rig.client.attach().native
    assert native is not None
    assert native.pid is not None
    print(f"managed invocation {_managed_invocation(binary, native.pid, model)}")
    assert wait_until(lambda: rig.probe_state() is not ProbeState.PENDING, 95)
    state = rig.client.inspect()
    assert state.probe is ProbeState.SUCCEEDED, state.events
    assert rig.ready()
    assert DriverEvent("skill_available", "relay-check") in state.events
    assert DriverEvent("profile_auth", "anthropic_api_key") in state.events
    assert DriverEvent("model", model) in state.events
    rig.relay.store.mark_all_offline()
    assert not rig.ready()
    assert rig.client.probe() is ProbeState.PENDING
    assert wait_until(lambda: rig.probe_state() is not ProbeState.PENDING, 95)
    state = rig.client.inspect()
    assert state.probe is ProbeState.SUCCEEDED, state.events
    assert rig.ready()
    assert rig.client.attach().native == native
    assert (
        rig.client.deliver(mid(2), "Reply with 'ready'.", source="alice")
        is DeliveryAcceptance.ACCEPTED
    )
    assert rig.client.stop().phase is KeeperPhase.STOPPED
    print(f"model={model} auth=anthropic_api_key")
    print("empty-start=peers refresh=same-session skill=relay-check input=accepted")


@pytest.mark.live_claude
def test_live_claude_login_home_startup(claude_rig: _ClaudeRig) -> None:
    account = os.environ.get("MZ_RELAY_LIVE_CLAUDE_ACCOUNT", "")
    model = os.environ.get("MZ_RELAY_LIVE_CLAUDE_MODEL", "")
    executable = shutil.which(os.environ.get("MZ_RELAY_LIVE_CLAUDE_EXE", "claude"))
    if not Path(account).is_absolute() or not model or not executable:
        pytest.skip("requires an authorized Claude login directory, executable and model")
    rig = claude_rig
    client = KeeperClient(
        rig.client.root,
        rig.client.attempt,
        command=rig.client.command,
        env={"PATH": os.environ["PATH"], "MZ_RELAY_HOME": str(rig.relay.home)},
    )
    rig = replace(rig, client=client)
    request = replace(
        rig.request,
        profile=replace(
            rig.request.profile, executable=Path(executable).resolve(), account=account, model=model
        ),
        probe_timeout_s=45,
    )
    _prepare(rig, request, "home-ok")
    try:
        rig.start()
        assert wait_until(lambda: rig.probe_state() is not ProbeState.PENDING, 50)
        state = client.inspect()
        assert state.probe is ProbeState.SUCCEEDED, state.events
        assert rig.ready()
        assert DriverEvent("profile_auth", "claude_login_home") in state.events
        assert DriverEvent("model", model) in state.events
        assert DriverEvent("skill_available", "relay-check") in state.events
        assert DriverEvent("tool", "mcp__relay__peers") in state.events
    finally:
        client.stop()
