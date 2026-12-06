"""Exact-session OpenCode wake admission and native delivery."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from contextlib import closing, nullcontext
from pathlib import Path

import pytest
from mz_relay.cli import Terminal, main
from mz_relay.errors import RelayError
from mz_relay.managed.keeper_client import ProcessIdentity
from mz_relay.message_wake import BoardWakePage, MessageWake
from mz_relay.opencode_wake import OpenCodeServer, resume_session
from mz_relay.paths import Paths
from mz_relay.roster import AgentSpec, load_roster
from mz_relay.store import Store
from relay_rig import FakeClock

SESSION = "ses_0123456789abcdef"
PROMPT_ID = "msg_0123456789abcdef"


class Server:
    def __init__(self, location: Path, *, exists: bool = True, connected: bool = True) -> None:
        self.location = location
        self.exists = exists
        self.connected = connected
        self.calls: list[tuple[str, str, dict[str, object] | None]] = []

    def close(self) -> None:
        return

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, object] | None = None,
        *,
        timeout: float = 5,
    ) -> object:
        self.calls.append((method, path, body))
        if path == f"/api/session/{SESSION}":
            return (
                {
                    "id": SESSION,
                    "location": {"directory": str(self.location)},
                    "model": {"providerID": "provider", "id": "model", "variant": "default"},
                }
                if self.exists
                else None
            )
        if path == f"/api/session/{SESSION}/message/{PROMPT_ID}":
            if any(method == "POST" for method, _, _ in self.calls):
                return {"type": "user", "id": PROMPT_ID, "sessionID": SESSION}
            return None
        if method == "PUT" and path.startswith("/api/experimental/mcp/relay?"):
            return None
        if path.startswith("/api/mcp?"):
            status = "connected" if self.connected else "error"
            return [{"name": "relay", "status": {"status": status}}]
        if path.endswith("/prompt"):
            return {"type": "user", "id": PROMPT_ID, "sessionID": SESSION}
        assert path == f"/api/experimental/session/{SESSION}/wait"
        return None


@pytest.mark.parametrize(("exists", "wrong_workspace"), [(False, False), (True, True)])
def test_missing_or_wrong_workspace_session_never_receives_a_prompt(
    tmp_path: Path, exists: bool, wrong_workspace: bool
) -> None:
    server = Server(tmp_path / "elsewhere" if wrong_workspace else tmp_path, exists=exists)
    with pytest.raises(RelayError, match="authorized workspace"):
        resume_session(server, tmp_path, SESSION, PROMPT_ID)
    assert server.calls == [("GET", f"/api/session/{SESSION}", None)]


def test_wake_retries_wait_on_the_same_native_message(tmp_path: Path) -> None:
    server = Server(tmp_path)
    resume_session(server, tmp_path, SESSION, PROMPT_ID)
    resume_session(server, tmp_path, SESSION, PROMPT_ID)
    prompts = [entry for entry in server.calls if entry[1].endswith("/prompt")]
    assert len(prompts) == 1
    method, path, body = prompts[0]
    assert method == "POST"
    assert path == f"/api/session/{SESSION}/prompt"
    assert body is not None
    assert body["id"] == PROMPT_ID
    assert "board_planner_notices" in str(body["text"])
    assert "board_watcher_notices" in str(body["text"])


def test_session_cannot_wake_after_switching_away_from_enrolled_model(tmp_path: Path) -> None:
    server = Server(tmp_path)
    with pytest.raises(RelayError, match="enrolled model"):
        resume_session(server, tmp_path, SESSION, PROMPT_ID, model="other/model")
    assert server.calls == [("GET", f"/api/session/{SESSION}", None)]


def test_offline_prompt_waits_for_the_workspace_relay_mcp(tmp_path: Path) -> None:
    server = Server(tmp_path, connected=False)
    with pytest.raises(OSError, match="MCP"):
        resume_session(
            server,
            tmp_path,
            SESSION,
            PROMPT_ID,
            relay_config={
                "type": "local",
                "command": ["/fake/relay"],
                "cwd": str(tmp_path),
                "environment": {},
                "protocol": "legacy",
                "codemode": False,
            },
        )
    assert [method for method, _, _ in server.calls] == ["GET", "GET", "PUT", "GET"]


@pytest.mark.parametrize("planner", [True, False], ids=["planner", "watcher"])
def test_open_code_enrollment_authorizes_one_offline_launch(
    relay_paths: Paths, monkeypatch: pytest.MonkeyPatch, planner: bool
) -> None:
    root = relay_paths.config_dir
    monkeypatch.setenv("MZ_RELAY_HOME", str(root))
    monkeypatch.setenv("MZ_RELAY_OPENCODE_SESSION", SESSION)
    workspace = root / "workspace"
    workspace.mkdir()
    binary = root / "opencode"
    binary.write_text("#!/bin/sh\nprintf 'opencode v2.4.4\\n'\n")
    binary.chmod(0o700)
    proof_file = root / "planner.key"
    for file, proof in ((root / "operator.key", "operator-proof"), (proof_file, "planner-proof")):
        file.write_text(proof + "\n")
        file.chmod(0o600)
    config = root / "managed.toml"
    config_text = f'''operator_capability = "operator.key"
executable_roots = ["{root}"]
[repositories]
main = "{workspace}"
[profiles.native]
harness = "opencode"
label = "personal"
zone = "personal"
account = "env"
executable = "{binary}"
model = "provider/model"
tools = "full"
scope = "workspace"
'''
    if planner:
        config_text += """
