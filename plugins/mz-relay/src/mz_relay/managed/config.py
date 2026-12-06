"""Owner-managed profiles, trusted resources, and local authority."""

from __future__ import annotations

import hmac
import logging
import os
import re
import stat
import sys
import tomllib
from collections.abc import Mapping, Set
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, cast

from mz_relay.errors import PathError, RelayError
from mz_relay.ids import valid_id
from mz_relay.managed.contracts import ControlAction, ProjectSpec, WorkerSpec
from mz_relay.paths import Paths
from mz_relay.roster import MANAGED_PREFIX, NAME_RE, USER_NAME, Harness, Label, Roster, ToolMode

if TYPE_CHECKING:
    from mz_relay.store import Registration

log = logging.getLogger(__name__)
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MAX_CONFIG = 1024 * 1024
_MAX_PROOF = 4096
DEFAULT_KEEP_ALIVE_S = 300.0


class ManagedConfigError(RelayError):
    def __init__(self, message: str) -> None:
        super().__init__("managed_config_invalid", message)


class ProfileScope(StrEnum):
    WORKSPACE = "workspace"
    READ_ONLY = "read_only"


@dataclass(frozen=True)
class HarnessProfile:
    id: str
    harness: Harness
    executable: Path
    account: str
    model: str
    label: Label
    environment: frozenset[str]
    tools: ToolMode
    scope: ProfileScope
    keep_alive_s: float = DEFAULT_KEEP_ALIVE_S
    zone: str = field(kw_only=True)
    local: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.zone, str) or not NAME_RE.fullmatch(self.zone):
            raise ValueError("zone must be a relay name")
        if not isinstance(self.local, bool):
            raise ValueError("local must be a boolean")
        if isinstance(self.keep_alive_s, bool) or not (0 < self.keep_alive_s <= sys.float_info.max):
            raise ValueError("keep_alive_s must be positive and finite")


@dataclass(frozen=True)
class ControlSelection:
    """Project scope, with canonical repository and profiles for managed projects."""

    action: ControlAction
    project: str
    repo_alias: str
    profile_ids: frozenset[str] = frozenset()
    zone: str = field(kw_only=True)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.action, ControlAction)
            or not isinstance(self.profile_ids, frozenset)
            or not all(
                isinstance(value, str) and NAME_RE.fullmatch(value)
                for value in (self.project, self.repo_alias, self.zone, *self.profile_ids)
            )
        ):
            raise ValueError("invalid managed control selection")


@dataclass(frozen=True)
class _Authority:
    projects: frozenset[str]
    profiles: frozenset[str]
    repositories: frozenset[str]
    actions: frozenset[ControlAction]
    human_decisions: bool
    dispatch_approval: bool
    digest: bytes | None = field(repr=False)

    def allows_project(self, project: str) -> bool:
        return any(
            project.startswith(pattern[:-1]) if pattern.endswith("*") else project == pattern
            for pattern in self.projects
        )


