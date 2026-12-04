"""Keeper-owned Pi RPC and Pi's built-in stdio MCP client."""

from __future__ import annotations

import json
import logging
import os
import re
import select
import subprocess
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from mz_relay.launcher import PLUGIN_DIR, daemon_env, relay_command
from mz_relay.managed.config import HarnessProfile, ProfileScope
from mz_relay.managed.contracts import SkillMode
from mz_relay.managed.driver import (
    OBSERVATION_LIMIT,
    DeliveryAcceptance,
    DeliveryRequest,
    DriverCapabilities,
    DriverEvent,
    DriverInspection,
    LaunchRequest,
    NativeSession,
    ProbeRequest,
    TurnActivity,
    safe_identifier,
    wire_object,
    wire_text,
)
from mz_relay.paths import user_home
from mz_relay.presence import ORCHESTRATOR_AUTH_FILE, read_attempt_auth
from mz_relay.roster import Harness, ToolMode

log = logging.getLogger(__name__)

_PEERS = "mcp__relay__peers"
_BOOTSTRAP = f"Call `{_PEERS}` now with empty arguments to check relay connectivity, then stop."
_RPC_TIMEOUT = 10.0
_ACTIVITY_TIMEOUT = 0.25
_MAX_FRAME = 16 * 1024 * 1024
_TOOL_EVENTS = frozenset({"tool_execution_start", "tool_execution_end"})


def _launch_args(request: LaunchRequest, capability: Path) -> tuple[list[str], dict[str, str]]:
    auth = read_attempt_auth(capability)
    if auth.attempt != request.attempt:
        raise ValueError("Pi capability belongs to another attempt")
    agent_dir = Path(tempfile.mkdtemp(prefix="pi-", dir=capability.parent))
    relay_env = daemon_env(os.environ, user_home())
    relay_env.update(request.auth_environment())
    relay_env["MZ_RELAY_NAME"] = request.attempt.worker_id
    command, *arguments = relay_command("mcp", "--harness", "pi")
    config = {
        "mcpServers": {
            "relay": {"command": command, "args": arguments, "env": relay_env, "exposure": "direct"}
        }
    }
    (agent_dir / "mcp.json").write_text(json.dumps(config), encoding="utf-8")
    env = {
        **{key: os.environ[key] for key in request.profile.environment if key in os.environ},
        **relay_env,
        "HOME": str(agent_dir),
        "MZ_RELAY_PI_PROBE_PROMPT": _BOOTSTRAP,
        "PI_OFFLINE": "1",
    }
    env.pop(ORCHESTRATOR_AUTH_FILE, None)
    env.pop("CLAUDE_PLUGIN_OPTION_RELAY_NAME", None)
    env.pop("PI_CODING_AGENT_SESSION_DIR", None)
    args = [
        str(request.profile.executable),
        "--agent-dir",
        str(agent_dir),
        "--session-dir",
        str(agent_dir / "sessions"),
        "--mode",
        "rpc",
        "--provider",
        request.profile.account,
        "--model",
        request.profile.model,
        "--name",
        request.attempt.worker_id,
        "--no-approve",
        "--no-extensions",
        "--no-skills",
        "--no-context-files",
        "--no-prompt-templates",
        "--no-themes",
        "--extension",
        "builtin:mcp",
        "--extension",
        str(PLUGIN_DIR / "adapters" / "pi" / "mz_relay.ts"),
    ]
    sections = [guide.content for guide in request.resources.guides]
    for skill in request.resources.skills:
        if skill.mode is SkillMode.PRELOAD:
            sections.append(skill.content)
        else:
            args.extend(("--skill", str(skill.path)))
    if sections:
        prompt = agent_dir / "guidance.md"
        prompt.write_text("\n\n".join(sections), encoding="utf-8")
        args.extend(("--append-system-prompt", str(prompt)))
    return args, env


