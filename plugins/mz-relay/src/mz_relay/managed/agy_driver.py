"""Keeper-owned Antigravity CLI sessions over the Agent Client Protocol (ACP)."""

from __future__ import annotations

import json
import logging
import os
import re
import select
import shlex
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from mz_relay import __version__
from mz_relay.errors import RelayError
from mz_relay.launcher import ENV_NAMES, daemon_env, relay_command
from mz_relay.managed.config import HarnessProfile, ProfileScope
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
    ProbeResult,
    ProbeState,
    TurnActivity,
    UsageSnapshot,
    incomplete_usage,
    safe_identifier,
    usage_count,
    wire_items,
    wire_object,
)
from mz_relay.managed.keeper_client import private_directory
from mz_relay.paths import user_home
from mz_relay.presence import MANAGED_AUTH_FILE, ORCHESTRATOR_AUTH_FILE
from mz_relay.roster import Harness, ToolMode

log = logging.getLogger(__name__)

MIN_AGY_VERSION = (1, 5, 27)
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)", re.ASCII)
_APP_DATA_DIR = "antigravity-cli"
_MCP_SERVER_NAME = "relay"
_PEERS_NAMES = frozenset({"peers", "mcp__relay__peers", "relay__peers", "mz_relay_peers"})
_RELAY_TOOL_NAMES = frozenset(
    {
        "send",
        "inbox",
        "ack",
        "peers",
        "board_post",
        "board_list",
        "board_get",
        "board_claim",
        "board_update",
        "board_review",
        "board_watch",
        "board_watcher_notices",
        "board_watcher_ack",
        "board_reservation",
        "board_planner_notices",
        "board_planner_ack",
        "board_planner_edit",
        "board_planner_handoff",
        "board_planner_review",
        "notes_add",
        "notes_search",
        "notes_list",
    }
)
_RELAY_TOOL_PREFIXES = ("mcp__relay__", "mcp__mz-relay__", "relay__", "mz_relay_")
_READ_KINDS = frozenset({"read", "search", "think"})
_WORKSPACE_KINDS = frozenset({"read", "search", "think", "edit", "delete", "move", "execute"})
_BOOTSTRAP = (
    "Call the relay peers tool once with no arguments to check the relay connection. "
    "Use only that tool in this turn. Then finish the turn."
)
_STARTUP_S = 15.0
_INPUT_S = 2.0
_CLOSE_S = 1.0
_MAX_FRAME = 4 * 1024 * 1024
type Wire = dict[str, object]


class AgyDriverError(RelayError):
    def __init__(self, message: str) -> None:
        super().__init__("managed_agy", message)


class _RpcRejected(AgyDriverError):
    def __init__(self, method: str, code: object) -> None:
        super().__init__(f"Antigravity ACP server rejected {method}")
        self.rpc_code = code


class _Unsent(TimeoutError):
    """The write deadline elapsed before any bytes were written to stdin."""


def parse_version(text: str) -> tuple[int, int, int] | None:
    match = _VERSION_RE.search(text)
    if match is None:
        return None
    return (int(match[1]), int(match[2]), int(match[3]))


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Antigravity ACP deadline exceeded")
    return remaining


def _split_model_selector(selector: str) -> tuple[str, str | None]:
    model, sep, effort = selector.partition("#")
    if not model or (sep and not effort):
        raise ValueError("invalid Antigravity model selector")
    if not safe_identifier(model, 80) or (effort and not safe_identifier(effort, 24)):
        raise ValueError("invalid Antigravity model or effort identifier")
    return model, effort or None


def _is_relay_tool(tool_call: Mapping[str, object]) -> bool:
    name = tool_call.get("name")
    title = tool_call.get("title")
    raw_input = tool_call.get("rawInput")
    args = raw_input if isinstance(raw_input, dict) else tool_call.get("args")
    if isinstance(name, str):
        if name in _RELAY_TOOL_NAMES or name.startswith(_RELAY_TOOL_PREFIXES):
            return True
        if name == "call_mcp_tool" and isinstance(args, dict):
            server = args.get("ServerName")
            if isinstance(server, str) and server in {"relay", "mz-relay"}:
                return True
    return isinstance(title, str) and title.startswith(_RELAY_TOOL_PREFIXES)


