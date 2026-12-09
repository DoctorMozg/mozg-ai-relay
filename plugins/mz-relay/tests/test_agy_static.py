"""Static Antigravity CLI (agy) support: roster, adapter, snippet, doctor, CLI markers, gate."""

from __future__ import annotations

import io
import json
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from mz_relay.adapters.agy import AgyAdapter
from mz_relay.cli import AGENT_ENV_MARKERS, EXIT_OK, EXIT_USAGE, Terminal, main
from mz_relay.delivery import DeliveryBinding, DeliveryJob, Outcome
from mz_relay.doctor import TESTED_VERSIONS, Doctor
from mz_relay.errors import BindingError, RosterError
from mz_relay.gate import AgyGate, managed_agy_read_only_decision, parse_agy_hook_input
from mz_relay.hooks import run_hook
from mz_relay.identity import IdentityQuery, resolve_identity
from mz_relay.ids import new_id
from mz_relay.install import agy_snippet
from mz_relay.roster import Harness, RosterCache, ToolMode, parse_roster
from mz_relay.service import READ_ONLY_LINES
from mz_relay.tool_backend import MCP_HARNESSES
from relay_rig import PLUGIN, PROC_WAIT_S, envelope, paths_in

CWD = "/tmp/agy-work"
CONV_ID = "055a398f-db14-4c5f-abbb-1bf03f8120a7"


def _agy_roster(cwd: str = CWD, *, tools: str = "full", agy_home: str | None = None) -> str:
    extra = f'agy_home = "{agy_home}"\n' if agy_home is not None else ""
    return f"""version = 1
[agents.builder]
harness = "agy"
label = "personal"
zone = "personal"
role = "builder"
description = "Antigravity CLI agent."
tools = "{tools}"
cwd = "{cwd}"
{extra}"""


class TestAgyRosterAndIdentity:
    def test_parses_agy_agent_with_default_and_explicit_home(self, tmp_path: Path) -> None:
        pw_home = tmp_path / "home"
        roster = parse_roster(_agy_roster(), pw_home=pw_home)
        agent = roster.get("builder")
        assert agent.harness is Harness.AGY
        assert agent.agy_home == pw_home / ".gemini"

        custom = tmp_path / "custom-gemini"
        roster2 = parse_roster(_agy_roster(agy_home=str(custom)), pw_home=pw_home)
        assert roster2.get("builder").agy_home == custom

    def test_rejects_foreign_harness_keys_on_agy(self, tmp_path: Path) -> None:
        bad = _agy_roster() + 'claude_config_dir = "/tmp/claude"\n'
        with pytest.raises(RosterError, match="does not apply to a agy agent"):
            parse_roster(bad, pw_home=tmp_path)

    def test_resolves_agy_identity_by_name_and_cwd(self, tmp_path: Path) -> None:
        work = tmp_path / "repo"
        work.mkdir()
        roster = parse_roster(_agy_roster(str(work)), pw_home=tmp_path)
        assert resolve_identity(roster, IdentityQuery(Harness.AGY, work)).name == "builder"
        assert (
            resolve_identity(roster, IdentityQuery(Harness.AGY, tmp_path, name="builder")).name
            == "builder"
        )


class TestAgyAdapterAndCoreWiring:
    def test_adapter_validates_none_and_rejects_push_bindings(self, tmp_path: Path) -> None:
        roster = parse_roster(_agy_roster(), pw_home=tmp_path)
        spec = roster.get("builder")
        adapter = AgyAdapter()
        assert adapter.validate_binding(spec, None) is None
        with pytest.raises(BindingError):
            adapter.validate_binding(spec, {"socket": "/tmp/x.sock"})

    def test_adapter_deliver_and_confirm_are_pull_only(self, tmp_path: Path) -> None:
        from mz_relay.envelope import Status
        from mz_relay.store import StoredMessage

        roster = parse_roster(_agy_roster(), pw_home=tmp_path)
        spec = roster.get("builder")
        row = StoredMessage(
            envelope=envelope(new_id(), source="alice", to="builder", body="ping"),
            status=Status.QUEUED,
            created_at=1.0,
            updated_at=1.0,
            attempts=0,
            next_attempt_at=None,
            lease_until=None,
            handed_off_at=None,
            via=None,
            reason=None,
        )
        job = DeliveryJob(row, "text", spec, DeliveryBinding("pull", {}), 2.0)
        adapter = AgyAdapter()
        assert adapter.deliver(job).outcome is Outcome.PULL_ONLY
        assert adapter.confirm(job).outcome is Outcome.PULL_ONLY

    def test_agy_in_mcp_harnesses_and_read_only_lines(self) -> None:
        assert Harness.AGY in MCP_HARNESSES
        assert Harness.AGY in READ_ONLY_LINES
        assert TESTED_VERSIONS["agy"] == "1.5.27"


