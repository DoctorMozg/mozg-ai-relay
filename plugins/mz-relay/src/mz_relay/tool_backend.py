"""The MCP tools backed by relayd, the retry after a failed registration, and `mz-relay mcp`."""

from __future__ import annotations

import io
import json
import logging
import os
import signal
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import FrameType
from typing import TextIO

from mz_relay import __version__, ids
from mz_relay.adapters.claude_registry import (
    NotInClaudeSession,
    claude_config_dir,
    discover_own_session,
)
from mz_relay.clock import SystemClock
from mz_relay.errors import (
    AuthError,
    DaemonUnavailable,
    EnvelopeError,
    ProtocolError,
    RelayError,
    RelayUnavailable,
)
from mz_relay.human_decisions import WORKFLOW_OPS
from mz_relay.launcher import DaemonLauncher
from mz_relay.managed.contracts import ControlAction
from mz_relay.managed.crew_preview import CREW_TOOLS
from mz_relay.managed.project_plan import PLAN_TOOLS
from mz_relay.mcp_server import INBOX_LIMIT_MAX, INBOX_LIMIT_MIN, McpServer, SendArgs, WorkOp
from mz_relay.paths import Paths, user_home
from mz_relay.presence import (
    CODEX_RECONNECT_FILE,
    MANAGED_AUTH_FILE,
    ORCHESTRATOR_AUTH_FILE,
    PLANNER_TOOLS,
    PresenceSession,
    RegisterArgs,
    configured_name,
    read_codex_reconnect_proof,
    read_orchestrator_proof,
)
from mz_relay.roster import MANAGED_PREFIX, Harness

log = logging.getLogger(__name__)

MCP_HARNESSES = (Harness.CLAUDE, Harness.CODEX, Harness.OPENCODE, Harness.PI, Harness.AGY)
LOG_FORMAT = "%(asctime)s mz-relay-mcp[%(process)d] %(levelname)s %(name)s: %(message)s"
CONTROL_TOOLS = {
    f"project_{action.value}": action
    for action in (
        ControlAction.CREATE,
        ControlAction.TEAM_SAVE,
        ControlAction.START,
        ControlAction.POOL_SCALE,
        ControlAction.STATUS,
        ControlAction.DISPATCH,
        ControlAction.SAVE,
        ControlAction.EXPORT,
    )
}


CONTROL_ERROR_CODES = frozenset(
    {
        "bad_token",
        "conflict",
        "daemon_unavailable",
        "invalid_args",
        "invalid_request",
        "managed_config_invalid",
        "not_allowed",
        "not_found",
    }
)


