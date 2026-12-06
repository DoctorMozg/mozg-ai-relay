"""Wake an existing workspace session through OpenCode's private V2 API."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import select
import socket
import subprocess
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Literal, Protocol, TypedDict
from urllib.parse import urlencode

from mz_relay.envelope import PLANNER_NOTICE_PROMPT
from mz_relay.errors import RelayError
from mz_relay.managed.keeper_client import ProcessIdentity

log = logging.getLogger(__name__)
SESSION = re.compile(r"ses_[A-Za-z0-9_-]{1,128}", re.ASCII)
MESSAGE = re.compile(r"msg_[A-Za-z0-9_-]{1,128}", re.ASCII)
STARTUP_S = 8.0
WAIT_S = 300.0
MAX_RESPONSE = 512 * 1024
MCP_STARTUP_S = 12.0
WATCHER_WAKE_PROMPT = (
    "Read pending ticket updates with board_watcher_notices. "
    "Open each ticket with board_get and acknowledge handled updates with board_watcher_ack."
)
INBOX_PROMPT = "Check for a Board reservation and Relay inbox messages as well."


class RelayMcpConfig(TypedDict):
    type: Literal["local"]
    command: list[str]
    cwd: str
    environment: dict[str, str]
    protocol: Literal["legacy"]
    codemode: Literal[False]


class SessionEndpoint(Protocol):
    def request(
        self,
        method: str,
        path: str,
        body: dict[str, object] | None = None,
        *,
        timeout: float = 5,
    ) -> object: ...


class OpenCodeServer:
    def __init__(self, process: subprocess.Popen[bytes], port: int, authorization: str) -> None:
        self.process = process
        self.port = port
        self.authorization = authorization
        self.approved_model: str | None = None
        self.relay_config: RelayMcpConfig | None = None

    @classmethod
    def start(cls, executable: Path, workspace: Path, env: Mapping[str, str]) -> OpenCodeServer:
        password = secrets.token_urlsafe(32)
        server_env = dict(env)
        server_env["OPENCODE_PASSWORD"] = password
        authorization = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
        process = subprocess.Popen(
            [str(executable), "serve", "--stdio", "--hostname", "127.0.0.1", "--port", "0"],
            cwd=workspace,
            env=server_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        server = cls(process, 0, authorization)
        try:
            server.port = server._read_port()
        except (OSError, TimeoutError, ValueError, RecursionError):
            server.close()
            raise OSError("OpenCode did not start a private wake listener") from None
        return server

    def _read_port(self) -> int:
        output = self.process.stdout
        assert output is not None
        raw = bytearray()
        end = time.monotonic() + STARTUP_S
        while b"\n" not in raw and len(raw) < 4096:
            if not select.select([output], [], [], max(0.0, end - time.monotonic()))[0]:
                raise TimeoutError("OpenCode listener timed out")
            chunk = os.read(output.fileno(), 4096 - len(raw))
            if not chunk:
                raise ValueError("missing OpenCode listener")
            raw.extend(chunk)
        reply = json.loads(raw.split(b"\n", 1)[0])
        url = reply.get("url") if isinstance(reply, dict) else None
        if not isinstance(url, str):
            raise ValueError("missing OpenCode listener URL")
        match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/?", url)
        if match is None or int(match[1]) > 65535:
            raise ValueError("invalid OpenCode listener")
        return int(match[1])

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, object] | None = None,
        *,
        timeout: float = 5,
    ) -> object:
        conn = HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        timer = None
        try:
            conn.connect()
            transport = conn.sock
            if transport is None:
                raise OSError("OpenCode socket missing after connect")

            def interrupt() -> None:
                try:
                    transport.shutdown(socket.SHUT_RDWR)
                except OSError:
                    log.debug("OpenCode wake socket closed before deadline")

            timer = threading.Timer(timeout, interrupt)
            timer.daemon = True
            timer.start()
            conn.request(
                method,
                path,
                None if body is None else json.dumps(body).encode(),
                {"Authorization": self.authorization, "Content-Type": "application/json"},
            )
            with conn.getresponse() as reply:
                if reply.status == 204 or (method == "GET" and reply.status == 404):
                    return None
                if not 200 <= reply.status < 300:
                    raise OSError("OpenCode rejected the wake operation")
                payload = reply.read(MAX_RESPONSE + 1)
                if len(payload) > MAX_RESPONSE:
                    raise ValueError("OpenCode wake response exceeded the limit")
                return json.loads(payload)["data"]
        except (HTTPException, ValueError, TypeError, KeyError, RecursionError):
            raise OSError("invalid OpenCode wake response") from None
        finally:
            if timer is not None:
                timer.cancel()
            conn.close()

    def close(self) -> None:
        if self.process.stdin is not None:
            with suppress(OSError):
                self.process.stdin.close()
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=1)
        finally:
            if self.process.stdout is not None:
                self.process.stdout.close()


def session_path(
    server: SessionEndpoint, workspace: Path, session: str, *, model: str | None = None
) -> str:
    if SESSION.fullmatch(session) is None or not workspace.is_absolute():
        raise RelayError("wake_session_unverified", "invalid OpenCode session or workspace")
    path = f"/api/session/{session}"
    item = server.request("GET", path)
    location = item.get("location") if isinstance(item, dict) else None
    if (
        not isinstance(item, dict)
        or item.get("id") != session
        or not isinstance(location, dict)
        or location.get("directory") != str(workspace)
        or item.get("parentID") is not None
    ):
        raise RelayError(
            "wake_session_unverified", "OpenCode session not in the authorized workspace"
        )
    if model is not None:
        provider, _, model_variant = model.partition("/")
        model_id, _, variant = model_variant.partition("#")
        selected = item.get("model")
        if not isinstance(selected, dict) or (
            selected.get("providerID"),
            selected.get("id"),
            selected.get("variant", "default"),
        ) != (provider, model_id, variant or "default"):
            raise RelayError(
                "wake_session_unverified", "OpenCode session does not use the enrolled model"
            )
    return path


def resume_session(
    server: SessionEndpoint,
    workspace: Path,
    session: str,
    message: str,
    *,
    planner: bool = True,
    model: str | None = None,
    relay_config: RelayMcpConfig | None = None,
) -> None:
    if MESSAGE.fullmatch(message) is None:
        raise ValueError("invalid OpenCode wake message ID")
    path = session_path(server, workspace, session, model=model)
    receipt = server.request("GET", f"{path}/message/{message}")
    if receipt is None:
        if relay_config is not None:
            _connect_relay(server, workspace, relay_config)
        notice_prompt = PLANNER_NOTICE_PROMPT if planner else WATCHER_WAKE_PROMPT
        receipt = server.request(
            "POST",
            f"{path}/prompt",
            {"id": message, "text": f"{notice_prompt} {INBOX_PROMPT}", "delivery": "queue"},
        )
    if not isinstance(receipt, dict) or (
        receipt.get("type"),
        receipt.get("id"),
        receipt.get("sessionID"),
    ) != ("user", message, session):
        raise OSError("OpenCode did not confirm the exact wake prompt")
    server.request("POST", f"/api/experimental/session/{session}/wait", timeout=WAIT_S)


def _connect_relay(server: SessionEndpoint, workspace: Path, config: RelayMcpConfig) -> None:
    query = urlencode({"location[directory]": str(workspace)})
    end = time.monotonic() + MCP_STARTUP_S
    server.request("PUT", f"/api/experimental/mcp/relay?{query}", {"config": config})
    while (remaining := end - time.monotonic()) > 0:
        servers = server.request("GET", f"/api/mcp?{query}", timeout=remaining)
        if isinstance(servers, list):
            for item in servers:
                if not isinstance(item, dict) or item.get("name") != "relay":
                    continue
                status = item.get("status")
                if not isinstance(status, dict) or status.get("status") == "pending":
                    continue
                if status.get("status") == "connected":
                    return
                raise OSError("OpenCode did not connect the workspace Relay MCP")
        time.sleep(min(0.1, remaining))
    raise OSError("OpenCode workspace Relay MCP startup timed out")


def launch_wake(
    server: OpenCodeServer, workspace: Path, session: str, message: str, *, planner: bool
) -> ProcessIdentity:
    identity = ProcessIdentity.capture(server.process.pid)
    if identity is None:
        server.close()
        raise ChildProcessError("OpenCode wake listener exited before launch")

    def run() -> None:
        try:
            resume_session(
                server,
                workspace,
                session,
                message,
                planner=planner,
                model=server.approved_model,
                relay_config=server.relay_config,
            )
        except (RelayError, OSError):
            log.warning("OpenCode wake turn failed", exc_info=True)
        finally:
            server.close()

    threading.Thread(target=run, name="opencode-wake-turn", daemon=True).start()
    return identity
