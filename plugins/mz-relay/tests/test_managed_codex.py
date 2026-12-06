"""Managed Codex acceptance at the App Server wire and real relay stdio boundaries."""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from mz_relay.envelope import Status
from mz_relay.errors import RelayError
from mz_relay.managed.config import HarnessProfile, ProfileScope
from mz_relay.managed.contracts import AttemptRef, GrantSet, ProjectSpec, SkillMode, WorkerAction
from mz_relay.managed.driver import (
    DeliveryAcceptance,
    DeliveryRequest,
    LaunchRequest,
    NativeSession,
    ProbeRequest,
    ProbeState,
    UsageSnapshot,
    wire_items,
    wire_object,
    wire_text,
)
from mz_relay.managed.keeper_client import KeeperClient, KeeperPhase, KeeperStatus, ProcessIdentity
from mz_relay.managed.resources import ResolvedGuide, ResolvedResources, ResolvedSkill
from mz_relay.managed.workspace import PreparedWorkspace
from mz_relay.presence import ORCHESTRATOR_AUTH_FILE
from mz_relay.roster import Harness, Label, ToolMode
from mz_relay.store import StatusChange
from relay_rig import SRC, ServiceRig, envelope, wait_until
from test_managed_identity import SCOPE, WORKER, compose_service, set_test_profile
from test_managed_identity import managed_rig as managed_rig
from test_managed_mcp import service_wire

if TYPE_CHECKING:
    from mz_relay.identity import ManagedIdentity
    from mz_relay.managed.driver import HarnessDriver

THREAD = "fake-codex-thread"
MODEL = "fixture-model"
WAIT = 8.0
CANARY = "fixture-private-account-data"
FIRST_PROMPT = "Summarize the guide."
SKILL_PATH = Path(".agents/skills/fixture-skill/SKILL.md")


def _reply(rid: object, result: object) -> None:
    print(json.dumps({"id": rid, "result": result}), flush=True)


def _event(method: str, params: object) -> None:
    print(json.dumps({"method": method, "params": params}), flush=True)