class RelayToolBackend:
    """Serve tools with the presence token, keeping managed traffic on its registered socket."""

    def __init__(
        self,
        presence: PresenceSession,
        launcher: DaemonLauncher,
        *,
        new_id: Callable[[], str] = ids.new_id,
        managed: bool = False,
        orchestrator_auth: Path | None = None,
    ) -> None:
        self._presence = presence
        self._launcher = launcher
        self._new_id = new_id
        self._discovery = presence.current() if managed else None
        self._orchestrator_auth = orchestrator_auth
        self._listed = False

    def instructions(self) -> str:
        return self._presence.current().brief

    def close(self) -> None:
        self._presence.close()

    def send(self, args: SendArgs) -> str:
        # Drawn once, so a retry after a lost connection dedupes instead of sending twice.
        wire: dict[str, object] = {
            "id": self._new_id(),
            "to": args.to,
            "kind": args.kind.value,
            "body": args.body,
        }
        if args.context_id is not None:
            wire["context_id"] = args.context_id
        if args.in_reply_to is not None:
            wire["in_reply_to"] = args.in_reply_to
        if self._orchestrator_auth is not None and self._discovery is None:
            try:
                wire["orchestrator_credential"] = read_orchestrator_proof(self._orchestrator_auth)
            except RelayError as exc:
                # Unrestricted sends still work while a capability is missing or unavailable.
                log.debug("peer send capability unavailable: %s", exc.code)
        return self._call("send", wire)

    def inbox(self, limit: int) -> str:
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise EnvelopeError(f"inbox limit must be an integer, got {limit!r}")
        if not INBOX_LIMIT_MIN <= limit <= INBOX_LIMIT_MAX:
            raise EnvelopeError(
                f"inbox limit must be {INBOX_LIMIT_MIN}..{INBOX_LIMIT_MAX}, got {limit}"
            )
        return self._call("inbox", {"limit": limit})

    def ack(self, msg_id: str, *, finished: bool = False) -> str:
        if not isinstance(msg_id, str) or not msg_id:
            raise EnvelopeError(f"ack needs a message id, got {msg_id!r}")
        wire: dict[str, object] = {"id": msg_id}
        if finished:
            wire["finished"] = True
        return self._call("ack", wire)

    def peers(self, after: str | None = None) -> str:
        text = self._call("peers", {} if after is None else {"after": after})
        if self._listed and self._discovery is self._presence.current():
            # A retried peers call may have succeeded on a new socket with no client discovery.
            result = self._presence.call_registered("mcp_ready", {})
            if result.get("ready") is not True:
                raise ProtocolError("invalid_request", "relayd did not confirm MCP readiness")
            self._listed = False
        return text

    def tools_listed(self) -> None:
        self._listed = self._discovery is not None

    def work(self, op: WorkOp, arguments: Mapping[str, object]) -> str:
        return json.dumps(self._result(op, arguments), ensure_ascii=False)

    def extension_tools(self) -> list[dict[str, object]]:
        return list(self._presence.current().ext_tools)

    def managed_tools(self) -> list[dict[str, object]]:
        auth = self._orchestrator_auth
        if auth is None or self._discovery is not None:
            return []
        try:
            registered = self.extension_tools()
        except DaemonUnavailable:
            # The registered call below can reconnect an owned socket.
            registered = []
        # Older daemons may send a fixed catalog on registration.
        if any(
            isinstance(name := entry.get("name"), str) and name in CONTROL_TOOLS
            for entry in registered
        ):
            return []
        try:
            proof = read_orchestrator_proof(auth)
            result = self._result("managed_discover", {"orchestrator_credential": proof})
        except RelayError as exc:
            log.debug("managed discovery unavailable: %s", exc.code)
            return []
        tools = result.get("tools")
        if not isinstance(tools, list):
            return []
        return [
            dict(entry)
            for entry in tools
            if isinstance(entry, dict)
            and isinstance(entry.get("name"), str)
            and (
                entry["name"] in CONTROL_TOOLS
                or entry["name"] in WORKFLOW_OPS
                or entry["name"] in CREW_TOOLS | PLAN_TOOLS
            )
        ]

    def ext_call(self, name: str, arguments: Mapping[str, object]) -> str:
        if (action := CONTROL_TOOLS.get(name)) is not None:
            return self.managed_control(action, arguments)
        if name in WORKFLOW_OPS:
            return self._workflow_call(name, arguments)
        if name in CREW_TOOLS | PLAN_TOOLS:
            return self._workflow_call("crew_templates", {"tool": name, "args": dict(arguments)})
        wire: dict[str, object] = {"tool": name, "args": dict(arguments)}
        if (
            name in PLANNER_TOOLS
            and self._orchestrator_auth is not None
            and self._discovery is None
        ):
            wire["orchestrator_credential"] = read_orchestrator_proof(self._orchestrator_auth)
        return self._call("ext_call", wire)

    def managed_control(self, action: ControlAction, arguments: Mapping[str, object]) -> str:
        return self._workflow_call(
            "managed_control", {"action": action.value, "args": dict(arguments)}
        )

    def _workflow_call(self, op: str, arguments: Mapping[str, object]) -> str:
        if self._orchestrator_auth is None or self._discovery is not None:
            raise AuthError("managed control requires a static orchestrator capability")
        proof = read_orchestrator_proof(self._orchestrator_auth)
        try:
            result = self._result(op, {**arguments, "orchestrator_credential": proof})
        except RelayError as exc:
            code = exc.code if exc.code in CONTROL_ERROR_CODES else "internal_error"
            if op == "crew_templates" and code in {
                "invalid_args",
                "conflict",
                "not_found",
                "not_allowed",
            }:
                raise RelayError(code, exc.message) from None
            raise RelayError(code, "managed control request failed") from None
        return json.dumps(result, ensure_ascii=False)

    def _call(self, op: str, args: Mapping[str, object]) -> str:
        text = self._result(op, args).get("text")
        if not isinstance(text, str):
            raise ProtocolError("invalid_request", f"relayd's {op} result has no text")
        return text

    def _result(self, op: str, args: Mapping[str, object]) -> dict[str, object]:
        try:
            return self._attempt(op, args)
        except DaemonUnavailable as exc:
            if op == "work_report":
                log.warning("work report reply unavailable")
                raise DaemonUnavailable(
                    "work report outcome is unknown; check with work_get"
                ) from None
            if op == "ext_call" and self._discovery is not None:
                log.warning("managed extension reply unavailable; operation was not replayed")
                raise DaemonUnavailable(
                    "managed extension outcome is unknown; check current state"
                ) from None
            log.info("relayd unavailable during %s (%s); retrying once", op, exc.message)
        try:
            return self._attempt(op, args)
        except DaemonUnavailable as exc:
            log.warning("relayd still unavailable during %s: %s", op, exc.message)
            raise

    def _attempt(self, op: str, args: Mapping[str, object]) -> dict[str, object]:
        if self._discovery is not None or self._orchestrator_auth is not None:
            return self._presence.call_registered(op, args)
        relay = self._launcher.connect(client="mcp")
        try:
            return relay.call(op, {**args, "token": self._presence.current().token})
        finally:
            relay.close()