class TestAgySnippetCliAndDoctor:
    def test_agy_snippet_and_cli_output(self, capsys: pytest.CaptureFixture[str]) -> None:
        bin_path = Path("/usr/local/bin/mz-relay")
        data = agy_snippet(bin_path, "builder")
        assert data == {
            "mcpServers": {
                "mz-relay": {
                    "command": "/usr/local/bin/mz-relay",
                    "args": ["mcp", "--harness", "agy"],
                    "env": {"MZ_RELAY_NAME": "builder"},
                }
            }
        }
        assert main(["snippet", "agy", "--name", "builder"]) == EXIT_OK
        rendered = json.loads(capsys.readouterr().out)
        assert rendered["mcpServers"]["mz-relay"]["args"] == ["mcp", "--harness", "agy"]
        assert rendered["mcpServers"]["mz-relay"]["env"] == {"MZ_RELAY_NAME": "builder"}

    @pytest.mark.parametrize(
        "marker",
        ["ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_PROJECT_ID"],
    )
    def test_antigravity_env_markers_refuse_user_commands(self, marker: str) -> None:
        assert marker in AGENT_ENV_MARKERS
        terminal = Terminal(lambda: True, lambda _: "yes", {marker: "1"})
        assert main(["send", "builder", "hi"], terminal=terminal) == EXIT_USAGE

    def test_doctor_checks_agy_home_and_version(self, relay_home: Path) -> None:
        paths = paths_in(relay_home)
        paths.config_dir.mkdir(parents=True, exist_ok=True)
        home = relay_home / "missing-gemini"
        paths.roster.write_text(_agy_roster(str(relay_home), agy_home=str(home)), encoding="utf-8")

        def fake_run(
            argv: Sequence[str], env: Mapping[str, str], timeout: float
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 0, stdout="1.5.27\n", stderr="")

        def fake_which(name: str) -> str | None:
            return "/usr/local/bin/agy" if name == "agy" else None

        findings = Doctor(paths, run=fake_run, which=fake_which).check()
        by_topic = {f.topic: f for f in findings}
        assert by_topic["builder"].level == "warn"
        assert by_topic["agy version"].level == "ok"

        home.mkdir()
        findings2 = Doctor(paths, run=fake_run, which=fake_which).check()
        assert {f.topic: f for f in findings2}["builder"].level == "ok"


