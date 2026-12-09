"""Validation and pytest outcome enforcement for the opt-in managed release suite."""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TypedDict

import pytest
from mz_relay.adapters import AdapterContext, build_adapters
from mz_relay.cli import main
from mz_relay.client import RelayClient
from mz_relay.clock import SystemClock
from mz_relay.errors import RelayError
from mz_relay.launcher import daemon_env, relay_command
from mz_relay.managed.codex_driver import CodexDriver, CodexDriverError, _descends_from
from mz_relay.managed.compose import keeper_drivers
from mz_relay.managed.config import (
    HarnessProfile,
    ManagedConfigError,
    ProfileScope,
    load_managed_config,
)
from mz_relay.managed.contracts import AttemptRef, SkillMode
from mz_relay.managed.driver import (
    DriverEvent,
    DriverInspection,
    LaunchRequest,
    NativeSession,
    ProbeState,
    safe_identifier,
    wire_items,
    wire_object,
    wire_text,
)
from mz_relay.managed.keeper_client import KeeperClient, KeeperError, KeeperStatus, ProcessIdentity
from mz_relay.managed.opencode_driver import OpenCodeDriver
from mz_relay.paths import Paths, user_home
from mz_relay.presence import MANAGED_AUTH_FILE, ORCHESTRATOR_AUTH_FILE
from mz_relay.relayd import DaemonConfig, RelayDaemon
from mz_relay.roster import Harness
from relay_rig import SRC, McpProc, paths_in, pull_roster, socket_accepts, wait_until

log = logging.getLogger(__name__)
TRANSPORTS = {
    "claude": ("relay_mcp",),
    "codex": ("relay_mcp",),
    "pi": ("pi_native", "pi_bridge"),
    "opencode": ("opencode_v2",),
    "agy": ("relay_mcp",),
}
PROVIDER_FLAGS = (
    "mcp_initialized",
    "mcp_listed",
    "mcp_called",
    "skill_available",
    "skill_loaded",
    "unsupported_probe_observed",
    "mcp_called_after_restart",
)
SHARED_FLAGS = (
    "competing_claim_denied",
    "review_grant_distinct",
    "notes_round_trip",
    "access_denied",
    "escalation_denied",
    "launch_failed",
    "registration_failed",
    "retry_idempotent",
    "crash_reattached",
    "restart_denied_without_approval",
    "restart_with_approval",
    "workspace_preserved",
    "restored_without_launch",
)


class Evidence:
    def __init__(self, raw: object, path: str) -> None:
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: expected evidence object")
        self.data: Mapping[str, object] = raw
        self.path = path

    def text(self, field: str) -> str:
        value = self.data.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{self.path}.{field}: expected nonempty text")
        return value

    def items(self, field: str) -> list[object]:
        value = self.data.get(field)
        if not isinstance(value, list):
            raise ValueError(f"{self.path}.{field}: expected evidence list")
        return value

    def child(self, field: str) -> Evidence:
        return Evidence(self.data.get(field), f"{self.path}.{field}")

    def require(self, fields: str, observed: bool) -> None:
        if not observed:
            raise ValueError(f"{self.path}.{fields}: evidence is absent or inconsistent")

    def flags(self, fields: tuple[str, ...]) -> None:
        for field in fields:
            self.require(field, self.data.get(field) is True)

    def same(self, *fields: str) -> str:
        value = self.text(fields[0])
        for field in fields[1:]:
            self.require("/".join(fields), self.text(field) == value)
        return value


def _provider(row: Evidence) -> str:
    harness = row.text("harness")
    for field in ("profile", "cli_version"):
        row.text(field)
    row.same("configured_provider", "resolved_provider")
    row.same("configured_model", "resolved_model")
    row.require("transport", row.text("transport") in TRANSPORTS[harness])
    row.flags(PROVIDER_FLAGS)
    worker = row.same(
        "worker_id", "mcp_worker_id", "reconnected_worker_id", "post_restart_mcp_worker_id"
    )
    attempt = row.same("attempt_id", "reconnected_attempt_id", "post_restart_mcp_attempt_id")
    row.same("native_session_id", "reconnected_native_session_id")
    trace = row.items("delivery_trace")
    row.require("delivery_trace", len(trace) == 3)
    events = [Evidence(event, f"{row.path}.delivery_trace") for event in trace]
    message = events[0].text("message_id")
    for event, status in zip(events, ("queued", "delivered", "acked"), strict=True):
        event.require("status", event.text("status") == status)
        event.require("message_id", event.text("message_id") == message)
        event.require("attempt_id", event.text("attempt_id") == attempt)
        actor = event.text("actor")
        event.require("actor", actor != worker if status == "queued" else actor == worker)
    return worker


