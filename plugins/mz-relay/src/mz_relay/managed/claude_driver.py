"""Keeper-owned Claude Code headless stream for the locally verified CLI protocol."""

from __future__ import annotations

import json
import logging
import os
import select
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from uuid import uuid4

from mz_relay.managed.driver import (
    OBSERVATION_LIMIT,
    DriverEvent,
    NativeSession,
    safe_identifier,
    wire_object,
)

log = logging.getLogger(__name__)

_API_KEY = "ANTHROPIC_API_KEY"
_PEERS = "mcp__relay__peers"
_FRAME_BYTES = 1024 * 1024


class _ProtocolError(Exception):
    """A provider control or stream error safe to report without the underlying frame."""


def _objects(raw: object) -> Iterator[dict[str, object]]:
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                yield wire_object(item)


@dataclass
class _Turn:
    token: str
    replayed: bool = False
    done: bool = False
    success: bool = False
    peers_id: str | None = None
    peers_ok: bool = False


class _Stream:
    def __init__(self, process: subprocess.Popen[bytes], reference: NativeSession) -> None:
        self.process = process
        self.reference = reference
        self.state = threading.Condition()
        self.operations = threading.Lock()
        self.events: deque[DriverEvent] = deque(maxlen=OBSERVATION_LIMIT)
        self.turn: _Turn | None = None
        self.closed = False
        self.control_id: str | None = None
        self.control_reply: dict[str, object] | None = None
        self.model: str | None = None
        self.identity_verified = False
        assert process.stdin is not None
        os.set_blocking(process.stdin.fileno(), False)
        threading.Thread(target=self._read, daemon=True, name="claude-native-reader").start()

    def wait(self, ready: Callable[[], bool], deadline: float) -> None:
        with self.state:
            self.state.wait_for(lambda: ready() or self.closed, max(0, deadline - time.monotonic()))
            if not ready():
                if self.closed:
                    raise _ProtocolError("Claude stream ended")
                raise TimeoutError("Claude stream operation timed out")

    def send(self, frame: dict[str, object], deadline: float) -> None:
        assert self.process.stdin is not None
        data = memoryview(json.dumps(frame, ensure_ascii=False).encode() + b"\n")
        fd = self.process.stdin.fileno()
        while data:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                raise TimeoutError("Claude stream write timed out")
            try:
                data = data[os.write(fd, data) :]
            except BlockingIOError:
                continue

    def control(self, subtype: str, deadline: float, **args: object) -> dict[str, object]:
        token = str(uuid4())
        with self.state:
            self.control_id, self.control_reply = token, None
        self.send(
            {
                "type": "control_request",
                "request_id": token,
                "request": {"subtype": subtype, **args},
            },
            deadline,
        )
        self.wait(lambda: self.control_reply is not None, deadline)
        with self.state:
            reply = self.control_reply
            self.control_id, self.control_reply = None, None
        if reply is None or reply.get("subtype") != "success":
            raise _ProtocolError("Claude rejected a control operation")
        return wire_object(reply.get("response", {}))

    def submit(self, body: str, deadline: float) -> _Turn:
        self.wait(lambda: self.turn is None or self.turn.done, deadline)
        turn = _Turn(str(uuid4()))
        with self.state:
            self.turn = turn
        self.send(
            {
                "type": "user",
                "session_id": self.reference.reference,
                "uuid": turn.token,
                "parent_tool_use_id": None,
                "message": {"role": "user", "content": body},
            },
            deadline,
        )
        return turn

    def _read(self) -> None:
        assert self.process.stdout is not None
        try:
            with self.process.stdout as output:
                while raw := output.readline(_FRAME_BYTES + 1):
                    if len(raw) > _FRAME_BYTES:
                        log.warning("Claude native frame exceeds the observation limit")
                        while raw and not raw.endswith(b"\n"):
                            raw = output.readline(_FRAME_BYTES + 1)
                        continue
                    try:
                        frame = wire_object(json.loads(raw))
                        with self.state:
                            self._observe(frame)
                            self.state.notify_all()
                    except (ValueError, RecursionError):
                        log.debug("Claude returned a malformed native frame")
        except OSError:
            log.debug("Claude native output closed during read")
        finally:
            with self.state:
                self.closed = True
                self.state.notify_all()

    def _observe(self, frame: dict[str, object]) -> None:
        kind = frame.get("type")
        if kind == "control_response":
            response = wire_object(frame.get("response"))
            if self.control_id is not None and response.get("request_id") == self.control_id:
                self.control_reply = response
            return
        if frame.get("session_id") != self.reference.reference:
            return
        if kind == "system" and frame.get("subtype") == "init":
            self.identity_verified = (
                self.model is not None
                and frame.get("model") == self.model
                and frame.get("apiKeySource") == _API_KEY
                and frame.get("permissionMode") == "dontAsk"
            )
            if self.identity_verified:
                self.events.append(DriverEvent("model", self.model))
            return
        turn = self.turn
        if turn is None or turn.done or frame.get("parent_tool_use_id") is not None:
            return
        if kind == "result":
            turn.done = True
            turn.success = frame.get("is_error") is False and frame.get("subtype") == "success"
            if not turn.success:
                self.events.append(DriverEvent("native_turn_failed"))
        elif kind == "user" and frame.get("isReplay") is True and frame.get("uuid") == turn.token:
            turn.replayed = True
        elif kind in ("user", "assistant"):
            self._observe_content(wire_object(frame.get("message")), turn)

    def _observe_content(self, message: dict[str, object], turn: _Turn) -> None:
        for block in _objects(message.get("content")):
            kind, name = block.get("type"), block.get("name")
            if kind == "tool_use" and isinstance(name, str) and safe_identifier(name, 80):
                self.events.append(DriverEvent("tool", name))
                identity = block.get("id")
                if name == _PEERS and isinstance(identity, str):
                    turn.peers_id = identity
            if (
                kind == "tool_result"
                and turn.peers_id is not None
                and block.get("tool_use_id") == turn.peers_id
                and block.get("is_error", False) is False
            ):
                turn.peers_ok = True
