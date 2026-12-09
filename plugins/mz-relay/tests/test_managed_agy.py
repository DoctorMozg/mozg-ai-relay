"""Managed Antigravity CLI (agy acp) driver tests against a fake ACP stdio server."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
from mz_relay.ids import new_id
from mz_relay.managed.agy_driver import (
    AcpPermissionPolicy,
    AgyDriver,
    AgyDriverError,
    parse_version,
)
from mz_relay.managed.compose import keeper_drivers
from mz_relay.managed.config import HarnessProfile, ProfileScope
from mz_relay.managed.contracts import AttemptRef, SkillMode
from mz_relay.managed.driver import (
    DeliveryAcceptance,
    DeliveryRequest,
    ExecutableIdentity,
    LaunchRequest,
    ProbeRequest,
    ProbeState,
    UsageSnapshot,
)
from mz_relay.managed.project_plan import _review_vendor
from mz_relay.managed.resources import ResolvedGuide, ResolvedResources, ResolvedSkill
from mz_relay.managed.workspace import PreparedWorkspace
from mz_relay.roster import Harness, Label, ToolMode
from relay_rig import wait_until

SESSION_ID = "c3b66b04-872b-4fbe-a3a4-058a026ef20a"

_FAKE_ACP = """import json
import os
import pathlib
import sys
import time

if sys.argv[1:] == ["--version"]:
    ver_file = pathlib.Path("agy-version")
    ver = ver_file.read_text().strip() if ver_file.exists() else "1.5.27"
    print(ver)
    raise SystemExit(0)

assert sys.argv[1] == "acp"
assert "--stdio" in sys.argv
assert "--disable-telemetry" in sys.argv
assert "--sandbox" in sys.argv
assert "--dangerously-skip-permissions" not in sys.argv
assert "MZ_RELAY_MANAGED_AUTH_FILE" not in os.environ
assert "MZ_RELAY_ORCHESTRATOR_AUTH_FILE" not in os.environ

mode = pathlib.Path("acp-mode").read_text().strip() if pathlib.Path("acp-mode").exists() else "ok"
log_file = pathlib.Path("acp-log.jsonl")

def record(item):
    with log_file.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(item) + "\\n")

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

def ask_permission(req_id, tool_call, options):
    send({
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "session/request_permission",
        "params": {
            "sessionId": SESSION_ID,
            "toolCall": tool_call,
            "options": options,
        },
    })
    while True:
        line = sys.stdin.readline()
        if not line:
            raise SystemExit(0)
        reply = json.loads(line)
        if reply.get("id") == req_id and "result" in reply:
            return reply["result"]["outcome"]

SESSION_ID = "c3b66b04-872b-4fbe-a3a4-058a026ef20a"
record({"argv": sys.argv[1:]})