def _unavailable(error: RelayError) -> RelayUnavailable:
    return RelayUnavailable(error.code, f"mz-relay is unavailable: {error.code}: {error.message}")


class LateRegistrationBackend:
    """Serves the tools after a failed registration and registers again on each tool call.
    Harnesses keep an MCP server running for long (Codex: a shared daemon), so a fix must land."""

    def __init__(self, error: RelayError, register: Callable[[], RelayToolBackend]) -> None:
        if not isinstance(error, RelayError):
            raise TypeError(f"error must be a RelayError, got {type(error).__name__}")
        self._error = error
        self._register = register
        self._backend: RelayToolBackend | None = None

    def instructions(self) -> str:
        return f"{_unavailable(self._error).message}. Each tool call tries to register again."

    def close(self) -> None:
        if self._backend is not None:
            self._backend.close()

    def send(self, args: SendArgs) -> str:
        return self._call(lambda backend: backend.send(args))

    def inbox(self, limit: int) -> str:
        return self._call(lambda backend: backend.inbox(limit))

    def ack(self, msg_id: str, *, finished: bool = False) -> str:
        return self._call(lambda backend: backend.ack(msg_id, finished=finished))

    def peers(self, after: str | None = None) -> str:
        return self._call(lambda backend: backend.peers(after))

    def work(self, op: WorkOp, arguments: Mapping[str, object]) -> str:
        return self._ensure_registered().work(op, arguments)

    def extension_tools(self) -> list[dict[str, object]]:
        # Unregistered at initialize means no extension tools this session; the list is fixed then.
        return [] if self._backend is None else self._backend.extension_tools()

    def managed_tools(self) -> list[dict[str, object]]:
        try:
            backend = self._ensure_registered()
        except RelayUnavailable:
            return []
        return backend.managed_tools()

    def ext_call(self, name: str, arguments: Mapping[str, object]) -> str:
        return self._call(lambda backend: backend.ext_call(name, arguments))

    def _ensure_registered(self) -> RelayToolBackend:
        if self._backend is not None:
            return self._backend
        try:
            backend = self._register()
        except RelayError as exc:
            log.info("registration still fails: %s: %s", exc.code, exc.message)
            self._error = exc
            raise _unavailable(exc) from exc
        log.info("registered after initial failure")
        self._backend = backend
        return backend

    def _call(self, tool: Callable[[RelayToolBackend], str]) -> str:
        if self._backend is not None:
            return tool(self._backend)
        backend = self._ensure_registered()
        # The agent got the unavailable text at initialize, so its first answer carries the brief.
        return f"{backend.instructions()}\n\n{tool(backend)}"


class _Terminated(BaseException):
    """Raised by the SIGTERM handler to unwind the blocking stdin read."""


def _on_sigterm(signum: int, frame: FrameType | None) -> None:
    raise _Terminated


