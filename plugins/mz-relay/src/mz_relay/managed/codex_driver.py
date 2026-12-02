"""Keeper-owned Codex App Server sessions over stdio."""

from __future__ import annotations

import json
import logging
import os
import select
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO

from mz_relay.errors import RelayError
from mz_relay.launcher import ENV_NAMES, daemon_env, relay_command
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
    safe_identifier,
    wire_items,
    wire_object,
    wire_text,
)
from mz_relay.managed.keeper_client import ProcessIdentity, encode, read_record, write_record
from mz_relay.managed.resources import ResolvedSkill
from mz_relay.paths import user_home
from mz_relay.presence import MANAGED_AUTH_FILE, ORCHESTRATOR_AUTH_FILE
from mz_relay.roster import Harness, ToolMode

log = logging.getLogger(__name__)
_SERVER = "mz-relay"
_PROCESS_RECORD = "codex-mcp-process.json"
_STARTUP_S = 15.0
_CONTROL_S = 2.5
_MAX_FRAME = 4 * 1024 * 1024
type Wire = dict[str, object]


class CodexDriverError(RelayError):
    def __init__(self, message: str) -> None:
        super().__init__("managed_codex", message)


class _Rejected(CodexDriverError):
    def __init__(self, method: str, code: object) -> None:
        super().__init__(f"Codex App Server rejected {method}")
        self.definitive = type(code) is int and code in {-32601, -32602}


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Codex App Server deadline exceeded")
    return remaining


class _AppServer:
    def __init__(self, request: LaunchRequest, env: dict[str, str]) -> None:
        try:
            self.process = subprocess.Popen(
                [str(request.profile.executable), "app-server", "--listen", "stdio://"],
                cwd=request.workspace.path,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            raise CodexDriverError("cannot launch the configured Codex executable") from None
        assert self.process.stdin is not None
        assert self.process.stdout is not None
        self._input = self.process.stdin
        os.set_blocking(self._input.fileno(), False)
        self._write_lock = threading.Lock()
        self._input_usable = True
        self._lock = threading.Lock()
        self._next_id = 0
        self._pending: dict[int, Future[Wire]] = {}
        self._closed = False
        self.thread_id: str | None = None
        self._events: deque[DriverEvent] = deque(maxlen=OBSERVATION_LIMIT)
        threading.Thread(
            target=self._read, args=(self.process.stdout,), name="codex-app-server", daemon=True
        ).start()

    def notify(self, method: str, deadline: float) -> None:
        self._send({"method": method}, deadline)

    def call(self, method: str, params: Wire | None, deadline: float) -> Wire:
        with self._lock:
            if self._closed:
                raise CodexDriverError("Codex App Server control channel closed")
            self._next_id += 1
            rid = self._next_id
            pending: Future[Wire] = Future()
            self._pending[rid] = pending
        try:
            frame: Wire = {"id": rid, "method": method}
            if params is not None:
                frame["params"] = params
            self._send(frame, deadline)
            response = pending.result(timeout=_remaining(deadline))
        finally:
            with self._lock:
                self._pending.pop(rid, None)
        if "error" in response:
            raise _Rejected(method, wire_object(response["error"]).get("code"))
        return wire_object(response.get("result"))

    def note(self, event: DriverEvent) -> None:
        with self._lock:
            self._events.append(event)

    def inspect(self) -> DriverInspection:
        with self._lock:
            return DriverInspection(self.process.poll() is None, tuple(self._events))

    def close(self) -> None:
        # EOF lets the provider finish its protocol cleanup before a forced stop.
        with self._write_lock:
            self._input.close()
        try:
            self.process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=0.5)

    def _send(self, frame: Wire, deadline: float) -> None:
        data = encode(frame)
        view = memoryview(data)
        if len(view) > _MAX_FRAME:
            raise CodexDriverError("Codex App Server request is too large")
        if not self._write_lock.acquire(timeout=_remaining(deadline)):
            raise TimeoutError("Codex App Server write deadline exceeded")
        try:
            if not self._input_usable:
                raise CodexDriverError("Codex App Server control input is unavailable")
            fd = self._input.fileno()
            while view:
                if not select.select([], [fd], [], _remaining(deadline))[1]:
                    raise TimeoutError("Codex App Server write deadline exceeded")
                try:
                    view = view[os.write(fd, view) :]
                except BlockingIOError:
                    continue
        except TimeoutError:
            # An incomplete line would corrupt every subsequent request on this pipe.
            if len(view) != len(data):
                self._input_usable = False
            raise
        except (OSError, ValueError):
            self._input_usable = False
            raise CodexDriverError("Codex App Server write failed") from None
        finally:
            self._write_lock.release()

    def _read(self, output: BinaryIO) -> None:
        try:
            with output:
                while line := output.readline(_MAX_FRAME + 1):
                    if len(line) > _MAX_FRAME or not line.endswith(b"\n"):
                        raise ValueError("invalid App Server frame")
                    self._dispatch(wire_object(json.loads(line)))
        except (OSError, ValueError):
            log.warning("Codex App Server output became unreadable")
        finally:
            with self._lock:
                self._closed = True
                for future in self._pending.values():
                    if not future.done():
                        future.set_exception(CodexDriverError("Codex App Server response lost"))

    def _dispatch(self, frame: Wire) -> None:
        rid = frame.get("id")
        if isinstance(frame.get("method"), str) and rid is not None:
            # Unattended workers never authorize provider-initiated escalation.
            try:
                self._send(
                    {"id": rid, "error": {"code": -32601, "message": "Unsupported request"}},
                    time.monotonic() + 0.25,
                )
            except (CodexDriverError, TimeoutError):
                log.debug("could not reject an unsolicited Codex request")
            return
        if type(rid) is int:
            with self._lock:
                pending = self._pending.get(rid)
                if pending is not None and not pending.done():
                    pending.set_result(frame)
            return
        method = frame.get("method")
        if method not in ("item/completed", "turn/completed") or self.thread_id is None:
            return
        params = wire_object(frame.get("params"))
        if params.get("threadId") != self.thread_id:
            return
        if method == "turn/completed":
            status = wire_object(params.get("turn")).get("status")
            if isinstance(status, str) and status in {"completed", "interrupted", "failed"}:
                self.note(DriverEvent(f"turn/{status}"))
            return
        item = wire_object(params.get("item"))
        tool = item.get("tool")
        if (
            item.get("type") == "mcpToolCall"
            and item.get("server") == _SERVER
            and isinstance(tool, str)
            and safe_identifier(tool, 80)
        ):
            self.note(DriverEvent("item/completed", tool))


