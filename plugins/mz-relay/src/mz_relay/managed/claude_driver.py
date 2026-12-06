"""Keeper-owned Claude Code headless stream for the locally verified CLI protocol."""

from __future__ import annotations

import json
import logging
import os
import re
import select
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from mz_relay.launcher import daemon_env, relay_command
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
    UsageSnapshot,
    incomplete_usage,
    safe_identifier,
    usage_count,
    wire_object,
)
from mz_relay.managed.keeper_client import private_directory, write_record
from mz_relay.managed.resources import ResolvedSkill
from mz_relay.paths import user_home
from mz_relay.roster import Harness, ToolMode

log = logging.getLogger(__name__)

_SUPPORTED_VERSIONS = ("2.1.332", "2.1.337")
_TERMINAL_RESULT_SUBTYPES = frozenset(
    {
        "success",
        "error_during_execution",
        "error_max_turns",
        "error_max_budget_usd",
        "error_max_structured_output_retries",
    }
)
_API_KEY = "ANTHROPIC_API_KEY"
_PLUGIN = "managed-relay"
_PEERS = "mcp__relay__peers"
_READ_TOOLS = ("Read", "Glob", "Grep")
_FRAME_BYTES = 1024 * 1024
_INPUT_S = 2.0  # Less than the keeper's control response timeout.
_BOOTSTRAP = (
    "Call the mcp__relay__peers tool once with no arguments to check the relay connection. "
    "Use only that tool in this turn. Then finish the turn."
)


class _ProtocolError(Exception):
    """A provider control or stream error safe to report without the underlying frame."""


def _objects(raw: object) -> Iterator[dict[str, object]]:
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                yield wire_object(item)


@dataclass(frozen=True, repr=False)
class _ClaudeLogin:
    email: str
    organization: str | None

    @classmethod
    def authenticate(cls, executable: Path, cwd: Path, env: Mapping[str, str]) -> _ClaudeLogin:
        try:
            output = subprocess.run(
                [str(executable), "--setting-sources", "", "auth", "status"],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=cwd,
                env=env,
                timeout=3,
            ).stdout
            status = wire_object(json.loads(output))
        except (OSError, subprocess.SubprocessError, ValueError):
            raise ValueError("Claude could not verify the account home; sign in again") from None
        email, organization = status.get("email"), status.get("orgName")
        if (
            status.get("loggedIn") is not True
            or status.get("authMethod") != "claude.ai"
            or status.get("apiProvider") != "firstParty"
            or status.get("configDirectory") != env["CLAUDE_CONFIG_DIR"]
            or not isinstance(email, str)
            or not email
        ):
            raise ValueError("Claude could not verify the account home; sign in again")
        return cls(email, organization if isinstance(organization, str) else None)

    def matches(self, account: Mapping[str, object]) -> bool:
        return (
            account.get("apiKeySource") in (None, "none")
            and bool(account.get("subscriptionType"))
            and account.get("email") == self.email
            and (self.organization is None or account.get("organization") == self.organization)
        )


@dataclass
class _Turn:
    token: str
    on_accept: Callable[[], None] | None = None
    replayed: bool = False
    done: bool = False
    usage_result: bool = False
    indexed_usage_result: int | None = None
    success: bool = False
    peers_id: str | None = None
    peers_ok: bool = False