def _review(shared: Evidence, ticket: str, author: str, workers: set[str]) -> None:
    reviewer = shared.text("reviewer")
    shared.require("reviewer/report_author", reviewer in workers and reviewer != author)
    report = shared.same("report_id", "reviewed_report_id")
    decision = shared.text("verdict")
    shared.require("verdict", decision in ("approve", "reject"))
    readback = shared.child("report_readback")
    readback.require("report_id", readback.text("report_id") == report)
    readback.require("ticket_id", readback.text("ticket_id") == ticket)
    readback.require("actor", readback.text("actor") == author)
    readback.require("text", readback.text("text") == shared.text("report_text"))
    verdict = shared.child("verdict_readback")
    for key, expected in (
        ("report_id", report),
        ("ticket_id", ticket),
        ("actor", reviewer),
        ("decision", decision),
    ):
        verdict.require(key, verdict.text(key) == expected)
    author_grant = shared.child("author_authority")
    reviewer_grant = shared.child("reviewer_authority")
    author_grant.require("worker_id", author_grant.text("worker_id") == author)
    reviewer_grant.require("worker_id", reviewer_grant.text("worker_id") == reviewer)
    reviewer_grant.require("role", reviewer_grant.text("role") != author_grant.text("role"))
    author_actions = _actions(author_grant)
    review_actions = _actions(reviewer_grant)
    author_grant.require("actions", {"claim", "update"} <= author_actions)
    reviewer_grant.require(
        "actions", "review" in review_actions and review_actions != author_actions
    )


def _actions(authority: Evidence) -> set[str]:
    actions: set[str] = set()
    for action in authority.items("actions"):
        if not isinstance(action, str) or action not in {"claim", "update", "review", "note"}:
            raise ValueError(f"{authority.path}.actions: invalid action")
        actions.add(action)
    return actions


def require_release_evidence(raw: object) -> None:
    evidence = Evidence(raw, "release")
    workers: set[str] = set()
    harnesses: set[str] = set()
    for item in evidence.items("providers"):
        harness = Evidence(item, "provider harness").text("harness")
        if harness not in TRANSPORTS:
            raise ValueError(f"unsupported harness {harness}")
        if harness in harnesses:
            raise ValueError(f"duplicate harness {harness}")
        row = Evidence(item, harness)
        worker = _provider(row)
        row.require("worker_id", worker not in workers)
        workers.add(worker)
        harnesses.add(harness)
    missing = TRANSPORTS.keys() - harnesses
    if missing:
        raise ValueError(f"missing harnesses: {', '.join(sorted(missing))}")

    shared = evidence.child("shared")
    shared.flags(SHARED_FLAGS)
    author = shared.same("dispatch_target", "claimant", "report_author")
    shared.require("dispatch_target/claimant/report_author", author in workers)
    ticket = shared.same(
        "dispatch_ticket_id", "claimed_ticket_id", "refused_ticket_id", "report_ticket_id"
    )
    puller = shared.same("refused_claimant", "pull_worker")
    shared.require("refused_claimant/pull_worker", puller in workers and puller != author)
    pulled = shared.same("ready_ticket_id", "pulled_ticket_id")
    shared.require("ready_ticket_id/pulled_ticket_id", pulled != ticket)
    _review(shared, ticket, author, workers)
    log.info("Managed release evidence verified for all four harnesses")