def _is_peers_tool(tool_call: Mapping[str, object]) -> bool:
    name = tool_call.get("name")
    raw_input = tool_call.get("rawInput")
    args = raw_input if isinstance(raw_input, dict) else tool_call.get("args")
    if isinstance(name, str) and name in _PEERS_NAMES:
        return True
    if name == "call_mcp_tool" and isinstance(args, dict):
        return (
            args.get("ServerName") in {"relay", "mz-relay"} and args.get("ToolName") in _PEERS_NAMES
        )
    return False


def _locations_within(tool_call: Mapping[str, object], workspace: Path) -> bool:
    locations = tool_call.get("locations")
    if not isinstance(locations, list):
        return True
    root = workspace.resolve()
    for item in locations:
        if not isinstance(item, dict):
            continue
        raw = item.get("path")
        if not isinstance(raw, str) or not raw:
            continue
        try:
            resolved = Path(raw).resolve()
        except (OSError, RuntimeError):
            return False
        if not resolved.is_relative_to(root):
            return False
    return True


@dataclass(frozen=True)
class AcpPermissionPolicy:
    workspace: Path
    read_only: bool

    def allow(self, tool_call: Mapping[str, object]) -> bool:
        if _is_relay_tool(tool_call):
            return True
        kind = tool_call.get("kind")
        allowed_kinds = _READ_KINDS if self.read_only else _WORKSPACE_KINDS
        if not isinstance(kind, str) or kind not in allowed_kinds:
            return False
        return _locations_within(tool_call, self.workspace)

    def choose_option(
        self, tool_call: Mapping[str, object], options: Sequence[Mapping[str, object]]
    ) -> dict[str, object]:
        want = (
            ("allow_once", "allow_always")
            if self.allow(tool_call)
            else ("reject_once", "reject_always")
        )
        for kind in want:
            for option in options:
                option_id = option.get("optionId")
                if option.get("kind") == kind and isinstance(option_id, str) and option_id:
                    return {"outcome": "selected", "optionId": option_id}
        return {"outcome": "cancelled"}


def _config_values(option: Mapping[str, object]) -> list[str]:
    values: list[str] = []
    raw_options = option.get("options")
    if not isinstance(raw_options, list):
        return values
    for item in raw_options:
        if not isinstance(item, dict):
            continue
        value = item.get("value")
        if isinstance(value, str):
            values.append(value)
        nested = item.get("options")
        if isinstance(nested, list):
            for child in nested:
                if isinstance(child, dict) and isinstance(child.get("value"), str):
                    values.append(child["value"])
    return values


def _find_config_option(
    config_options: Sequence[object], *, category: str, fallback_ids: tuple[str, ...]
) -> dict[str, object] | None:
    for raw in config_options:
        if isinstance(raw, dict) and raw.get("category") == category:
            return wire_object(raw)
    for raw in config_options:
        if isinstance(raw, dict) and raw.get("id") in fallback_ids:
            return wire_object(raw)
    return None


@dataclass
class _Turn:
    request_id: int
    future: Future[Wire]
    peers_ids: set[str]
    peers_ok: bool = False
    done: bool = False