[orchestrators.planner]
capability = "planner.key"
projects = ["demo"]
profiles = ["native"]
repositories = ["main"]
actions = []
"""
    config.write_text(config_text)
    config.chmod(0o600)
    name = "planner" if planner else "watcher"
    planner_scope = """[planner]
principal = "planner"
project = "demo"
"""
    relay_paths.roster.write_text(f'''version = 1
{planner_scope if planner else ""}
[agents.{name}]
harness = "opencode"
label = "personal"
zone = "personal"
role = "planner"
description = "Watches the project."
cwd = "{workspace}"
''')
    endpoint = Server(workspace)

    def start(_binary: Path, _workspace: Path, env: Mapping[str, str]) -> Server:
        assert "MZ_RELAY_OPENCODE_SESSION" not in env
        assert "MZ_RELAY_ORCHESTRATOR_AUTH_FILE" not in env
        assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["permissions"] == [
            {"action": "*", "resource": "*", "effect": "deny"},
            {"action": "relay_*", "resource": "*", "effect": "allow"},
        ]
        return endpoint

    monkeypatch.setattr(OpenCodeServer, "start", start)
    arguments = [
        "wake",
        "enroll",
        name,
        "--repository",
        "main",
        "--profile",
        "native",
        "--session",
        SESSION,
    ]
    terminal = Terminal(lambda: True, lambda _: "yes", {})
    if planner:
        assert main(arguments, terminal=terminal) == 1
        arguments.extend(["--orchestrator-auth-file", str(proof_file)])
    assert main(arguments, terminal=terminal) == 0
    assert endpoint.calls == [("GET", f"/api/session/{SESSION}", None)]
    assert "planner-proof" not in (root / "wake.toml").read_text()
    roster = load_roster(relay_paths.roster, pw_home=relay_paths.pw_home)
    clock = FakeClock()
    receipt = ProcessIdentity.capture(os.getpid())
    assert receipt is not None
    launches: list[tuple[str, ...]] = []

    def launch(_spec: AgentSpec, argv: tuple[str, ...]) -> ProcessIdentity:
        launches.append(argv)
        return receipt

    operation = "planner-notice:demo-2:generation" if planner else "watcher-notice:demo-2:11"
    with closing(Store(relay_paths.db)) as store:
        wake = MessageWake(
            relay_paths,
            store.wakes,
            clock,
            launch,
            board_work=lambda _spec, _cursor: BoardWakePage((operation,)),
            board_admission=lambda _spec, _operation: nullcontext(True),
        )
        if planner:
            proof_file.unlink()
            wake.run_once(roster, lambda: False)
            assert launches == []
            proof_file.write_text("planner-proof\n")
            proof_file.chmod(0o600)
        wake.run_once(roster, lambda: False)
        wake.run_once(roster, lambda: False)

    [argv] = launches
    assert argv[:2] == (str(binary), SESSION)
    assert argv[2].startswith("msg_")
    assert operation not in " ".join(argv)