class TestAgyPreToolUseGate:
    def test_gate_denies_write_for_read_only_and_allows_read_and_relay_mcp(
        self, relay_home: Path
    ) -> None:
        work = relay_home / "work"
        work.mkdir()
        paths = paths_in(relay_home)
        paths.roster.write_text(_agy_roster(str(work), tools="read_only"), encoding="utf-8")
        gate = AgyGate(RosterCache(paths.roster, paths.pw_home), env={})

        def check(name: str, args: dict[str, object] | None = None) -> dict[str, object]:
            payload = {
                "conversationId": CONV_ID,
                "cwd": str(work),
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "t1", "name": name, "args": args or {}},
            }
            return gate.decide(parse_agy_hook_input(json.dumps(payload)))

        assert check("read_file", {"Path": str(work / "a.py")}) == {"decision": "allow"}
        assert check("call_mcp_tool", {"ServerName": "mz-relay", "ToolName": "send"}) == {
            "decision": "allow"
        }
        denied_write = check("write_to_file", {"TargetFile": str(work / "a.py")})
        assert denied_write["decision"] == "deny"
        assert "read_only" in str(denied_write["reason"])
        denied_cmd = check("run_command", {"CommandLine": "rm -rf /"})
        assert denied_cmd["decision"] == "deny"
        denied_other_mcp = check("call_mcp_tool", {"ServerName": "other-server", "ToolName": "x"})
        assert denied_other_mcp["decision"] == "deny"

    def test_gate_allows_writes_for_full_agent(self, relay_home: Path) -> None:
        work = relay_home / "work"
        work.mkdir()
        paths = paths_in(relay_home)
        paths.roster.write_text(_agy_roster(str(work), tools="full"), encoding="utf-8")
        gate = AgyGate(RosterCache(paths.roster, paths.pw_home), env={})
        payload = {
            "conversationId": CONV_ID,
            "cwd": str(work),
            "hookEventName": "PreToolUse",
            "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "pytest"}},
        }
        assert gate.decide(parse_agy_hook_input(json.dumps(payload))) == {"decision": "allow"}

    def test_hooks_json_command_runs_agy_gate_end_to_end(
        self, relay_home: Path, relay_env: dict[str, str]
    ) -> None:
        work = relay_home / "work"
        work.mkdir()
        paths_in(relay_home).roster.write_text(
            _agy_roster(str(work), tools="read_only"), encoding="utf-8"
        )
        hooks = json.loads((PLUGIN / "hooks.json").read_text(encoding="utf-8"))
        command = hooks["mz-relay-gate"]["PreToolUse"][0]["hooks"][0]["command"]
        payload = {
            "conversationId": CONV_ID,
            "cwd": str(work),
            "hookEventName": "PreToolUse",
            "toolCall": {"id": "t1", "name": "write_file", "args": {"Path": str(work / "x")}},
        }
        done = subprocess.run(
            ["/bin/sh", "-c", command],
            cwd=PLUGIN,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=relay_env,
            timeout=PROC_WAIT_S,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        result = json.loads(done.stdout)
        assert result["decision"] == "deny"
        assert set(result) == {"decision", "reason"}

    def test_tool_mode_default_is_full(self, tmp_path: Path) -> None:
        raw = """version = 1
[agents.builder]
harness = "agy"
label = "personal"
zone = "personal"
role = "builder"
description = "Antigravity CLI agent."
"""
        assert parse_roster(raw, pw_home=tmp_path).get("builder").tools is ToolMode.FULL


class TestAgyManagedReadOnlyHook:
    def test_managed_ro_decision_allows_workspace_reads_and_relay_mcp_only(
        self, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()
        outside = tmp_path / "secret.txt"
        outside.write_text("secret", encoding="utf-8")

        def decide(
            name: str, args: dict[str, object] | None = None, *, web_research: bool = False
        ) -> dict[str, object]:
            payload = {
                "conversationId": CONV_ID,
                "cwd": str(work),
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "t1", "name": name, "args": args or {}},
            }
            return managed_agy_read_only_decision(
                parse_agy_hook_input(json.dumps(payload)),
                work,
                web_research=web_research,
            )

        assert decide("call_mcp_tool", {"ServerName": "relay", "ToolName": "peers"}) == {
            "decision": "allow"
        }
        assert decide("read_file", {"Path": str(work / "a.py")}) == {"decision": "allow"}
        assert decide("read_file", {"Path": "sub/a.py"}) == {"decision": "allow"}
        assert decide("read_file", {"Path": str(outside)})["decision"] == "deny"
        assert decide("read_file", {"Path": "../secret.txt"})["decision"] == "deny"
        assert decide("write_file", {"Path": str(work / "a.py")})["decision"] == "deny"
        assert decide("edit_file", {"Path": str(work / "a.py")})["decision"] == "deny"
        assert decide("run_command", {"CommandLine": "ls"})["decision"] == "deny"
        assert decide("call_mcp_tool", {"ServerName": "other", "ToolName": "x"})["decision"] == (
            "deny"
        )
        assert decide("search_web", {"query": "x"})["decision"] == "deny"
        assert decide("search_web", {"query": "x"}, web_research=True) == {"decision": "allow"}

    def test_run_hook_agy_managed_ro_fails_closed_on_bad_input_or_args(
        self, tmp_path: Path
    ) -> None:
        work = tmp_path / "work"
        work.mkdir()

        def invoke(argv: list[str], raw_stdin: str) -> dict[str, object]:
            out = io.StringIO()
            err = io.StringIO()
            rc = run_hook(argv, io.StringIO(raw_stdin), out, err, {})
            assert rc == 0
            parsed = json.loads(out.getvalue())
            assert isinstance(parsed, dict)
            return parsed

        assert invoke(["agy-managed-ro", "--workspace", str(work)], "not-json")["decision"] == (
            "deny"
        )
        assert invoke(["agy-managed-ro", "--workspace", "relative/dir"], "{}")["decision"] == (
            "deny"
        )
        assert invoke(["agy-managed-ro"], "{}")["decision"] == "deny"

        valid = json.dumps(
            {
                "conversationId": CONV_ID,
                "cwd": str(work),
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "t1", "name": "search_web", "args": {"query": "docs"}},
            }
        )
        assert invoke(["agy-managed-ro", "--workspace", str(work)], valid)["decision"] == "deny"
        assert invoke(["agy-managed-ro", "--workspace", str(work), "--web-research"], valid) == {
            "decision": "allow"
        }