@dataclass(frozen=True)
class ManagedConfig:
    repositories: Mapping[str, Path]
    profiles: Mapping[str, HarnessProfile]
    executable_roots: tuple[Path, ...]
    guide_roots: tuple[Path, ...]
    skill_roots: tuple[Path, ...]
    inbox_wake_workers: frozenset[str]
    _paths: Paths = field(repr=False)
    _orchestrators: Mapping[str, _Authority] = field(repr=False)
    _operator_digest: bytes | None = field(repr=False)
    template_roots: tuple[Path, ...] = ()

    def resolve_repository(self, project: ProjectSpec) -> Path:
        repo = self.repositories.get(project.repo_alias)
        if repo is None:
            raise ManagedConfigError("unknown local repository alias")
        _require_available(repo, executable=False)
        return repo

    def resolve_profile(self, worker: WorkerSpec, *, zone: str) -> HarnessProfile:
        profile = self.profiles.get(worker.profile_id)
        if profile is None:
            raise ManagedConfigError("unknown local harness profile")
        if profile.harness is not worker.harness:
            raise ManagedConfigError("profile harness does not match worker harness")
        if profile.zone != zone:
            raise ManagedConfigError("profile zone does not match project zone")
        _require_available(profile.executable, executable=True)
        if not any(profile.executable.is_relative_to(root) for root in self.executable_roots):
            raise ManagedConfigError("profile executable must be under an executable root")
        return profile

    def allows_orchestrator(self, principal: str, selection: ControlSelection) -> bool:
        """Check scope on this snapshot for a principal whose identity is already established."""
        authority = self._orchestrators.get(principal)
        return (
            authority is not None
            and authority.digest is not None
            and selection.action in authority.actions
            and selection.repo_alias in authority.repositories
            and selection.profile_ids <= authority.profiles
            and authority.allows_project(selection.project)
        )

    def allows_orchestrator_project(
        self, principal: str, action: ControlAction, project: str
    ) -> bool:
        """Check project scope before resolving a repository and its profiles."""
        authority = self._orchestrators.get(principal)
        return (
            authority is not None
            and authority.digest is not None
            and action in authority.actions
            and authority.allows_project(project)
        )

    def allows_human_decisions(
        self,
        registration: Registration,
        static_roster: Roster,
        proof: str,
        project: str | None = None,
    ) -> bool:
        agent = static_roster.agents.get(registration.name)
        authority = self._orchestrators.get(registration.name)
        return (
            registration.online
            and agent is not None
            and agent.harness is registration.harness
            and authority is not None
            and authority.human_decisions
            and bool(authority.projects)
            and (project is None or authority.allows_project(project))
            and _matches(proof, authority.digest)
        )

    def requires_dispatch_approval(self, principal: str) -> bool:
        authority = self._orchestrators.get(principal)
        return authority is not None and authority.dispatch_approval

    def discover_actions(
        self, registration: Registration, static_roster: Roster, proof: str
    ) -> frozenset[ControlAction]:
        """Authenticate discovery against the freshly loaded local authority."""
        agent = static_roster.agents.get(registration.name)
        authority = self._orchestrators.get(registration.name)
        if (
            not registration.online
            or agent is None
            or agent.harness is not registration.harness
            or authority is None
            or not authority.projects
            or not _matches(proof, authority.digest)
        ):
            return frozenset()
        if authority.repositories:
            return authority.actions
        return frozenset()

    def authenticates_orchestrator(self, principal: str, proof: str) -> bool:
        """Check identity without granting a project action."""
        authority = self._orchestrators.get(principal)
        return authority is not None and _matches(proof, authority.digest)

    def is_protected_orchestrator(self, principal: str) -> bool:
        return principal in self._orchestrators

    def has_named_capability(self, principal: str) -> bool:
        return self.named_capability_digest(principal) is not None

    def named_capability_digest(self, principal: str) -> bytes | None:
        authority = self._orchestrators.get(principal)
        return None if authority is None else authority.digest

    def authorize_orchestrator(
        self,
        registration: Registration,
        static_roster: Roster,
        selection: ControlSelection,
        proof: str,
    ) -> ManagedConfig | None:
        """Return the current authorized snapshot for a service-authenticated static agent."""
        agent = static_roster.agents.get(registration.name)
        if (
            not registration.online
            or agent is None
            or agent.harness is not registration.harness
            or agent.zone != selection.zone
        ):
            return None
        current = load_managed_config(self._paths)
        if (
            current is not None
            and current.allows_orchestrator(registration.name, selection)
            and _matches(proof, current._orchestrators[registration.name].digest)
        ):
            return current
        return None

    def authorize_operator(self, proof: str) -> ManagedConfig | None:
        """Return the current snapshot when the separate operator proof matches."""
        current = load_managed_config(self._paths)
        if current is not None and _matches(proof, current._operator_digest):
            return current
        return None

    @property
    def operator_configured(self) -> bool:
        return self._operator_digest is not None


def _require_available(path: Path, *, executable: bool) -> None:
    try:
        if path.resolve(strict=True) == path:
            if executable and path.is_file() and os.access(path, os.X_OK):
                return
            if not executable and path.is_dir():
                return
    except (OSError, RuntimeError):
        pass
    resource = "executable" if executable else "repository"
    raise ManagedConfigError(f"configured {resource} is unavailable")


def _matches(proof: str, digest: bytes | None) -> bool:
    if digest is None or not isinstance(proof, str) or not 0 < len(proof) <= _MAX_PROOF:
        return False
    try:
        encoded = proof.encode("utf-8")
    except UnicodeError:
        return False
    return hmac.compare_digest(sha256(encoded).digest(), digest)


def _read_private(path: Path, key: str, limit: int) -> bytes | None:
    # Check the open descriptor so validation applies to the file we actually read.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError:
        raise ManagedConfigError(f"cannot read {key}") from None
    try:
        info = os.fstat(fd)
        if (
            info.st_uid != os.getuid()
            or not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}
        ):
            raise ManagedConfigError(f"{key} must be an owner-only regular file (0400 or 0600)")
        with os.fdopen(fd, "rb", closefd=False) as file:
            data = file.read(limit + 1)
    except OSError:
        raise ManagedConfigError(f"cannot read {key}") from None
    finally:
        os.close(fd)
    if len(data) > limit:
        raise ManagedConfigError(f"{key} is too large")
    return data