def require_ack_order(raw: object) -> None:
    delivery = Evidence(raw, "delivery")
    original = delivery.items("delivery_trace")
    instruction = delivery.items("ack_instruction")
    delivery.require("ack_instruction", len(original) == 3 and len(instruction) == 2)
    events = [
        Evidence(item, "delivery event") for item in original[:2] + instruction + original[2:]
    ]
    expected = ("queued", "delivered", "queued", "delivered", "acked")
    sequence: list[int] = []
    worker = events[1].text("actor")
    attempt = events[1].text("attempt_id")
    message = events[0].text("message_id")
    command = events[2].text("message_id")
    delivery.require("ack_instruction", command != message)
    delivery.require("ack_instruction_for", delivery.text("ack_instruction_for") == message)
    for index, (event, status) in enumerate(zip(events, expected, strict=True)):
        seq = event.data.get("seq")
        if type(seq) is not int or seq <= 0:
            raise ValueError("delivery event sequence is missing")
        sequence.append(seq)
        event.require("status", event.text("status") == status)
        event.require("attempt_id", event.text("attempt_id") == attempt)
        event.require(
            "message_id", event.text("message_id") == (command if index in (2, 3) else message)
        )
        allowed = (
            event.text("actor") != worker if status == "queued" else event.text("actor") == worker
        )
        event.require("actor", allowed)
    queued_at = events[2].data.get("event_at")
    native_at = events[3].data.get("native_accepted_at")
    acked_at = events[4].data.get("event_at")
    native_order = (
        isinstance(queued_at, (int, float))
        and isinstance(native_at, (int, float))
        and isinstance(acked_at, (int, float))
        and 0 < queued_at <= native_at < acked_at
    )
    # A keeper may record acceptance before the daemon's next confirmation poll.
    if (
        len(set(sequence)) != len(sequence)
        or sequence[:4] != sorted(sequence[:4])
        or sequence[4] <= sequence[2]
        or (sequence[4] < sequence[3] and not native_order)
    ):
        raise ValueError("ACK must follow keeper delivery of its explicit instruction")


class UnsupportedProfile(TypedDict):
    harness: str
    attempt_id: str
    probe: str
    result: str


UNSUPPORTED_PROFILES = {
    Harness.CLAUDE: (
        "account",
        "Claude account must be env or an existing absolute config directory",
    ),
    Harness.CODEX: ("account", "Codex profile needs a local absolute account directory"),
    Harness.PI: ("read_only_scope", "Pi cannot enforce the read-only profile"),
    Harness.OPENCODE: (
        "account",
        "OpenCode requires account='env' and scoped environment credentials",
    ),
    Harness.AGY: (
        "account",
        "Antigravity account must be env or an existing absolute config directory",
    ),
}

SKILL_MECHANISMS = {
    Harness.CLAUDE: ("command_catalog", "managed_context"),
    Harness.CODEX: ("typed_catalog", "typed_initial_turn"),
    Harness.PI: ("scoped_guidance", "appended_system_prompt"),
    Harness.OPENCODE: ("v2_catalog", "v2_prompt_receipt"),
    Harness.AGY: ("acp_system_prompt", "acp_turn_receipt"),
}


def probe_unsupported_profile(profile: HarnessProfile, ref: AttemptRef) -> UnsupportedProfile:
    harness = profile.harness
    probe, expected = UNSUPPORTED_PROFILES[harness]
    invalid = (
        replace(profile, scope=ProfileScope.READ_ONLY)
        if probe == "read_only_scope"
        else replace(profile, account="release-unsupported-account")
    )
    driver = keeper_drivers()[harness]()
    try:
        driver.validate(invalid)
    except (ValueError, CodexDriverError) as error:
        if str(error) == expected:
            return {
                "harness": harness.value,
                "attempt_id": ref.attempt_id,
                "probe": probe,
                "result": "profile_rejected",
            }
    raise ValueError(f"{harness.value}: expected {probe} rejection from native driver")


def require_native_observations(raw: object, challenges: set[str]) -> None:
    row = Evidence(raw, "provider")
    harness = Harness(row.text("harness"))
    rejected = row.child("unsupported_profile")
    rejected.require("harness", rejected.text("harness") == harness.value)
    rejected.require("attempt_id", rejected.text("attempt_id") == row.text("attempt_id"))
    rejected.require("probe", rejected.text("probe") == UNSUPPORTED_PROFILES[harness][0])
    rejected.require("result", rejected.text("result") == "profile_rejected")
    skill = row.child("skill_observation")
    skill.require("attempt_id", skill.text("attempt_id") == row.text("attempt_id"))
    skill.require("skill", skill.text("skill") == release_skill(harness))
    observed = (skill.text("availability"), skill.text("admission"))
    skill.require("native preload", observed == SKILL_MECHANISMS[harness])
    digest = skill.text("challenge_sha256")
    skill.require("unique challenge", re.fullmatch(r"[0-9a-f]{64}", digest) is not None)
    skill.require("unique challenge", digest not in challenges)
    challenges.add(digest)
    if harness is Harness.PI:
        route = row.child("transport_observation")
        route.require("route", route.text("route") == "scoped_builtin_stdio")
        route.require("transport", row.text("transport") == "pi_native")
        pid = route.data.get("registered_mcp_pid")
        route.require("registered_mcp_pid", type(pid) is int and pid > 0)


