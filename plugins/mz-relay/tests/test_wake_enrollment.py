"""Exercise operator setup and the static wake fence with local harness fixtures."""

from __future__ import annotations

import json
import os
import stat
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path

import pytest
from mz_relay.cli import Terminal, main
from mz_relay.envelope import Status
from mz_relay.ids import new_id
from mz_relay.managed.keeper_client import ProcessIdentity
from mz_relay.message_wake import BoardWakePage, MessageWake
from mz_relay.paths import Paths
from mz_relay.roster import AgentSpec, Harness, load_roster
from mz_relay.store import Store
from relay_rig import FakeClock, envelope

SESSION = "1673b245-d783-4c21-8f52-ab192a80f514"
NAME = "build-agent"
TERMINAL = Terminal(lambda: True, lambda _: "yes", {})
FIXTURE_PROOF = "operator-fixture-key"


@dataclass(frozen=True)
class Local:
    paths: Paths
    harness: Harness
    executable: Path
    workspace: Path
    account: Path
    session_file: Path

    @property
    def config(self) -> Path:
        return self.paths.config_dir / "managed.toml"

    @property
    def wake(self) -> Path:
        return self.paths.config_dir / "wake.toml"

    def enroll(self) -> int:
        return main(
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

    def fixture_cli(self, *, version: str | None = None, signed_in: bool = True) -> None:
        if version is None:
            version = (
                "codex-cli 0.173.0" if self.harness is Harness.CODEX else "2.1.332 (Claude Code)"
            )
        self.executable.write_text(
            "#!/bin/sh\n"
            'if [ -n "${ANTHROPIC_API_KEY:-}${OPENAI_API_KEY:-}" ] || '
            '[ -n "${MZ_RELAY_ORCHESTRATOR_AUTH_FILE:-}" ]; then exit 9; fi\n'
            f"if [ \"$1\" = --version ]; then printf '%s\\n' '{version}'; exit 0; fi\n"
            'account="${CODEX_HOME:-${CLAUDE_CONFIG_DIR:-}}"\n'
            f"if [ \"$account\" != '{self.account}' ]; then exit 8; fi\n"
            'if [ "$1 $2" = "login status" ] || [ "$1 $2" = "auth status" ]; then\n'
            f"  printf '%s\\n' '{{\"loggedIn\": {str(signed_in).lower()}}}'\n"
            f"  exit {0 if signed_in else 1}\n"
            "fi\nexit 7\n"
        )
        self.executable.chmod(0o700)

    def native_session(self, cwd: Path) -> None:
        data = (
            {"type": "session_meta", "payload": {"id": SESSION, "cwd": str(cwd)}}
            if self.harness is Harness.CODEX
            else {"type": "user", "sessionId": SESSION, "cwd": str(cwd)}
        )
        self.session_file.write_text(json.dumps(data) + "\n")


@pytest.fixture(params=[Harness.CODEX, Harness.CLAUDE])
def local(
    relay_paths: Paths, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Local:
    harness = Harness(request.param)
    root = relay_paths.config_dir
    workspace, account = root / "work", root / "account"
    workspace.mkdir()
    account.mkdir()
    launcher = root / "fixture-cli"
    assert root == relay_paths.runtime_dir.parent
    monkeypatch.setenv("MZ_RELAY_HOME", str(root))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ignored-fixture-env")
    monkeypatch.setenv("OPENAI_API_KEY", "ignored-fixture-env")
    monkeypatch.setenv("MZ_RELAY_ORCHESTRATOR_AUTH_FILE", "/fake/protected")
    harness_fields = (
        f'codex_home = "{account}"\ncodex_thread = "unused-rename"'
        if harness is Harness.CODEX
        else f'claude_config_dir = "{account}"'
    )
    relay_paths.roster.write_text(f"""version = 1
[agents.{NAME}]
harness = "{harness}"
label = "personal"
role = "builder"
description = "Tests the exact static wake identity."
cwd = "{workspace}"
{harness_fields}
""")
    for key, proof in (("operator.key", FIXTURE_PROOF), ("orc.key", "orchestrator-fixture-key")):
        file = root / key
        file.write_text(proof + "\n")
        file.chmod(0o600)
    config = root / "managed.toml"
    config.write_text(f"""operator_capability = "operator.key"
executable_roots = ["{root}"]
[repositories]
main = "{workspace}"
[profiles.native]
harness = "{harness}"
label = "personal"
account = "{account}"
executable = "{launcher}"
model = "fixture-model"
tools = "full"
scope = "workspace"
""")
    config.chmod(0o600)
    if harness is Harness.CODEX:
        session_file = (
            account / "sessions/2026/12/04" / f"rollout-2026-12-04T00-00-00-{SESSION}.jsonl"
        )
    else:
        session_file = account / "projects/fixture" / f"{SESSION}.jsonl"
    session_file.parent.mkdir(parents=True)
    fixture = Local(relay_paths, harness, launcher, workspace, account, session_file)
    fixture.fixture_cli()
    fixture.native_session(workspace)
    return fixture


@pytest.mark.parametrize("board_only", [False, True])
def test_enrollment_resumes_exact_session_through_shared_fence(
    local: Local, board_only: bool
) -> None:
    assert local.enroll() == 0
    assert stat.S_IMODE(local.wake.stat().st_mode) == 0o600
    assert "command" not in local.wake.read_text()
    assert FIXTURE_PROOF not in local.wake.read_text()
    assert main(["wake", "stop", NAME], terminal=TERMINAL) == 0
    assert local.enroll() == 0
    assert "stopped = true" in local.wake.read_text()

    paths = local.paths
    calls: list[tuple[str, tuple[str, ...]]] = []
    clock = FakeClock()
    record = ProcessIdentity.capture(os.getpid())
    assert record is not None

    def launch(spec: AgentSpec, argv: tuple[str, ...]) -> ProcessIdentity:
        calls.append((spec.name, argv))
        return record

    with closing(Store(paths.db)) as store:
        work = new_id()
        if not board_only:
            store.insert_message(
                envelope(work, source="user", label="local", to=NAME, at=clock.now()),
                Status.QUEUED,
                clock.now(),
                next_attempt_at=None,
            )
        roster = load_roster(paths.roster, pw_home=paths.pw_home)
        wake = MessageWake(
            paths,
            store.wakes,
            clock,
            launch,
            board_work=(lambda _spec, _after: BoardWakePage((work,))) if board_only else None,
            board_admission=lambda spec, operation: nullcontext(
                spec.name == NAME and operation == work
            ),
        )
        wake.run_once(roster, lambda: False)
        assert not calls
        assert main(["wake", "enable", NAME], terminal=TERMINAL) == 0
        local.fixture_cli(version="0.0.1")
        wake.run_once(roster, lambda: False)
        assert not calls
        local.fixture_cli()
        assert local.enroll() == 0
        wake.run_once(roster, lambda: False)
        wake.run_once(roster, lambda: False)
        assert len(calls) == 1
    name, argv = calls[0]
    assert name == NAME
    assert argv[0] == str(local.executable)
    assert SESSION in argv
    assert "unused-rename" not in argv
    assert all(FIXTURE_PROOF not in value and work not in value for value in argv)
    if local.harness is Harness.CODEX:
        assert argv[1:3] == ("exec", "resume")
        assert f'MZ_RELAY_NAME = "{NAME}"' in " ".join(argv)
    else:
        assert argv[argv.index("--resume") + 1] == SESSION
        mcp = json.loads(argv[argv.index("--mcp-config") + 1])
        assert mcp["mcpServers"]["relay"]["env"]["MZ_RELAY_NAME"] == NAME


def test_another_identity_cannot_enroll_the_same_native_session(
    local: Local, capsys: pytest.CaptureFixture[str]
) -> None:
    assert local.enroll() == 0
    roster = local.paths.roster.read_text()
    agent = roster[roster.index("[agents.") :]
    with local.paths.roster.open("a") as out:
        out.write("\n" + agent.replace(f"[agents.{NAME}]", "[agents.other]"))
    before = local.wake.read_bytes()
    assert (
        main(
            [
                "wake",
                "enroll",
                "other",
                "--repository",
                "main",
                "--profile",
                "native",
                "--session",
                SESSION,
            ],
            terminal=TERMINAL,
        )
        == 1
    )
    assert "native session belongs to another enrollment" in capsys.readouterr().err
    assert local.wake.read_bytes() == before


@pytest.mark.parametrize(
    ("invalid", "diagnostic"),
    [
        ("version", "wake_version_unsupported"),
        ("account", "wake_account_unavailable"),
        ("workspace", "wake_session_unverified"),
        ("operator", "operator capability"),
        ("protected", "unprotected static"),
    ],
)
def test_enrollment_rejects_distinct_binding_failures(
    local: Local, invalid: str, diagnostic: str, capsys: pytest.CaptureFixture[str]
) -> None:
    if invalid == "version":
        local.fixture_cli(version="0.0.1")
    elif invalid == "account":
        local.fixture_cli(signed_in=False)
    elif invalid == "workspace":
        local.native_session(local.account)
    elif invalid == "operator":
        (local.paths.config_dir / "operator.key").unlink()
    else:
        with local.config.open("a") as file:
            file.write(f"""
[orchestrators.{NAME}]
capability = "orc.key"
projects = ["delivery"]
profiles = ["native"]
repositories = ["main"]
actions = ["dispatch"]
""")
    assert local.enroll() == 1
    assert diagnostic in capsys.readouterr().err
    assert not local.wake.exists()