class _PiRpc:
    """Continuously drain Pi output while the keeper submits bounded commands."""

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self.process = process
        self.changed = threading.Condition()
        self.closed = False
        self.pending: str | None = None
        self.response: dict[str, object] | None = None
        self.events: deque[DriverEvent] = deque(maxlen=OBSERVATION_LIMIT)
        self.watching_probe = False
        self.probe_called = False
        self.probe_result: bool | None = None
        assert process.stdin is not None
        os.set_blocking(process.stdin.fileno(), False)
        threading.Thread(target=self._read, daemon=True, name="pi-rpc").start()

    def _read(self) -> None:
        stream = self.process.stdout
        assert stream is not None
        try:
            while line := stream.readline(_MAX_FRAME + 1):
                if len(line) > _MAX_FRAME or not line.endswith(b"\n"):
                    log.warning("Pi RPC exceeded its frame limit")
                    return
                frame = wire_object(json.loads(line))
                kind = frame.get("type")
                with self.changed:
                    if kind == "response" and frame.get("id") == self.pending:
                        self.response = frame
                    elif isinstance(kind, str) and kind in _TOOL_EVENTS:
                        tool = frame.get("toolName")
                        if isinstance(tool, str) and safe_identifier(tool, 80):
                            self.events.append(DriverEvent(kind, tool))
                        if self.watching_probe and kind == "tool_execution_end" and tool == _PEERS:
                            self.probe_called |= frame.get("isError") is False
                    elif kind == "agent_settled" and self.watching_probe:
                        self.probe_result = self.probe_called and frame.get("aborted") is not True
                        self.watching_probe = False
                    self.changed.notify_all()
        except (OSError, ValueError, RecursionError):
            log.warning("Pi RPC channel failed")
        finally:
            stream.close()
            with self.changed:
                self.closed = True
                self.changed.notify_all()

    def command(self, kind: str, deadline: float, **fields: object) -> dict[str, object]:
        stdin = self.process.stdin
        assert stdin is not None
        rid = uuid4().hex
        payload = memoryview(
            (json.dumps({"id": rid, "type": kind, **fields}) + "\n").encode("utf-8")
        )
        with self.changed:
            if self.closed:
                raise ConnectionError("Pi RPC closed")
            # Stop can run while the keeper's probe thread is waiting. Pin the write FD
            # so closing stdin there cannot redirect any pending write to a recycled FD.
            fd = os.dup(stdin.fileno())
            self.pending = rid
            self.response = None
        frame_size = len(payload)
        try:
            while payload:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                    if len(payload) < frame_size:
                        # A truncated JSONL frame makes it unsafe to reuse the write channel.
                        with self.changed:
                            self.closed = True
                            stdin.close()
                    raise TimeoutError("timed out writing to Pi RPC")
                try:
                    payload = payload[os.write(fd, payload) :]
                except BlockingIOError:
                    continue
            with self.changed:
                while self.response is None and not self.closed:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("timed out waiting for Pi RPC")
                    self.changed.wait(remaining)
                if self.response is None:
                    raise ConnectionError("Pi RPC closed")
                if self.response.get("command") != kind:
                    raise ConnectionError("Pi RPC response has the wrong command")
                return self.response
        finally:
            os.close(fd)
            with self.changed:
                self.pending = None
                self.response = None

    def begin_probe(self) -> None:
        with self.changed:
            self.probe_result = None
            self.probe_called = False
            self.watching_probe = True

    def wait_for_probe(self, deadline: float) -> bool:
        with self.changed:
            while self.probe_result is None and not self.closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Pi relay probe did not settle")
                self.changed.wait(remaining)
            return self.probe_result is True

    def finish_probe(self) -> None:
        with self.changed:
            self.watching_probe = False

    def shutdown(self) -> None:
        process = self.process
        with self.changed:
            self.closed = True
            if process.stdin is not None:
                process.stdin.close()
            self.changed.notify_all()
        for signal in (None, process.terminate, process.kill):
            if signal is not None:
                with suppress(ProcessLookupError):
                    signal()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                continue
            return
        raise TimeoutError("Pi did not stop")


def _state(reply: Mapping[str, object]) -> dict[str, object]:
    if reply.get("success") is not True:
        raise ConnectionError("Pi rejected the state query")
    return wire_object(reply.get("data"))