CANONICAL_RELEASE = (
    "plugins/mz-relay/tests/live/test_live_managed.py::test_real_managed_mixed_team_release"
)


class _StrictOutcomes:
    def __init__(self, require_release: bool) -> None:
        self.invalid = False
        self.passes = 0
        self.require_release = require_release
        self.selected: pytest.Item | None = None
        self.release_passed = False
        self.release_recorded = False

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        matches = [item for item in session.items if item.nodeid == CANONICAL_RELEASE]
        if len(matches) == 1 and matches[0].get_closest_marker("live_managed") is not None:
            self.selected = matches[0]

    def record(self, request: pytest.FixtureRequest, evidence: object) -> None:
        if not self.require_release or request.node is not self.selected:
            raise ValueError("only the canonical managed scenario can record release evidence")
        require_release_evidence(evidence)
        combined = Evidence(evidence, "release")
        challenges: set[str] = set()
        for row in combined.items("providers"):
            require_ack_order(row)
            require_native_observations(row, challenges)
            policy = Evidence(row, "provider").child("policy_observation")
            for field, expected in (
                ("board_post", "not_allowed"),
                ("cross_project_notes", "not_found"),
                ("project_control", "bad_token"),
            ):
                policy.require(field, policy.text(field) == expected)
        require_ack_order(combined.child("shared").data.get("dispatch_delivery"))
        self.release_recorded = True

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        self.invalid |= report.skipped

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self.invalid |= report.skipped or hasattr(report, "wasxfail")
        if report.when == "call" and report.passed:
            self.passes += 1
            if report.nodeid == CANONICAL_RELEASE:
                self.release_passed = True

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        missing = self.require_release and not (self.release_passed and self.release_recorded)
        if missing:
            reporter = session.config.pluginmanager.get_plugin("terminalreporter")
            if reporter is not None:
                reporter.write_line("canonical managed release scenario and evidence are required")
        invalid = self.invalid or self.passes == 0 or missing
        if session.exitstatus == pytest.ExitCode.OK and invalid:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--managed-release", action="store_true", default=False)
    parser.addoption("--managed-config", default="", help="Absolute path to live managed.toml")
    parser.addoption("--expected-codex-provider", default="", help="Expected Codex model provider")


def pytest_configure(config: pytest.Config) -> None:
    require_release: bool = config.getoption("--managed-release")
    config.pluginmanager.register(_StrictOutcomes(require_release), "managed-release-outcomes")


@pytest.fixture
def record_managed_release(request: pytest.FixtureRequest) -> Callable[[object], None]:
    plugin = request.config.pluginmanager.get_plugin("managed-release-outcomes")
    if not isinstance(plugin, _StrictOutcomes):
        raise ValueError("managed release outcome plugin is unavailable")
    return partial(plugin.record, request)


PROJECT = "team"
SKILL = "relay-release"
WAIT = 150.0


def release_skill(harness: Harness) -> str:
    return f"{SKILL}-{harness.value}"


def release_skill_root(repo: Path, harness: Harness) -> Path:
    if harness is Harness.CODEX:
        # Codex indexes skills under the disposable repo's native catalog.
        return repo / ".agents" / "skills"
    return repo.parent / "release-skills"