class AcpClient:
    """Line-delimited JSON-RPC 2.0 stdio client for `agy acp`."""

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        permission_policy: AcpPermissionPolicy,
    ) -> None:
        assert process.stdin is not None
        assert process.stdout is not None
        self.process = process
        self._policy = permission_policy
        self._input = process.stdin
        os.set_blocking(self._input.fileno(), False)
        self._write_lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._state = threading.Condition()
        self._next_id = 0
        self._pending: dict[int, Future[Wire]] = {}
        self._closed = False
        self._input_usable = True
        self._output_drained = False
        self._events: deque[DriverEvent] = deque(maxlen=OBSERVATION_LIMIT)
        self._usage: UsageSnapshot | None = None
        self._model: str | None = None
        self._turn: _Turn | None = None
        self._turn_generation = 0
        self._tool_names: dict[str, str] = {}
        self._tool_is_peers: dict[str, bool] = {}
        self.session_id: str | None = None
        self.can_resume = False
        self.can_close = False
        self._reader = threading.Thread(
            target=self._read, args=(process.stdout,), name="agy-acp-reader", daemon=True
        )
        self._reader.start()

    def _send(self, frame: Wire, deadline: float) -> None:
        encoded = memoryview(json.dumps(frame, ensure_ascii=False).encode("utf-8") + b"\n")
        total = len(encoded)
        with self._write_lock:
            with self._state:
                if self._closed or not self._input_usable:
                    raise AgyDriverError("Antigravity ACP channel closed")
                fd = os.dup(self._input.fileno())
            written = 0
            try:
                while encoded:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                        if written:
                            self._close_input()
                            raise TimeoutError("Antigravity ACP partial write timed out")
                        raise _Unsent("Antigravity ACP write timed out")
                    try:
                        count = os.write(fd, encoded)
                    except BlockingIOError:
                        continue
                    except OSError:
                        self._close_input()
                        raise
                    written += count
                    encoded = encoded[count:]
                assert written == total
            finally:
                os.close(fd)

    def notify(self, method: str, params: Wire, deadline: float) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params}, deadline)

    def call(self, method: str, params: Wire, deadline: float) -> Wire:
        with self._state:
            if self._closed or not self._input_usable:
                raise AgyDriverError("Antigravity ACP channel closed")
            self._next_id += 1
            rid = self._next_id
            pending: Future[Wire] = Future()
            self._pending[rid] = pending
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}, deadline)
            response = pending.result(timeout=_remaining(deadline))
        finally:
            with self._state:
                self._pending.pop(rid, None)
        if "error" in response:
            error = wire_object(response["error"])
            raise _RpcRejected(method, error.get("code"))
        return wire_object(response.get("result", {}))

    def start_prompt(
        self,
        session_id: str,
        text: str,
        deadline: float,
        *,
        on_accept: Callable[[], None] | None = None,
    ) -> _Turn:
        with self._state:
            if self._closed or not self._input_usable:
                raise AgyDriverError("Antigravity ACP channel closed")
            if self._turn is not None and not self._turn.done:
                raise AgyDriverError("Antigravity ACP turn already in flight")
            self._next_id += 1
            rid = self._next_id
            pending: Future[Wire] = Future()
            turn = _Turn(rid, pending, set())
            self._pending[rid] = pending
            self._turn = turn
            self._turn_generation += 1
        frame: Wire = {
            "jsonrpc": "2.0",
            "id": rid,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": text}],
            },
        }
        try:
            self._send(frame, deadline)
        except _Unsent:
            with self._state:
                self._pending.pop(rid, None)
                if self._turn is turn:
                    self._turn = None
                    self._turn_generation += 1
                    self._state.notify_all()
            raise
        except Exception:
            with self._state:
                self._pending.pop(rid, None)
                if self._turn is turn:
                    turn.done = True
                    self._turn_generation += 1
                    self._state.notify_all()
            raise
        if on_accept is not None:
            on_accept()
        return turn

    def wait_prompt(self, turn: _Turn, deadline: float) -> Wire:
        response = turn.future.result(timeout=_remaining(deadline))
        if "error" in response:
            error = wire_object(response["error"])
            raise _RpcRejected("session/prompt", error.get("code"))
        return wire_object(response.get("result", {}))

    def wait_idle(self, deadline: float) -> None:
        with self._state:
            self._state.wait_for(
                lambda: self._closed or self._turn is None or self._turn.done,
                max(0.0, deadline - time.monotonic()),
            )
            if self._turn is not None and not self._turn.done:
                if self._closed:
                    raise AgyDriverError("Antigravity ACP channel closed")
                raise TimeoutError("Antigravity ACP turn did not finish")

    def note(self, event: DriverEvent) -> None:
        with self._state:
            self._events.append(event)

    def set_model(self, model: str) -> None:
        with self._state:
            self._model = model
            self._events.append(DriverEvent("model", model))

    def running(self) -> bool:
        with self._state:
            return self._running_locked()

    def _running_locked(self) -> bool:
        return not self._closed and self._input_usable and self.process.poll() is None

    def inspect(self) -> DriverInspection:
        with self._state:
            running = self._running_locked()
            busy = self._turn is not None and not self._turn.done
            activity = TurnActivity(self._turn_generation, busy) if running else None
            return DriverInspection(
                running,
                tuple(self._events),
                activity=activity,
                usage=self._usage,
                model=self._model,
            )

    def is_idle_at(self, generation: int) -> bool:
        with self._state:
            return (
                self._running_locked()
                and self._turn_generation == generation
                and (self._turn is None or self._turn.done)
            )

    def drain_usage(self, timeout_s: float) -> bool:
        if self.process.poll() is None:
            return False
        self._reader.join(timeout_s)
        return not self._reader.is_alive() and self._output_drained

    def _close_input(self) -> None:
        with self._state:
            if not self._input_usable:
                return
            self._input_usable = False
        with suppress(OSError):
            self._input.close()

    def close(self) -> None:
        with self._stop_lock:
            session_id = self.session_id
            if session_id is not None and self.running():
                deadline = time.monotonic() + _CLOSE_S
                with suppress(Exception):
                    self.notify("session/cancel", {"sessionId": session_id}, deadline)
                if self.can_close:
                    with suppress(Exception):
                        self.call("session/close", {"sessionId": session_id}, deadline)
            with self._write_lock:
                self._close_input()
            for action in (None, self.process.terminate, self.process.kill):
                if action is not None:
                    with suppress(ProcessLookupError):
                        action()
                try:
                    self.process.wait(timeout=0.5)
                    return
                except subprocess.TimeoutExpired:
                    continue

    def _read(self, stream: BinaryIO) -> None:
        complete = True
        try:
            while raw := stream.readline(_MAX_FRAME + 1):
                if len(raw) > _MAX_FRAME:
                    complete = False
                    log.warning("Antigravity ACP frame exceeded the observation limit")
                    while raw and not raw.endswith(b"\n"):
                        raw = stream.readline(_MAX_FRAME + 1)
                    continue
                try:
                    frame = wire_object(json.loads(raw))
                except (ValueError, RecursionError):
                    complete = False
                    log.debug("Antigravity ACP returned a malformed frame")
                    continue
                self._handle_frame(frame)
        except OSError:
            log.debug("Antigravity ACP stdout closed during read")
        finally:
            with suppress(OSError):
                stream.close()
            with self._state:
                if self._turn is not None and not self._turn.done:
                    self._usage = incomplete_usage(self._usage)
                    self._turn.done = True
                    self._turn_generation += 1
                self._output_drained = complete
                self._closed = True
                for pending in self._pending.values():
                    if not pending.done():
                        pending.set_exception(AgyDriverError("Antigravity ACP channel closed"))
                self._pending.clear()
                self._state.notify_all()

    def _handle_frame(self, frame: Wire) -> None:
        method = frame.get("method")
        if isinstance(method, str):
            if "id" in frame and frame["id"] is not None:
                self._handle_server_request(frame["id"], method, frame.get("params"))
            else:
                self._handle_notification(method, frame.get("params"))
            return
        rid = frame.get("id")
        if type(rid) is not int:
            return
        with self._state:
            pending = self._pending.pop(rid, None)
            if self._turn is not None and self._turn.request_id == rid:
                self._observe_prompt_result(frame, self._turn)
                self._turn.done = True
                self._turn_generation += 1
                self._state.notify_all()
        if pending is not None and not pending.done():
            pending.set_result(frame)

    def _handle_server_request(self, rid: object, method: str, raw_params: object) -> None:
        params = wire_object(raw_params) if isinstance(raw_params, dict) else {}
        if method == "session/request_permission":
            tool_call = params.get("toolCall")
            options = params.get("options")
            if isinstance(tool_call, dict) and isinstance(options, list):
                valid_options = [wire_object(opt) for opt in options if isinstance(opt, dict)]
                outcome = self._policy.choose_option(wire_object(tool_call), valid_options)
            else:
                outcome = {"outcome": "cancelled"}
            reply: Wire = {"jsonrpc": "2.0", "id": rid, "result": {"outcome": outcome}}
        else:
            reply = {
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32601, "message": "method not supported by relay client"},
            }
        with suppress(Exception):
            self._send(reply, time.monotonic() + _INPUT_S)

    def _handle_notification(self, method: str, raw_params: object) -> None:
        if method != "session/update" or not isinstance(raw_params, dict):
            return
        params = wire_object(raw_params)
        if self.session_id is not None and params.get("sessionId") != self.session_id:
            return
        raw_update = params.get("update")
        if not isinstance(raw_update, dict):
            return
        update = wire_object(raw_update)
        kind = update.get("sessionUpdate")
        with self._state:
            if kind in ("tool_call", "tool_call_update"):
                self._observe_tool_call(update)
            elif kind == "usage_update":
                self._observe_usage_update(update)
            self._state.notify_all()

    def _observe_tool_call(self, update: Wire) -> None:
        call_id = update.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            return
        name = update.get("name")
        display = name
        if name == "call_mcp_tool":
            raw_input = update.get("rawInput")
            args = raw_input if isinstance(raw_input, dict) else update.get("args")
            if isinstance(args, dict):
                server, tool_name = args.get("ServerName"), args.get("ToolName")
                if (
                    isinstance(server, str)
                    and isinstance(tool_name, str)
                    and server in {"relay", "mz-relay"}
                ):
                    display = f"mcp__relay__{tool_name}"
        if isinstance(display, str) and safe_identifier(display, 80):
            if call_id not in self._tool_names:
                self._events.append(DriverEvent("tool", display))
            self._tool_names[call_id] = display
        if _is_peers_tool(update):
            self._tool_is_peers[call_id] = True
            if self._turn is not None:
                self._turn.peers_ids.add(call_id)
        status = update.get("status")
        if (
            status == "completed"
            and self._turn is not None
            and (call_id in self._turn.peers_ids or self._tool_is_peers.get(call_id, False))
        ):
            self._turn.peers_ok = True

    def _observe_usage_update(self, update: Wire) -> None:
        used = usage_count(update.get("used"))
        size = usage_count(update.get("size"))
        if used is None and size is None:
            return
        previous = self._usage or UsageSnapshot()
        self._usage = UsageSnapshot(
            input_tokens=previous.input_tokens,
            output_tokens=previous.output_tokens,
            context_tokens=used if used is not None else previous.context_tokens,
            context_capacity=size if size is not None else previous.context_capacity,
            input_incomplete=previous.input_incomplete,
            output_incomplete=previous.output_incomplete,
        )

    def _observe_prompt_result(self, frame: Wire, turn: _Turn) -> None:
        if "error" in frame:
            self._events.append(DriverEvent("native_turn_failed"))
            return
        raw_result = frame.get("result")
        if not isinstance(raw_result, dict):
            return
        result = wire_object(raw_result)
        stop_reason = result.get("stopReason")
        if stop_reason not in (None, "end_turn"):
            self._events.append(DriverEvent("native_turn_failed"))
        raw_usage = result.get("usage")
        if not isinstance(raw_usage, dict):
            return
        usage = wire_object(raw_usage)
        inp = usage_count(usage.get("inputTokens"))
        cached_read = usage_count(usage.get("cachedReadTokens")) or 0
        cached_write = usage_count(usage.get("cachedWriteTokens")) or 0
        out = usage_count(usage.get("outputTokens"))
        if inp is None and out is None:
            return
        total_inp = usage_count(inp + cached_read + cached_write) if inp is not None else None
        previous = self._usage or UsageSnapshot(0, 0)
        new_in = (
            usage_count((previous.input_tokens or 0) + total_inp)
            if total_inp is not None and not previous.input_incomplete
            else previous.input_tokens
        )
        new_out = (
            usage_count((previous.output_tokens or 0) + out)
            if out is not None and not previous.output_incomplete
            else previous.output_tokens
        )
        self._usage = UsageSnapshot(
            input_tokens=new_in,
            output_tokens=new_out,
            context_tokens=previous.context_tokens,
            context_capacity=previous.context_capacity,
            input_incomplete=previous.input_incomplete,
            output_incomplete=previous.output_incomplete,
        )


