"""Stable native harness ABI shared by keepers, drivers, and the launcher."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from enum import StrEnum
from os import stat_result
from pathlib import Path
from typing import Literal, Protocol, cast, runtime_checkable

from mz_relay.ids import valid_id
from mz_relay.managed.config import DEFAULT_KEEP_ALIVE_S, HarnessProfile, ProfileScope
from mz_relay.managed.contracts import AttemptRef, SkillMode
from mz_relay.managed.resources import (
    ResolvedGuide,
    ResolvedResources,
    ResolvedSkill,
    ResourceWarning,
)
from mz_relay.managed.workspace import PreparedWorkspace
from mz_relay.presence import MANAGED_AUTH_FILE
from mz_relay.roster import MANAGED_PREFIX, NAME_RE, Harness, Label, ToolMode

OBSERVATION_LIMIT = 32
DELIVERY_BYTES = 256 * 1024  # Includes a formatted relay envelope and multibyte message text.
_SAFE_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:@/-]+")


def usage_count(value: object) -> int | None:
    """Parse one optional native counter without coercing invalid data to zero."""
    return value if type(value) is int and 0 <= value < 2**63 else None


def safe_identifier(value: str, limit: int) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= limit
        and _SAFE_IDENTIFIER.fullmatch(value) is not None
    )


@dataclass(frozen=True)
class DriverCapabilities:
    native_preload: bool = False
    delivery: bool = False
    inspection: bool = False
    readiness_probe: bool = False
    turn_activity: bool = False


@dataclass(frozen=True)
class ExecutableIdentity:
    device: int
    inode: int
    ctime_ns: int

    @classmethod
    def from_stat(cls, value: stat_result) -> ExecutableIdentity:
        return cls(value.st_dev, value.st_ino, value.st_ctime_ns)

    @classmethod
    def from_wire(cls, value: object) -> ExecutableIdentity:
        record = wire_object(value)
        device, inode, ctime_ns = (record[key] for key in ("device", "inode", "ctime_ns"))
        if type(device) is not int or type(inode) is not int or type(ctime_ns) is not int:
            raise ValueError("invalid keeper executable identity")
        return cls(device, inode, ctime_ns)


@dataclass(frozen=True)
class LaunchRequest:
    attempt: AttemptRef
    profile: HarnessProfile
    workspace: PreparedWorkspace
    resources: ResolvedResources
    initial_prompt: str = field(default="", repr=False)
    probe_timeout_s: float = 30.0
    auth_file: Path | None = field(default=None, repr=False)
    executable_identity: ExecutableIdentity | None = None
    peer_requests: bool = field(default=False, kw_only=True)
    web_research: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        if not self.attempt.worker_id.startswith(MANAGED_PREFIX):
            raise ValueError("expected a managed worker ID")
        if not all(
            path.is_absolute()
            for path in (self.profile.executable, self.workspace.path, self.workspace.common_dir)
        ):
            raise ValueError("keeper launch requires absolute profile and workspace paths")
        if not isinstance(self.initial_prompt, str) or "\0" in self.initial_prompt:
            raise ValueError("invalid initial prompt")
        if isinstance(self.probe_timeout_s, bool) or not (
            math.isfinite(self.probe_timeout_s) and 0 < self.probe_timeout_s <= 300
        ):
            raise ValueError("probe timeout must be in (0, 300] seconds")
        if self.auth_file is not None and not self.auth_file.is_absolute():
            raise ValueError("attempt capability path must be absolute")
        if not isinstance(self.peer_requests, bool) or not isinstance(self.web_research, bool):
            raise ValueError("keeper launch grants must be booleans")
        if self.web_research and self.profile.harness is not Harness.CLAUDE:
            raise ValueError("managed web research requires Claude Code")

    def check_executable(self) -> None:
        expected = self.executable_identity
        if expected is None:
            return  # Older keeper launch facts have no executable stamp.
        # Keep the original launch path for scripts that resolve resources relative to it.
        if ExecutableIdentity.from_stat(self.profile.executable.stat()) != expected:
            raise ValueError("prepared managed executable changed")

    def auth_environment(self) -> dict[str, str]:
        """Pass only to the managed native process and its MCP transport."""
        if self.auth_file is None:
            raise ValueError("launch has no attempt capability")
        return {MANAGED_AUTH_FILE: str(self.auth_file)}


@dataclass(frozen=True)
class NativeSession:
    """Stable provider identifier and optional PID of its local keeper-owned transport."""

    reference: str
    pid: int | None = None

    def __post_init__(self) -> None:
        if not safe_identifier(self.reference, 256):
            raise ValueError("invalid native session reference")
        if self.pid is not None and (type(self.pid) is not int or self.pid < 1):
            raise ValueError("invalid native process ID")


@dataclass(frozen=True)
class DriverEvent:
    """Bounded status identifiers, with no transcript, arguments, or tool output."""

    kind: str
    tool: str | None = None


@dataclass(frozen=True)
class UsageSnapshot:
    """Optional numeric telemetry with absolute counters for one native session.

    An incomplete counter had a known observation gap, which a later delta cannot repair.
    """

    input_tokens: int | None = None
    output_tokens: int | None = None
    context_tokens: int | None = None
    context_capacity: int | None = None
    input_incomplete: bool = False
    output_incomplete: bool = False

    def __post_init__(self) -> None:
        if type(self.input_incomplete) is not bool or type(self.output_incomplete) is not bool:
            raise ValueError("usage completeness flags must be booleans")
        for count in (
            self.input_tokens,
            self.output_tokens,
            self.context_tokens,
            self.context_capacity,
        ):
            if count is not None and usage_count(count) is None:
                raise ValueError("usage counts must be nonnegative signed 64-bit integers")


@dataclass(frozen=True)
class TurnActivity:
    generation: int
    busy: bool


@dataclass(frozen=True)
class DriverInspection:
    running: bool
    events: tuple[DriverEvent, ...] = ()
    activity: TurnActivity | None = None
    usage: UsageSnapshot | None = None
    model: str | None = None


def incomplete_usage(usage: UsageSnapshot | None) -> UsageSnapshot:
    """Keep the last context sample when terminal totals cannot be established."""
    return replace(
        usage or UsageSnapshot(),
        input_tokens=None,
        output_tokens=None,
        input_incomplete=True,
        output_incomplete=True,
    )


@runtime_checkable
class IdleReleaseGuard(Protocol):
    def idle_release(
        self, reference: NativeSession, generation: int
    ) -> AbstractContextManager[bool]:
        """Recheck exact idle activity while holding the native input fence through close."""
        ...


@runtime_checkable
class TerminalUsageDrain(Protocol):
    def drain_usage(self, reference: NativeSession, timeout_s: float) -> bool:
        """Prove the owned, exited session's observer decoded stdout through EOF."""
        ...


