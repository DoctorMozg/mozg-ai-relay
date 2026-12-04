"""Operator-approved native session bindings for the static wake fence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from mz_relay.errors import RelayError
from mz_relay.install import toml_string
from mz_relay.launcher import daemon_env, relay_command
from mz_relay.managed.config import HarnessProfile, ManagedConfig, ProfileScope, load_managed_config
from mz_relay.paths import Paths
from mz_relay.procs import Runner, run_in_group
from mz_relay.roster import MANAGED_PREFIX, NAME_RE, AgentSpec, Harness, ToolMode

CLAUDE_WAKE_VERSION = "2.1.332"
CODEX_WAKE_VERSION = "0.173.0"
VERSION_RE = re.compile(r"\d+\.\d+\.\d+", re.ASCII)
SESSION_LINE_LIMIT = 256 * 1024
WAKE_PROMPT = "Check your Relay Board reservation and inbox. Claim reserved work by exact ID."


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


def _authorization(spec: AgentSpec, profile: HarnessProfile) -> str:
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
    _check_native(paths, profile, account, run)
    if _authorization(spec, profile) != authorization:
        raise _refuse("native executable changed during validation; enroll again")
    return NativeBinding(repository, profile_id, session, authorization)


def native_command(paths: Paths, spec: AgentSpec, binding: NativeBinding) -> tuple[str, ...]:
    config = load_managed_config(paths)
    if config is None:
        raise _refuse("authorized native wake configuration is no longer available")
    profile, account = _target(config, spec, binding.repository, binding.profile)
    if _authorization(spec, profile) != binding.authorization:
        raise _refuse("native wake authorization changed; enroll the identity again")
    _check_session(spec, account, binding.session)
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
            binding.session,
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
        binding.session,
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
