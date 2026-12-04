"""Keeper-owned OpenCode 2.4.2 V2 lease and session."""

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
from contextlib import suppress
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import quote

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
from mz_relay.paths import user_home, xdg_base
from mz_relay.roster import Harness, ToolMode

log = logging.getLogger(__name__)

_PROMPT_REJECTED = frozenset({400, 401, 403, 404, 422})
_MCP = "mz_relay"
_PEERS = f"{_MCP}_peers"
_BOOTSTRAP = f"Call {_PEERS} once with no arguments, then end this turn. Do not use other tools."
_IO_S = 2.0
_START_S = 15.0
_MAX_RESPONSE = 4 * 1024 * 1024
_READ_ACTIONS = ("read", "glob", "grep", "list", "skill", f"{_MCP}_*")


class _NativeError(RuntimeError):
    def __init__(self, status: int = 0) -> None:
        super().__init__(f"OpenCode V2 request failed (status {status})")
        self.status = status


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("OpenCode native operation timed out")
    return remaining


def _model(selector: str) -> dict[str, str]:
    match = re.fullmatch(r"([^/#\s]+)/([^#\s]+)(?:#([^#\s]+))?", selector)
    if match is None:
        raise ValueError("OpenCode requires a provider/model selector with an optional #variant")
    result = {"providerID": match[1], "id": match[2]}
    if match[3]:
        result["variant"] = match[3]
    return result


def _environment(profile: HarnessProfile) -> dict[str, str]:
    relay = daemon_env(os.environ, user_home())
    for name in profile.environment:
        if name in ENV_NAMES or name.startswith("LC_"):
            continue
        if name == "HOME" or name.startswith(("OPENCODE_", "XDG_", "MZ_RELAY_")):
            raise ValueError("OpenCode profile requests a reserved environment variable")
        if name not in os.environ:
            continue
        relay[name] = os.environ[name]
    return relay


def _config(request: LaunchRequest, root: Path) -> tuple[dict[str, object], tuple[str, ...]]:
    skills = root / "skills"
    preload: list[str] = []
    seen: set[str] = set()
    for skill in request.resources.skills:
        name = skill.reference
        if "/" in name or name.endswith(".md"):
            name = skill.path.parent.name if skill.path.name == "SKILL.md" else skill.path.stem
        else:
            name = name.rsplit(":", 1)[-1]
        if not safe_identifier(name, 100) or name in {".", ".."} or "/" in name or name in seen:
            raise ValueError("OpenCode requires unique scoped skill names")
        seen.add(name)
        path = skills / name
        path.mkdir(parents=True, mode=0o700)
        (path / "SKILL.md").write_text(skill.content, encoding="utf-8")
        if skill.mode is SkillMode.PRELOAD:
            preload.append(name)

    instructions: list[str] = []
    for index, guide in enumerate(request.resources.guides):
        path = root / f"guide-{index}.md"
        path.write_text(guide.content, encoding="utf-8")
        instructions.append(str(path))

    home = user_home()
    relay = daemon_env(os.environ, home)
    for key, default in (
        ("XDG_CONFIG_HOME", home / ".config"),
        ("XDG_STATE_HOME", home / ".local" / "state"),
    ):
        relay[key] = str(xdg_base(os.environ, key, default))
    relay.update(request.auth_environment())
    return {
        "automations": False,
        "share": "disabled",
        "update": "disable",
        "skills": [str(skills)] if seen else [],
        "instructions": instructions,
        "mcp": {
            "servers": {
                _MCP: {
                    "type": "local",
                    "command": relay_command("mcp", "--harness", "opencode"),
                    "cwd": str(request.workspace.path),
                    "environment": relay,
                    "codemode": False,
                    "protocol": "legacy",
                }
            }
        },
    }, tuple(preload)