def _exec_mcp(argv: list[str]) -> None:
    # The actual relay command remains sourced from the shared launcher.
    auth_file = Path(os.environ[MANAGED_AUTH_FILE])
    identity = ProcessIdentity.capture(os.getpid())
    if identity is None:
        raise CodexDriverError("cannot identify the Codex MCP process")
    write_record(auth_file.with_name(_PROCESS_RECORD), encode(asdict(identity)))
    os.execv(argv[0], argv)


def _recorded_process(path: Path) -> ProcessIdentity:
    raw = read_record(path, 1024)
    if raw is None:
        raise CodexDriverError("Codex MCP child has no process record")
    data = wire_object(json.loads(raw))
    pid, ticks, boot = data.get("pid"), data.get("birth_ticks"), data.get("boot_id")
    if type(pid) is not int or type(ticks) is not int:
        raise CodexDriverError("invalid Codex MCP child identity")
    return ProcessIdentity(pid, ticks, wire_text(boot))


def _descends_from(pid: int, parent: int) -> bool:
    while pid > 1 and pid != parent:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
        pid = int(stat.rsplit(b") ", 1)[1].split()[1])
    return pid == parent


def _renew_mcp(path: Path, app_pid: int, deadline: float) -> ProcessIdentity:
    child = _recorded_process(path)
    if not child.is_current() or child.pid == app_pid:
        raise CodexDriverError("Codex MCP child identity changed")
    fd = os.pidfd_open(child.pid)
    try:
        cmdline = Path(f"/proc/{child.pid}/cmdline").read_bytes()
        expected = b"\0".join(map(os.fsencode, relay_command("mcp", "--harness", "codex"))) + b"\0"
        if not child.is_current() or cmdline != expected or not _descends_from(child.pid, app_pid):
            raise CodexDriverError("cannot verify the Codex App Server's MCP child")
        signal.pidfd_send_signal(fd, signal.SIGTERM)
        if not select.select([fd], [], [], _remaining(deadline))[0]:
            raise TimeoutError("Codex MCP child did not exit before refresh")
    finally:
        os.close(fd)
    return child