def _profile_env(profile: HarnessProfile) -> dict[str, str]:
    env = daemon_env(os.environ, user_home())
    # Signed-in Linux agy sessions read OAuth tokens from Secret Service over the user D-Bus.
    if profile.account != "env" and "DBUS_SESSION_BUS_ADDRESS" in os.environ:
        env["DBUS_SESSION_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
    for name in profile.environment:
        if name in ENV_NAMES or name.startswith("LC_"):
            continue
        if name == "HOME" or name.startswith(("MZ_RELAY_",)):
            raise ValueError("Antigravity profile requests a reserved environment variable")
        if name in os.environ:
            env[name] = os.environ[name]
    env.pop(ORCHESTRATOR_AUTH_FILE, None)
    env.pop(MANAGED_AUTH_FILE, None)
    return env


def _env_auth_method(profile: HarnessProfile, env: Mapping[str, str]) -> str:
    if "GEMINI_API_KEY" in profile.environment and env.get("GEMINI_API_KEY"):
        return "gemini-api-key"
    if (
        {"GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION"} <= profile.environment
        and env.get("GOOGLE_CLOUD_PROJECT")
        and env.get("GOOGLE_CLOUD_LOCATION")
    ):
        return "agent-platform"
    raise ValueError(
        "Antigravity env account requires GEMINI_API_KEY or "
        "GOOGLE_CLOUD_PROJECT and GOOGLE_CLOUD_LOCATION in profile environment"
    )


def _relay_mcp_spec(request: LaunchRequest) -> dict[str, object]:
    command, *args = relay_command("mcp", "--harness", "agy")
    relay_env = daemon_env(os.environ, user_home())
    relay_env.update(request.auth_environment())
    relay_env["MZ_RELAY_NAME"] = request.attempt.worker_id
    return {
        "name": _MCP_SERVER_NAME,
        "command": command,
        "args": args,
        "env": [{"name": k, "value": v} for k, v in sorted(relay_env.items())],
    }


def write_read_only_hooks(gemini_dir: Path, workspace: Path, *, web_research: bool = False) -> Path:
    """Install a fail-closed PreToolUse hook under an isolated gemini_dir for read-only turns."""
    config_dir = gemini_dir / "config"
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    hook_args = ["hook", "agy-managed-ro", "--workspace", str(workspace.resolve())]
    if web_research:
        hook_args.append("--web-research")
    payload = {
        "mz-relay-managed-ro": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": shlex.join(relay_command(*hook_args)),
                            "timeout": 10,
                        }
                    ],
                }
            ]
        }
    }
    hooks_path = config_dir / "hooks.json"
    fd = os.open(hooks_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return hooks_path


def _guidance_text(request: LaunchRequest) -> str:
    sections = [guide.content for guide in request.resources.guides]
    sections.extend(skill.content for skill in request.resources.skills)
    return "\n\n".join(section for section in sections if section)


def _available_model_ids(models_block: object) -> tuple[list[str], str | None]:
    if not isinstance(models_block, dict):
        return [], None
    current = models_block.get("currentModelId")
    current_id = current if isinstance(current, str) else None
    raw_list = models_block.get("availableModels")
    if not isinstance(raw_list, list):
        return [], current_id
    ids = [
        item["modelId"]
        for item in raw_list
        if isinstance(item, dict) and isinstance(item.get("modelId"), str)
    ]
    return ids, current_id


def configure_acp_session(
    client: AcpClient,
    session_id: str,
    config_options: Sequence[object],
    selector: str,
    deadline: float,
    *,
    models: object = None,
) -> str:
    """Validate and select the profile's model (full slug or base#effort) on an ACP session."""
    model, effort = _split_model_selector(selector)
    model_ids, current_model_id = _available_model_ids(models)
    if effort is None and model_ids and model in model_ids:
        if current_model_id != model:
            client.call(
                "session/set_model",
                {"sessionId": session_id, "modelId": model},
                deadline,
            )
        client.set_model(selector)
        return selector

    model_opt = _find_config_option(config_options, category="model", fallback_ids=("model",))
    if model_opt is not None:
        offered = _config_values(model_opt)
        if offered and model not in offered:
            raise AgyDriverError("Antigravity model is unavailable")
        current = model_opt.get("currentValue")
        opt_id = model_opt.get("id")
        if isinstance(opt_id, str) and current != model:
            updated = client.call(
                "session/set_config_option",
                {"sessionId": session_id, "configId": opt_id, "value": model},
                deadline,
            )
            raw_updated = updated.get("configOptions")
            if isinstance(raw_updated, list) and raw_updated:
                config_options = raw_updated
    elif model_ids and model not in model_ids:
        raise AgyDriverError("Antigravity model is unavailable")

    if effort is not None:
        effort_opt = _find_config_option(
            config_options,
            category="thought_level",
            fallback_ids=("thought_level", "effort", "thinking_level"),
        )
        if effort_opt is None:
            raise AgyDriverError("Antigravity session does not expose a thinking level option")
        offered_efforts = _config_values(effort_opt)
        if offered_efforts and effort not in offered_efforts:
            raise AgyDriverError("Antigravity thinking level is unavailable")
        opt_id = effort_opt.get("id")
        if isinstance(opt_id, str) and effort_opt.get("currentValue") != effort:
            client.call(
                "session/set_config_option",
                {"sessionId": session_id, "configId": opt_id, "value": effort},
                deadline,
            )
    client.set_model(selector)
    return selector


class AgyDriver:
    """Keeper-owned Antigravity CLI session driven via `agy acp` JSON-RPC over stdio."""

    def __init__(self) -> None:
        self._client: AcpClient | None = None
        self._reference: NativeSession | None = None
        self._validated: HarnessProfile | None = None
        self._prompt = ""
        self._workspace: Path | None = None
        self._mcp_server: dict[str, object] | None = None
        self._operations = threading.RLock()

    def validate(self, profile: HarnessProfile) -> DriverCapabilities:
        if profile.harness is not Harness.AGY:
            raise ValueError("invalid Antigravity profile harness")
        _split_model_selector(profile.model)
        if profile.account != "env":
            account = Path(profile.account)
            if not account.is_absolute() or not account.is_dir():
                raise ValueError(
                    "Antigravity account must be env or an existing absolute config directory"
                )
        if self._validated != profile:
            try:
                banner = subprocess.run(
                    [str(profile.executable), "--version"],
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=daemon_env(os.environ, user_home()),
                    text=True,
                    encoding="ascii",
                    errors="replace",
                    timeout=3,
                ).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                raise ValueError("cannot inspect the configured Antigravity executable") from None
            parsed = parse_version(banner)
            if parsed is None or parsed < MIN_AGY_VERSION:
                minimum = ".".join(str(part) for part in MIN_AGY_VERSION)
                raise ValueError(
                    f"Antigravity CLI version is unsupported for managed ACP (need >= {minimum})"
                )
            self._validated = profile
        return DriverCapabilities(
            native_preload=True,
            delivery=True,
            inspection=True,
            readiness_probe=True,
            turn_activity=True,
        )

    def start(self, request: LaunchRequest) -> NativeSession:
        if self._client is not None:
            raise ValueError("Antigravity attempt has already started")
        request.check_executable()
        self.validate(request.profile)
        if request.auth_file is None:
            raise ValueError("Antigravity launch requires an attempt capability")
        profile = request.profile
        env = _profile_env(profile)
        auth_method: str | None = None
        read_only = profile.tools is ToolMode.READ_ONLY or profile.scope is ProfileScope.READ_ONLY
        attempt_dir = request.auth_file.parent / "agy"
        with private_directory(request.auth_file.parent):
            attempt_dir.mkdir(mode=0o700)
            gemini_dir = attempt_dir / "gemini"
            gemini_dir.mkdir(mode=0o700)
            if profile.account == "env":
                auth_method = _env_auth_method(profile, env)
            else:
                account_dir = Path(profile.account).resolve(strict=True)
                source_app_data = account_dir / _APP_DATA_DIR
                if source_app_data.exists():
                    (gemini_dir / _APP_DATA_DIR).symlink_to(source_app_data)
            if read_only:
                write_read_only_hooks(
                    gemini_dir,
                    request.workspace.path,
                    web_research=request.web_research,
                )
        command = [
            str(profile.executable),
            "acp",
            "--stdio",
            "--disable-telemetry",
            "--gemini-dir",
            str(gemini_dir),
            "--app-data-dir",
            _APP_DATA_DIR,
            "--sandbox",
        ]
        request.check_executable()
        try:
            child = subprocess.Popen(
                command,
                cwd=request.workspace.path,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            raise AgyDriverError("cannot launch the configured Antigravity executable") from None
        policy = AcpPermissionPolicy(request.workspace.path, read_only=read_only)
        client = AcpClient(child, policy)
        deadline = time.monotonic() + _STARTUP_S
        mcp_server = _relay_mcp_spec(request)
        try:
            init = client.call(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "mz-relay", "version": __version__},
                },
                deadline,
            )
            if init.get("protocolVersion") != 1:
                raise AgyDriverError("Antigravity ACP returned an unsupported protocol version")
            caps = wire_object(init.get("agentCapabilities", {}))
            sess_caps = caps.get("sessionCapabilities")
            if isinstance(sess_caps, dict):
                client.can_resume = "resume" in sess_caps
                client.can_close = "close" in sess_caps
            if auth_method is not None:
                client.call("authenticate", {"methodId": auth_method}, deadline)
                client.note(DriverEvent("profile_auth", auth_method))
            else:
                client.note(DriverEvent("profile_auth", "agy_login_home"))
            new_params: Wire = {
                "cwd": str(request.workspace.path),
                "mcpServers": [mcp_server],
            }
            guidance = _guidance_text(request)
            if guidance:
                new_params["_meta"] = {"antigravity": {"systemPrompt": {"append": guidance}}}
            created = client.call("session/new", new_params, deadline)
            raw_session = created.get("sessionId")
            if not isinstance(raw_session, str) or not safe_identifier(raw_session, 256):
                raise AgyDriverError("Antigravity ACP returned an invalid session ID")
            client.session_id = raw_session
            raw_opts = created.get("configOptions")
            config_options: list[object] = (
                wire_items(raw_opts) if isinstance(raw_opts, list) else []
            )
            configure_acp_session(
                client,
                raw_session,
                config_options,
                profile.model,
                deadline,
                models=created.get("models"),
            )
            for skill in request.resources.skills:
                if safe_identifier(skill.reference, 80):
                    client.note(DriverEvent("skill_available", skill.reference))
        except Exception:
            client.close()
            raise
        session = NativeSession(raw_session, child.pid)
        self._client = client
        self._reference = session
        self._prompt = request.initial_prompt
        self._workspace = request.workspace.path
        self._mcp_server = mcp_server
        log.info("started keeper-owned Antigravity ACP session")
        return session

    def attach(self, reference: NativeSession) -> bool:
        return self._client is not None and self._reference == reference and self._client.running()

    def inspect(self, reference: NativeSession) -> DriverInspection:
        if self._client is None or self._reference != reference:
            return DriverInspection(False)
        return self._client.inspect()

    def drain_usage(self, reference: NativeSession, timeout_s: float) -> bool:
        if self._client is None or self._reference != reference:
            return False
        return self._client.drain_usage(timeout_s)

    @contextmanager
    def idle_release(self, reference: NativeSession, generation: int) -> Iterator[bool]:
        if not self._operations.acquire(blocking=False):
            yield False
            return
        try:
            yield (
                self._client is not None
                and self._reference == reference
                and self._client.is_idle_at(generation)
            )
        finally:
            self._operations.release()

    def deliver(self, request: DeliveryRequest) -> DeliveryAcceptance:
        client = self._client
        if client is None or not self.attach(request.session):
            return DeliveryAcceptance.UNSUPPORTED
        if not self._operations.acquire(blocking=False):
            return DeliveryAcceptance.REJECTED
        try:
            if not client.running() or client.session_id is None:
                return DeliveryAcceptance.UNSUPPORTED
            activity = client.inspect().activity
            if activity is not None and activity.busy:
                return DeliveryAcceptance.REJECTED
            deadline = time.monotonic() + _INPUT_S
            try:
                client.start_prompt(
                    client.session_id,
                    request.body,
                    deadline,
                    on_accept=request.on_accept,
                )
            except _Unsent:
                return DeliveryAcceptance.REJECTED
            except (TimeoutError, AgyDriverError, OSError, ValueError):
                return DeliveryAcceptance.UNKNOWN
            return DeliveryAcceptance.ACCEPTED
        finally:
            self._operations.release()

    def probe(self, request: ProbeRequest) -> ProbeResult:
        client = self._client
        if client is None or not self.attach(request.session):
            return False
        if not self._operations.acquire(timeout=max(0.0, request.deadline - time.monotonic())):
            raise TimeoutError("Antigravity ACP session is busy")
        try:
            if client.session_id is None:
                return False
            if request.refresh:
                activity = client.inspect().activity
                if activity is not None and activity.busy:
                    return ProbeState.DEFERRED
                if (
                    client.can_resume
                    and self._workspace is not None
                    and self._mcp_server is not None
                ):
                    client.call(
                        "session/resume",
                        {
                            "sessionId": client.session_id,
                            "cwd": str(self._workspace),
                            "mcpServers": [self._mcp_server],
                        },
                        request.deadline,
                    )
            client.wait_idle(request.deadline)
            turn = client.start_prompt(client.session_id, _BOOTSTRAP, request.deadline)
            result = client.wait_prompt(turn, request.deadline)
            if result.get("stopReason") != "end_turn" or not turn.peers_ok:
                return False
            if self._prompt:
                client.start_prompt(client.session_id, self._prompt, request.deadline)
                self._prompt = ""
            return True
        except TimeoutError:
            raise
        except (AgyDriverError, OSError, ValueError):
            client.note(DriverEvent("native_probe_failed"))
            log.warning("Antigravity ACP readiness could not be established")
            return False
        finally:
            self._operations.release()

    def stop(self, reference: NativeSession) -> None:
        if self._client is None or self._reference != reference:
            raise ValueError("Antigravity native session reference does not match")
        self._client.close()