class _FakeAppServer:
    """Native-side fixture. Only App Server requests can cause MCP traffic."""

    def __init__(self) -> None:
        self.home = Path(os.environ["CODEX_HOME"])
        self.scenario = (self.home / "scenario").read_text()
        self.mcp: subprocess.Popen[str] | None = None
        self.server: dict[str, object] = {}
        self.tools: dict[str, object] = {}
        self.turns = 0
        self.initialized = False
        self.handshake = False
        self.permission = ""
        self.record("spawned")

    def record(self, event: str) -> None:
        with (self.home / "observed").open("a") as log:
            log.write(event + "\n")

    def call_stdio(self, method: str, params: object, *, notify: bool = False) -> dict[str, object]:
        child = self.mcp
        assert child is not None
        assert child.stdin is not None
        assert child.stdout is not None
        rpc = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            rpc["id"] = 1
        child.stdin.write(json.dumps(rpc) + "\n")
        child.stdin.flush()
        return (
            {}
            if notify
            else wire_object(wire_object(json.loads(child.stdout.readline()))["result"])
        )

    def close_mcp(self) -> None:
        if self.mcp is not None:
            self.mcp.terminate()
            self.mcp.wait(timeout=2)
            self.mcp = None

    def discover(self) -> dict[str, object]:
        if self.mcp is None:
            argv = [wire_text(self.server["command"])]
            argv.extend(map(wire_text, wire_items(self.server["args"])))
            env = {
                key: os.environ[key]
                for key in map(wire_text, wire_items(self.server.get("env_vars", [])))
                if key in os.environ
            }
            env.update(
                {
                    key: wire_text(value)
                    for key, value in wire_object(self.server.get("env", {})).items()
                }
            )
            self.mcp = subprocess.Popen(
                argv,
                env=env,
                cwd=wire_text(self.server["cwd"]),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            initialized = self.call_stdio("initialize", {"protocolVersion": "2025-06-18"})
            self.call_stdio("notifications/initialized", {}, notify=True)
            advertised = map(wire_object, wire_items(self.call_stdio("tools/list", {})["tools"]))
            names: dict[str, object] = {wire_text(tool["name"]): tool for tool in advertised}
            self.record("mcp/raw-catalog:" + ",".join(sorted(names)))
            allowed = self.server.get("enabled_tools")
            self.tools = (
                names
                if allowed is None
                else {
                    name: names[name]
                    for name in map(wire_text, wire_items(allowed))
                    if name in names
                }
            )
            disabled = self.server.get("disabled_tools", [])
            for name in wire_items(disabled):
                self.tools.pop(wire_text(name), None)
            self.record("mcp/initialized+discovered")
            self.record("mcp/catalog:" + ",".join(sorted(self.tools)))
            return wire_object(initialized["capabilities"])
        return {"tools": {}}

    def thread_metadata(self) -> dict[str, object]:
        return {
            "id": THREAD,
            "sessionId": THREAD,
            "source": "cli",
            "status": {"type": "idle"},
            "cwd": str(Path.cwd()),
            "createdAt": 0,
            "updatedAt": 0,
            "preview": "",
            "cliVersion": "0.172.0",
            "projectId": None,
            "ephemeral": False,
            "modelProvider": "fixture",
            "turns": [],
            "path": str(self.home / "fixture-rollout.jsonl") if self.turns else None,
        }

    def thread(self, params: dict[str, object]) -> dict[str, object]:
        config = wire_object(params["config"])
        self.server = wire_object(wire_object(config["mcp_servers"])["mz-relay"])
        cwd = wire_text(params["cwd"])
        roots = wire_items(params["runtimeWorkspaceRoots"])
        assert Path(cwd) == Path.cwd()
        assert roots == [cwd]
        approval = wire_text(params["approvalPolicy"])
        assert approval == "never"
        assert "default_tools_approval_mode" not in self.server
        assert self.server["tools"] == {
            name: {"approval_mode": "approve"}
            for name in (
                "ack",
                "notes_add",
                "notes_add_links",
                "board_get",
                "board_claim",
                "board_update",
                "board_request_test",
                "board_review",
            )
        }
        model = wire_text(params["model"])
        assert model == MODEL
        permission = wire_text(params["permissions"])
        self.permission = permission
        assert config["default_permissions"] == permission
        policy = wire_object(wire_object(config["permissions"])[permission])
        fs = wire_object(policy["filesystem"])
        read_only = self.scenario == "read-only" or self.scenario.startswith("wrong-read-only-")
        access = "read" if read_only else "write"
        assert fs == {":minimal": "read", ":workspace_roots": {".": access}}
        assert set(policy) == {"filesystem", "network"}
        network = wire_object(policy["network"])["enabled"]
        assert network is False
        if self.scenario == "read-only":
            instructions = wire_text(params["developerInstructions"])
            assert "Follow the reviewed workspace guide." in instructions
        assert ORCHESTRATOR_AUTH_FILE not in os.environ
        assert "U9_UNLISTED_SECRET" not in os.environ
        assert os.getenv("U9_ALLOWED_FIXTURE") == "allowed" or self.scenario != "read-only"
        effective_sandbox = "readOnly" if access == "read" else "workspaceWrite"
        return {
            "thread": self.thread_metadata(),
            "model": "wrong-effective-model" if self.scenario == "wrong-effective-model" else model,
            "modelProvider": "fixture",
            "cwd": cwd,
            "runtimeWorkspaceRoots": ["/other"]
            if self.scenario == "wrong-read-only-roots"
            else roots,
            "approvalPolicy": "on-request"
            if self.scenario == "wrong-read-only-approval"
            else approval,
            "approvalsReviewer": "user",
            "activePermissionProfile": {
                "id": ":workspace" if self.scenario == "wrong-read-only-profile" else permission,
            },
            "sandbox": {
                "type": "workspaceWrite"
                if self.scenario == "wrong-read-only-sandbox"
                else effective_sandbox,
                "networkAccess": True if self.scenario == "wrong-read-only-network" else network,
            },
        }

    def peers(self) -> dict[str, object]:
        result = self.call_stdio("tools/call", {"name": "peers", "arguments": {}})
        self.record("mcp/peers")
        return result

    def completed_item(self, thread: str, turn: object, tool: str) -> None:
        _event(
            "item/completed",
            {
                "threadId": thread,
                "turnId": turn,
                "completedAtMs": 0,
                "item": {
                    "type": "mcpToolCall",
                    "id": f"{turn}-{tool}",
                    "status": "completed",
                    "server": "mz-relay",
                    "tool": tool,
                    "arguments": {"fixture": CANARY},
                },
            },
        )

    def turn(self, rid: object, params: dict[str, object]) -> None:
        assert params.get("model", MODEL) == MODEL
        assert params.get("approvalPolicy", "never") == "never"
        assert "sandboxPolicy" not in params
        assert params.get("permissions") in {None, self.permission}
        assert params.get("runtimeWorkspaceRoots", [str(Path.cwd())]) == [str(Path.cwd())]
        assert params.get("cwd", str(Path.cwd())) == str(Path.cwd())
        inputs = list(map(wire_object, wire_items(params["input"])))
        texts = [wire_text(item["text"]) for item in inputs if item["type"] == "text"]
        assert texts
        assert all(text.strip() for text in texts)
        prompt = "\n".join(texts)
        self.turns += 1
        turn_id = f"turn-{self.turns}"
        turn: dict[str, object] = {"id": turn_id, "items": [], "status": "completed"}
        item_tool = "peers"
        if "peers" in prompt.lower() and "relay" in prompt.lower():
            self.record("bootstrap")
            if self.scenario == "stall-discovery":
                return
            if self.scenario == "mcpServer/tool/call":
                _reply(rid, {"turn": {**turn, "status": "failed"}})
                return
            self.discover()
            assert self.peers().get("isError") is False
        elif self.scenario == "lose-initial-reply":
            assert FIRST_PROMPT in prompt
            self.record("initial-turn-reply-lost")
            return
        elif self.scenario == "reject-initial":
            assert FIRST_PROMPT in prompt
            if self.turns == 1:
                self.record("initial-turn-rejected")
                print(json.dumps({"id": rid, "error": {"code": -32602}}), flush=True)
                return
            self.record("initial-turn-accepted")
        elif self.scenario == "read-only":
            assert FIRST_PROMPT in prompt
            workspace = Path.cwd()
            assert {
                "type": "skill",
                "name": "fixture-skill",
                "path": str(workspace / SKILL_PATH),
            } in inputs
            self.record("initial-prompt+resolved-skill")
        elif "explicit relay ack" in prompt:
            ack = self.call_stdio(
                "tools/call",
                {
                    "name": "ack",
                    "arguments": {"id": "codex-message"},
                },
            )
            assert ack.get("isError") is False
            item_tool = "ack"
        elif self.scenario in {"failed-turn", "interrupted-turn"}:
            assert "accept even if inference fails" in prompt
            _reply(rid, {"turn": {**turn, "status": "inProgress"}})
            turn["status"] = self.scenario.removesuffix("-turn")
            _event("turn/completed", {"threadId": THREAD, "turn": turn})
            return
        elif self.scenario == "lose-turn-response":
            assert "test body" in prompt
            self.record("turn-accepted-without-reply")
        else:
            assert "first native delivery" in prompt
            self.record("ordinary-delivery-body")
            _reply(rid, {"turn": {**turn, "status": "inProgress"}})
            release = self.home / "release-turn"
            assert wait_until(release.exists, 4.0)
        self.completed_item("foreign", "foreign-turn", "foreign")
        self.completed_item(THREAD, turn_id, item_tool)
        _event("turn/completed", {"threadId": THREAD, "turn": turn})
        if not ("first native delivery" in prompt or self.scenario == "lose-turn-response"):
            _reply(rid, {"turn": turn})

    def run(self) -> None:
        try:
            for line in sys.stdin:
                request = wire_object(json.loads(line))
                method = wire_text(request["method"])
                rid = request.get("id")
                raw_params = request.get("params")
                params = wire_object(raw_params) if raw_params is not None else {}
                self.record(method)
                if rid is None:
                    assert method == "initialized"
                    assert self.handshake
                    assert not self.initialized
                    self.initialized = True
                    continue
                if method != "initialize":
                    assert self.initialized
                if method == self.scenario:
                    print(
                        json.dumps({"id": rid, "error": {"code": -32601, "message": CANARY}}),
                        flush=True,
                    )
                    continue
                if method in {
                    "mcpServerStatus/list",
                    "mcpServer/tool/call",
                    "thread/read",
                    "thread/resume",
                    "turn/start",
                }:
                    assert params["threadId"] == THREAD
                match method:
                    case "initialize":
                        assert not self.handshake
                        client = wire_object(params["clientInfo"])
                        assert wire_text(client["name"]).strip()
                        assert wire_text(client["version"]).strip()
                        capabilities = wire_object(params["capabilities"])
                        assert capabilities["experimentalApi"] is True
                        self.handshake = True
                        result: object = {
                            "userAgent": "fixture",
                            "codexHome": str(self.home),
                            "platformFamily": "unix",
                            "platformOs": "linux",
                        }
                    case "account/read":
                        assert not params.get("refreshToken")
                        account = None if self.scenario == "signed-out" else {"type": "apiKey"}
                        result = {"account": account, "requiresOpenaiAuth": True}
                    case "model/list":
                        model = "other" if self.scenario == "missing-model" else MODEL
                        result = {
                            "data": [
                                {
                                    "id": model,
                                    "model": model,
                                    "displayName": model,
                                    "description": "",
                                    "hidden": False,
                                    "isDefault": True,
                                    "defaultReasoningEffort": "medium",
                                    "supportedReasoningEfforts": [],
                                }
                            ],
                            "nextCursor": None,
                        }
                    case "skills/list":
                        assert params["cwds"] == [str(Path.cwd())]
                        registered = (Path.cwd() / SKILL_PATH).is_file()
                        skills = (
                            [
                                {
                                    "enabled": True,
                                    "name": "fixture-skill",
                                    "description": "Fixture skill",
                                    "path": str(Path.cwd() / SKILL_PATH),
                                    "scope": "repo",
                                }
                            ]
                            if registered
                            else []
                        )
                        result = {
                            "data": [{"cwd": str(Path.cwd()), "skills": skills, "errors": []}]
                        }
                    case "thread/start":
                        result = self.thread(params)
                    case "thread/read":
                        assert params.get("includeTurns", False) is False
                        result = {"thread": self.thread_metadata()}
                    case "thread/resume":
                        assert self.turns
                        result = self.thread(params)
                    case "config/mcpServer/reload":
                        if self.mcp is not None and self.mcp.poll() is not None:
                            self.close_mcp()
                        result = {}
                    case "mcpServerStatus/list":
                        assert params["serverName"] == "mz-relay"
                        if self.scenario == "stall-discovery":
                            continue
                        capabilities = self.discover()
                        result = {
                            "data": [
                                {
                                    "name": "mz-relay",
                                    "tools": self.tools,
                                    "authStatus": "unsupported",
                                    "resources": [],
                                    "resourceTemplates": [],
                                    "serverCapabilities": capabilities,
                                }
                            ],
                            "nextCursor": None,
                        }
                    case "mcpServer/tool/call":
                        assert params["server"] == "mz-relay"
                        assert params["tool"] == "peers"
                        assert params.get("arguments", {}) == {}
                        result = self.peers()
                    case "turn/start":
                        self.turn(rid, params)
                        continue
                    case _:
                        raise AssertionError("Unexpected App Server method")
                _reply(rid, result)
                if method == "thread/start" and self.scenario.startswith("wrong-read-only-"):
                    self.record("mutated-settings-response-sent")
        finally:
            self.close_mcp()


@pytest.fixture
def codex_driver() -> HarnessDriver:
    from mz_relay.managed.codex_driver import CodexDriver

    return CodexDriver()


def _keeper_command(*args: str) -> list[str]:
    code = f"""
import os
import sys
from pathlib import Path
sys.path.insert(0, {str(SRC)!r})
from mz_relay.managed.codex_driver import CodexDriver
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.keeper import run_keeper
from mz_relay.roster import Harness
os.environ["U9_UNLISTED_SECRET"] = {CANARY!r}
os.environ["MZ_RELAY_ORCHESTRATOR_AUTH_FILE"] = "/invalid/orchestrator"
drivers = {{Harness.CODEX: CodexDriver}}
raise SystemExit(run_keeper(Path(sys.argv[2]), AttemptRef(*sys.argv[3:]), drivers))
"""
    return [sys.executable, "-I", "-c", code, *args]


@pytest.fixture
def request_for(tmp_path: Path, relay_home: Path) -> LaunchRequest:
    account = tmp_path / "codex-profile"
    account.mkdir()
    (account / "scenario").write_text("ok")
    executable = tmp_path / "codex-fixture"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"sys.path[:0] = [{str(SRC)!r}, {str(Path(__file__).parent)!r}]\n"
        "from test_managed_codex import _FakeAppServer\n"
        "_FakeAppServer().run()\n"
    )
    executable.chmod(0o700)
    auth_file = tmp_path / "attempt.auth"
    attempt = AttemptRef.fresh("mzr-codex-fixture")
    auth_file.touch(mode=0o600)
    auth_file.write_text(
        json.dumps(
            {
                "worker_id": attempt.worker_id,
                "attempt_id": attempt.attempt_id,
                "credential": CANARY,
            }
        )
    )
    return LaunchRequest(
        attempt,
        HarnessProfile(
            "codex-fixture",
            Harness.CODEX,
            executable,
            str(account),
            MODEL,
            Label.LOCAL,
            frozenset({"U9_ALLOWED_FIXTURE"}),
            ToolMode.FULL,
            ProfileScope.WORKSPACE,
            zone="personal",
        ),
        PreparedWorkspace(relay_home, relay_home / ".git", "a" * 40, None),
        ResolvedResources(),
        probe_timeout_s=2.0,
        auth_file=auth_file,
    )


