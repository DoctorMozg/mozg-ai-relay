"""A session's presence: its own relayd connection holding the registration, renewed on drop."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from mz_relay.client import CLIENT_KINDS, RelayClient
from mz_relay.clock import Clock
from mz_relay.errors import AuthError, DaemonUnavailable, ProtocolError, RelayError
from mz_relay.ids import valid_id
from mz_relay.launcher import DaemonLauncher
from mz_relay.managed.config import ManagedConfigError, _read_private
from mz_relay.managed.contracts import AttemptRef
from mz_relay.roster import MANAGED_PREFIX, Harness

log = logging.getLogger(__name__)

DEFAULT_BACKOFF_S = (0.5, 1.0, 2.0, 4.0, 10.0)
# Backoff sleeps in slices so close() stops a long wait promptly.
SLEEP_SLICE_S = 0.05
# The plugin option first: .mcp.json maps it under its own name, so MCP server and hooks agree.
NAME_VARIABLES = ("CLAUDE_PLUGIN_OPTION_RELAY_NAME", "MZ_RELAY_NAME")
MANAGED_AUTH_FILE = "MZ_RELAY_MANAGED_AUTH_FILE"
ORCHESTRATOR_AUTH_FILE = "MZ_RELAY_ORCHESTRATOR_AUTH_FILE"
PLANNER_TOOLS = frozenset(
    {
        "board_planner_notices",
        "board_planner_ack",
        "board_planner_edit",
        "board_planner_handoff",
        "board_planner_review",
    }
)
CODEX_RECONNECT_FILE = "MZ_RELAY_CODEX_RECONNECT_FILE"
MAX_PROOF = 4096


@dataclass(frozen=True)
class AttemptAuth:
    attempt: AttemptRef
    credential: str = field(repr=False)


def _credential(value: object) -> str:
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= MAX_PROOF
        or any(c.isspace() or c == "\0" for c in value)
    ):
        raise AuthError("invalid relay credential")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise AuthError("invalid relay credential") from None
    return value


def validate_attempt_auth(raw: bytes) -> AttemptAuth:
    """Validate the keeper's JSON handoff (worker_id, attempt_id, credential)."""
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {"worker_id", "attempt_id", "credential"}:
            raise ValueError("invalid attempt fields")
        attempt = AttemptRef(data["worker_id"], data["attempt_id"])
        if not attempt.worker_id.startswith(MANAGED_PREFIX):
            raise ValueError("invalid managed worker ID")
    except (ValueError, RecursionError):
        raise AuthError("invalid relay attempt capability") from None
    return AttemptAuth(attempt, _credential(data["credential"]))


def _capability_file(path: Path, limit: int) -> bytes:
    if not path.is_absolute():
        raise AuthError("relay capability file path must be absolute")
    try:
        raw = _read_private(path, "relay capability file", limit)
    except (ManagedConfigError, ValueError):
        raise AuthError("cannot read relay capability file securely") from None
    if raw is None:
        raise AuthError("relay capability file is missing")
    return raw


def read_attempt_auth(path: Path) -> AttemptAuth:
    return validate_attempt_auth(_capability_file(path, MAX_PROOF * 6 + 512))


def read_orchestrator_proof(path: Path) -> str:
    raw = _capability_file(path, MAX_PROOF)
    try:
        return _credential(raw.decode("utf-8").removesuffix("\n"))
    except UnicodeError:
        raise AuthError("invalid relay orchestrator capability") from None


def read_codex_reconnect_proof(path: Path) -> str:
    raw = _capability_file(path, MAX_PROOF)
    try:
        return _credential(raw.decode("utf-8").removesuffix("\n"))
    except UnicodeError:
        raise AuthError("invalid Codex reconnect capability") from None


def configured_name(env: Mapping[str, str]) -> str | None:
    """The first configured roster name; empty or an unsubstituted `${...}` counts as unset."""
    for variable in NAME_VARIABLES:
        name = env.get(variable, "").strip()
        if name and not (name.startswith("${") and name.endswith("}")):
            return name
    return None