class _Stream:
    def __init__(
        self,
        process: subprocess.Popen[bytes],
        reference: NativeSession,
        login: _ClaudeLogin | None = None,
    ) -> None:
        self.process = process
        self.reference = reference
        self.login = login
        self.state = threading.Condition()
        self.operations = threading.Lock()
        self.events: deque[DriverEvent] = deque(maxlen=OBSERVATION_LIMIT)
        self.turn: _Turn | None = None
        self.turn_generation = 0
        self._result_ids: set[UUID] = set()
        self.closed = False
        self.control_id: str | None = None
        self.control_reply: dict[str, object] | None = None
        self.model: str | None = None
        self.identity_verified = False
        self.usage: UsageSnapshot | None = None
        self.result_index = -1
        assert process.stdin is not None
        os.set_blocking(process.stdin.fileno(), False)
        self.output_drained = False
        self.reader = threading.Thread(target=self._read, daemon=True, name="claude-native-reader")
        self.reader.start()

    def wait(self, ready: Callable[[], bool], deadline: float) -> None:
        with self.state:
            self.state.wait_for(lambda: ready() or self.closed, max(0, deadline - time.monotonic()))
            if not ready():
                if self.closed:
                    raise _ProtocolError("Claude stream ended")
                raise TimeoutError("Claude stream operation timed out")

    def close_input(self) -> None:
        with self.state:
            self.closed = True
            assert self.process.stdin is not None
            self.process.stdin.close()
            self.state.notify_all()

    def send(self, frame: dict[str, object], deadline: float) -> None:
        stdin = self.process.stdin
        assert stdin is not None
        data = memoryview(json.dumps(frame, ensure_ascii=False).encode() + b"\n")
        with self.state:
            if self.closed:
                raise _ProtocolError("Claude stream ended")
            # Stop can close stdin while a probe is writing.
            fd = os.dup(stdin.fileno())
        written = 0
        try:
            while data:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                    if written:
                        # A partial JSONL frame makes this transport unusable.
                        self.close_input()
                    raise TimeoutError("Claude stream write timed out")
                try:
                    count = os.write(fd, data)
                except BlockingIOError:
                    continue
                except OSError:
                    self.close_input()
                    raise
                written += count
                data = data[count:]
        finally:
            os.close(fd)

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

    def submit(
        self, body: str, deadline: float, *, on_accept: Callable[[], None] | None = None
    ) -> _Turn:
        self.wait(lambda: self.turn is None or self.turn.done, deadline)
        turn = _Turn(str(uuid4()), on_accept=on_accept)
        with self.state:
            self.turn = turn
            self.turn_generation += 1
        try:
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
        except TimeoutError:
            with self.state:
                if not self.closed:
                    self.turn = None
            raise
        return turn

    def _read(self) -> None:
        assert self.process.stdout is not None
        complete = True
        try:
            with self.process.stdout as output:
                while raw := output.readline(_FRAME_BYTES + 1):
                    if len(raw) > _FRAME_BYTES:
                        complete = False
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
                        complete = False
                        log.debug("Claude returned a malformed native frame")
        except OSError:
            log.debug("Claude native output closed during read")
        else:
            with self.state:
                turn = self.turn
                if (
                    self.identity_verified
                    and turn is not None
                    and turn.replayed
                    and not (turn.done or turn.usage_result)
                ):
                    self.usage = incomplete_usage(self.usage)
                self.output_drained = complete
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
            key_source = frame.get("apiKeySource")
            verified_source = (
                key_source == _API_KEY if self.login is None else key_source in (None, "none")
            )
            self.identity_verified = (
                self.model is not None
                and frame.get("model") == self.model
                and verified_source
                and frame.get("permissionMode") == "dontAsk"
            )
            if self.identity_verified:
                self.events.append(DriverEvent("model", self.model))
            return
        turn = self.turn
        if frame.get("parent_tool_use_id") is not None:
            return
        if kind == "result":
            self._observe_result(frame, turn)
            return
        if turn is None:
            return
        if kind == "user" and frame.get("isReplay") is True and frame.get("uuid") == turn.token:
            if not turn.replayed and turn.on_accept is not None:
                turn.on_accept()
            turn.replayed = True
            return
        if turn.done:
            return
        if kind in ("user", "assistant"):
            self._observe_content(wire_object(frame.get("message")), turn)

    def _observe_result(self, frame: dict[str, object], turn: _Turn | None) -> None:
        if frame.get("isReplay", False) is not False:
            return
        raw_id = frame.get("uuid")
        if raw_id is not None:
            if not isinstance(raw_id, str) or len(raw_id) != 36:
                return
            try:
                result_id = UUID(raw_id)
            except ValueError:
                return
            if result_id in self._result_ids:
                return
            # Remember early results too, so a repeat after input replay cannot finish a turn.
            self._result_ids.add(result_id)
        if turn is None or turn.done or not turn.replayed:
            return
        input_id = frame.get("user_message_uuid")
        if "user_message_uuids" in frame:
            inputs = frame["user_message_uuids"]
            if not isinstance(inputs, list) or turn.token not in inputs:
                return
            if input_id is not None and input_id not in inputs:
                return
        elif input_id != turn.token:
            return
        is_error, subtype = frame.get("is_error"), frame.get("subtype")
        valid = (
            isinstance(is_error, bool)
            and isinstance(subtype, str)
            and subtype in _TERMINAL_RESULT_SUBTYPES
        )
        index = usage_count(frame.get("result_index"))
        if index is not None and index <= self.result_index:
            # A fuller copy can prove completion of this turn without adding the delta again.
            if raw_id is None or index != self.result_index or index != turn.indexed_usage_result:
                return
        elif self.identity_verified and (raw_id is not None or index is not None):
            if index is None or index != self.result_index + 1:
                self.usage = incomplete_usage(self.usage)
            if index is not None:
                self.result_index = index
            self._observe_usage(frame.get("model_usage_since_last_result") if valid else None)
            turn.usage_result = valid
            if valid:
                turn.indexed_usage_result = index
        # A numeric result can account for an exact input, but idle needs the UUID proof.
        if not valid or raw_id is None:
            return
        turn.done = True
        self.turn_generation += 1
        turn.success = not is_error and subtype == "success"
        if not turn.success:
            self.events.append(DriverEvent("native_turn_failed"))

    def _observe_usage(self, raw: object) -> None:
        # In 2.1.332 the result writer drains this delta from the headless cost
        # ledger. Both result.usage and modelUsage are running totals.
        if isinstance(raw, dict) and not raw:
            return
        if not isinstance(raw, dict):
            self.usage = UsageSnapshot(input_incomplete=True, output_incomplete=True)
            return
        # A gap cannot be repaired by a later delta. Keep each counter disabled
        # independently once its session total becomes unknown.
        previous = self.usage or UsageSnapshot(0, 0)
        input_tokens = previous.input_tokens
        output_tokens = previous.output_tokens
        capacity = None
        for model, entry in wire_object(raw).items():
            counts = wire_object(entry) if isinstance(entry, dict) else {}
            uncached = usage_count(counts.get("inputTokens"))
            cached = usage_count(counts.get("cacheReadInputTokens"))
            written = usage_count(counts.get("cacheCreationInputTokens"))
            output = usage_count(counts.get("outputTokens"))
            if input_tokens is None or uncached is None or cached is None or written is None:
                input_tokens = None
            else:
                input_tokens = usage_count(input_tokens + uncached + cached + written)
            output_tokens = (
                usage_count(output_tokens + output)
                if output_tokens is not None and output is not None
                else None
            )
            if model == self.model:
                capacity = usage_count(counts.get("contextWindow")) or None
        self.usage = UsageSnapshot(
            input_tokens,
            output_tokens,
            context_capacity=capacity,
            input_incomplete=input_tokens is None,
            output_incomplete=output_tokens is None,
        )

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