def _observed(request: LaunchRequest) -> str:
    return (Path(request.profile.account) / "observed").read_text()


@pytest.fixture
def activated_keeper(
    request: pytest.FixtureRequest,
    request_for: LaunchRequest,
    managed_rig: tuple[ServiceRig, ManagedIdentity],
    relay_env: dict[str, str],
) -> Iterator[tuple[KeeperClient, LaunchRequest]]:
    rig, identity = managed_rig
    mode = getattr(request, "param", None)
    worker_spec = replace(WORKER, harness=Harness.CODEX, profile_id=request_for.profile.id)
    if mode == "read-only-reviewer":
        worker_spec = replace(
            worker_spec,
            grants=GrantSet(actions=frozenset({WorkerAction.REVIEW})),
        )
    identity.records.create_project(
        ProjectSpec("codex", "Codex", "repo", "personal"),
        scope=SCOPE,
        operation_id="create-codex",
        workers=(worker_spec,),
    )
    worker = identity.records.team("codex")[0].worker_id
    attempt = AttemptRef.fresh(worker)
    client = KeeperClient(
        rig.home / "keepers",
        attempt,
        command=_keeper_command,
        env={
            **relay_env,
            "U9_ALLOWED_FIXTURE": "allowed",
        },
    )
    launch = replace(request_for, attempt=attempt, auth_file=None)
    if mode in {"read-only", "read-only-reviewer"}:
        (Path(launch.profile.account) / "scenario").write_text("read-only")
        guide = rig.home / "guide.md"
        guide.write_text("Follow the reviewed workspace guide.")
        skill = rig.home / SKILL_PATH
        skill.parent.mkdir(parents=True)
        skill.write_text(
            "---\nname: fixture-skill\ndescription: Fixture skill\n---\nReview the guide."
        )
        launch = replace(
            launch,
            profile=replace(launch.profile, scope=ProfileScope.READ_ONLY, tools=ToolMode.READ_ONLY),
            resources=ResolvedResources(
                guides=(ResolvedGuide("guide.md", guide, guide.read_text()),),
                skills=(ResolvedSkill("skill", skill, skill.read_text(), SkillMode.PRELOAD, True),),
            ),
            initial_prompt=FIRST_PROMPT,
        )
    if mode in {"reject-initial", "lose-initial-reply"}:
        (Path(launch.profile.account) / "scenario").write_text(mode)
        launch = replace(launch, initial_prompt=FIRST_PROMPT)
    set_test_profile(identity, launch.profile)
    auth = client.prepare(launch)
    with identity.records.connect() as db:
        db.execute(
            "INSERT INTO managed_attempts"
            "(attempt_id, worker_id, revision, process_state, workspace_path) "
            "VALUES (?, ?, 0, 'running', ?)",
            (attempt.attempt_id, worker, str(rig.home)),
        )
    identity.set_credential(attempt, auth.credential, zone=launch.profile.zone)
    yield client, launch
    if client.status_file.exists():
        _kill_activated_keeper_group(client.snapshot())


