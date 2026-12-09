"""Static wake enrollment and ACP wake launcher tests for Antigravity CLI (agy)."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
from mz_relay.agy_wake import launch_agy_wake, verify_conversation
from mz_relay.cli import EXIT_ERROR, EXIT_OK, Terminal, main
from mz_relay.errors import RelayError
from mz_relay.paths import Paths
from mz_relay.roster import Harness, load_roster
from mz_relay.store import Registration, Store
from mz_relay.wake_enrollment import build_agy_wake, native_command, validate_binding
from relay_rig import wait_until

SESSION = "1673b245-d783-4c21-8f52-ab192a80f514"
NAME = "agy-worker"
TERMINAL = Terminal(lambda: True, lambda _: "yes", {})

_FAKE_WAKE_ACP = """import json
import os
import pathlib
import sys

if sys.argv[1:] == ["--version"]:
    ver_file = pathlib.Path(__file__).with_name("fake-ver")
    ver = ver_file.read_text().strip() if ver_file.is_file() else "1.5.27"
    print(ver)
    raise SystemExit(0)

if sys.argv[1:] == ["usage", "--json"]:
    signed_file = pathlib.Path(__file__).with_name("fake-signed")
    signed = signed_file.read_text().strip() if signed_file.is_file() else "yes"
    if signed == "yes":
        print("{}")
        raise SystemExit(0)
    print("Error: Please sign in")
    raise SystemExit(1)

assert sys.argv[1] == "acp"
log = pathlib.Path("wake-acp.jsonl")
def record(item):
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(item) + "\\n")

if "--gemini-dir" in sys.argv:
    gdir = pathlib.Path(sys.argv[sys.argv.index("--gemini-dir") + 1])
    record({
        "gemini_dir": str(gdir),
        "has_ro_hooks": (gdir / "config" / "hooks.json").is_file(),
    })

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    frame = json.loads(line)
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
                "agentCapabilities": {"sessionCapabilities": {"resume": {}, "close": {}}},
            },
        })
    elif method == "authenticate":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
    elif method == "session/resume":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "configOptions": [
                    {
                        "id": "model",
                        "category": "model",
                        "type": "select",
                        "currentValue": "gemini-4-hydrogen-medium",
                        "options": [
                            {"value": "gemini-4-hydrogen-medium", "name": "Hydrogen"},
                            {"value": "gemini-4-neon-high", "name": "Neon"},
                        ],
                    }
                ]
            },
        })
    elif method == "session/set_config_option":
        send({"jsonrpc": "2.0", "id": rid, "result": {"configOptions": []}})
    elif method == "session/prompt":
        send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn"}})
    elif method == "session/close":
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
"""


def _write_summary_db(gemini_dir: Path, session_id: str, workspace_uris: str) -> None:
    db_path = gemini_dir / "antigravity-cli" / "conversation_summaries.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, workspace_uris TEXT NOT NULL)"
        )
        db.execute(
            "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?)",
            (session_id, workspace_uris),
        )
        db.commit()


def _setup_env(
    relay_paths: Paths,
    monkeypatch: pytest.MonkeyPatch,
    *,
    account_mode: str = "oauth",
    planner: bool = False,
) -> tuple[Path, Path, Path, Path]:
    root = relay_paths.config_dir
    workspace = root / "work"
    gemini_dir = root / "gemini"
    workspace.mkdir()
    gemini_dir.mkdir()
    executable = root / "fake-agy"
    executable.write_text(f"#!{sys.executable}\n{_FAKE_WAKE_ACP}", encoding="utf-8")
    executable.chmod(0o700)
    monkeypatch.setenv("MZ_RELAY_HOME", str(root))
    for key, proof in (("operator.key", "op-secret"), ("planner.key", "plan-secret")):
        path = root / key
        path.write_text(proof + "\n", encoding="utf-8")
        path.chmod(0o600)

    planner_section = f'[planner]\nprincipal = "{NAME}"\nproject = "demo"\n' if planner else ""
    relay_paths.roster.write_text(
        f"""version = 1
{planner_section}
[agents.{NAME}]
harness = "agy"
label = "personal"
zone = "personal"
role = "builder"
description = "Antigravity static wake agent."
cwd = "{workspace}"
agy_home = "{gemini_dir}"
""",
        encoding="utf-8",
    )
    account = "env" if account_mode == "env" else str(gemini_dir)
    env_line = 'environment = ["GEMINI_API_KEY"]' if account_mode == "env" else "environment = []"
    orc_section = (
        f"""