def _managed_command(request: LaunchRequest, reference: str) -> list[str]:
    profile = request.profile
    tools: tuple[str, ...] = _READ_TOOLS
    read_only = profile.tools is ToolMode.READ_ONLY or profile.scope is ProfileScope.READ_ONLY
    if not read_only:
        tools += ("Edit", "Write", "Skill")
    if request.web_research:
        tools += ("WebSearch", "WebFetch")
    permissions = {
        "defaultMode": "dontAsk",
        "allow": [*tools, "mcp__relay__*"],
        "deny": ["Bash", "Edit", "Write", "NotebookEdit", "Agent", "Skill"] if read_only else [],
    }
    settings: dict[str, object] = {"permissions": permissions}
    if profile.account == "env" and not request.web_research:
        auth_flag = "--bare"
    else:
        # Bare mode omits the native login and the web tools.
        auth_flag = "--no-session-persistence"
        settings.update(disableAllHooks=True, autoMemoryEnabled=False)
    relay, *relay_args = relay_command("mcp", "--harness", "claude")
    command = [
        str(profile.executable),
        "-p",
        auth_flag,
        "--verbose",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--replay-user-messages",
        "--session-id",
        reference,
        "--model",
        profile.model,
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--permission-mode",
        "dontAsk",
        "--tools",
        ",".join(tools),
        "--settings",
        json.dumps(settings),
        "--mcp-config",
        json.dumps(
            {
                "mcpServers": {
                    "relay": {
                        "command": relay,
                        "args": relay_args,
                        "env": {_API_KEY: ""},
                    }
                }
            }
        ),
    ]
    return command