class OpenCodeDriver:
    """Reattach to the explicit native session while its keeper holds the private lease."""

    def __init__(self) -> None:
        self._process: subprocess.Popen[bytes] | None = None
        self._session: NativeSession | None = None
        self._port = 0
        self._authorization = ""
        self._workspace: Path | None = None
        self._initial = ""
        self._preload: tuple[str, ...] = ()
        self._transition = threading.Lock()

    def validate(self, profile: HarnessProfile) -> DriverCapabilities:
        if profile.harness is not Harness.OPENCODE or profile.account != "env":
            raise ValueError("OpenCode requires account='env' and scoped environment credentials")
        _model(profile.model)
        try:
            version = subprocess.run(
                [profile.executable, "--version"],
                env=_environment(profile),
                capture_output=True,
                timeout=_IO_S,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            raise ValueError("could not verify the OpenCode executable version") from None
        if version.stdout.strip() not in {b"opencode v2.4.2", b"2.4.2", b"v2.4.2"}:
            raise ValueError("managed OpenCode requires verified V2 version 2.4.2")
        return DriverCapabilities(
            native_preload=True, delivery=True, inspection=True, readiness_probe=True
        )

    def start(self, request: LaunchRequest) -> NativeSession:
        if self._process is not None:
            raise ValueError("OpenCode lease has already been started")
        request.check_executable()
        self.validate(request.profile)
        if request.auth_file is None:
            raise ValueError("OpenCode launch requires an attempt capability file")
        root = request.auth_file.parent / "native-opencode"
        root.mkdir(mode=0o700)
        config, self._preload = _config(request, root)
        env = _environment(request.profile)
        password = secrets.token_urlsafe(32)
        env.update(
            HOME=str(root),
            XDG_DATA_HOME=str(root / "data"),
            XDG_CONFIG_HOME=str(root / "config"),
            XDG_CACHE_HOME=str(root / "cache"),
            XDG_STATE_HOME=str(root / "state"),
            OPENCODE_CONFIG_PROJECT_DISABLE="1",
            OPENCODE_DISABLE_CLAUDE_CODE="1",
            OPENCODE_CONFIG_CONTENT=json.dumps(config),
            OPENCODE_PASSWORD=password,
        )
        self._authorization = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()
        self._workspace = request.workspace.path
        self._initial = request.initial_prompt
        request.check_executable()
        process = subprocess.Popen(
            [
                request.profile.executable,
                "serve",
                "--stdio",
                "--hostname",
                "127.0.0.1",
                "--port",
                "0",
            ],
            cwd=self._workspace,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._process = process
        deadline = time.monotonic() + _START_S
        try:
            self._port = self._listener(process, deadline)
            body: dict[str, object] = {
                "location": {"directory": str(self._workspace)},
                "model": _model(request.profile.model),
            }
            if (
                request.profile.scope is ProfileScope.READ_ONLY
                or request.profile.tools is ToolMode.READ_ONLY
            ):
                body["permissions"] = [
                    {"action": "*", "resource": "*", "effect": "deny"},
                    *(
                        {"action": action, "resource": "*", "effect": "allow"}
                        for action in _READ_ACTIONS
                    ),
                ]
            created = wire_object(self._api("POST", "/api/session", body=body, deadline=deadline))
            reference = wire_text(created["id"])
            if not reference.startswith("ses") or not self._matches(created, reference):
                raise _NativeError()
            self._session = NativeSession(reference, process.pid)
        except (OSError, HTTPException, ValueError, KeyError, _NativeError):
            self._close(process)
            raise RuntimeError("could not start a bound OpenCode V2 session") from None
        log.info("started managed OpenCode V2 session for profile %s", request.profile.id)
        return self._session

    @staticmethod
    def _listener(process: subprocess.Popen[bytes], deadline: float) -> int:
        assert process.stdout is not None
        raw = bytearray()
        while b"\n" not in raw and len(raw) < 4096:
            if not select.select([process.stdout], [], [], _remaining(deadline))[0]:
                raise TimeoutError("OpenCode listener startup timed out")
            chunk = os.read(process.stdout.fileno(), 4096 - len(raw))
            if not chunk:
                raise _NativeError()
            raw.extend(chunk)
        url = wire_text(wire_object(json.loads(raw.split(b"\n", 1)[0]))["url"])
        match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/?", url)
        if match is None or int(match[1]) > 65535:
            raise _NativeError()
        return int(match[1])

    def _api(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        deadline: float | None = None,
    ) -> object:
        end = deadline if deadline is not None else time.monotonic() + _IO_S
        conn = HTTPConnection("127.0.0.1", self._port, timeout=_remaining(end))
        timer = None
        try:
            conn.connect()
            transport = conn.sock
            if transport is None:
                raise _NativeError()

            def interrupt() -> None:
                try:
                    transport.shutdown(socket.SHUT_RDWR)
                except OSError:
                    log.debug("OpenCode request socket already closed at deadline")

            # The socket timeout measures inactivity, so also interrupt a slow active response.
            timer = threading.Timer(_remaining(end), interrupt)
            timer.daemon = True
            timer.start()
            conn.request(
                method,
                path,
                None if body is None else json.dumps(body).encode(),
                {"Authorization": self._authorization, "Content-Type": "application/json"},
            )
            with conn.getresponse() as response:
                _remaining(end)
                if response.status == 204:
                    return None
                if not 200 <= response.status < 300:
                    raise _NativeError(response.status)
                raw = response.read(_MAX_RESPONSE + 1)
                _remaining(end)
                if len(raw) > _MAX_RESPONSE:
                    raise _NativeError()
                return wire_object(json.loads(raw))["data"]
        except TimeoutError:
            raise TimeoutError("OpenCode native operation timed out") from None
        except (OSError, HTTPException, KeyError, ValueError, RecursionError):
            _remaining(end)
            raise _NativeError() from None
        finally:
            if timer is not None:
                timer.cancel()
            conn.close()

    def _owns(self, reference: NativeSession) -> bool:
        return (
            self._session == reference
            and self._process is not None
            and self._process.poll() is None
        )

    def _matches(self, data: dict[str, object], reference: str) -> bool:
        return data.get("id") == reference and wire_object(data.get("location")).get(
            "directory"
        ) == str(self._workspace)

    def attach(self, reference: NativeSession) -> bool:
        if not self._owns(reference):
            return False
        try:
            return self._matches(
                wire_object(self._api("GET", self._path(reference))), reference.reference
            )
        except (_NativeError, TimeoutError, ValueError):
            return False

    @staticmethod
    def _path(reference: NativeSession) -> str:
        return "/api/session/" + quote(reference.reference, safe="")

    def _prompt(
        self,
        session: NativeSession,
        text: str,
        *,
        deadline: float | None = None,
    ) -> None:
        message = "msg_" + secrets.token_hex(16)
        body: dict[str, object] = {"id": message, "text": text, "delivery": "queue"}
        if self._preload:
            body["skills"] = [{"id": skill} for skill in self._preload]
        result = wire_object(
            self._api("POST", self._path(session) + "/prompt", body=body, deadline=deadline)
        )
        if (result.get("type"), result.get("id"), result.get("sessionID")) != (
            "user",
            message,
            session.reference,
        ):
            raise _NativeError()

    def deliver(self, request: DeliveryRequest) -> DeliveryAcceptance:
        if not self._transition.acquire(blocking=False):
            return DeliveryAcceptance.REJECTED
        try:
            if not self._owns(request.session):
                return DeliveryAcceptance.REJECTED
            self._prompt(request.session, request.body)
        except _NativeError as error:
            if error.status in _PROMPT_REJECTED:
                log.debug("OpenCode rejected native delivery with status %d", error.status)
                return DeliveryAcceptance.REJECTED
            return DeliveryAcceptance.UNKNOWN
        except (TimeoutError, ValueError):
            return DeliveryAcceptance.UNKNOWN
        finally:
            self._transition.release()
        return DeliveryAcceptance.ACCEPTED

    def _tools(
        self, session: NativeSession, *, deadline: float | None = None
    ) -> list[tuple[str, DriverEvent]]:
        messages = self._api(
            "GET",
            self._path(session) + "/message?type=assistant&limit=16&order=desc",
            deadline=deadline,
        )
        results: list[tuple[str, DriverEvent]] = []
        for message in reversed(wire_items(messages)):
            item = wire_object(message)
            for part in map(wire_object, wire_items(item["content"])):
                if part.get("type") != "tool":
                    continue
                status = wire_object(part["state"]).get("status")
                if status in ("running", "completed", "error"):
                    name = part.get("name")
                    # Unknown provider-generated identifiers may contain sensitive strings.
                    tool = (
                        name if isinstance(name, str) and name in (_PEERS, *_READ_ACTIONS) else None
                    )
                    results.append((wire_text(item["id"]), DriverEvent(f"tool.{status}", tool)))
        return results

    def inspect(self, reference: NativeSession) -> DriverInspection:
        if not self._owns(reference):
            return DriverInspection(False)
        try:
            events = tuple(event for _, event in self._tools(reference)[-OBSERVATION_LIMIT:])
        except (_NativeError, TimeoutError, KeyError, ValueError):
            events = ()
        return DriverInspection(self._owns(reference), events)

    def probe(self, request: ProbeRequest) -> bool:
        if not self._transition.acquire(timeout=_remaining(request.deadline)):
            raise TimeoutError("OpenCode probe could not acquire the session")
        try:
            return self._probe(request)
        except (_NativeError, KeyError, ValueError):
            log.warning("OpenCode V2 MCP readiness probe failed")
            return False
        finally:
            self._transition.release()

    def _probe(self, request: ProbeRequest) -> bool:
        session, deadline = request.session, request.deadline
        if not self._owns(session):
            return False
        wait = "/api/experimental/session/" + quote(session.reference, safe="") + "/wait"
        self._api("POST", wait, deadline=deadline)
        if request.refresh:
            mcp = f"/api/experimental/mcp/{_MCP}"
            self._api("POST", mcp + "/disconnect", deadline=deadline)
            self._api("POST", mcp + "/connect", deadline=deadline)
        while True:
            catalog = wire_items(self._api("GET", "/api/mcp", deadline=deadline))
            status = next(
                (
                    wire_object(server["status"])["status"]
                    for server in map(wire_object, catalog)
                    if server.get("name") == _MCP
                ),
                None,
            )
            if status == "connected":
                break
            # OpenCode may return an empty catalog while its location plugins settle.
            if status not in (None, "pending"):
                return False
            time.sleep(min(0.05, _remaining(deadline)))
        if self._preload:
            skills = wire_items(self._api("GET", "/api/skill", deadline=deadline))
            ids = {wire_text(wire_object(skill)["id"]) for skill in skills}
            if not set(self._preload) <= ids:
                return False
        before = {message for message, _ in self._tools(session, deadline=deadline)}
        self._prompt(session, _BOOTSTRAP, deadline=deadline)
        self._api("POST", wait, deadline=deadline)
        ready = any(
            message not in before and event == DriverEvent("tool.completed", _PEERS)
            for message, event in self._tools(session, deadline=deadline)
        )
        if ready and self._initial:
            initial, self._initial = self._initial, ""
            try:
                self._prompt(session, initial, deadline=deadline)
            except _NativeError as error:
                if error.status in _PROMPT_REJECTED:
                    self._initial = initial
                raise
        return ready

    def stop(self, reference: NativeSession) -> None:
        if reference != self._session or self._process is None:
            raise ValueError("cannot stop an unbound OpenCode session")
        # Closing the lease also cancels an in-flight probe without waiting for its deadline.
        self._close(self._process)

    @staticmethod
    def _close(process: subprocess.Popen[bytes]) -> None:
        if process.stdin is not None:
            with suppress(OSError):
                process.stdin.close()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
        finally:
            if process.stdout is not None:
                process.stdout.close()