class DeliveryAcceptance(StrEnum):
    """Native transport evidence, independent of any relay ACK.

    Return REJECTED only when the provider definitely did not accept the submission.
    A lost response or ambiguous outcome is UNKNOWN.
    """

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNSUPPORTED = "unsupported"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class DeliveryRequest:
    session: NativeSession
    source: str
    message_id: str
    body: str = field(repr=False)
    on_accept: Callable[[], None] | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.source, str)
            or not NAME_RE.fullmatch(self.source)
            or not valid_id(self.message_id)
        ):
            raise ValueError("invalid delivery sender or ID")
        if not isinstance(self.body, str) or len(self.body.encode("utf-8")) > DELIVERY_BYTES:
            raise ValueError("invalid delivery body")


class ProbeState(StrEnum):
    BUSY = "busy"
    PENDING = "pending"
    DEFERRED = "deferred"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    UNSUPPORTED = "unsupported"


type ProbeResult = bool | Literal[ProbeState.DEFERRED]


@dataclass(frozen=True)
class ProbeRequest:
    session: NativeSession
    deadline: float  # Absolute time.monotonic() deadline.
    refresh: bool


class HarnessDriver(Protocol):
    """Own one native attempt and keep its transport in the keeper's process group.

    Use bounded waits for native operations. Return delivery acceptance once the transport
    accepts the submission. Model completion and relay acknowledgement are separate.
    """

    def validate(self, profile: HarnessProfile) -> DriverCapabilities:
        """Validate local profile requirements before creating a native session."""
        ...

    def start(self, request: LaunchRequest) -> NativeSession:
        """Start once, using the bound profile, workspace and attempt capability."""
        ...

    def attach(self, reference: NativeSession) -> bool:
        """Confirm the existing control channel still belongs to this reference."""
        ...

    def deliver(self, request: DeliveryRequest) -> DeliveryAcceptance: ...

    def inspect(self, reference: NativeSession) -> DriverInspection: ...

    def probe(self, request: ProbeRequest) -> ProbeResult:
        """Have the native provider initialize, list tools and call peers on its MCP connection.

        Use native invocation or a controlled bootstrap turn. On refresh, renew the connection
        and handshake in the existing session. Respect the deadline and synchronize with other
        driver methods, which can run while the probe is in flight. Return DEFERRED only when
        refresh cannot yet proceed and no native change was made. Relay attestation is separate.
        """
        ...

    def stop(self, reference: NativeSession) -> None:
        """Stop the verified session, without signaling an unverified PID or process group."""
        ...