def _stage_resources(
    request: LaunchRequest, directory: Path
) -> tuple[dict[str, ResolvedSkill], list[str]]:
    plugin = directory / "plugin"
    skills: dict[str, ResolvedSkill] = {}
    context = [guide.content for guide in request.resources.guides]
    for skill in request.resources.skills:
        if skill.mode is SkillMode.REQUEST:
            context.append(skill.content)
            continue
        name = (
            skill.path.parent.name
            if "/" in skill.reference or skill.reference.endswith(".md")
            else skill.reference.rsplit(":", 1)[-1]
        )
        if re.fullmatch(r"[a-z0-9-]{1,64}", name) is None or name in skills:
            if skill.required:
                raise ValueError("Claude cannot preload an invalid or duplicate skill name")
            log.warning("Claude skipped an optional skill with an invalid or duplicate name")
            continue
        skills[name] = skill
        # Plugin discovery exposes the command; the startup context carries its body.
        context.append(skill.content)
    flags: list[str] = []
    if skills:
        manifest = plugin / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir(mode=0o700, parents=True)
        write_record(manifest, json.dumps({"name": _PLUGIN, "version": "1.0.0"}).encode())
        for name, skill in skills.items():
            path = plugin / "skills" / name / "SKILL.md"
            path.parent.mkdir(mode=0o700, parents=True)
            write_record(path, skill.content.encode())
        flags.extend(("--plugin-dir", str(plugin)))
    if context:
        prompt = directory / "managed-context.md"
        write_record(prompt, "\n\n".join(context).encode())
        flags.extend(("--append-system-prompt-file", str(prompt)))
    return skills, flags