def run_mcp(harness: Harness, env: Mapping[str, str]) -> int:
    """Registers this session with relayd and serves the MCP tools on stdin/stdout."""
    if harness not in MCP_HARNESSES:
        allowed = ", ".join(h.value for h in MCP_HARNESSES)
        raise ValueError(f"mcp serves {allowed}, not {harness}")
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, stream=sys.stderr)
    previous = signal.signal(signal.SIGTERM, _on_sigterm)
    managed = MANAGED_AUTH_FILE in env or (configured_name(env) or "").startswith(MANAGED_PREFIX)
    orchestrator_auth = Path(env[ORCHESTRATOR_AUTH_FILE]) if ORCHESTRATOR_AUTH_FILE in env else None
    backend: RelayToolBackend | LateRegistrationBackend | None = None
    managed_args: RegisterArgs | None = None

    def register() -> RelayToolBackend:
        nonlocal managed_args
        launcher = _launcher(env)
        args = managed_args or _register_args(harness, env)
        if managed:
            if args.managed_attempt is None:
                raise AuthError("managed registration requires an attempt capability")
            # Pin this child to the attempt it first read, even across daemon restarts.
            managed_args = args
        presence = PresenceSession(
            launcher,
            args,
            clock=SystemClock(),
            owned_calls=managed or orchestrator_auth is not None,
        )
        presence.start()
        return RelayToolBackend(
            presence, launcher, managed=managed, orchestrator_auth=orchestrator_auth
        )

    def discover() -> RelayToolBackend:
        nonlocal backend
        if backend is not None:
            backend.close()
        backend = None
        registered = register()
        backend = registered
        return registered

    def tools_listed() -> None:
        if isinstance(backend, RelayToolBackend):
            backend.tools_listed()

    def discover_tools() -> list[dict[str, object]]:
        return backend.managed_tools() if backend is not None else []

    try:
        if managed:
            server = McpServer(
                None, version=__version__, discover=discover, on_tools_list=tools_listed
            )
        else:
            try:
                backend = register()
            except RelayError as exc:
                log.warning("serving without relayd: %s: %s", exc.code, exc.message)
                backend = LateRegistrationBackend(exc, register)
            server = McpServer(
                backend,
                version=__version__,
                discover_tools=discover_tools if orchestrator_auth is not None else None,
            )
        return server.serve(_utf8(sys.stdin), _utf8(sys.stdout))
    except _Terminated:
        log.info("SIGTERM; MCP server stops")
        return 0
    finally:
        signal.signal(signal.SIGTERM, previous)
        if backend is not None:
            backend.close()


def _launcher(env: Mapping[str, str]) -> DaemonLauncher:
    paths = Paths.from_env(env, uid=os.getuid(), pw_home=user_home())
    return DaemonLauncher(paths, clock=SystemClock(), env=env)


def _register_args(harness: Harness, env: Mapping[str, str]) -> RegisterArgs:
    name = configured_name(env)
    log.info("registering %s session as %s", harness, name or "<resolved from cwd>")
    config_dir: Path | None = None
    delivery: dict[str, object] | None = None
    if harness is Harness.CLAUDE and MANAGED_AUTH_FILE not in env:
        config_dir, delivery = _claude_binding(env)
    native_id: str | None = None
    reconnect_credential: str | None = None
    if (
        harness is Harness.CODEX
        and CODEX_RECONNECT_FILE in env
        and MANAGED_AUTH_FILE not in env
        and not (name or "").startswith(MANAGED_PREFIX)
    ):
        native_id = env.get("CODEX_THREAD_ID")
        reconnect_credential = read_codex_reconnect_proof(Path(env[CODEX_RECONNECT_FILE]))
    return RegisterArgs(
        name=name,
        harness=harness,
        cwd=Path.cwd(),
        pid=os.getpid(),
        client="mcp",
        config_dir=config_dir,
        delivery=delivery,
        native_id=native_id,
        reconnect_credential=reconnect_credential,
        orchestrator_auth=Path(env[ORCHESTRATOR_AUTH_FILE])
        if ORCHESTRATOR_AUTH_FILE in env
        else None,
    ).with_managed_auth(env)


def _claude_binding(env: Mapping[str, str]) -> tuple[Path, dict[str, object] | None]:
    """The session's native inbox binding; without a messaging socket the waiter delivers."""
    try:
        # Claude Code is this MCP child's parent; CLAUDE_PID may leak in from an outer session.
        own = discover_own_session(env, ppid=os.getppid())
    except NotInClaudeSession as exc:
        log.warning("registering tools only, with no native inbox: %s", exc.message)
        return claude_config_dir(env), None
    delivery: dict[str, object] = {
        "messaging_socket": str(own.messaging_socket),
        "pid": own.pid,
        "config_dir": str(own.config_dir),
        "session_id": own.session_id,
    }
    log.info("native inbox binding for Claude pid %d", own.pid)
    return own.config_dir, delivery


def _utf8(stream: TextIO) -> TextIO:
    # Replies carry non-ASCII text, so a C-locale default encoding would fail on write.
    if isinstance(stream, io.TextIOWrapper):
        stream.reconfigure(encoding="utf-8")
    return stream