def _kill_activated_keeper_group(state: KeeperStatus) -> None:
    owner = state.keeper
    child = state.native_process
    if owner is None or not owner.is_current():
        assert child is None or not child.is_current(), "recorded native process is still running"
        return
    try:
        os.killpg(owner.pid, signal.SIGKILL)
    except ProcessLookupError:
        if owner.is_current() or (child is not None and child.is_current()):
            raise


@pytest.mark.parametrize("child_alive", [False, True])
@pytest.mark.parametrize("keeper_alive", [False, True])
def test_activated_keeper_teardown_checks_that_the_gone_group_left_no_native_process(
    monkeypatch: pytest.MonkeyPatch, child_alive: bool, keeper_alive: bool
) -> None:
    boot = "00000000-0000-4000-8000-000000000000"
    owner = ProcessIdentity(123, 1, boot)
    child = ProcessIdentity(124, 2, boot)
    state = KeeperStatus(
        AttemptRef.fresh("mzr-teardown"), KeeperPhase.EXITED, keeper=owner, native_process=child
    )
    owner_alive = keeper_alive
    signal_attempted = False

    def is_current(process: ProcessIdentity) -> bool:
        return owner_alive if process == owner else child_alive

    def kill_gone_group(group: int, sig: signal.Signals) -> None:
        nonlocal owner_alive, signal_attempted
        assert group == owner.pid
        assert sig == signal.SIGKILL
        signal_attempted = True
        owner_alive = False
        raise ProcessLookupError

    monkeypatch.setattr(ProcessIdentity, "is_current", is_current)
    monkeypatch.setattr(os, "killpg", kill_gone_group)
    if child_alive and not keeper_alive:
        with pytest.raises(AssertionError, match="recorded native process is still running"):
            _kill_activated_keeper_group(state)
    elif child_alive:
        with pytest.raises(ProcessLookupError):
            _kill_activated_keeper_group(state)
    else:
        _kill_activated_keeper_group(state)
        assert not owner.is_current()
        assert not child.is_current()
    assert signal_attempted is keeper_alive


def _start_keeper(client: KeeperClient) -> None:
    assert client.start()
    assert wait_until(
        lambda: client.snapshot().phase not in {KeeperPhase.INTENT, KeeperPhase.STARTING}, WAIT
    )
    assert client.snapshot().phase is KeeperPhase.RUNNING