type DriverRegistry = Mapping[Harness, Callable[[], HarnessDriver]]


def wire_object(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise ValueError("expected a keeper object")
    return cast(dict[str, object], raw)


def wire_text(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError("expected keeper text")
    return raw


def wire_items(raw: object) -> list[object]:
    if not isinstance(raw, list):
        raise ValueError("expected a keeper array")
    return cast(list[object], raw)


def _guide(data: dict[str, object]) -> ResolvedGuide:
    return ResolvedGuide(
        wire_text(data["reference"]),
        Path(wire_text(data["path"])),
        wire_text(data["content"]),
    )


def _skill(data: dict[str, object]) -> ResolvedSkill:
    guide = _guide(data)
    required = data["required"]
    if not isinstance(required, bool):
        raise ValueError("invalid resolved skill requirement")
    return ResolvedSkill(
        guide.reference, guide.path, guide.content, SkillMode(wire_text(data["mode"])), required
    )


def load_launch_request(data: object, auth_file: Path) -> LaunchRequest:
    """Decode a keeper snapshot without accepting an auth path from the record."""
    req = wire_object(data)
    attempt = wire_object(req["attempt"])
    profile = wire_object(req["profile"])
    ws = wire_object(req["workspace"])
    resources = wire_object(req["resources"])
    timeout = req["probe_timeout_s"]
    if not isinstance(timeout, int | float) or isinstance(timeout, bool):
        raise ValueError("invalid keeper probe timeout")
    keep_alive = profile.get("keep_alive_s", DEFAULT_KEEP_ALIVE_S)
    if not isinstance(keep_alive, int | float) or isinstance(keep_alive, bool):
        raise ValueError("invalid keeper keep_alive_s")
    local = profile["local"]
    if not isinstance(local, bool):
        raise ValueError("invalid keeper local profile setting")
    peer_requests = req.get("peer_requests", False)
    web_research = req.get("web_research", False)
    if not isinstance(peer_requests, bool) or not isinstance(web_research, bool):
        raise ValueError("invalid keeper launch grants")
    warnings = tuple(
        ResourceWarning(wire_text(item["reference"]), wire_text(item["reason"]))
        for item in map(wire_object, wire_items(resources["warnings"]))
    )
    return LaunchRequest(
        attempt=AttemptRef(wire_text(attempt["worker_id"]), wire_text(attempt["attempt_id"])),
        profile=HarnessProfile(
            id=wire_text(profile["id"]),
            harness=Harness(wire_text(profile["harness"])),
            executable=Path(wire_text(profile["executable"])),
            account=wire_text(profile["account"]),
            model=wire_text(profile["model"]),
            label=Label(wire_text(profile["label"])),
            environment=frozenset(map(wire_text, wire_items(profile["environment"]))),
            tools=ToolMode(wire_text(profile["tools"])),
            scope=ProfileScope(wire_text(profile["scope"])),
            keep_alive_s=keep_alive,
            zone=wire_text(profile["zone"]),
            local=local,
        ),
        workspace=PreparedWorkspace(
            path=Path(wire_text(ws["path"])),
            common_dir=Path(wire_text(ws["common_dir"])),
            base_commit=wire_text(ws["base_commit"]),
            working_ref=wire_text(ws["working_ref"]) if ws["working_ref"] is not None else None,
        ),
        resources=ResolvedResources(
            guides=tuple(map(_guide, map(wire_object, wire_items(resources["guides"])))),
            skills=tuple(map(_skill, map(wire_object, wire_items(resources["skills"])))),
            warnings=warnings,
        ),
        initial_prompt=wire_text(req["initial_prompt"]),
        probe_timeout_s=float(timeout),
        auth_file=auth_file,
        executable_identity=(
            ExecutableIdentity.from_wire(req["executable_identity"])
            if "executable_identity" in req
            else None
        ),
        peer_requests=peer_requests,
        web_research=web_research,
    )