class _ConfigParser:
    def __init__(self, paths: Paths) -> None:
        self.paths = paths
        self.capabilities: set[Path | bytes] = set()

    @staticmethod
    def table(raw: object, key: str, fields: str = "") -> Mapping[str, object]:
        if not isinstance(raw, dict):
            raise ManagedConfigError(f"{key} must be a table")
        table = cast(dict[str, object], raw)
        if fields and table.keys() - set(fields.split()):
            raise ManagedConfigError(f"{key} contains unexpected keys")
        return table

    @staticmethod
    def string(value: object, key: str) -> str:
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            raise ManagedConfigError(f"{key} must be non-empty text")
        return value

    def names(self, value: object, key: str) -> tuple[str, ...]:
        if not isinstance(value, list):
            raise ManagedConfigError(f"{key} must be an array of strings")
        return tuple(self.string(item, key) for item in cast(list[object], value))

    def choice[E: StrEnum](self, value: object, key: str, enum: type[E]) -> E:
        try:
            return enum(self.string(value, key))
        except ValueError:
            raise ManagedConfigError(f"{key} has an unsupported value") from None

    def canonical(self, value: object, key: str, *, follow_symlinks: bool = True) -> Path:
        # Resource availability must not decide whether the operator can inspect or recover.
        try:
            path = self.paths.expand(self.string(value, key))
        except PathError:
            raise ManagedConfigError(f"{key} must reference a valid absolute path") from None
        if not path.is_absolute() or ".." in path.parts:
            raise ManagedConfigError(f"{key} must reference a valid absolute path")
        if not follow_symlinks:
            return path
        try:
            return path.resolve(strict=False)
        except (OSError, RuntimeError):
            log.debug("managed resource path could not be resolved: %s", key)
            return path

    def capability(self, value: object) -> bytes | None:
        key = "managed capability"
        name = self.string(value, key)
        if Path(name).name != name or name in {".", "..", "managed.toml"}:
            raise ManagedConfigError(f"{key} must be a file name in the relay config directory")
        path = self.paths.config_dir / name
        if path in self.capabilities:
            raise ManagedConfigError("managed capabilities must be distinct")
        self.capabilities.add(path)
        raw = _read_private(path, key, _MAX_PROOF)
        if raw is None:
            return None
        try:
            proof = raw.decode("utf-8").removesuffix("\n")
        except UnicodeError:
            raise ManagedConfigError(f"{key} must contain a single proof") from None
        if not proof or any(char.isspace() or char == "\0" for char in proof):
            raise ManagedConfigError(f"{key} must contain a single proof")
        digest = sha256(proof.encode("utf-8")).digest()
        if digest in self.capabilities:
            raise ManagedConfigError("managed capabilities must be distinct")
        self.capabilities.add(digest)
        return digest

    def profile(self, id_: str, raw: object) -> HarnessProfile:
        table = self.table(
            raw,
            "profiles",
            "harness executable account model label zone local "
            "environment tools scope keep_alive_s",
        )
        executable = self.canonical(table.get("executable"), "executable")
        environment = frozenset(self.names(table.get("environment", []), "environment"))
        if not all(
            _ENV_NAME.fullmatch(name)
            and name not in {"MZ_RELAY_MANAGED_AUTH_FILE", "MZ_RELAY_ORCHESTRATOR_AUTH_FILE"}
            for name in environment
        ):
            raise ManagedConfigError("environment must contain variable names without relay proofs")
        keep_alive = table.get("keep_alive_s", DEFAULT_KEEP_ALIVE_S)
        if (
            not isinstance(keep_alive, int | float)
            or isinstance(keep_alive, bool)
            or not (0 < keep_alive <= sys.float_info.max)
        ):
            raise ManagedConfigError("keep_alive_s must be positive and finite")
        zone = self.string(table.get("zone"), "zone")
        if not NAME_RE.fullmatch(zone):
            raise ManagedConfigError("zone must be a relay name")
        local = table.get("local", False)
        if not isinstance(local, bool):
            raise ManagedConfigError("local must be a boolean")
        return HarnessProfile(
            id=id_,
            harness=self.choice(table.get("harness"), "harness", Harness),
            executable=executable,
            account=self.string(table.get("account"), "account"),
            model=self.string(table.get("model"), "model"),
            label=self.choice(table.get("label"), "label", Label),
            environment=environment,
            tools=self.choice(table.get("tools"), "tools", ToolMode),
            scope=self.choice(table.get("scope"), "scope", ProfileScope),
            keep_alive_s=keep_alive,
            zone=zone,
            local=local,
        )

    def authority(self, raw: object, known_profiles: Set[str], known_repos: Set[str]) -> _Authority:
        table = self.table(
            raw,
            "orchestrators",
            "capability projects profiles repositories actions human_decisions dispatch_approval",
        )
        projects = frozenset(self.names(table.get("projects"), "projects"))
        for pattern in projects:
            if not NAME_RE.fullmatch(pattern.removesuffix("*")) or (
                pattern.endswith("*") and not pattern.endswith("-*")
            ):
                raise ManagedConfigError("projects must contain slugs or hyphen-delimited prefixes")
        profiles = frozenset(self.names(table.get("profiles"), "profiles"))
        repositories = frozenset(self.names(table.get("repositories"), "repositories"))
        if profiles - known_profiles:
            raise ManagedConfigError("orchestrator profiles contain unknown IDs")
        if repositories - known_repos:
            raise ManagedConfigError("orchestrator repositories contain unknown aliases")
        actions = frozenset(
            self.choice(value, "actions", ControlAction)
            for value in self.names(table.get("actions"), "actions")
        )
        if ControlAction.RESTART in actions:
            raise ManagedConfigError("orchestrator actions cannot include operator restart")
        human_decisions = table.get("human_decisions", False)
        if not isinstance(human_decisions, bool):
            raise ManagedConfigError("human_decisions must be a boolean")
        dispatch_approval = table.get("dispatch_approval", False)
        if not isinstance(dispatch_approval, bool):
            raise ManagedConfigError("dispatch_approval must be a boolean")
        return _Authority(
            projects,
            profiles,
            repositories,
            actions,
            human_decisions,
            dispatch_approval,
            self.capability(table.get("capability")),
        )

    def parse(self, doc: dict[str, object]) -> ManagedConfig:
        table = self.table(
            doc,
            "managed.toml",
            "repositories profiles orchestrators "
            "executable_roots guide_roots skill_roots template_roots "
            "operator_capability inbox_wake_workers",
        )
        roots = {
            key: tuple(self.canonical(path, key) for path in self.names(table.get(key, []), key))
            for key in ("executable_roots", "guide_roots", "skill_roots")
        }
        repos = self.table(table.get("repositories", {}), "repositories")
        profiles = self.table(table.get("profiles", {}), "profiles")
        orchestrators = self.table(table.get("orchestrators", {}), "orchestrators")
        if not all(NAME_RE.fullmatch(name) for name in (*repos, *profiles, *orchestrators)):
            raise ManagedConfigError("managed aliases and principals must be relay names")
        if any(name == USER_NAME or name.startswith("mzr-") for name in orchestrators):
            raise ManagedConfigError("orchestrators must use static agent names")
        wake_workers = frozenset(
            self.names(table.get("inbox_wake_workers", []), "inbox_wake_workers")
        )
        if any(
            not name.startswith(MANAGED_PREFIX)
            or not NAME_RE.fullmatch(name)
            or not valid_id(name.removeprefix(MANAGED_PREFIX).upper())
            for name in wake_workers
        ):
            raise ManagedConfigError("inbox_wake_workers must contain exact managed worker IDs")
        operator = table.get("operator_capability")
        return ManagedConfig(
            repositories=MappingProxyType(
                {name: self.canonical(value, "repository") for name, value in repos.items()}
            ),
            profiles=MappingProxyType(
                {name: self.profile(name, value) for name, value in profiles.items()}
            ),
            executable_roots=roots["executable_roots"],
            guide_roots=roots["guide_roots"],
            skill_roots=roots["skill_roots"],
            inbox_wake_workers=wake_workers,
            _paths=self.paths,
            _orchestrators=MappingProxyType(
                {
                    name: self.authority(value, profiles.keys(), repos.keys())
                    for name, value in orchestrators.items()
                }
            ),
            _operator_digest=self.capability(operator) if operator is not None else None,
            template_roots=tuple(
                self.canonical(path, "template_roots", follow_symlinks=False)
                for path in self.names(table.get("template_roots", []), "template_roots")
            ),
        )


def load_managed_config(paths: Paths) -> ManagedConfig | None:
    """Load local authority afresh. A missing capability revokes its principal."""
    try:
        raw = _read_private(paths.config_dir / "managed.toml", "managed.toml", _MAX_CONFIG)
        if raw is None:
            log.debug("managed relay config absent")
            return None
        try:
            doc: dict[str, object] = tomllib.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise ManagedConfigError("managed.toml contains invalid UTF-8 or TOML") from None
        return _ConfigParser(paths).parse(doc)
    except ManagedConfigError as exc:
        log.warning("managed relay config rejected: %s", exc)
        raise