@dataclass(frozen=True)
class RegisterArgs:
    name: str | None
    harness: Harness
    cwd: Path
    pid: int
    client: str
    config_dir: Path | None = None
    delivery: Mapping[str, object] | None = None
    managed_attempt: str | None = None
    managed_credential: str | None = field(default=None, repr=False)
    native_id: str | None = None
    reconnect_credential: str | None = field(default=None, repr=False)
    orchestrator_auth: Path | None = None

    def __post_init__(self) -> None:
        if self.name is not None and not self.name:
            raise ValueError("name must be None or a non-empty string")
        if not self.cwd.is_absolute():
            raise ValueError(f"cwd must be absolute, got {self.cwd}")
        if self.pid <= 0:
            raise ValueError(f"pid must be positive, got {self.pid}")
        if self.client not in CLIENT_KINDS:
            raise ValueError(
                f"client must be one of {', '.join(sorted(CLIENT_KINDS))}, got {self.client!r}"
            )
        if self.config_dir is not None and not self.config_dir.is_absolute():
            raise ValueError(f"config_dir must be absolute, got {self.config_dir}")
        if self.managed_attempt is not None or self.managed_credential is not None:
            if not (self.name or "").startswith(MANAGED_PREFIX) or not valid_id(
                self.managed_attempt
            ):
                raise AuthError("invalid managed registration identity")
            _credential(self.managed_credential)
        if self.reconnect_credential is not None:
            if (
                self.harness is not Harness.CODEX
                or self.client != "mcp"
                or self.managed_attempt is not None
                or (self.name or "").startswith(MANAGED_PREFIX)
                or not self.native_id
                or any(char.isspace() or char == "\0" for char in self.native_id)
            ):
                raise AuthError("Codex reconnect requires a valid CODEX_THREAD_ID")
            _credential(self.reconnect_credential)

    def with_managed_auth(self, env: Mapping[str, str]) -> RegisterArgs:
        if MANAGED_AUTH_FILE not in env:
            return self
        auth = read_attempt_auth(Path(env[MANAGED_AUTH_FILE]))
        if self.name is not None and self.name != auth.attempt.worker_id:
            raise AuthError("relay name does not match attempt capability")
        return replace(
            self,
            name=auth.attempt.worker_id,
            managed_attempt=auth.attempt.attempt_id,
            managed_credential=auth.credential,
        )

    def to_wire(self) -> dict[str, object]:
        wire: dict[str, object] = {
            "name": self.name,
            "harness": self.harness.value,
            "cwd": str(self.cwd),
            "pid": self.pid,
        }
        if self.config_dir is not None:
            wire["config_dir"] = str(self.config_dir)
        if self.delivery is not None:
            wire["delivery"] = dict(self.delivery)
        if self.managed_attempt is not None:
            wire["managed_attempt"] = self.managed_attempt
            wire["managed_credential"] = self.managed_credential
        if self.native_id is not None:
            wire["native_id"] = self.native_id
        if self.reconnect_credential is not None:
            wire["reconnect_credential"] = self.reconnect_credential
        if (
            self.orchestrator_auth is not None
            and self.client in {"mcp", "hook"}
            and self.managed_attempt is None
        ):
            try:
                wire["orchestrator_credential"] = read_orchestrator_proof(self.orchestrator_auth)
            except AuthError:
                # An unavailable optional proof must not prevent ordinary registration.
                log.debug("named capability unavailable for registration")
        return wire


@dataclass(frozen=True)
class Registered:
    token: str = field(repr=False)
    agent: dict[str, object]
    delivery_mode: str | None
    brief: str
    # The agent's extension tools; relayd sends the field only when extensions are enabled.
    ext_tools: tuple[dict[str, object], ...] = ()

    @classmethod
    def register(cls, relay: RelayClient, args: RegisterArgs) -> Registered:
        try:
            result = relay.call("register", args.to_wire())
            attempt = args.managed_attempt
            if attempt is not None and result.get("managed_attempt") != attempt:
                raise AuthError("relay did not authenticate the managed attempt")
            return cls.from_result(result)
        except DaemonUnavailable:
            if args.reconnect_credential is not None:
                raise DaemonUnavailable("Codex reconnect registration unavailable") from None
            raise
        except RelayError:
            if args.reconnect_credential is not None:
                raise AuthError("Codex reconnect registration was refused") from None
            if args.managed_attempt is not None:
                raise AuthError("managed registration was refused") from None
            raise

    @classmethod
    def from_result(cls, result: Mapping[str, object]) -> Registered:
        token = result.get("token")
        agent = result.get("agent")
        mode = result.get("delivery_mode")
        brief = result.get("brief")
        if not isinstance(token, str) or not token:
            raise ProtocolError("invalid_request", "register result has no token")
        if not isinstance(agent, dict):
            raise ProtocolError("invalid_request", f"register result agent is {type(agent)}")
        if mode is not None and not isinstance(mode, str):
            raise ProtocolError("invalid_request", f"register result delivery_mode is {mode!r}")
        if not isinstance(brief, str):
            raise ProtocolError("invalid_request", f"register result brief is {type(brief)}")
        tools = result.get("ext_tools", [])
        if not isinstance(tools, list) or not all(isinstance(t, dict) for t in tools):
            raise ProtocolError("invalid_request", "register result ext_tools is not a tool list")
        return cls(
            token=token, agent=dict(agent), delivery_mode=mode, brief=brief, ext_tools=tuple(tools)
        )