class ClaudeDriver:
    """One streaming subprocess, attached by its original keeper and explicit session ID."""

    def __init__(self) -> None:
        self._stream: _Stream | None = None
        self._validated: HarnessProfile | None = None
        self._version: str | None = None
        self._skills: dict[str, ResolvedSkill] = {}
        self._prompt = ""
        self._profile: HarnessProfile | None = None

    def validate(self, profile: HarnessProfile) -> DriverCapabilities:
        if profile.harness is not Harness.CLAUDE or not safe_identifier(profile.model, 80):
            raise ValueError("invalid Claude profile or model identifier")
        account = Path(profile.account)
        if profile.account != "env" and (not account.is_absolute() or not account.is_dir()):
            raise ValueError("Claude account must be env or an existing absolute config directory")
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
                raise ValueError("cannot inspect the configured Claude executable") from None
            version, _, product = banner.partition(" ")
            if version not in _SUPPORTED_VERSIONS or product != "(Claude Code)":
                raise ValueError("Claude Code version is unsupported for managed streams")
            self._validated = profile
            self._version = version
        return DriverCapabilities(
            native_preload=True,
            delivery=True,
            inspection=True,
            readiness_probe=True,
            turn_activity=True,
        )

    def start(self, request: LaunchRequest) -> NativeSession:
        if self._stream is not None:
            raise ValueError("Claude attempt has already started")
        request.check_executable()
        self.validate(request.profile)
        if request.auth_file is None:
            raise ValueError("Claude launch requires an attempt capability")
        directory = request.auth_file.parent / "claude"
        env = daemon_env(os.environ, user_home())
        login = None
        if request.profile.account == "env":
            key = os.environ.get(_API_KEY) if _API_KEY in request.profile.environment else None
            if not key:
                raise ValueError("Claude profile requires an explicitly supplied Anthropic API key")
            env.update(CLAUDE_CONFIG_DIR=str(directory), ANTHROPIC_API_KEY=key)
        else:
            env["CLAUDE_CONFIG_DIR"] = str(Path(request.profile.account).resolve(strict=True))
            login = _ClaudeLogin.authenticate(
                request.profile.executable, request.workspace.path, env
            )
        with private_directory(request.auth_file.parent):
            directory.mkdir(mode=0o700)
            self._skills, flags = _stage_resources(request, directory)
        reference = str(uuid4())
        env.update(request.auth_environment())
        command = [*_managed_command(request, reference), *flags]
        request.check_executable()
        child = subprocess.Popen(
            command,
            cwd=request.workspace.path,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        session = NativeSession(reference, child.pid)
        self._prompt = request.initial_prompt
        self._profile = request.profile
        self._stream = _Stream(child, session, login)
        log.info("started keeper-owned Claude stream")
        return session

    def attach(self, reference: NativeSession) -> bool:
        stream = self._stream
        return (
            stream is not None
            and stream.reference == reference
            and not stream.closed
            and stream.process.poll() is None
        )

    def inspect(self, reference: NativeSession) -> DriverInspection:
        stream = self._stream
        if stream is None or stream.reference != reference:
            return DriverInspection(False)
        with stream.state:
            running = self.attach(reference)
            activity = None
            if running and stream.identity_verified:
                activity = TurnActivity(
                    stream.turn_generation, stream.turn is not None and not stream.turn.done
                )
            return DriverInspection(
                running,
                tuple(stream.events),
                activity=activity,
                usage=stream.usage if stream.identity_verified else None,
                model=stream.model if stream.identity_verified else None,
            )

    def drain_usage(self, reference: NativeSession, timeout_s: float) -> bool:
        stream = self._stream
        if stream is None or stream.reference != reference or stream.process.poll() is None:
            return False
        stream.reader.join(timeout_s)
        return not stream.reader.is_alive() and stream.output_drained

    def deliver(self, request: DeliveryRequest) -> DeliveryAcceptance:
        stream = self._stream
        if stream is None or not self.attach(request.session):
            return DeliveryAcceptance.UNSUPPORTED
        if not stream.operations.acquire(blocking=False):
            return DeliveryAcceptance.REJECTED
        try:
            if not stream.identity_verified:
                return DeliveryAcceptance.REJECTED
            deadline = time.monotonic() + _INPUT_S
            try:
                stream.wait(lambda: stream.turn is None or stream.turn.done, deadline)
            except (TimeoutError, _ProtocolError):
                return DeliveryAcceptance.REJECTED
            try:
                turn = stream.submit(request.body, deadline, on_accept=request.on_accept)
            except TimeoutError:
                return DeliveryAcceptance.UNKNOWN if stream.closed else DeliveryAcceptance.REJECTED
            except (_ProtocolError, OSError, ValueError):
                return DeliveryAcceptance.UNKNOWN
            try:
                stream.wait(lambda: turn.replayed, deadline)
            except (TimeoutError, _ProtocolError):
                return DeliveryAcceptance.UNKNOWN
            return DeliveryAcceptance.ACCEPTED
        finally:
            stream.operations.release()

    def _initialize(self, stream: _Stream, deadline: float) -> None:
        profile = self._profile
        assert profile is not None
        hello = stream.control("initialize", deadline)
        account = wire_object(hello.get("account"))
        if stream.login is None:
            valid_auth = account.get("apiKeySource") == _API_KEY
            auth_method = "anthropic_api_key"
        else:
            valid_auth = stream.login.matches(account)
            auth_method = "claude_login_home"
        if (
            hello.get("current_permission_mode") != "dontAsk"
            or hello.get("claude_code_version") != self._version
            or account.get("apiProvider") != "firstParty"
            or not valid_auth
        ):
            raise _ProtocolError("Claude profile or permissions are unavailable")
        resolved = None
        for entry in _objects(hello.get("models")):
            if profile.model in (entry.get("value"), entry.get("resolvedModel")):
                model = entry.get("resolvedModel", profile.model)
                if isinstance(model, str) and safe_identifier(model, 80):
                    resolved = model
                    break
        if resolved is None:
            raise _ProtocolError("Claude model is unavailable")
        commands = {
            entry.get("name")
            for entry in _objects(hello.get("commands"))
            if isinstance(entry.get("name"), str)
        }
        missing = {name for name in self._skills if f"{_PLUGIN}:{name}" not in commands}
        if any(self._skills[name].required for name in missing):
            raise _ProtocolError("Claude did not load the configured skill plugin")
        with stream.state:
            stream.model = resolved
            stream.events.append(DriverEvent("profile_auth", auth_method))
            for skill in self._skills:
                kind = "skill_unavailable" if skill in missing else "skill_available"
                stream.events.append(DriverEvent(kind, skill))

    def _discovery(self, stream: _Stream, deadline: float) -> None:
        while time.monotonic() < deadline:
            status = stream.control("mcp_status", deadline)
            servers = list(_objects(status.get("mcpServers")))
            if stream.login is not None and any(item.get("name") != "relay" for item in servers):
                raise _ProtocolError("Claude account home exposed an unmanaged MCP server")
            for item in servers:
                if item.get("name") != "relay":
                    continue
                if item.get("status") == "connected":
                    return
                if item.get("status") in ("failed", "needs-auth", "disabled"):
                    raise _ProtocolError("Claude could not connect to the relay MCP server")
            time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        raise TimeoutError("Claude relay discovery timed out")

    def probe(self, request: ProbeRequest) -> bool:
        stream = self._stream
        if stream is None or not self.attach(request.session):
            return False
        if not stream.operations.acquire(timeout=max(0, request.deadline - time.monotonic())):
            raise TimeoutError("Claude native session is busy")
        try:
            stream.wait(lambda: stream.turn is None or stream.turn.done, request.deadline)
            if stream.model is None:
                self._initialize(stream, request.deadline)
            if request.refresh:
                for enabled in (False, True):
                    stream.control(
                        "mcp_toggle", request.deadline, serverName="relay", enabled=enabled
                    )
            self._discovery(stream, request.deadline)
            turn = stream.submit(_BOOTSTRAP, request.deadline)
            stream.wait(lambda: turn.done, request.deadline)
            if not (turn.success and turn.peers_ok and stream.identity_verified):
                return False
            if self._prompt:
                stream.submit(self._prompt, request.deadline)
                self._prompt = ""
            return True
        except TimeoutError:
            raise
        except (_ProtocolError, OSError, ValueError):
            with stream.state:
                stream.events.append(DriverEvent("native_probe_failed"))
            log.warning("Claude native readiness could not be established")
            return False
        finally:
            stream.operations.release()

    def stop(self, reference: NativeSession) -> None:
        stream = self._stream
        if stream is None or stream.reference != reference:
            raise ValueError("Claude native session reference does not match")
        child = stream.process
        child.terminate()
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=1)
        stream.close_input()