[orchestrators.{NAME}]
capability = "planner.key"
projects = ["demo"]
profiles = ["native"]
repositories = ["main"]
actions = ["status"]
"""
        if planner
        else ""
    )
    config = root / "managed.toml"
    config.write_text(
        f"""operator_capability = "operator.key"
executable_roots = ["{root}"]
[repositories]
main = "{workspace}"
[profiles.native]
harness = "agy"
label = "personal"
zone = "personal"
account = "{account}"
executable = "{executable}"
model = "gemini-4-neon-high"
{env_line}
tools = "full"
scope = "workspace"
{orc_section}
""",
        encoding="utf-8",
    )
    config.chmod(0o600)
    _write_summary_db(gemini_dir, SESSION, json.dumps([workspace.as_uri()]))
    return root, workspace, gemini_dir, executable


class TestVerifyConversation:
    def test_accepts_uri_and_plain_path_and_rejects_mismatch(self, tmp_path: Path) -> None:
        gemini_dir = tmp_path / "gemini"
        work = tmp_path / "work"
        other = tmp_path / "other"
        work.mkdir()
        other.mkdir()

        _write_summary_db(gemini_dir, SESSION, json.dumps([work.as_uri()]))
        verify_conversation(gemini_dir, work, SESSION)

        _write_summary_db(gemini_dir, SESSION, str(work))
        verify_conversation(gemini_dir, work, SESSION)

        with pytest.raises(RelayError) as exc:
            verify_conversation(gemini_dir, other, SESSION)
        assert exc.value.code == "wake_session_unverified"


class TestAgyWakeEnrollmentAndLaunch:
    def test_enrolls_oauth_agy_session_and_launches_wake_turn(
        self, relay_paths: Paths, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _root, workspace, _gemini_dir, executable = _setup_env(
            relay_paths, monkeypatch, account_mode="oauth"
        )
        rc = main(
            [
                "wake",
                "enroll",
                NAME,
                "--repository",
                "main",
                "--profile",
                "native",
                "--session",
                SESSION,
            ],
            terminal=TERMINAL,
        )
        assert rc == EXIT_OK

        spec = load_roster(relay_paths.roster, pw_home=relay_paths.pw_home).get(NAME)
        from mz_relay.managed.config import load_managed_config

        config = load_managed_config(relay_paths)
        assert config is not None
        binding = validate_binding(relay_paths, config, spec, "main", "native", SESSION)
        cmd = native_command(relay_paths, spec, binding)
        assert cmd.argv == (str(executable), SESSION, "wake")

        wake_cfg = build_agy_wake(relay_paths, spec, binding, executable)
        assert wake_cfg.auth_method is None
        identity = launch_agy_wake(wake_cfg)
        assert identity.pid > 0

        log_path = workspace / "wake-acp.jsonl"
        wait_until(
            lambda: (
                log_path.is_file()
                and any(
                    json.loads(line).get("method") == "session/close"
                    for line in log_path.read_text(encoding="utf-8").splitlines()
                    if line
                )
            ),
            timeout_s=5.0,
        )
        entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        rpc = [e for e in entries if "method" in e]
        methods = [e["method"] for e in rpc]
        assert methods[:4] == [
            "initialize",
            "session/resume",
            "session/set_config_option",
            "session/prompt",
        ]
        resume = rpc[1]["params"]
        assert resume["sessionId"] == SESSION
        mcp = resume["mcpServers"][0]
        assert mcp["args"][-3:] == ["mcp", "--harness", "agy"]
        assert any(item == {"name": "MZ_RELAY_NAME", "value": NAME} for item in mcp["env"])

    def test_read_only_wake_uses_isolated_hooks_dir_and_cleans_up(
        self, relay_paths: Paths, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _root, workspace, gemini_dir, executable = _setup_env(
            relay_paths, monkeypatch, account_mode="oauth"
        )
        from mz_relay.agy_wake import AgyWakeConfig

        cfg = AgyWakeConfig(
            executable=executable,
            workspace=workspace,
            gemini_dir=gemini_dir,
            env={"PATH": "/usr/bin:/bin"},
            model="gemini-4-neon-high",
            session_id=SESSION,
            mcp_server={"name": "relay", "command": "mz-relay", "args": [], "env": []},
            read_only=True,
            auth_method=None,
            prompt="Check inbox.",
        )
        identity = launch_agy_wake(cfg)
        log_path = workspace / "wake-acp.jsonl"
        wait_until(
            lambda: (
                log_path.is_file()
                and any(
                    json.loads(line).get("method") == "session/close"
                    for line in log_path.read_text(encoding="utf-8").splitlines()
                    if line
                )
            ),
            timeout_s=5.0,
        )
        entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        first = entries[0]
        assert first["has_ro_hooks"] is True
        isolated = Path(first["gemini_dir"])
        assert isolated != gemini_dir
        assert not (gemini_dir / "config" / "hooks.json").exists()
        wait_until(lambda: not identity.is_current() and not isolated.exists(), timeout_s=5.0)

    def test_enrolls_env_planner_with_proof_and_authenticates_on_wake(
        self, relay_paths: Paths, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "api-key-test")
        root, workspace, _gemini_dir, executable = _setup_env(
            relay_paths, monkeypatch, account_mode="env", planner=True
        )
        proof = root / "planner.key"
        # Missing proof is refused for a planner.
        assert (
            main(
                [
                    "wake",
                    "enroll",
                    NAME,
                    "--repository",
                    "main",
                    "--profile",
                    "native",
                    "--session",
                    SESSION,
                ],
                terminal=TERMINAL,
            )
            == EXIT_ERROR
        )
        # Valid proof succeeds.
        assert (
            main(
                [
                    "wake",
                    "enroll",
                    NAME,
                    "--repository",
                    "main",
                    "--profile",
                    "native",
                    "--session",
                    SESSION,
                    "--orchestrator-auth-file",
                    str(proof),
                ],
                terminal=TERMINAL,
            )
            == EXIT_OK
        )
        spec = load_roster(relay_paths.roster, pw_home=relay_paths.pw_home).get(NAME)
        from mz_relay.managed.config import load_managed_config

        config = load_managed_config(relay_paths)
        assert config is not None
        binding = validate_binding(
            relay_paths, config, spec, "main", "native", SESSION, orchestrator_auth=proof
        )
        wake_cfg = build_agy_wake(relay_paths, spec, binding, executable)
        assert wake_cfg.auth_method == "gemini-api-key"
        launch_agy_wake(wake_cfg)
        log_path = workspace / "wake-acp.jsonl"
        wait_until(
            lambda: (
                log_path.is_file()
                and any(
                    json.loads(line).get("method") == "session/close"
                    for line in log_path.read_text(encoding="utf-8").splitlines()
                    if line
                )
            ),
            timeout_s=5.0,
        )
        entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        rpc = [e for e in entries if "method" in e]
        assert rpc[1]["method"] == "authenticate"
        assert rpc[1]["params"] == {"methodId": "gemini-api-key"}
        mcp_env = {item["name"]: item["value"] for item in rpc[2]["params"]["mcpServers"][0]["env"]}
        assert mcp_env["MZ_RELAY_ORCHESTRATOR_AUTH_FILE"] == str(proof)

    def test_refuses_signed_out_oauth_and_online_conflict(
        self, relay_paths: Paths, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root, _workspace, _gemini_dir, _executable = _setup_env(
            relay_paths, monkeypatch, account_mode="oauth"
        )
        signed_flag = root / "fake-signed"
        signed_flag.write_text("no", encoding="utf-8")
        assert (
            main(
                [
                    "wake",
                    "enroll",
                    NAME,
                    "--repository",
                    "main",
                    "--profile",
                    "native",
                    "--session",
                    SESSION,
                ],
                terminal=TERMINAL,
            )
            == EXIT_ERROR
        )

        signed_flag.write_text("yes", encoding="utf-8")
        store = Store(relay_paths.db)
        try:
            store.upsert_registration(
                Registration(
                    token="tok-1",
                    name=NAME,
                    harness=Harness.AGY,
                    zone="personal",
                    pid=9999,
                    client="mcp",
                    delivery_mode=None,
                    binding=None,
                    online=True,
                    created_at=1.0,
                    last_seen=1.0,
                )
            )
        finally:
            store.close()
        assert (
            main(
                [
                    "wake",
                    "enroll",
                    NAME,
                    "--repository",
                    "main",
                    "--profile",
                    "native",
                    "--session",
                    SESSION,
                ],
                terminal=TERMINAL,
            )
            == EXIT_ERROR
        )