class PiDriver:
    """Use one isolated native Pi session per managed attempt."""

    def __init__(self) -> None:
        self._rpc: _PiRpc | None = None
        self._session: NativeSession | None = None
        self._initial_prompt = ""
        self._operations = threading.Lock()
        self._generation = 0

    def validate(self, profile: HarnessProfile) -> DriverCapabilities:
        if profile.harness is not Harness.PI:
            raise ValueError("Pi requires a Pi profile")
        if profile.scope is ProfileScope.READ_ONLY or profile.tools is ToolMode.READ_ONLY:
            raise ValueError("Pi cannot enforce the read-only profile")
        if not (
            profile.executable.is_absolute()
            and profile.executable.is_file()
            and os.access(profile.executable, os.X_OK)
        ):
            raise ValueError("Pi executable is unavailable")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", profile.account) or not safe_identifier(
            profile.model, 256
        ):
            raise ValueError("Pi profile requires a provider ID and exact model ID")
        return DriverCapabilities(
            native_preload=True,
            delivery=True,
            inspection=True,
            readiness_probe=True,
            turn_activity=True,
        )

    def start(self, request: LaunchRequest) -> NativeSession:
        self.validate(request.profile)
        if request.auth_file is None:
            raise ValueError("Pi requires an attempt capability")
        if self._rpc is not None:
            raise ValueError("Pi was already started")
        args, env = _launch_args(request, request.auth_file)
        request.check_executable()
        process = subprocess.Popen(
            args,
            cwd=request.workspace.path,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._rpc = rpc = _PiRpc(process)
        try:
            state = _state(rpc.command("get_state", time.monotonic() + _RPC_TIMEOUT))
            model = wire_object(state.get("model"))
            if (
                model.get("provider") != request.profile.account
                or model.get("id") != request.profile.model
            ):
                raise ValueError("Pi did not select the requested provider and model")
            self._session = NativeSession(wire_text(state.get("sessionId")), process.pid)
        except (OSError, ValueError, TimeoutError):
            rpc.shutdown()
            raise
        self._initial_prompt = request.initial_prompt
        log.info("Pi RPC started for managed attempt %s", request.attempt.attempt_id)
        return self._session

    def attach(self, reference: NativeSession) -> bool:
        rpc = self._rpc
        return (
            reference == self._session
            and rpc is not None
            and not rpc.closed
            and rpc.process.poll() is None
        )

    def inspect(self, reference: NativeSession) -> DriverInspection:
        rpc = self._rpc
        if reference != self._session or rpc is None:
            return DriverInspection(False)
        activity = None
        if self._operations.acquire(blocking=False):
            try:
                activity = self._activity(rpc, reference)
            finally:
                self._operations.release()
        with rpc.changed:
            running = self.attach(reference)
            return DriverInspection(running, tuple(rpc.events), activity if running else None)

    def _activity(self, rpc: _PiRpc, reference: NativeSession) -> TurnActivity | None:
        if not self.attach(reference):
            return None
        try:
            state = _state(rpc.command("get_state", time.monotonic() + _ACTIVITY_TIMEOUT))
        except (OSError, ValueError):
            log.debug("Pi activity could not be verified")
            return None
        streaming = state.get("isStreaming")
        compacting = state.get("isCompacting")
        pending = state.get("pendingMessageCount")
        if (
            state.get("sessionId") != reference.reference
            or type(streaming) is not bool
            or type(compacting) is not bool
            or type(pending) is not int
            or pending < 0
        ):
            return None
        return TurnActivity(self._generation, streaming or compacting or pending > 0)

    @contextmanager
    def idle_release(self, reference: NativeSession, generation: int) -> Iterator[bool]:
        if not self._operations.acquire(blocking=False):
            yield False
            return
        try:
            rpc = self._rpc
            activity = self._activity(rpc, reference) if rpc is not None else None
            yield activity == TurnActivity(generation, False)
        finally:
            self._operations.release()

    def _prompt(self, rpc: _PiRpc, deadline: float, **fields: object) -> dict[str, object]:
        # Invalidate idle evidence before Pi can consume any input, even on a lost reply.
        self._generation += 1
        return rpc.command("prompt", deadline, **fields)

    def deliver(self, request: DeliveryRequest) -> DeliveryAcceptance:
        if not self._operations.acquire(blocking=False):
            return DeliveryAcceptance.REJECTED
        try:
            rpc = self._rpc
            if rpc is None or not self.attach(request.session):
                return DeliveryAcceptance.REJECTED
            # A relay body can start with a Pi slash command. Keep it plain model input.
            message = f"Relay message {request.message_id} from {request.source}\n\n{request.body}"
            try:
                response = self._prompt(
                    rpc,
                    time.monotonic() + _RPC_TIMEOUT,
                    message=message,
                    streamingBehavior="followUp",
                )
            except (OSError, ValueError, TimeoutError):
                log.warning("Pi RPC delivery outcome is unknown")
                return DeliveryAcceptance.UNKNOWN
            if response.get("success") is True:
                return DeliveryAcceptance.ACCEPTED
            if response.get("success") is False:
                return DeliveryAcceptance.REJECTED
            return DeliveryAcceptance.UNKNOWN
        finally:
            self._operations.release()

    def probe(self, request: ProbeRequest) -> bool:
        remaining = request.deadline - time.monotonic()
        if remaining <= 0 or not self._operations.acquire(timeout=remaining):
            raise TimeoutError("Pi relay probe could not obtain the RPC channel")
        try:
            rpc = self._rpc
            if rpc is None or not self.attach(request.session):
                return False
            while True:
                if time.monotonic() >= request.deadline:
                    raise TimeoutError("Pi session did not become idle before relay probe")
                state = _state(rpc.command("get_state", request.deadline))
                if state.get("sessionId") != request.session.reference:
                    return False
                if not (state.get("isStreaming") or state.get("isCompacting")):
                    break
                remaining = request.deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Pi session did not become idle before relay probe")
                time.sleep(min(0.05, remaining))
            if request.refresh:
                reply = self._prompt(rpc, request.deadline, message="/mcp reconnect relay")
                if reply.get("success") is not True:
                    return False
                if wire_object(reply.get("data")).get("disposition") != "handled":
                    return False
            rpc.begin_probe()
            try:
                reply = self._prompt(rpc, request.deadline, message=_BOOTSTRAP)
                if reply.get("success") is not True or not rpc.wait_for_probe(request.deadline):
                    return False
            finally:
                rpc.finish_probe()
            if self._initial_prompt:
                initial, self._initial_prompt = self._initial_prompt, ""
                message = initial
                if message.lstrip().startswith("/"):
                    message = f"Worker task\n\n{message}"
                reply = self._prompt(rpc, request.deadline, message=message)
                if reply.get("success") is not True:
                    if reply.get("success") is False:
                        self._initial_prompt = initial
                    log.warning("Pi did not accept the initial worker prompt")
                    return False
            return True
        finally:
            self._operations.release()

    def stop(self, reference: NativeSession) -> None:
        if reference == self._session and self._rpc is not None:
            self._rpc.shutdown()