perm_seq = 9000
for raw in sys.stdin:
    frame = json.loads(raw)
    method = frame.get("method")
    rid = frame.get("id")
    params = frame.get("params", {})
    record({"method": method, "params": params})

    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": True,
                    "sessionCapabilities": {"resume": {}, "close": {}},
                },
                "agentInfo": {"name": "Antigravity ACP Server", "version": "1.5.27"},
            },
        })
    elif method == "authenticate":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/new":
        mcp = params.get("mcpServers", [])
        assert len(mcp) == 1 and mcp[0]["name"] == "relay"
        env_map = {item["name"]: item["value"] for item in mcp[0]["env"]}
        assert "MZ_RELAY_MANAGED_AUTH_FILE" in env_map
        assert env_map["MZ_RELAY_NAME"].startswith("mzr-")
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "sessionId": SESSION_ID,
                "models": {
                    "availableModels": [
                        {"modelId": "gemini-4-hydrogen-low", "name": "Hydrogen Low"},
                        {"modelId": "gemini-4-hydrogen-medium", "name": "Hydrogen Medium"},
                        {"modelId": "gemini-4-neon-high", "name": "Neon High"},
                    ],
                    "currentModelId": "gemini-4-hydrogen-medium",
                },
                "configOptions": [
                    {
                        "id": "model",
                        "name": "Model",
                        "category": "model",
                        "type": "select",
                        "currentValue": "gemini-4-hydrogen-medium",
                        "options": [
                            {"value": "gemini-4-hydrogen-medium", "name": "Hydrogen"},
                            {"value": "gemini-4-neon-high", "name": "Neon"},
                        ],
                    },
                    {
                        "id": "thought_level",
                        "name": "Thinking",
                        "category": "thought_level",
                        "type": "select",
                        "currentValue": "medium",
                        "options": [
                            {"value": "low", "name": "Low"},
                            {"value": "medium", "name": "Medium"},
                            {"value": "high", "name": "High"},
                        ],
                    },
                ],
            },
        })
    elif method == "session/set_model":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/resume":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/set_config_option":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "configOptions": [
                    {
                        "id": "model",
                        "name": "Model",
                        "category": "model",
                        "type": "select",
                        "currentValue": params.get("value", "gemini-4-neon-high"),
                        "options": [
                            {"value": "gemini-4-hydrogen-medium", "name": "Hydrogen"},
                            {"value": "gemini-4-neon-high", "name": "Neon"},
                        ],
                    },
                    {
                        "id": "thought_level",
                        "name": "Thinking",
                        "category": "thought_level",
                        "type": "select",
                        "currentValue": "medium",
                        "options": [
                            {"value": "low", "name": "Low"},
                            {"value": "medium", "name": "Medium"},
                            {"value": "high", "name": "High"},
                        ],
                    },
                ]
            },
        })
    elif method == "session/prompt":
        prompt_text = params["prompt"][0]["text"]
        if "peers" in prompt_text:
            perm_seq += 1
            relay_outcome = ask_permission(
                perm_seq,
                {"toolCallId": "call_peers", "name": "mcp__relay__peers", "kind": "other"},
                [
                    {"optionId": "allow-1", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "deny-1", "name": "Deny", "kind": "reject_once"},
                ],
            )
            record({"permission": "peers", "outcome": relay_outcome})
            if mode != "no-peers":
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": SESSION_ID,
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "call_peers",
                            "name": "mcp__relay__peers",
                            "kind": "other",
                            "status": "in_progress",
                        },
                    },
                })
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": SESSION_ID,
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "call_peers",
                            "status": "completed",
                        },
                    },
                })
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": SESSION_ID,
                    "update": {
                        "sessionUpdate": "usage_update",
                        "used": 1200,
                        "size": 200000,
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 1000, "outputTokens": 200},
                },
            })
        else:
            if mode == "slow-turn":
                time.sleep(0.35)
            perm_seq += 1
            edit_outcome = ask_permission(
                perm_seq,
                {
                    "toolCallId": "call_edit",
                    "name": "write_file",
                    "kind": "edit",
                    "locations": [{"path": str(pathlib.Path.cwd() / "a.txt")}],
                },
                [
                    {"optionId": "allow-edit", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "deny-edit", "name": "Deny", "kind": "reject_once"},
                ],
            )
            record({"permission": "edit", "outcome": edit_outcome})
            send({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "stopReason": "end_turn",
                    "usage": {"inputTokens": 500, "outputTokens": 100},
                },
            })
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/cancel":
        pass