class PresenceSession:
    def __init__(
        self,
        launcher: DaemonLauncher,
        args: RegisterArgs,
        *,
        clock: Clock,
        backoff_s: Sequence[float] = DEFAULT_BACKOFF_S,
        owned_calls: bool = False,
    ) -> None:
        if not backoff_s:
            raise ValueError("backoff_s must hold at least one delay")
        if any(delay < 0 for delay in backoff_s):
            raise ValueError(f"backoff_s delays must not be negative, got {list(backoff_s)}")
        self._launcher = launcher
        self._args = args
        self._clock = clock
        self._backoff_s = tuple(backoff_s)
        self._owned_calls = owned_calls
        self._wait_s = 0.0
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._relay: RelayClient | None = None
        self._registered: Registered | None = None
        self._monitor: threading.Thread | None = None

    def start(self, *, wait_s: float = 3.0) -> Registered:
        """Registers over a connection of its own, then watches it for a drop."""
        if wait_s <= 0:
            raise ValueError(f"wait_s must be positive, got {wait_s}")
        if self._closed.is_set():
            raise ValueError("presence session is closed")
        if self._wait_s:
            raise ValueError("presence session already started")
        self._wait_s = wait_s
        relay, registered = self._register()
        with self._lock:
            self._relay, self._registered = relay, registered
        if self._owned_calls:
            # The blocking call reader owns all replies on an active tool socket.
            return registered
        self._monitor = threading.Thread(
            target=self._watch, name=f"mz-relay-presence-{self._args.pid}", daemon=True
        )
        self._monitor.start()
        return registered

    def call_registered(self, op: str, args: Mapping[str, object]) -> dict[str, object]:
        """Call on the registered socket from its sole reader, reconnecting on demand."""
        if not self._owned_calls or not self._wait_s or self._closed.is_set():
            raise ValueError("presence session has no owned call socket")
        relay = self._relay
        if relay is None:
            relay, self._registered = self._register()
            self._relay = relay
        try:
            return relay.call(op, {**args, "token": self.current().token})
        except (DaemonUnavailable, ProtocolError):
            relay.close()
            self._relay, self._registered = None, None
            raise

    def current(self) -> Registered:
        """The latest registration; it changes after each re-registration."""
        with self._lock:
            registered = self._registered
        if registered is None:
            raise DaemonUnavailable("this session has not registered with relayd yet")
        return registered

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            relay, self._relay = self._relay, None
        if relay is not None:
            relay.close()
        monitor = self._monitor
        if monitor is not None and monitor is not threading.current_thread():
            # A reconnect in flight may block in launcher.connect for up to wait_s.
            monitor.join(self._wait_s + 1.0)

    def _register(self) -> tuple[RelayClient, Registered]:
        relay = self._launcher.connect(client=self._args.client, wait_s=self._wait_s)
        try:
            registered = Registered.register(relay, self._args)
        except BaseException:
            relay.close()
            raise
        log.info(
            "registered as %s (delivery %s)", registered.agent.get("name"), registered.delivery_mode
        )
        return relay, registered

    def _watch(self) -> None:
        while True:
            with self._lock:
                relay = self._relay
            if relay is None:
                return
            relay.recv_eof()
            if self._closed.is_set():
                return
            log.info("presence connection dropped; re-registering")
            if not self._reconnect():
                return

    def _reconnect(self) -> bool:
        attempt = 0
        while not self._closed.is_set():
            # The last backoff value repeats for every later attempt.
            delay = self._backoff_s[min(attempt, len(self._backoff_s) - 1)]
            if not self._sleep(delay):
                return False
            attempt += 1
            try:
                relay, registered = self._register()
            except RelayError as exc:
                log.warning("re-registration attempt %d failed: %s", attempt, exc)
                continue
            with self._lock:
                if self._closed.is_set():
                    relay.close()
                    return False
                self._relay, self._registered = relay, registered
            log.info("re-registered after %d attempt(s)", attempt)
            return True
        return False

    def _sleep(self, delay: float) -> bool:
        """Sleeps delay seconds on the clock; False when close() came first."""
        deadline = self._clock.now() + delay
        while not self._closed.is_set():
            remaining = deadline - self._clock.now()
            if remaining <= 0:
                return True
            self._clock.sleep(min(SLEEP_SLICE_S, remaining))
        return False
