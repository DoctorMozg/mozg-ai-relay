"""Operator-approved native session bindings for the static wake fence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from mz_relay.agy_wake import AgyWakeConfig, verify_conversation
from mz_relay.envelope import PLANNER_NOTICE_PROMPT
from mz_relay.errors import RelayError
from mz_relay.install import toml_string
from mz_relay.launcher import daemon_env, relay_command
from mz_relay.managed.agy_driver import _env_auth_method
from mz_relay.managed.config import HarnessProfile, ManagedConfig, ProfileScope, load_managed_config
from mz_relay.opencode_wake import SESSION as OPENCODE_SESSION
from mz_relay.opencode_wake import WATCHER_WAKE_PROMPT, OpenCodeServer, RelayMcpConfig, session_path
from mz_relay.paths import Paths
from mz_relay.presence import ORCHESTRATOR_AUTH_FILE, read_orchestrator_proof
from mz_relay.procs import Runner, run_in_group
from mz_relay.roster import MANAGED_PREFIX, NAME_RE, AgentSpec, Harness, ToolMode, load_roster

CLAUDE_WAKE_VERSION = "2.1.332"
CODEX_WAKE_VERSION = "0.173.0"
OPENCODE_WAKE_VERSION = "2.4.4"
AGY_WAKE_VERSION = "1.5.27"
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
    orchestrator_auth: Path | None = None

    @classmethod
    def parse(cls, raw: object) -> NativeBinding:
        required = {
            "repository",
            "profile",
            "session",
            "authorization",
        }
        if not isinstance(raw, dict) or set(raw) - {"orchestrator_auth"} != required:
            raise ValueError("invalid native wake binding")
        repo, profile, session, authorization = (
            raw["repository"],
            raw["profile"],
            raw["session"],
            raw["authorization"],
        )
        proof = raw.get("orchestrator_auth")
        if (
            not isinstance(repo, str)
            or not NAME_RE.fullmatch(repo)
            or not isinstance(profile, str)
            or not NAME_RE.fullmatch(profile)
            or not isinstance(session, str)
            or not (_canonical_session(session) or OPENCODE_SESSION.fullmatch(session))
            or not isinstance(authorization, str)
            or len(authorization) != 64
            or any(c not in "0123456789abcdef" for c in authorization)
            or (
                proof is not None
                and (not isinstance(proof, str) or not Path(proof).is_absolute() or "\0" in proof)
            )
        ):
            raise ValueError("invalid native wake binding")
        return cls(repo, profile, session, authorization, None if proof is None else Path(proof))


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
        or spec.harness not in {Harness.CLAUDE, Harness.CODEX, Harness.OPENCODE, Harness.AGY}
        or (
            spec.harness not in {Harness.OPENCODE, Harness.AGY}
            and config.is_protected_orchestrator(spec.name)
        )
    ):
        raise _refuse(
            "wake enrollment requires an unprotected static agent or "
            "an OpenCode/Antigravity planner"
        )
    profile = config.profiles.get(profile_id)
    workspace = config.repositories.get(repository)
    if workspace is None or workspace != spec.cwd or not workspace.is_dir():
        raise _refuse("authorized repository must match the roster workspace")
    if (
        profile is None
        or profile.harness != spec.harness
        or profile.label != spec.label
        or profile.zone != spec.zone
        or profile.local != spec.local
    ):
        raise _refuse("authorized profile must match the roster harness, label, zone and locality")
    account: Path | None
    if spec.harness is Harness.OPENCODE:
        if profile.account != "env":
            raise _refuse("OpenCode wake requires an env profile", code="wake_account_unavailable")
        account = workspace
    elif spec.harness is Harness.AGY:
        account = spec.agy_home
        if profile.account != "env" and (account is None or str(account) != profile.account):
            raise _refuse(
                "authorized profile account must match an available roster account",
                code="wake_account_unavailable",
            )
    else:
        account = spec.codex_home if spec.harness is Harness.CODEX else spec.claude_config_dir
    if (
        account is None
        or (spec.harness not in {Harness.OPENCODE, Harness.AGY} and str(account) != profile.account)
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
                "zone": spec.zone,
                "local": spec.local,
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
    if spec.harness is Harness.AGY:
        assert spec.cwd is not None
        verify_conversation(account, spec.cwd, session)
        return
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
    if profile.harness in {Harness.CLAUDE, Harness.CODEX}:
        env["CODEX_HOME" if codex else "CLAUDE_CONFIG_DIR"] = str(account)
    executable = str(profile.executable)
    try:
        result = run([executable, "--version"], env, 5)
    except (OSError, subprocess.SubprocessError):
        raise _refuse(
            "could not check the configured native executable version",
            code="wake_version_unsupported",
        ) from None
    expected = {
        Harness.CLAUDE: CLAUDE_WAKE_VERSION,
        Harness.CODEX: CODEX_WAKE_VERSION,
        Harness.OPENCODE: OPENCODE_WAKE_VERSION,
        Harness.AGY: AGY_WAKE_VERSION,
    }[profile.harness]
    if result.returncode or VERSION_RE.findall(result.stdout) != [expected]:
        raise _refuse(
            f"static wake requires {profile.harness.value} {expected}",
            code="wake_version_unsupported",
        )
    if profile.harness is Harness.OPENCODE:
        return
    if profile.harness is Harness.AGY:
        if profile.account == "env":
            try:
                _env_auth_method(profile, _agy_wake_env(paths, profile))
            except ValueError as exc:
                raise _refuse(str(exc), code="wake_account_unavailable") from None
            return
        check_env = dict(env)
        if "DBUS_SESSION_BUS_ADDRESS" in os.environ:
            check_env["DBUS_SESSION_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
        try:
            status = run([executable, "usage", "--json"], check_env, 8)
            if status.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
        raise _refuse(
            "native CLI could not verify a signed-in local account",
            code="wake_account_unavailable",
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
                "SELECT DISTINCT name,online,binding,client FROM registrations WHERE harness=? "
                "AND attempt_id IS NULL AND (online=1 OR binding IS NOT NULL)",
                (spec.harness.value,),
            ).fetchall()
    except sqlite3.Error:
        raise _refuse("cannot verify saved Relay session ownership") from None
    if spec.harness is Harness.OPENCODE:
        _require_opencode_owner(rows, spec.name, session)
        return
    if spec.harness is Harness.AGY:
        _require_agy_owner(rows, spec.name, session)
        return
    codex = spec.harness is Harness.CODEX
    for name, online, raw, _ in rows:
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
        if target is None and codex and registered_account == account:
            thread = binding.get("codex_thread")
            if isinstance(thread, str):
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


def _require_opencode_owner(
    rows: list[tuple[str, int, str | None, str]], name: str, session: str
) -> None:
    bound_online: set[str] = set()
    pull_only: set[str] = set()
    for registered, online, raw, client in rows:
        if raw is None and client == "mcp":
            if online:
                pull_only.add(registered)
            continue
        try:
            binding = {} if raw is None else json.loads(raw)
        except ValueError:
            raise _refuse("cannot verify a manual OpenCode binding") from None
        if not isinstance(binding, dict):
            raise _refuse("cannot verify a manual OpenCode binding")
        target = binding.get("session_id")
        if target == session and registered != name:
            raise _refuse("native session is already recorded under another Relay identity")
        if online and registered == name and target != session:
            raise _refuse("the enrolled identity has an unverified or conflicting online session")
        if online and (not isinstance(target, str) or not OPENCODE_SESSION.fullmatch(target)):
            raise _refuse("an online OpenCode route could not be excluded from this native account")
        if online:
            bound_online.add(registered)
    if pull_only - bound_online:
        raise _refuse("a pull-only registration has an unverified online OpenCode session")


def _require_agy_owner(
    rows: list[tuple[str, int, str | None, str]], name: str, session: str
) -> None:
    for registered, online, raw, _ in rows:
        if online:
            raise _refuse(
                "an online Antigravity registration could not be excluded from this session"
            )
        if raw is None:
            continue
        try:
            binding = json.loads(raw)
        except ValueError:
            raise _refuse("cannot verify a manual Antigravity binding") from None
        if not isinstance(binding, dict):
            raise _refuse("cannot verify a manual Antigravity binding")
        target = binding.get("session_id")
        if target == session and registered != name:
            raise _refuse("native session is already recorded under another Relay identity")


def validate_binding(
    paths: Paths,
    config: ManagedConfig,
    spec: AgentSpec,
    repository: str,
    profile_id: str,
    session: str,
    *,
    run: Runner = run_in_group,
    orchestrator_auth: Path | None = None,
) -> NativeBinding:
    profile, account = _target(config, spec, repository, profile_id)
    authorization = _authorization(spec, profile)
    if spec.harness is Harness.OPENCODE:
        _check_native(paths, profile, account, run)
        _opencode_authority(paths, config, spec, orchestrator_auth)
        _require_session_owner(paths, spec, account, session)
        server = OpenCodeServer.start(profile.executable, account, _opencode_env(paths, profile))
        try:
            session_path(server, account, session, model=profile.model)
        finally:
            server.close()
        binding = NativeBinding(repository, profile_id, session, authorization, orchestrator_auth)
        native_command(paths, spec, binding).check_executable()
        return binding
    if spec.harness is Harness.AGY:
        _planner_authority(paths, config, spec, orchestrator_auth)
        _check_session(spec, account, session)
        _require_session_owner(paths, spec, account, session)
        _check_native(paths, profile, account, run)
        current = load_managed_config(paths)
        if current is None:
            raise _refuse("authorized native wake configuration is no longer available")
        current_profile, current_account = _target(current, spec, repository, profile_id)
        if _authorization(spec, current_profile) != authorization:
            raise _refuse("native wake authorization changed during validation; enroll again")
        _planner_authority(paths, current, spec, orchestrator_auth)
        _check_session(spec, current_account, session)
        _require_session_owner(paths, spec, current_account, session)
        return NativeBinding(repository, profile_id, session, authorization, orchestrator_auth)
    if orchestrator_auth is not None:
        raise _refuse("only an OpenCode or Antigravity planner can enroll with a named proof")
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


def native_command(
    paths: Paths, spec: AgentSpec, binding: NativeBinding, *, operation: str | None = None
) -> NativeCommand:
    config = load_managed_config(paths)
    if config is None:
        raise _refuse("authorized native wake configuration is no longer available")
    profile, account = _target(config, spec, binding.repository, binding.profile)
    executable = profile.executable.lstat()
    if _authorization(spec, profile, executable) != binding.authorization:
        raise _refuse("native wake authorization changed; enroll the identity again")
    if spec.harness is Harness.OPENCODE:
        _opencode_authority(paths, config, spec, binding.orchestrator_auth)
        if OPENCODE_SESSION.fullmatch(binding.session) is None:
            raise _refuse("invalid native OpenCode session ID")
        _require_session_owner(paths, spec, account, binding.session)
        # Retries for one Board generation use the same native prompt identity.
        if operation is None:
            message = f"msg_{secrets.token_hex(16)}"
        else:
            digest = hashlib.sha256(f"{spec.name}\0{binding.session}\0{operation}".encode())
            message = f"msg_{digest.hexdigest()[:32]}"
        return NativeCommand((str(profile.executable), binding.session, message), executable)
    if spec.harness is Harness.AGY:
        _planner_authority(paths, config, spec, binding.orchestrator_auth)
        _check_session(spec, account, binding.session)
        _require_session_owner(paths, spec, account, binding.session)
        kind = (
            "watcher"
            if operation is not None and operation.startswith("watcher-notice:")
            else "wake"
        )
        return NativeCommand((str(profile.executable), binding.session, kind), executable)
    _check_session(spec, account, binding.session)
    _require_session_owner(paths, spec, account, binding.session)
    watcher = operation is not None and operation.startswith("watcher-notice:")
    return NativeCommand(_native_argv(spec, profile, binding.session, watcher=watcher), executable)


def _planner_authority(
    paths: Paths, config: ManagedConfig, spec: AgentSpec, proof_file: Path | None
) -> None:
    roster = load_roster(paths.roster, pw_home=paths.pw_home)
    is_planner = roster.planner is not None and roster.planner.principal == spec.name
    if not is_planner and not config.is_protected_orchestrator(spec.name) and proof_file is None:
        return
    if (
        not is_planner
        or proof_file is None
        or not config.authenticates_orchestrator(spec.name, read_orchestrator_proof(proof_file))
    ):
        raise _refuse("planner wake requires a matching named proof")


def _agy_wake_env(paths: Paths, profile: HarnessProfile) -> dict[str, str]:
    env = daemon_env(os.environ, paths.pw_home)
    if profile.account != "env" and "DBUS_SESSION_BUS_ADDRESS" in os.environ:
        env["DBUS_SESSION_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
    for name in profile.environment:
        if name in os.environ and name not in env and not name.startswith("MZ_RELAY_"):
            env[name] = os.environ[name]
    env.pop(ORCHESTRATOR_AUTH_FILE, None)
    return env


def build_agy_wake(
    paths: Paths,
    spec: AgentSpec,
    binding: NativeBinding,
    executable: Path,
    *,
    watcher: bool = False,
) -> AgyWakeConfig:
    config = load_managed_config(paths)
    if config is None:
        raise _refuse("authorized native wake configuration is no longer available")
    profile, account = _target(config, spec, binding.repository, binding.profile)
    _planner_authority(paths, config, spec, binding.orchestrator_auth)
    stamp = profile.executable.lstat()
    if (
        executable != profile.executable
        or _authorization(spec, profile, stamp) != binding.authorization
    ):
        raise _refuse("native wake authorization changed; enroll the identity again")
    if spec.cwd is None:
        raise _refuse("Antigravity wake requires a roster workspace")
    env = _agy_wake_env(paths, profile)
    auth_method = _env_auth_method(profile, env) if profile.account == "env" else None
    relay_env = daemon_env(os.environ, paths.pw_home)
    relay_env["MZ_RELAY_NAME"] = spec.name
    if binding.orchestrator_auth is not None:
        relay_env[ORCHESTRATOR_AUTH_FILE] = str(binding.orchestrator_auth)
    launcher, *args = relay_command("mcp", "--harness", "agy")
    mcp_server: dict[str, object] = {
        "name": "relay",
        "command": launcher,
        "args": args,
        "env": [{"name": key, "value": value} for key, value in sorted(relay_env.items())],
    }
    read_only = (
        spec.tools is ToolMode.READ_ONLY
        or profile.tools is ToolMode.READ_ONLY
        or profile.scope is ProfileScope.READ_ONLY
    )
    if binding.orchestrator_auth is not None:
        prompt = PLANNER_NOTICE_PROMPT
    elif watcher:
        prompt = WATCHER_WAKE_PROMPT
    else:
        prompt = WAKE_PROMPT
    return AgyWakeConfig(
        executable=profile.executable,
        workspace=spec.cwd,
        gemini_dir=account,
        env=env,
        model=profile.model,
        session_id=binding.session,
        mcp_server=mcp_server,
        read_only=read_only,
        auth_method=auth_method,
        prompt=prompt,
    )


def _opencode_authority(
    paths: Paths, config: ManagedConfig, spec: AgentSpec, proof_file: Path | None
) -> None:
    roster = load_roster(paths.roster, pw_home=paths.pw_home)
    is_planner = roster.planner is not None and roster.planner.principal == spec.name
    if not is_planner and not config.is_protected_orchestrator(spec.name) and proof_file is None:
        return
    if (
        not is_planner
        or proof_file is None
        or not config.authenticates_orchestrator(spec.name, read_orchestrator_proof(proof_file))
    ):
        raise _refuse("OpenCode planner wake requires a matching named proof")


def _opencode_env(paths: Paths, profile: HarnessProfile) -> dict[str, str]:
    env = daemon_env(os.environ, paths.pw_home)
    # Resolve native data under the operator's account, independently of the Relay config.
    env["XDG_DATA_HOME"] = str(paths.pw_home / ".local" / "share")
    env["XDG_CONFIG_HOME"] = str(paths.runtime_dir / "opencode-wake-config")
    env["OPENCODE_CONFIG_PROJECT_DISABLE"] = "1"
    env["OPENCODE_DISABLE_CLAUDE_CODE"] = "1"
    for name in profile.environment:
        if (
            name in os.environ
            and name not in env
            and not name.startswith(("OPENCODE_", "MZ_RELAY_", "XDG_"))
        ):
            env[name] = os.environ[name]
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(
        {
            "automations": False,
            "share": "disabled",
            "update": "disable",
            "permissions": [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "relay_*", "resource": "*", "effect": "allow"},
            ],
        }
    )
    return env


def _relay_mcp_config(paths: Paths, spec: AgentSpec, proof: Path | None) -> RelayMcpConfig:
    if spec.cwd is None:
        raise _refuse("OpenCode wake requires a roster workspace")
    relay = daemon_env(os.environ, paths.pw_home)
    relay["MZ_RELAY_NAME"] = spec.name
    if proof is not None:
        relay[ORCHESTRATOR_AUTH_FILE] = str(proof)
    return {
        "type": "local",
        "command": relay_command("mcp", "--harness", "opencode"),
        "cwd": str(spec.cwd),
        "environment": relay,
        "codemode": False,
        "protocol": "legacy",
    }


def start_opencode(
    paths: Paths, spec: AgentSpec, binding: NativeBinding, executable: Path
) -> OpenCodeServer:
    config = load_managed_config(paths)
    if config is None:
        raise _refuse("authorized native wake configuration is no longer available")
    profile, workspace = _target(config, spec, binding.repository, binding.profile)
    _opencode_authority(paths, config, spec, binding.orchestrator_auth)
    stamp = profile.executable.lstat()
    if (
        executable != profile.executable
        or _authorization(spec, profile, stamp) != binding.authorization
    ):
        raise _refuse("native wake authorization changed; enroll the identity again")
    server = OpenCodeServer.start(
        profile.executable,
        workspace,
        _opencode_env(paths, profile),
    )
    server.approved_model = profile.model
    server.relay_config = _relay_mcp_config(paths, spec, binding.orchestrator_auth)
    return server


def _native_argv(
    spec: AgentSpec, profile: HarnessProfile, session: str, *, watcher: bool
) -> tuple[str, ...]:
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
    prompt = WATCHER_WAKE_PROMPT if watcher else WAKE_PROMPT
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
        codex_tools: tuple[str, ...] = CODEX_WAKE_APPROVED_TOOLS
        if watcher:
            codex_tools += ("board_watcher_notices", "board_watcher_ack")
        for tool in codex_tools:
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
            prompt,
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
        prompt,
    )
