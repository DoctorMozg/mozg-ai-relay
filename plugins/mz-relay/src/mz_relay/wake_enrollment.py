"""Operator-approved native session bindings for the static wake fence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from mz_relay.errors import RelayError
from mz_relay.install import toml_string
from mz_relay.launcher import daemon_env, relay_command
from mz_relay.managed.config import HarnessProfile, ManagedConfig, ProfileScope, load_managed_config
from mz_relay.paths import Paths
from mz_relay.procs import Runner, run_in_group
from mz_relay.roster import MANAGED_PREFIX, NAME_RE, AgentSpec, Harness, ToolMode, load_roster

CLAUDE_WAKE_VERSION = "2.1.332"
CODEX_WAKE_VERSION = "0.173.0"
VERSION_RE = re.compile(r"\d+\.\d+\.\d+", re.ASCII)
SESSION_LINE_LIMIT = 256 * 1024
WAKE_PROMPT = "Check your Relay Board reservation and inbox. Claim reserved work by exact ID."
CODEX_WAKE_APPROVED_TOOLS = ("board_reservation", "board_get", "board_claim", "inbox", "ack")


@dataclass(frozen=True)
class NativeBinding:
    repository: str
    profile: str
    session: str
    authorization: str

    @classmethod
    def parse(cls, raw: object) -> NativeBinding:
        if not isinstance(raw, dict) or set(raw) != {
            "repository",
            "profile",
            "session",
            "authorization",
        }:
            raise ValueError("invalid native wake binding")
        repo, profile, session, authorization = (
            raw["repository"],
            raw["profile"],
            raw["session"],
            raw["authorization"],
        )
        if (
            not isinstance(repo, str)
            or not NAME_RE.fullmatch(repo)
            or not isinstance(profile, str)
            or not NAME_RE.fullmatch(profile)
            or not isinstance(session, str)
            or not _canonical_session(session)
            or not isinstance(authorization, str)
            or len(authorization) != 64
            or any(c not in "0123456789abcdef" for c in authorization)
        ):
            raise ValueError("invalid native wake binding")
        return cls(repo, profile, session, authorization)


def _canonical_session(value: str) -> bool:
    try:
        return str(UUID(value)) == value
    except ValueError:
        return False


def _refuse(message: str, *, code: str = "wake_enrollment_refused") -> RelayError:
    return RelayError(code, message)


def _target(
    config: ManagedConfig, spec: AgentSpec, repository: str, profile_id: str
) -> tuple[HarnessProfile, Path]:
    if (
        spec.name.startswith(MANAGED_PREFIX)
        or spec.harness not in {Harness.CLAUDE, Harness.CODEX}
        or config.is_protected_orchestrator(spec.name)
    ):
        raise _refuse("wake enrollment requires an unprotected static Codex or Claude identity")
    profile = config.profiles.get(profile_id)
    workspace = config.repositories.get(repository)
    if workspace is None or workspace != spec.cwd or not workspace.is_dir():
        raise _refuse("authorized repository must match the roster workspace")
    if profile is None or profile.harness != spec.harness or profile.label != spec.label:
        raise _refuse("authorized profile must match the roster harness and account label")
    account = spec.codex_home if spec.harness is Harness.CODEX else spec.claude_config_dir
    if (
        account is None
        or str(account) != profile.account
        or not account.is_dir()
        or account.resolve() != account
    ):
        raise _refuse(
            "authorized profile account must match an available roster account",
            code="wake_account_unavailable",
        )
    executable = profile.executable
    if not (
        executable.is_file()
        and os.access(executable, os.X_OK)
        and any(executable.is_relative_to(root) for root in config.executable_roots)
        and executable.resolve() == executable
    ):
        raise _refuse("authorized executable is unavailable")
    return profile, account


def _authorization(
    spec: AgentSpec, profile: HarnessProfile, binary: os.stat_result | None = None
) -> str:
    if binary is None:
        binary = profile.executable.stat()
    return hashlib.sha256(
        json.dumps(
            {
                "name": spec.name,
                "workspace": str(spec.cwd),
                "harness": spec.harness.value,
                "account": profile.account,
                "label": spec.label.value,
                "executable": str(profile.executable),
                "executable_stamp": [
                    binary.st_dev,
                    binary.st_ino,
                    binary.st_mtime_ns,
                    binary.st_size,
                ],
                "model": profile.model,
                "profile_tools": profile.tools.value,
                "roster_tools": spec.tools.value,
                "scope": profile.scope.value,
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()


def _check_session(spec: AgentSpec, account: Path, session: str) -> None:
    from mz_relay.adapters.claude_transcript import TranscriptWatcher
    from mz_relay.adapters.codex_threads import find_rollout

    if not _canonical_session(session):
        raise _refuse("native session ID must be a canonical UUID")
    codex = spec.harness is Harness.CODEX
    try:
        path = (
            find_rollout(account, session) if codex else TranscriptWatcher(account, session).path()
        )
        if path is not None and path.is_file() and path.resolve().is_relative_to(account):
            with path.open("rb") as file:
                for _ in range(32):
                    line = file.readline(SESSION_LINE_LIMIT + 1)
                    if not line or len(line) > SESSION_LINE_LIMIT:
                        break
                    item = json.loads(line)
                    if not isinstance(item, dict):
                        continue
                    if codex and item.get("type") == "session_meta":
                        data = item.get("payload")
                        if (
                            isinstance(data, dict)
                            and data.get("id") == session
                            and isinstance(data.get("cwd"), str)
                            and Path(data["cwd"]).resolve() == spec.cwd
                        ):
                            return
                        break
                    if (
                        not codex
                        and item.get("sessionId") == session
                        and isinstance(item.get("cwd"), str)
                    ):
                        if Path(item["cwd"]).resolve() == spec.cwd:
                            return
                        break
    except (OSError, ValueError, RecursionError, RuntimeError):
        pass
    raise _refuse(
        "native session was not verified in the authorized account and workspace",
        code="wake_session_unverified",
    )


def _check_native(paths: Paths, profile: HarnessProfile, account: Path, run: Runner) -> None:
    codex = profile.harness is Harness.CODEX
    env = daemon_env(os.environ, paths.pw_home)
    env["CODEX_HOME" if codex else "CLAUDE_CONFIG_DIR"] = str(account)
    executable = str(profile.executable)
    try:
        result = run([executable, "--version"], env, 5)
    except (OSError, subprocess.SubprocessError):
        raise _refuse(
            "could not check the configured native executable version",
            code="wake_version_unsupported",
        ) from None
    expected = CODEX_WAKE_VERSION if codex else CLAUDE_WAKE_VERSION
    if result.returncode or VERSION_RE.findall(result.stdout) != [expected]:
        raise _refuse(
            f"static wake requires {profile.harness.value} {expected}",
            code="wake_version_unsupported",
        )
    args = ["login", "status"] if codex else ["auth", "status", "--json"]
    try:
        status = run([executable, *args], env, 8)
        if codex and status.returncode == 0:
            return
        if not codex and status.returncode == 0:
            body = json.loads(status.stdout)
            if isinstance(body, dict) and body.get("loggedIn") is True:
                return
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    raise _refuse(
        "native CLI could not verify a signed-in local account", code="wake_account_unavailable"
    )


def _codex_route(account: Path, thread: str) -> str | None:
    from mz_relay.adapters.codex_threads import CodexThreadMissing, lookup_thread

    if _canonical_session(thread):
        return thread
    try:
        found = lookup_thread(account, thread)
    except CodexThreadMissing:
        return None
    if found.count != 1:
        raise _refuse("Codex thread name is ambiguous")
    return found.thread.id


def _require_session_owner(paths: Paths, spec: AgentSpec, account: Path, session: str) -> None:
    from mz_relay.identity import IdentityQuery, resolve_identity

    roster = load_roster(paths.roster, pw_home=paths.pw_home)
    if roster.get(spec.name) != spec:
        raise _refuse("roster identity changed; review the enrollment and retry")
    explicit = False
    if spec.harness is Harness.CODEX:
        for other in roster.agents.values():
            if (
                other.harness is not Harness.CODEX
                or other.codex_home is None
                or other.codex_home.resolve() != account
                or other.codex_thread is None
            ):
                continue
            target = _codex_route(account, other.codex_thread)
            if other.name == spec.name:
                if target is not None and target != session:
                    raise _refuse("Codex roster binding points to another session")
                explicit = target == session
            elif target == session:
                raise _refuse("native session is bound to another roster identity")
    if not explicit:
        assert spec.cwd is not None
        query = IdentityQuery(spec.harness, spec.cwd, config_dir=spec.claude_config_dir)
        if resolve_identity(roster, query).name != spec.name:
            raise _refuse("native session belongs to another roster identity")
    _require_uncontested_session(paths, spec, account, session)


def _require_uncontested_session(
    paths: Paths, spec: AgentSpec, account: Path, session: str
) -> None:
    from mz_relay.adapters.claude_registry import ClaudeRegistry

    # Enrollment can run before relayd starts. Inspect saved evidence without migrating the Store.
    try:
        paths.db.stat()
    except FileNotFoundError:
        return
    try:
        with closing(sqlite3.connect(paths.db.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("BEGIN")
            if db.execute(
                "SELECT 1 FROM codex_cutovers WHERE source=? OR destination=? OR native_id=?",
                (spec.name, spec.name, session),
            ).fetchone():
                raise _refuse("native session or identity has a persisted Codex cutover")
            rows = db.execute(
                "SELECT DISTINCT name,online,binding FROM registrations WHERE harness=? "
                "AND attempt_id IS NULL AND (online=1 OR binding IS NOT NULL)",
                (spec.harness.value,),
            ).fetchall()
    except sqlite3.Error:
        raise _refuse("cannot verify saved Relay session ownership") from None
    codex = spec.harness is Harness.CODEX
    for name, online, raw in rows:
        try:
            binding = {} if raw is None else json.loads(raw)
        except ValueError:
            raise _refuse("cannot verify a manual Relay binding") from None
        if not isinstance(binding, dict):
            raise _refuse("cannot verify a manual Relay binding")
        home = binding.get("codex_home" if codex else "config_dir")
        home_path = Path(home) if isinstance(home, str) and home else None
        registered_account = (
            home_path.resolve() if home_path is not None and home_path.is_absolute() else None
        )
        target = binding.get("native_id" if codex else "session_id")
        if not isinstance(target, str) or not _canonical_session(target):
            target = None
        if target is None and codex:
            thread = binding.get("codex_thread")
            if isinstance(thread, str):
                if _canonical_session(thread):
                    target = thread
                elif registered_account == account:
                    target = _codex_route(account, thread)
        if target is None and not codex and registered_account == account:
            pid = binding.get("pid")
            if isinstance(pid, int) and pid > 0:
                entry = ClaudeRegistry(account).read(pid)
                target = None if entry is None else entry.session_id
        if target is not None and not _canonical_session(target):
            target = None
        if target == session and name != spec.name:
            raise _refuse("native session is already recorded under another Relay identity")
        if online and name == spec.name and target != session:
            raise _refuse("the enrolled identity has an unverified or conflicting online session")
        if online and target is None and registered_account in {None, account}:
            raise _refuse("an online registration could not be excluded from this native account")


def validate_binding(
    paths: Paths,
    config: ManagedConfig,
    spec: AgentSpec,
    repository: str,
    profile_id: str,
    session: str,
    *,
    run: Runner = run_in_group,
) -> NativeBinding:
    profile, account = _target(config, spec, repository, profile_id)
    authorization = _authorization(spec, profile)
    _check_session(spec, account, session)
    _require_session_owner(paths, spec, account, session)
    _check_native(paths, profile, account, run)
    current = load_managed_config(paths)
    if current is None:
        raise _refuse("authorized native wake configuration is no longer available")
    current_profile, current_account = _target(current, spec, repository, profile_id)
    if _authorization(spec, current_profile) != authorization:
        raise _refuse("native wake authorization changed during validation; enroll again")
    _check_session(spec, current_account, session)
    _require_session_owner(paths, spec, current_account, session)
    return NativeBinding(repository, profile_id, session, authorization)


@dataclass(frozen=True)
class NativeCommand:
    argv: tuple[str, ...]
    executable: os.stat_result

    def check_executable(self) -> None:
        path = Path(self.argv[0])
        current = path.lstat()
        approved = self.executable
        if (
            not stat.S_ISREG(current.st_mode)
            or not os.access(path, os.X_OK)
            or current.st_dev != approved.st_dev
            or current.st_ino != approved.st_ino
            or current.st_mode != approved.st_mode
            or current.st_mtime_ns != approved.st_mtime_ns
            or current.st_ctime_ns != approved.st_ctime_ns
            or current.st_size != approved.st_size
        ):
            raise _refuse("authorized executable changed before launch; enroll the identity again")


def native_command(paths: Paths, spec: AgentSpec, binding: NativeBinding) -> NativeCommand:
    config = load_managed_config(paths)
    if config is None:
        raise _refuse("authorized native wake configuration is no longer available")
    profile, account = _target(config, spec, binding.repository, binding.profile)
    executable = profile.executable.lstat()
    if _authorization(spec, profile, executable) != binding.authorization:
        raise _refuse("native wake authorization changed; enroll the identity again")
    _check_session(spec, account, binding.session)
    _require_session_owner(paths, spec, account, binding.session)
    return NativeCommand(_native_argv(spec, profile, binding.session), executable)


def _native_argv(spec: AgentSpec, profile: HarnessProfile, session: str) -> tuple[str, ...]:
    launcher, *args = relay_command("mcp", "--harness", spec.harness.value)
    mcp_env = {"MZ_RELAY_NAME": spec.name}
    for key in (
        "MZ_RELAY_HOME",
        "MZ_RELAY_PYTHON",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR",
    ):
        if key in os.environ:
            mcp_env[key] = os.environ[key]
    read_only = (
        spec.tools is ToolMode.READ_ONLY
        or profile.tools is ToolMode.READ_ONLY
        or profile.scope is ProfileScope.READ_ONLY
    )
    if spec.harness is Harness.CODEX:
        server = "mcp_servers.mz-relay"
        settings = {
            f"{server}.command": toml_string(launcher),
            f"{server}.args": "[" + ", ".join(toml_string(arg) for arg in args) + "]",
            f"{server}.env": "{ "
            + ", ".join(f"{key} = {toml_string(value)}" for key, value in mcp_env.items())
            + " }",
            "sandbox_mode": toml_string("read-only" if read_only else "workspace-write"),
            "approval_policy": '"never"',
            "shell_environment_policy.inherit": '"none"',
        }
        # An unattended turn can use these tools while Relay still checks every call.
        for tool in CODEX_WAKE_APPROVED_TOOLS:
            settings[f"{server}.tools.{tool}.approval_mode"] = '"approve"'
        overrides = tuple(
            value for key, setting in settings.items() for value in ("-c", f"{key}={setting}")
        )
        return (
            str(profile.executable),
            "exec",
            "resume",
            "--ignore-user-config",
            *overrides,
            "--model",
            profile.model,
            session,
            WAKE_PROMPT,
        )

    tools = ["Read", "Glob", "Grep"]
    allowed = ["Read(./**)", "mcp__relay__*"]
    if not read_only:
        tools.extend(("Edit", "Write"))
        allowed.append("Edit(./**)")
    settings_json = json.dumps({"permissions": {"allow": allowed}})
    mcp = json.dumps({"mcpServers": {"relay": {"command": launcher, "args": args, "env": mcp_env}}})
    return (
        str(profile.executable),
        "-p",
        "--resume",
        session,
        "--model",
        profile.model,
        "--restricted",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--permission-mode",
        "dontAsk",
        "--tools",
        ",".join(tools),
        "--settings",
        settings_json,
        "--mcp-config",
        mcp,
        "--",
        WAKE_PROMPT,
    )