def test_empty_startup_reattach_delivery_ack_and_refresh(
    codex_driver: HarnessDriver,
    activated_keeper: tuple[KeeperClient, LaunchRequest],
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    client, request = activated_keeper
    worker = client.attempt.worker_id
    scope = {worker: client.attempt.attempt_id}

    with service_wire(rig):
        _start_keeper(client)
        assert wait_until(lambda: client.inspect().probe is ProbeState.SUCCEEDED, WAIT)
        assert rig.store.ready_names(scope) == {worker}
        session = client.attach().native
        assert session is not None
        assert session.reference == THREAD
        startup = _observed(request).splitlines()
        assert startup.count("turn/start") == startup.count("bootstrap")
        if "bootstrap" not in startup:
            assert "thread/read" in startup
            assert "thread/resume" not in startup
        completed_before = sum(event.kind == "turn/completed" for event in client.inspect().events)
        message = envelope("codex-message", to=worker, body="first native delivery")
        rig.store.insert_message(message, Status.QUEUED, rig.clock.now(), next_attempt_at=None)
        for _ in range(2):
            assert client.deliver(message.id, message.body, source=message.source) is (
                DeliveryAcceptance.ACCEPTED
            )
        row = rig.store.get(message.source, message.id)
        assert row is not None
        assert row.status is Status.QUEUED
        lines = _observed(request).splitlines()
        assert lines.count("ordinary-delivery-body") == 1
        assert lines.count("turn/start") - startup.count("bootstrap") == 1
        (Path(request.profile.account) / "release-turn").touch()
        assert wait_until(
            lambda: (
                sum(event.kind == "turn/completed" for event in client.inspect().events)
                == completed_before + 1
            ),
            WAIT,
        )
        assert rig.store.update(
            message.source,
            message.id,
            StatusChange(Status.HANDED_OFF),
            rig.clock.now(),
            expected=Status.QUEUED,
        )
        assert all(event.tool != "ack" for event in client.inspect().events)
        assert client.deliver("ack-trigger", "explicit relay ack", source=message.source) is (
            DeliveryAcceptance.ACCEPTED
        )
        row = rig.store.get(message.source, message.id)
        assert row is not None
        assert row.status is Status.ACKED
        events = client.inspect().events
        assert any(event.tool == "peers" for event in events)
        assert any(event.kind == "item/completed" and event.tool == "ack" for event in events)
        assert all(event.tool != "foreign" for event in events)
        assert CANARY not in repr(events)
    assert rig.store.ready_names(scope) == set()

    old_wire_position = len(_observed(request).splitlines())
    rig.service = compose_service(rig, identity)
    with service_wire(rig):
        assert client.attach().native == session
        assert rig.store.ready_names(scope) == set()
        assert client.probe() is ProbeState.PENDING
        assert wait_until(lambda: client.inspect().probe is ProbeState.SUCCEEDED, WAIT)
        assert client.inspect().native == session
        assert rig.store.ready_names(scope) == {worker}
        wire = _observed(request).splitlines()
        assert wire.count("thread/start") == 1
        assert "thread/resume" in wire[old_wire_position:]
        assert wire.count("mcp/initialized+discovered") == 2
        assert wire.count("mcp/peers") == 2
        assert client.stop().phase is KeeperPhase.STOPPED


@pytest.mark.parametrize(
    ("scenario", "last_call"),
    [
        ("initialize", "initialize"),
        ("signed-out", "account/read"),
        ("missing-model", "model/list"),
        ("thread/start", "thread/start"),
        ("wrong-effective-model", "thread/start"),
        ("wrong-read-only-roots", "thread/start"),
        ("wrong-read-only-approval", "thread/start"),
        ("wrong-read-only-profile", "thread/start"),
        ("wrong-read-only-sandbox", "thread/start"),
        ("wrong-read-only-network", "thread/start"),
    ],
)
def test_rejects_unavailable_app_server_profile(
    codex_driver: HarnessDriver,
    request_for: LaunchRequest,
    scenario: str,
    last_call: str,
) -> None:
    (Path(request_for.profile.account) / "scenario").write_text(scenario)
    launch = request_for
    if scenario.startswith("wrong-read-only-"):
        launch = replace(
            launch,
            profile=replace(launch.profile, scope=ProfileScope.READ_ONLY, tools=ToolMode.READ_ONLY),
        )
    with pytest.raises((RelayError, ValueError)) as failure:
        codex_driver.start(launch)
    assert CANARY not in str(failure.value)
    lines = _observed(request_for).splitlines()
    if scenario.startswith("wrong-read-only-"):
        assert lines[-2:] == [last_call, "mutated-settings-response-sent"]
    else:
        assert lines[-1] == last_call
    assert "turn/start" not in lines


def test_rejects_unresolved_profile_before_spawn(
    codex_driver: HarnessDriver,
    request_for: LaunchRequest,
) -> None:
    with pytest.raises((RelayError, ValueError)):
        codex_driver.validate(replace(request_for.profile, account="unresolved-account"))
    assert not (Path(request_for.profile.account) / "observed").exists()


def test_missing_required_preload_fails_before_spawn(
    codex_driver: HarnessDriver,
    request_for: LaunchRequest,
) -> None:
    resources = ResolvedResources(
        skills=(
            ResolvedSkill(
                "missing",
                request_for.workspace.path / "missing/SKILL.md",
                "",
                SkillMode.PRELOAD,
                True,
            ),
        )
    )
    with pytest.raises((RelayError, ValueError)):
        codex_driver.start(replace(request_for, resources=resources))
    assert not (Path(request_for.profile.account) / "observed").exists()


def test_required_preload_rejects_a_replaced_skill_file(
    codex_driver: HarnessDriver, request_for: LaunchRequest, tmp_path: Path
) -> None:
    source = tmp_path / "original.md"
    source.write_text("approved content")
    path = tmp_path / "skill.md"
    path.symlink_to(source)
    skill = ResolvedSkill("skill", path, source.read_text(), SkillMode.PRELOAD, True)
    request = replace(request_for, resources=ResolvedResources(skills=(skill,)))
    with pytest.raises(RelayError, match="missing or changed"):
        codex_driver.start(request)
    assert not (Path(request.profile.account) / "observed").exists()


def test_undiscovered_required_preload_fails_before_thread(
    codex_driver: HarnessDriver,
    request_for: LaunchRequest,
) -> None:
    skill = request_for.workspace.path / "outside-codex-skill-roots/SKILL.md"
    skill.parent.mkdir()
    content = "---\nname: fixture-skill\ndescription: Fixture skill\n---\nUse the fixture skill."
    skill.write_text(content)
    resources = ResolvedResources(
        skills=(ResolvedSkill("fixture-skill", skill, content, SkillMode.PRELOAD, True),)
    )
    with pytest.raises((RelayError, ValueError)):
        codex_driver.start(replace(request_for, resources=resources))
    observed = Path(request_for.profile.account) / "observed"
    if observed.exists():
        assert "thread/start" not in observed.read_text()


@pytest.mark.parametrize(
    ("scenario", "expected_probe"),
    [("stall-discovery", ProbeState.TIMED_OUT), ("mcpServer/tool/call", ProbeState.FAILED)],
)
def test_failed_probe_is_explicit_and_preserves_thread(
    codex_driver: HarnessDriver,
    activated_keeper: tuple[KeeperClient, LaunchRequest],
    managed_rig: tuple[ServiceRig, ManagedIdentity],
    scenario: str,
    expected_probe: ProbeState,
) -> None:
    rig, _ = managed_rig
    client, request = activated_keeper
    (Path(request.profile.account) / "scenario").write_text(scenario)
    with service_wire(rig):
        _start_keeper(client)
        assert wait_until(lambda: client.inspect().probe is expected_probe, WAIT)
        assert client.attach().native is not None
        assert rig.store.ready_names({client.attempt.worker_id: client.attempt.attempt_id}) == set()
        observed = _observed(request).splitlines()
        assert "mcp/peers" not in observed
        if "bootstrap" not in observed:
            assert "mcpServerStatus/list" in observed
            if expected_probe is ProbeState.FAILED:
                assert "mcpServer/tool/call" in observed
        assert client.stop().phase is KeeperPhase.STOPPED


@pytest.mark.parametrize("peer_requests", [False, True])
def test_read_only_codex_relay_send_keeps_the_harness_sandbox(
    request_for: LaunchRequest, peer_requests: bool
) -> None:
    from mz_relay.managed.codex_driver import _launch_parameters

    request = replace(
        request_for,
        profile=replace(
            request_for.profile, tools=ToolMode.READ_ONLY, scope=ProfileScope.READ_ONLY
        ),
        peer_requests=peer_requests,
    )
    params = _launch_parameters(request)
    config = wire_object(params["config"])
    relay = wire_object(wire_object(config["mcp_servers"])["mz-relay"])
    if peer_requests:
        assert "disabled_tools" not in relay
        assert wire_object(relay["tools"])["send"] == {"approval_mode": "approve"}
    else:
        assert relay["disabled_tools"] == ["send"]
        assert "send" not in wire_object(relay["tools"])
    sandbox = wire_object(wire_object(config["permissions"])[wire_text(params["permissions"])])
    assert sandbox["network"] == {"enabled": False}
    assert sandbox["filesystem"] == {":minimal": "read", ":workspace_roots": {".": "read"}}


@pytest.mark.parametrize(
    ("activated_keeper", "can_review"),
    [("read-only", False), ("read-only-reviewer", True)],
    indirect=["activated_keeper"],
)
def test_scoped_read_only_filters_tools_and_delivers_typed_skill(
    can_review: bool,
    codex_driver: HarnessDriver,
    activated_keeper: tuple[KeeperClient, LaunchRequest],
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, _ = managed_rig
    client, request = activated_keeper
    with service_wire(rig):
        _start_keeper(client)
        assert wait_until(lambda: client.inspect().probe is ProbeState.SUCCEEDED, WAIT)
        assert wait_until(lambda: "initial-prompt+resolved-skill" in _observed(request), WAIT)
        lines = _observed(request).splitlines()
        catalog = next(line for line in lines if line.startswith("mcp/catalog:"))
        names = set(catalog.removeprefix("mcp/catalog:").split(","))
        raw = next(line for line in lines if line.startswith("mcp/raw-catalog:"))
        advertised = set(raw.removeprefix("mcp/raw-catalog:").split(","))
        assert {"send", "ack"} <= advertised
        assert {"peers", "inbox", "ack", "board_get", "board_list"} <= names
        assert "send" not in names
        assert ("board_review" in names) is can_review
        assert "board_update" not in names
        assert lines.index("skills/list") < lines.index("thread/start")
        assert lines.index("mcp/peers") < lines.index("initial-prompt+resolved-skill")
        assert client.stop().phase is KeeperPhase.STOPPED


@pytest.mark.parametrize("activated_keeper", ["reject-initial"], indirect=True)
def test_definite_initial_rejection_delays_readiness_and_retries(
    activated_keeper: tuple[KeeperClient, LaunchRequest],
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, _ = managed_rig
    client, request = activated_keeper
    with service_wire(rig):
        _start_keeper(client)
        assert wait_until(lambda: "initial-turn-rejected" in _observed(request), WAIT)
        assert wait_until(lambda: client.inspect().probe is ProbeState.FAILED, WAIT)
        assert client.probe() is ProbeState.PENDING
        assert wait_until(lambda: client.inspect().probe is ProbeState.SUCCEEDED, WAIT)
        assert _observed(request).splitlines().count("initial-turn-accepted") == 1
        assert client.stop().phase is KeeperPhase.STOPPED


@pytest.mark.parametrize("activated_keeper", ["lose-initial-reply"], indirect=True)
def test_unconfirmed_initial_turn_stays_fenced(
    activated_keeper: tuple[KeeperClient, LaunchRequest],
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, _ = managed_rig
    client, request = activated_keeper
    with service_wire(rig):
        _start_keeper(client)
        assert wait_until(lambda: client.inspect().probe is ProbeState.TIMED_OUT, WAIT)
        assert client.probe() is ProbeState.PENDING
        assert wait_until(lambda: client.inspect().probe is ProbeState.FAILED, WAIT)
        assert _observed(request).splitlines().count("initial-turn-reply-lost") == 1
        assert client.stop().phase is KeeperPhase.STOPPED


def test_token_usage_observes_only_registered_thread(request_for: LaunchRequest) -> None:
    from mz_relay.managed.codex_driver import _AppServer

    app = _AppServer(request_for, {"CODEX_HOME": request_for.profile.account})
    method = "thread/tokenUsage/updated"

    def breakdown(input_tokens: int, output_tokens: int) -> dict[str, int]:
        return {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "totalTokens": input_tokens + output_tokens,
            "cachedInputTokens": 0,
            "reasoningOutputTokens": 0,
        }

    def dispatch(thread_id: str, usage: object) -> None:
        app._dispatch(
            {
                "method": method,
                "params": {"threadId": thread_id, "turnId": "turn-1", "tokenUsage": usage},
            }
        )

    first = {"total": breakdown(100, 20), "last": breakdown(40, 10), "modelContextWindow": 200}
    try:
        dispatch(THREAD, first)
        assert app.inspect().usage is None
        app.thread_id = THREAD
        dispatch(f"{THREAD}-foreign", first)
        dispatch(THREAD, None)
        app._dispatch({"method": method, "params": {"threadId": THREAD, "usage": first}})
        assert app.inspect().usage is None

        dispatch(THREAD, first)
        dispatch(THREAD, first)
        assert app.inspect().usage == UsageSnapshot(100, 20, 50, 200)

        # Each cumulative field can lag independently, while the current reading can shrink.
        dispatch(
            THREAD,
            {"total": breakdown(90, 25), "last": breakdown(20, 5), "modelContextWindow": 150},
        )
        assert app.inspect().usage == UsageSnapshot(100, 25, 25, 150)
        dispatch(
            THREAD,
            {"total": breakdown(110, 22), "last": breakdown(10, 5), "modelContextWindow": None},
        )
        assert app.inspect().usage == UsageSnapshot(110, 25, 15, None)

        dispatch(
            THREAD,
            {
                "total": {"inputTokens": True, "outputTokens": 2**63},
                "last": {"totalTokens": -1},
                "modelContextWindow": 0,
                "model": "unverified-model",
            },
        )
        assert app.inspect().usage == UsageSnapshot(110, 25, None, 0)
        dispatch(THREAD, {"total": {"outputTokens": 30}, "last": {"totalTokens": "15"}})
        dispatch(THREAD, None)
        assert app.inspect().usage == UsageSnapshot(110, 30, None, None)

        for input_tokens, invalid in enumerate((None, "invalid"), start=110):
            app._dispatch({"method": method, "params": invalid})
            assert app.inspect().usage == UsageSnapshot(input_tokens, 30, None, None)
            dispatch(THREAD, {"total": invalid, "last": breakdown(2, 1)})
            assert app.inspect().usage == UsageSnapshot(input_tokens, 30, 3, None)
            dispatch(THREAD, {"total": breakdown(input_tokens + 1, 30), "last": invalid})
            assert app.inspect().usage == UsageSnapshot(input_tokens + 1, 30, None, None)

        assert app.inspect().events == ()
        assert app.inspect().model is None
    finally:
        app.close()


def test_inspect_reports_model_from_validated_thread_start(request_for: LaunchRequest) -> None:
    from mz_relay.managed.codex_driver import CodexDriver

    driver = CodexDriver()
    session = driver.start(request_for)
    try:
        inspection = driver.inspect(session)
        assert inspection.model == MODEL
        assert inspection.usage is None
        assert driver.inspect(NativeSession(f"{THREAD}-foreign")).model is None
    finally:
        driver.stop(session)


@pytest.mark.parametrize("partial", [False, True])
def test_app_server_write_timeout_preserves_only_intact_channel(
    request_for: LaunchRequest, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    from mz_relay.managed.codex_driver import _AppServer, _Unsent

    app = _AppServer(request_for, {**os.environ, "CODEX_HOME": request_for.profile.account})
    try:
        calls = iter([True, False] if partial else [False])

        def writable(
            _read: list[int], write: list[int], _error: list[int], _timeout: float
        ) -> tuple[list[int], list[int], list[int]]:
            return [], write if next(calls) else [], []

        with monkeypatch.context() as patch:
            patch.setattr(select, "select", writable)
            patch.setattr(os, "write", lambda _fd, _data: 1)
            with pytest.raises(TimeoutError) as failure:
                app.call("fixture-test", {}, time.monotonic() + 1)

        assert isinstance(failure.value, _Unsent) is (not partial)
        if partial:
            assert not app.inspect().running
        else:
            assert app.inspect().running
    finally:
        app.close()


@pytest.mark.parametrize("broken", ["bad-output", "partial-input"])
def test_unusable_app_server_channel_bounds_child_shutdown(
    request_for: LaunchRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    from mz_relay.managed.codex_driver import _AppServer

    executable = tmp_path / "stubborn-codex"
    emit = "print('malformed frame', flush=True)\n" if broken == "bad-output" else ""
    executable.write_text(f"#!{sys.executable}\nimport time\n{emit}time.sleep(60)\n")
    executable.chmod(0o700)
    launch = replace(request_for, profile=replace(request_for.profile, executable=executable))
    app = _AppServer(launch, {"PATH": os.environ["PATH"]})
    try:
        if broken == "partial-input":
            calls = iter([True, False])

            def writable(
                _read: list[int], write: list[int], _error: list[int], _timeout: float
            ) -> tuple[list[int], list[int], list[int]]:
                return [], write if next(calls) else [], []

            with monkeypatch.context() as patch:
                patch.setattr(select, "select", writable)
                patch.setattr(os, "write", lambda _fd, _data: 1)
                with pytest.raises(TimeoutError):
                    app.call("fixture-test", {}, time.monotonic() + 1)

        assert wait_until(lambda: not app.inspect().running, 2)
        assert wait_until(lambda: app.process.poll() is not None, 3)
    finally:
        app.close()


def test_refresh_reconnects_after_a_verified_mcp_child_exits(
    activated_keeper: tuple[KeeperClient, LaunchRequest],
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, _ = managed_rig
    client, request = activated_keeper
    with service_wire(rig):
        _start_keeper(client)
        assert wait_until(lambda: client.inspect().probe is ProbeState.SUCCEEDED, WAIT)
        native = client.inspect().native
        record = client.auth_file.with_name("codex-mcp-process.json")
        child = ProcessIdentity(**json.loads(record.read_text()))
        assert child.is_current()
        os.kill(child.pid, signal.SIGTERM)
        assert wait_until(lambda: not child.is_current(), WAIT)
        assert client.probe() is ProbeState.PENDING
        assert wait_until(lambda: client.inspect().probe is ProbeState.SUCCEEDED, WAIT)
        assert client.inspect().native == native
        assert _observed(request).splitlines().count("mcp/initialized+discovered") == 2
        assert client.stop().phase is KeeperPhase.STOPPED


def test_lost_turn_response_is_unknown_and_is_not_replayed(
    codex_driver: HarnessDriver,
    activated_keeper: tuple[KeeperClient, LaunchRequest],
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, _ = managed_rig
    client, request = activated_keeper
    (Path(request.profile.account) / "scenario").write_text("lose-turn-response")
    with service_wire(rig):
        _start_keeper(client)
        assert wait_until(lambda: client.inspect().probe is ProbeState.SUCCEEDED, WAIT)
        for _ in range(2):
            assert client.deliver("lost-codex-turn", "test body", source="alice") is (
                DeliveryAcceptance.UNKNOWN
            )
        assert client.attach().native is not None
        lines = _observed(request).splitlines()
        assert lines.count("turn-accepted-without-reply") == 1
        assert lines.count("turn/start") - lines.count("bootstrap") == 1


@pytest.mark.parametrize("terminal", ["failed", "interrupted"])
def test_accepted_turn_with_unsuccessful_terminal_status(
    codex_driver: HarnessDriver,
    activated_keeper: tuple[KeeperClient, LaunchRequest],
    managed_rig: tuple[ServiceRig, ManagedIdentity],
    terminal: str,
) -> None:
    rig, _ = managed_rig
    client, request = activated_keeper
    (Path(request.profile.account) / "scenario").write_text(f"{terminal}-turn")
    with service_wire(rig):
        _start_keeper(client)
        assert wait_until(lambda: client.inspect().probe is ProbeState.SUCCEEDED, WAIT)
        expected = f"turn/{terminal}"
        before = [event.kind for event in client.inspect().events]
        assert client.deliver(
            "terminal-fixture", "accept even if inference fails", source="alice"
        ) is (DeliveryAcceptance.ACCEPTED)
        assert wait_until(
            lambda: expected in [event.kind for event in client.inspect().events], WAIT
        )
        after = [event.kind for event in client.inspect().events]
        assert after.count("turn/completed") == before.count("turn/completed")
        assert after.count(expected) == before.count(expected) + 1
        assert client.stop().phase is KeeperPhase.STOPPED


def test_refresh_rejects_stale_mcp_child_identity(
    codex_driver: HarnessDriver,
    activated_keeper: tuple[KeeperClient, LaunchRequest],
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, _ = managed_rig
    client, request = activated_keeper
    with service_wire(rig):
        _start_keeper(client)
        assert wait_until(lambda: client.inspect().probe is ProbeState.SUCCEEDED, WAIT)
        identity_file = client.auth_file.with_name("codex-mcp-process.json")
        identity = ProcessIdentity(**json.loads(identity_file.read_text()))
        stale = replace(identity, birth_ticks=identity.birth_ticks + 1)
        identity_file.write_text(json.dumps(asdict(stale)))
        assert client.probe() is ProbeState.PENDING
        assert wait_until(lambda: client.inspect().probe is ProbeState.FAILED, WAIT)
        assert identity.is_current()
        assert _observed(request).splitlines().count("mcp/initialized+discovered") == 1
        assert client.stop().phase is KeeperPhase.STOPPED


@pytest.mark.live_codex
def test_live_managed_codex_profile(
    codex_driver: HarnessDriver,
    activated_keeper: tuple[KeeperClient, LaunchRequest],
    managed_rig: tuple[ServiceRig, ManagedIdentity],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run only with an explicitly authorized, isolated Codex account and model."""
    rig, identity = managed_rig
    monkeypatch.setenv("MZ_RELAY_HOME", str(rig.home))
    client, fixture_request = activated_keeper
    executable, account, model = (
        os.environ.get("MZ_RELAY_U9_CODEX_BIN"),
        os.environ.get("MZ_RELAY_U9_CODEX_HOME"),
        os.environ.get("MZ_RELAY_U9_CODEX_MODEL"),
    )
    if not (executable and account and model):
        pytest.fail("Set all three MZ_RELAY_U9_CODEX_* selectors for an authorized live profile")
    profile = replace(
        fixture_request.profile,
        executable=Path(executable),
        account=account,
        model=model,
        environment=frozenset(),
        scope=ProfileScope.READ_ONLY,
        tools=ToolMode.READ_ONLY,
    )
    request = replace(
        fixture_request, profile=profile, auth_file=client.auth_file, probe_timeout_s=25.0
    )
    ref: NativeSession | None = None
    worker = client.attempt.worker_id
    scope = {worker: client.attempt.attempt_id}
    try:
        with service_wire(rig):
            ref = codex_driver.start(request)
            assert codex_driver.probe(ProbeRequest(ref, time.monotonic() + 25, False))
            assert rig.store.ready_names(scope) == {worker}
            startup_events = codex_driver.inspect(ref).events
            startup_kinds = {event.kind for event in startup_events}
            assert {"account/validated", "thread/configured"} <= startup_kinds
            completed_before = sum(event.kind == "turn/completed" for event in startup_events)
            assert (
                codex_driver.deliver(
                    DeliveryRequest(ref, "alice", "live-codex-1", "Reply with only OK.")
                )
                is DeliveryAcceptance.ACCEPTED
            )
            active_ref = ref
            assert wait_until(
                lambda: (
                    sum(
                        event.kind == "turn/completed"
                        for event in codex_driver.inspect(active_ref).events
                    )
                    == completed_before + 1
                ),
                90,
            )
        assert rig.store.ready_names(scope) == set()
        rig.service = compose_service(rig, identity)
        with service_wire(rig):
            resumes_before = sum(
                event.kind == "thread/resume" for event in codex_driver.inspect(ref).events
            )
            assert codex_driver.attach(ref)
            assert rig.store.ready_names(scope) == set()
            assert codex_driver.probe(ProbeRequest(ref, time.monotonic() + 25, True))
            assert rig.store.ready_names(scope) == {worker}
            resumes_after = sum(
                event.kind == "thread/resume" for event in codex_driver.inspect(ref).events
            )
            assert resumes_after == resumes_before + 1
    finally:
        if ref is not None:
            codex_driver.stop(ref)