"""


def _write_fake_agy(tmp_path: Path) -> Path:
    script = tmp_path / "fake-agy"
    script.write_text(f"#!{sys.executable}\n{_FAKE_ACP}", encoding="utf-8")
    script.chmod(0o700)
    return script


def _launch_request(
    tmp_path: Path,
    executable: Path,
    *,
    account: str = "env",
    model: str = "gemini-4-neon-high",
    tools: ToolMode = ToolMode.FULL,
    scope: ProfileScope = ProfileScope.WORKSPACE,
    environment: frozenset[str] = frozenset({"GEMINI_API_KEY"}),
    initial_prompt: str = "",
) -> LaunchRequest:
    workspace = tmp_path / "work"
    workspace.mkdir(exist_ok=True)
    attempt_id = new_id()
    attempt_dir = tmp_path / f"attempt-{attempt_id}"
    attempt_dir.mkdir(mode=0o700, exist_ok=True)
    auth_file = attempt_dir / "auth.key"
    auth_file.write_text("worker-secret\n", encoding="utf-8")
    auth_file.chmod(0o600)
    profile = HarnessProfile(
        id="agy-dev",
        harness=Harness.AGY,
        executable=executable,
        account=account,
        model=model,
        label=Label.PERSONAL,
        environment=environment,
        tools=tools,
        scope=scope,
        zone="personal",
    )
    guide = ResolvedGuide("guide.md", workspace / "guide.md", "Follow the project guide.")
    skill = ResolvedSkill(
        "review",
        workspace / "review" / "SKILL.md",
        "Review carefully.",
        SkillMode.PRELOAD,
        True,
    )
    return LaunchRequest(
        attempt=AttemptRef("mzr-worker", attempt_id),
        profile=profile,
        workspace=PreparedWorkspace(workspace, workspace / ".git", "0" * 40, None),
        resources=ResolvedResources(guides=(guide,), skills=(skill,), warnings=()),
        initial_prompt=initial_prompt,
        probe_timeout_s=10.0,
        auth_file=auth_file,
        executable_identity=ExecutableIdentity.from_stat(executable.stat()),
    )


def _read_log(workspace: Path) -> list[dict[str, object]]:
    path = workspace / "acp-log.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


class TestAgyDriverValidationAndHelpers:
    def test_keeper_drivers_includes_agy(self) -> None:
        assert keeper_drivers()[Harness.AGY] is AgyDriver

    def test_parse_version(self) -> None:
        assert parse_version("1.5.27") == (1, 5, 27)
        assert parse_version("agy 2.0.1") == (2, 0, 1)
        assert parse_version("unknown") is None

    def test_review_vendor_mapping(self, tmp_path: Path) -> None:
        exe = tmp_path / "agy"

        def make(model: str) -> HarnessProfile:
            return HarnessProfile(
                id="p",
                harness=Harness.AGY,
                executable=exe,
                account="env",
                model=model,
                label=Label.PERSONAL,
                environment=frozenset(),
                tools=ToolMode.READ_ONLY,
                scope=ProfileScope.READ_ONLY,
                zone="personal",
            )

        assert _review_vendor(make("gemini-4-neon-high")) == "google"
        assert _review_vendor(make("gemini-4-neon-high#high")) == "google"
        assert _review_vendor(make("claude-sonnet-5-5")) == "anthropic"

    def test_permission_policy_enforces_read_only_and_workspace_boundaries(
        self, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        outside = tmp_path / "outside.txt"
        options = [
            {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
            {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
        ]

        ro = AcpPermissionPolicy(work, read_only=True)
        assert ro.choose_option({"name": "mcp__relay__send", "kind": "other"}, options) == {
            "outcome": "selected",
            "optionId": "allow",
        }
        assert ro.choose_option(
            {"name": "read_file", "kind": "read", "locations": [{"path": str(work / "a.py")}]},
            options,
        ) == {"outcome": "selected", "optionId": "allow"}
        assert ro.choose_option(
            {"name": "write_file", "kind": "edit", "locations": [{"path": str(work / "a.py")}]},
            options,
        ) == {"outcome": "selected", "optionId": "deny"}
        assert ro.choose_option({"name": "run_command", "kind": "execute"}, options) == {
            "outcome": "selected",
            "optionId": "deny",
        }

        rw = AcpPermissionPolicy(work, read_only=False)
        assert rw.choose_option(
            {"name": "write_file", "kind": "edit", "locations": [{"path": str(work / "a.py")}]},
            options,
        ) == {"outcome": "selected", "optionId": "allow"}
        assert rw.choose_option(
            {"name": "write_file", "kind": "edit", "locations": [{"path": str(outside)}]},
            options,
        ) == {"outcome": "selected", "optionId": "deny"}
        assert rw.choose_option({"name": "web_fetch", "kind": "fetch"}, options) == {
            "outcome": "selected",
            "optionId": "deny",
        }

    def test_validate_rejects_old_version_and_missing_account_dir(self, tmp_path: Path) -> None:
        exe = _write_fake_agy(tmp_path)
        (tmp_path / "agy-version").write_text("1.4.0\n", encoding="utf-8")
        driver = AgyDriver()
        bad_account = HarnessProfile(
            id="p",
            harness=Harness.AGY,
            executable=exe,
            account=str(tmp_path / "missing"),
            model="gemini-4-neon-high",
            label=Label.PERSONAL,
            environment=frozenset(),
            tools=ToolMode.FULL,
            scope=ProfileScope.WORKSPACE,
            zone="personal",
        )
        with pytest.raises(ValueError, match="existing absolute config directory"):
            driver.validate(bad_account)

        env_profile = HarnessProfile(
            id="p",
            harness=Harness.AGY,
            executable=exe,
            account="env",
            model="gemini-4-neon-high",
            label=Label.PERSONAL,
            environment=frozenset({"GEMINI_API_KEY"}),
            tools=ToolMode.FULL,
            scope=ProfileScope.WORKSPACE,
            zone="personal",
        )
        # Run validate from tmp_path so fake-agy reads agy-version
        import os

        old = Path.cwd()
        os.chdir(tmp_path)
        try:
            with pytest.raises(ValueError, match="unsupported for managed ACP"):
                driver.validate(env_profile)
        finally:
            os.chdir(old)


class TestAgyDriverLifecycle:
    def test_full_lifecycle_env_auth_probe_refresh_deliver_usage_and_stop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        monkeypatch.setenv("MZ_RELAY_ORCHESTRATOR_AUTH_FILE", "/should/not/leak")
        exe = _write_fake_agy(tmp_path)
        req = _launch_request(
            tmp_path,
            exe,
            account="env",
            model="gemini-4-neon-high#high",
            tools=ToolMode.READ_ONLY,
            scope=ProfileScope.READ_ONLY,
        )
        driver = AgyDriver()
        session = driver.start(req)
        try:
            assert session.reference == SESSION_ID
            assert session.pid is not None
            assert driver.attach(session) is True

            # Readiness probe calls peers tool and records usage.
            assert (
                driver.probe(ProbeRequest(session, time.monotonic() + 5.0, refresh=False)) is True
            )
            snap = driver.inspect(session)
            assert snap.running is True
            assert snap.model == "gemini-4-neon-high#high"
            assert snap.usage == UsageSnapshot(
                input_tokens=1000,
                output_tokens=200,
                context_tokens=1200,
                context_capacity=200000,
            )
            assert snap.activity is not None
            assert snap.activity.busy is False
            assert any(e.kind == "tool" and e.tool == "mcp__relay__peers" for e in snap.events)

            # Refresh calls session/resume before bootstrap prompt.
            assert driver.probe(ProbeRequest(session, time.monotonic() + 5.0, refresh=True)) is True

            # Deliver a message and confirm on_accept + read-only edit denial + usage accumulation.
            accepted = False

            def mark_accepted() -> None:
                nonlocal accepted
                accepted = True

            result = driver.deliver(
                DeliveryRequest(
                    session,
                    "alice",
                    new_id(),
                    "Please inspect the file.",
                    on_accept=mark_accepted,
                )
            )
            assert result is DeliveryAcceptance.ACCEPTED
            assert accepted is True

            wait_until(
                lambda: (
                    (insp := driver.inspect(session)).activity is not None
                    and not insp.activity.busy
                    and insp.usage is not None
                    and insp.usage.input_tokens == 2500
                ),
                timeout_s=5.0,
            )

            # Idle release fence succeeds on matching generation and rejects stale generation.
            insp = driver.inspect(session)
            assert insp.activity is not None
            with driver.idle_release(session, insp.activity.generation + 1) as ok:
                assert ok is False
            with driver.idle_release(session, insp.activity.generation) as ok:
                assert ok is True
                driver.stop(session)

            assert driver.attach(session) is False
            assert driver.drain_usage(session, 2.0) is True
        finally:
            if driver.attach(session):
                driver.stop(session)

        entries = _read_log(req.workspace.path)
        methods = [e.get("method") for e in entries if "method" in e]
        assert "initialize" in methods
        assert "authenticate" in methods
        assert "session/new" in methods
        assert "session/resume" in methods
        assert "session/set_config_option" in methods
        assert "session/close" in methods
        new_call = next(e for e in entries if e.get("method") == "session/new")
        meta = new_call["params"]["_meta"]  # type: ignore[index]
        assert "Follow the project guide." in meta["antigravity"]["systemPrompt"]["append"]
        assert "Review carefully." in meta["antigravity"]["systemPrompt"]["append"]
        edit_perm = next(e for e in entries if e.get("permission") == "edit")
        assert edit_perm["outcome"] == {"outcome": "selected", "optionId": "deny-edit"}

    def test_workspace_profile_allows_in_workspace_edit_and_oauth_dir_skips_authenticate(
        self, tmp_path: Path
    ) -> None:
        oauth_dir = tmp_path / "oauth-gemini"
        oauth_dir.mkdir()
        exe = _write_fake_agy(tmp_path)
        req = _launch_request(
            tmp_path,
            exe,
            account=str(oauth_dir),
            model="gemini-4-hydrogen-medium",
            tools=ToolMode.FULL,
            scope=ProfileScope.WORKSPACE,
            environment=frozenset(),
        )
        driver = AgyDriver()
        session = driver.start(req)
        try:
            assert (
                driver.probe(ProbeRequest(session, time.monotonic() + 5.0, refresh=False)) is True
            )
            assert (
                driver.deliver(DeliveryRequest(session, "alice", new_id(), "Edit a.txt"))
                is DeliveryAcceptance.ACCEPTED
            )
            wait_until(
                lambda: (
                    (insp := driver.inspect(session)).activity is not None
                    and not insp.activity.busy
                    and insp.usage is not None
                    and insp.usage.input_tokens == 1500
                ),
                timeout_s=5.0,
            )
        finally:
            driver.stop(session)

        entries = _read_log(req.workspace.path)
        methods = [e.get("method") for e in entries if "method" in e]
        assert "authenticate" not in methods
        edit_perm = next(e for e in entries if e.get("permission") == "edit")
        assert edit_perm["outcome"] == {"outcome": "selected", "optionId": "allow-edit"}

    def test_start_rejects_unknown_model_and_probe_fails_without_peers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        exe = _write_fake_agy(tmp_path)
        req_bad = _launch_request(tmp_path, exe, model="nonexistent-model")
        with pytest.raises(AgyDriverError, match="model is unavailable"):
            AgyDriver().start(req_bad)

        req_no_peers = _launch_request(tmp_path, exe, model="gemini-4-hydrogen-medium")
        (req_no_peers.workspace.path / "acp-mode").write_text("no-peers", encoding="utf-8")
        driver = AgyDriver()
        session = driver.start(req_no_peers)
        try:
            assert (
                driver.probe(ProbeRequest(session, time.monotonic() + 5.0, refresh=False)) is False
            )
        finally:
            driver.stop(session)

    def test_busy_turn_defers_delivery_and_refresh_probe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        exe = _write_fake_agy(tmp_path)
        req = _launch_request(tmp_path, exe, model="gemini-4-hydrogen-medium")
        (req.workspace.path / "acp-mode").write_text("slow-turn", encoding="utf-8")
        driver = AgyDriver()
        session = driver.start(req)
        try:
            assert (
                driver.probe(ProbeRequest(session, time.monotonic() + 5.0, refresh=False)) is True
            )
            assert (
                driver.deliver(DeliveryRequest(session, "alice", new_id(), "Slow work"))
                is DeliveryAcceptance.ACCEPTED
            )
            assert (
                driver.deliver(DeliveryRequest(session, "alice", new_id(), "Second message"))
                is DeliveryAcceptance.REJECTED
            )
            assert (
                driver.probe(ProbeRequest(session, time.monotonic() + 5.0, refresh=True))
                is ProbeState.DEFERRED
            )
        finally:
            driver.stop(session)

    def test_read_only_installs_hooks_and_oauth_symlinks_app_data_and_set_model(
        self, tmp_path: Path
    ) -> None:
        oauth_dir = tmp_path / "oauth-gemini"
        (oauth_dir / "antigravity-cli").mkdir(parents=True)
        exe = _write_fake_agy(tmp_path)
        req = _launch_request(
            tmp_path,
            exe,
            account=str(oauth_dir),
            model="gemini-4-hydrogen-low",
            tools=ToolMode.READ_ONLY,
            scope=ProfileScope.READ_ONLY,
            environment=frozenset(),
        )
        driver = AgyDriver()
        session = driver.start(req)
        try:
            assert req.auth_file is not None
            isolated = req.auth_file.parent / "agy" / "gemini"
            assert (isolated / "antigravity-cli").is_symlink()
            assert (isolated / "antigravity-cli").resolve() == (
                oauth_dir / "antigravity-cli"
            ).resolve()
            hooks_file = isolated / "config" / "hooks.json"
            assert hooks_file.is_file()
            hooks_data = json.loads(hooks_file.read_text(encoding="utf-8"))
            cmd = hooks_data["mz-relay-managed-ro"]["PreToolUse"][0]["hooks"][0]["command"]
            assert "agy-managed-ro" in cmd
            assert str(req.workspace.path.resolve()) in cmd
        finally:
            driver.stop(session)

        entries = _read_log(req.workspace.path)
        set_model = next(e for e in entries if e.get("method") == "session/set_model")
        assert set_model["params"]["modelId"] == "gemini-4-hydrogen-low"  # type: ignore[index]