@dataclass(frozen=True)
class LiveProfile:
    provider: str
    fields: dict[str, object]

    def version(self, env: Mapping[str, str]) -> str:
        try:
            result = subprocess.run(
                [wire_text(self.fields["executable"]), "--version"],
                env=daemon_env(env, user_home()),
                capture_output=True,
                text=True,
                timeout=8,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            raise ValueError("configured CLI version is unavailable") from None
        output = result.stdout.strip()
        if not re.fullmatch(r"[A-Za-z0-9 .()+_-]{1,80}", output) or not re.search(
            r"\d+\.\d+\.\d+", output
        ):
            raise ValueError("configured CLI did not report a recognizable version")
        return output


def live_profiles(name: str, codex_provider: str) -> dict[Harness, LiveProfile]:
    """Load production profiles for the disposable release test daemon."""
    path = Path(name)
    if not path.is_absolute() or path.name != "managed.toml":
        raise ValueError("--managed-config requires an absolute path to managed.toml")
    if not safe_identifier(codex_provider, 80):
        raise ValueError("--expected-codex-provider requires the expected Codex provider ID")
    home = user_home()
    paths = Paths.from_env({}, uid=os.getuid(), pw_home=home)
    try:
        config = load_managed_config(replace(paths, config_dir=path.parent))
    except ManagedConfigError as exc:
        raise ValueError(f"invalid release managed.toml: {exc}") from None
    if config is None:
        raise ValueError("release managed.toml is missing")

    profiles: dict[Harness, LiveProfile] = {}
    for harness in Harness:
        matches = [profile for profile in config.profiles.values() if profile.harness is harness]
        if len(matches) != 1:
            raise ValueError(f"release managed.toml requires exactly one {harness.value} profile")
        (profile,) = matches
        provider = {
            Harness.CLAUDE: "anthropic",
            Harness.CODEX: codex_provider,
            Harness.PI: profile.account,
            Harness.OPENCODE: profile.model.partition("/")[0] if "/" in profile.model else "",
            Harness.AGY: "google",
        }[harness]
        if not safe_identifier(provider, 80):
            raise ValueError(f"{harness.value}: invalid provider selector")
        if not any(profile.executable.is_relative_to(root) for root in config.executable_roots):
            raise ValueError(f"{harness.value}: executable must be within an executable root")
        if any(
            key.startswith(("MZ_RELAY", "PYTHON", "LD_", "XDG_"))
            or key in {"HOME", "PATH"}
            or not os.environ.get(key)
            for key in profile.environment
        ):
            raise ValueError(f"{harness.value}: unavailable or invalid scoped environment")
        profiles[harness] = LiveProfile(
            provider,
            {
                "executable": str(profile.executable),
                "account": profile.account,
                "model": profile.model,
                "environment": sorted(profile.environment),
                "local": profile.local,
            },
        )
    return profiles


def query(path: Path, sql: str, *args: object) -> list[sqlite3.Row]:
    """Observe durable relay records without writes or reading credential columns."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return db.execute(sql, args).fetchall()


def await_observation[T](description: str, read: Callable[[], T | None]) -> T:
    observed: T | None = None

    def check() -> bool:
        nonlocal observed
        observed = read()
        return observed is not None

    if not wait_until(check, WAIT, 0.25) or observed is None:
        raise AssertionError(f"managed release did not observe {description}")
    return observed


def expect_policy_error(operation: Callable[[], object], code: str, message: str) -> str:
    try:
        operation()
    except RelayError as error:
        if (error.code, error.message) == (code, message):
            return error.code
    raise AssertionError(f"expected the specific {code} release policy result")


def _pi_agent_directory(keeper: KeeperClient, native: ProcessIdentity) -> Path:
    # Pi rewrites its process title after startup. Its private HOME still identifies the agent dir.
    assert native.is_current()
    environment = Path(f"/proc/{native.pid}/environ").read_bytes().split(b"\0")
    (home,) = (value[5:] for value in environment if value.startswith(b"HOME="))
    agent_dir = Path(os.fsdecode(home)).resolve()
    assert agent_dir.parent == keeper.directory.resolve()
    assert native.is_current()
    return agent_dir


def observed_pi_route(keeper: KeeperClient, state: KeeperStatus, mcp_pid: int) -> str:
    native = state.native_process
    probe = ProcessIdentity.capture(mcp_pid)
    assert native is not None
    assert probe is not None
    proc = Path("/proc")
    cwd = _pi_agent_directory(keeper, native)
    catalog = wire_object(json.loads((cwd / "mcp.json").read_bytes()))
    relay = wire_object(wire_object(catalog["mcpServers"])["relay"])
    expected = relay_command("mcp", "--harness", "pi")
    assert [relay.get("command"), *wire_items(relay.get("args"))] == expected
    assert relay.get("exposure") == "direct"
    executed = (proc / str(mcp_pid) / "cmdline").read_bytes()
    assert executed == b"\0".join(map(os.fsencode, expected)) + b"\0"
    assert _descends_from(mcp_pid, native.pid)
    assert native.is_current()
    assert probe.is_current()
    return "pi_native"


def observe_managed_preload(
    keeper: KeeperClient, state: KeeperStatus, harness: Harness, challenge: str
) -> tuple[str, str]:
    name = release_skill(harness)
    assert state.attempt == keeper.attempt
    assert state.probe is ProbeState.SUCCEEDED
    with keeper.open_directory() as directory:
        launch = keeper.read_launch(directory)
    assert launch.attempt == state.attempt
    (skill,) = launch.resources.skills
    assert skill.reference == name
    assert skill.required
    assert skill.mode is SkillMode.PRELOAD
    root = release_skill_root(launch.workspace.path, harness)
    assert skill.path == root / name / "SKILL.md"
    assert challenge in skill.content
    events = {(event.kind, event.tool) for event in state.events}
    if harness is Harness.CLAUDE:
        assert ("skill_available", name) in events, "Claude command catalog lacks the preload"
        _check_appended_prompt(keeper, state, "--append-system-prompt-file", skill.content)
    elif harness is Harness.PI:
        assert state.native_process is not None
        agent_dir = _pi_agent_directory(keeper, state.native_process)
        assert skill.content in (agent_dir / "guidance.md").read_text(encoding="utf-8")
    else:
        assert ("release_skill_available", name) in events, "native catalog lacks the preload"
        assert ("release_skill_admitted", name) in events, "no native preload admission"
    return SKILL_MECHANISMS[harness]


def _check_appended_prompt(
    keeper: KeeperClient, state: KeeperStatus, flag: str, content: str
) -> None:
    process = state.native_process
    assert process is not None
    assert process.is_current()
    argv = Path(f"/proc/{process.pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
    prompt = Path(os.fsdecode(argv[argv.index(os.fsencode(flag)) + 1])).resolve()
    assert prompt.is_relative_to(keeper.directory)
    assert content in prompt.read_text(encoding="utf-8")
    assert process.is_current()


def stop_owned_process(owner: ProcessIdentity) -> None:
    if not owner.is_current():
        return
    try:
        fd = os.pidfd_open(owner.pid)
    except ProcessLookupError:
        return
    try:
        if not owner.is_current():
            return
        if Path(f"/proc/{owner.pid}").stat().st_uid != os.getuid():
            raise PermissionError("cleanup target has a different owner")
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                signal.pidfd_send_signal(fd, sig)
            except ProcessLookupError:
                return
            if wait_until(lambda: not owner.is_current(), 2):
                return
        raise TimeoutError("owned process did not exit")
    finally:
        os.close(fd)


class LiveRelay:
    def __init__(self, home: Path, repo: Path, profiles: Mapping[Harness, LiveProfile]) -> None:
        self.paths = paths_in(home)
        self.paths.ensure_dirs()
        self.repo = repo
        self.operator = secrets.token_hex(32)
        self.child: subprocess.Popen[bytes] | None = None
        self.env = daemon_env(os.environ, user_home())
        self.env.update(
            MZ_RELAY_HOME=str(home), MZ_RELAY_PYTHON=sys.executable, PYTHONPATH=str(SRC)
        )
        for profile in profiles.values():
            for name in map(wire_text, wire_items(profile.fields.get("environment", []))):
                self.env[name] = os.environ[name]
        self.config = self.paths.config_dir / "managed.toml"
        self.board = self.paths.state_dir / "ext" / "board.db"
        self.notes = self.paths.state_dir / "ext" / "notes.db"
        self.keepers = self.paths.state_dir / "keepers"
        self.tracked: dict[AttemptRef, KeeperStatus] = {}
        self.owned_processes: set[ProcessIdentity] = set()
        self._configure(profiles)

    def _configure(self, profiles: Mapping[Harness, LiveProfile]) -> None:
        roots = sorted(
            {
                str(Path(wire_text(p.fields["executable"])).resolve().parent)
                for p in profiles.values()
            }
        )
        skill_roots = sorted({str(release_skill_root(self.repo, harness)) for harness in Harness})
        text = f"""
operator_capability = "operator.key"
executable_roots = {json.dumps(roots)}
skill_roots = {json.dumps(skill_roots)}
[repositories]
local = {json.dumps(str(self.repo))}
[orchestrators.alice]
capability = "alice.key"
projects = ["team", "team-failure"]
profiles = {json.dumps(list(profiles))}
repositories = ["local"]
actions = ["create", "team_save", "start", "status", "dispatch", "save", "export"]
"""
        for harness, profile in profiles.items():
            scope = "read_only" if harness is Harness.CODEX else "workspace"
            fields = {
                **profile.fields,
                "harness": harness.value,
                "tools": "read_only" if harness is Harness.CODEX else "full",
                "scope": scope,
                "label": "personal",
                "zone": "personal",
            }
            text += f"\n[profiles.{harness.value}]\n"
            text += "".join(f"{key} = {json.dumps(value)}\n" for key, value in fields.items())
        self.config.write_text(text, encoding="utf-8")
        self.config.chmod(0o600)
        for name, proof in (("alice.key", secrets.token_hex(32)), ("operator.key", self.operator)):
            path = self.paths.config_dir / name
            path.write_text(f"{proof}\n", encoding="utf-8")
            path.chmod(0o600)
        self.paths.roster.write_text(
            pull_roster(self.paths.config_dir) + '\n[extensions]\nenabled = ["board", "notes"]\n',
            encoding="utf-8",
        )
        config = load_managed_config(self.paths)
        assert config is not None
        assert all(
            p.executable.is_file() and os.access(p.executable, os.X_OK)
            for p in config.profiles.values()
        ), "a configured provider CLI is unavailable"

    def start(self) -> None:
        assert self.child is None
        self.child = subprocess.Popen(
            [sys.executable, "-B", __file__, "release-daemon"],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        assert wait_until(lambda: socket_accepts(self.paths.socket), 15.0), (
            "managed release daemon did not start"
        )

    def stop(self, *, crash: bool = False) -> None:
        child, self.child = self.child, None
        if child is None:
            return
        if crash:
            child.kill()
        else:
            child.terminate()
        try:
            child.wait(timeout=15)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
            raise

    def track(self, ref: AttemptRef) -> KeeperStatus:
        state = KeeperClient(self.keepers, ref).snapshot()
        self._remember(state)
        return state

    def _remember(self, state: KeeperStatus) -> None:
        self.tracked[state.attempt] = state
        self.owned_processes.update(
            owner for owner in (state.keeper, state.native_process) if owner is not None
        )

    def close(self) -> None:
        failures: list[str] = []
        daemon = self.child
        if daemon is not None and daemon.poll() is None:
            owner = ProcessIdentity.capture(daemon.pid)
            if owner is not None:
                self.owned_processes.add(owner)
        try:
            self.stop()
        except (OSError, subprocess.SubprocessError) as error:
            failures.append(f"daemon: {type(error).__name__}")
        for path in self.keepers.glob("*/status.json"):
            try:
                state = KeeperClient.read_status(path)
                if KeeperClient(self.keepers, state.attempt).status_file != path:
                    raise ValueError("keeper status path does not match its attempt")
                self._remember(state)
            except (KeeperError, OSError, ValueError, TypeError, KeyError) as error:
                failures.append(f"keeper status: {type(error).__name__}")
        for ref, state in self.tracked.items():
            if state.keeper is not None and state.keeper.is_current():
                try:
                    KeeperClient(self.keepers, ref).stop()
                except (KeeperError, OSError, ValueError) as error:
                    failures.append(f"keeper stop: {type(error).__name__}")
        for owner in self.owned_processes:
            try:
                stop_owned_process(owner)
            except (OSError, ValueError) as error:
                failures.append(f"owned process cleanup: {type(error).__name__}")
        if failures:
            raise AssertionError("managed release cleanup: " + ", ".join(failures))

    @contextmanager
    def mcp(
        self, *, name: str = "alice", ref: AttemptRef | None = None, harness: str = "opencode"
    ) -> Iterator[McpProc]:
        env = daemon_env(self.env, user_home())
        if ref is None and name == "alice":
            env[ORCHESTRATOR_AUTH_FILE] = str(self.paths.config_dir / "alice.key")
        if ref is not None:
            env[MANAGED_AUTH_FILE] = str(KeeperClient(self.keepers, ref).auth_file)
        peer = McpProc(
            ref.worker_id if ref else name,
            env,
            cwd=self.repo,
            log=self.paths.config_dir / "release-mcp.log",
            harness=harness,
        )
        try:
            peer.initialize()
            assert "result" in peer.request("tools/list", {}), "release MCP discovery failed"
            yield peer
        finally:
            peer.close()

    def operator_call(self, action: str, **args: object) -> dict[str, object]:
        return self.call(
            "managed_human", action=action, operator_credential=self.operator, args=args
        )

    def call(self, operation: str, **args: object) -> dict[str, object]:
        with closing(RelayClient(self.paths.socket, timeout_s=120)) as client:
            client.connect(client="cli")
            return client.call(operation, args)


class _ObservedCodex(CodexDriver):
    _release_skills: tuple[str, ...] = ()

    def start(self, request: LaunchRequest) -> NativeSession:
        try:
            native = super().start(request)
        except CodexDriverError as error:
            if (
                request.auth_file is not None
                and error.message == "required preload is not an enabled Codex skill"
            ):
                marker = request.auth_file.with_name("release-preload-unavailable")
                marker.touch(mode=0o600)
            raise
        selected = {item.get("path") for item in self._initial if item.get("type") == "skill"}
        self._release_skills = tuple(
            skill.reference for skill in request.resources.skills if str(skill.path) in selected
        )
        return native

    def inspect(self, reference: NativeSession) -> DriverInspection:
        result = super().inspect(reference)
        if not result.running:
            return result
        events = [DriverEvent("release_skill_available", name) for name in self._release_skills]
        if self._initial_ready.is_set():
            events.extend(
                DriverEvent("release_skill_admitted", name) for name in self._release_skills
            )
        return replace(result, events=(*result.events, *events)[-32:])


class _ObservedOpenCode(OpenCodeDriver):
    """Record only model IDs from the V2 assistant messages the driver already reads."""

    _observed_model: str | None = None
    _available_skills: tuple[str, ...] = ()
    _admitted_skills: tuple[str, ...] = ()

    def _api(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        deadline: float | None = None,
        require_no_content: bool = False,
        include_cursor: bool = False,
    ) -> object:
        result = super()._api(
            method,
            path,
            body=body,
            deadline=deadline,
            require_no_content=require_no_content,
            include_cursor=include_cursor,
        )
        if method == "GET" and path == "/api/skill" and isinstance(result, list):
            self._available_skills = _skill_ids(result)
        if (
            method == "POST"
            and path.endswith("/prompt")
            and body is not None
            and isinstance(result, dict)
            and result.get("type") == "user"
            and result.get("id") == body.get("id")
            and result.get("sessionID") == path.split("/")[-2]
        ):
            self._admitted_skills = _skill_ids(body.get("skills"))
        if method == "GET" and "/message?type=assistant" in path and isinstance(result, list):
            for item in result:
                if not isinstance(item, dict):
                    continue
                info = item.get("info", item)
                if not isinstance(info, dict):
                    continue
                model = info.get("model")
                provider, name = (
                    (model.get("providerID"), model.get("id", model.get("modelID")))
                    if isinstance(model, dict)
                    else (info.get("providerID"), info.get("modelID"))
                )
                if isinstance(provider, str) and isinstance(name, str):
                    observed = f"{provider}/{name}"
                    if safe_identifier(observed, 160):
                        self._observed_model = observed
                        break
        return result

    def inspect(self, reference: NativeSession) -> DriverInspection:
        result = super().inspect(reference)
        if not result.running:
            return result
        events = [DriverEvent("release_skill_available", name) for name in self._available_skills]
        events.extend(DriverEvent("release_skill_admitted", name) for name in self._admitted_skills)
        if self._observed_model is not None:
            events.append(DriverEvent("release_model", self._observed_model))
        return replace(
            result,
            events=(*result.events, *events)[-32:],
        )


def _skill_ids(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    return tuple(
        value
        for item in raw
        if isinstance(item, dict)
        and isinstance(value := item.get("id"), str)
        and value.startswith(f"{SKILL}-")
        and safe_identifier(value, 80)
    )


def _release_command(*args: str) -> list[str]:
    # KeeperClient deliberately strips PYTHONPATH before starting the detached process.
    imports = [str(SRC), str(Path(__file__).parent)]
    bootstrap = (
        f"import runpy, sys; sys.path[:0] = {imports!r}; "
        f"runpy.run_path({__file__!r}, run_name='__main__')"
    )
    return [sys.executable, "-B", "-c", bootstrap, *args]


if __name__ == "__main__":
    if sys.argv[1:] == ["release-daemon"]:
        paths = Paths.from_env(os.environ, uid=os.getuid(), pw_home=user_home())
        clock = SystemClock()
        factory = partial(KeeperClient, command=_release_command)
        adapters = build_adapters(AdapterContext(paths, clock, paths.pw_home, os.environ))
        daemon = RelayDaemon(DaemonConfig(paths, clock, keeper_factory=factory), adapters)
        raise SystemExit(daemon.serve_forever())
    drivers = {
        **keeper_drivers(),
        Harness.CODEX: _ObservedCodex,
        Harness.OPENCODE: _ObservedOpenCode,
    }
    raise SystemExit(main(keeper_drivers=drivers))
