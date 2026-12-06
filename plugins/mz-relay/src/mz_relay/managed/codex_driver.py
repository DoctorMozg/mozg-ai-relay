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
    TurnActivity,
    UsageSnapshot,
    safe_identifier,
    usage_count,
    wire_items,
    wire_object,
    wire_text,
)
from mz_relay.managed.keeper_client import ProcessIdentity, encode, read_record, write_record
from mz_relay.managed.resources import ResolvedSkill, ResourceError, _read_file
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


class _Unsent(TimeoutError):
    """The write deadline elapsed before any of this request was submitted."""


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Codex App Server deadline exceeded")
    return remaining


def _cumulative_count(value: object, previous: int | None) -> int | None:
    count = usage_count(value)
    if count is None:
        return previous
    return count if previous is None else max(count, previous)


class _AppServer:
    def __init__(self, request: LaunchRequest, env: dict[str, str]) -> None:
        request.check_executable()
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
        self._stop_lock = threading.Lock()
        self._input_usable = True
        self._lock = threading.Lock()
        self._next_id = 0
        self._pending: dict[int, Future[Wire]] = {}
        self._closed = False
        self._shutdown_started = False
        self.thread_id: str | None = None
        self._events: deque[DriverEvent] = deque(maxlen=OBSERVATION_LIMIT)
        self._usage: UsageSnapshot | None = None
        self._model: str | None = None
        self._output_drained = False
        self._turn_lock = threading.Lock()
        self._turns: set[str] = set()
        self._early_completions: deque[str] = deque(maxlen=OBSERVATION_LIMIT)
        self._submitting = False
        self._turn_unknown = False
        self._turn_generation = 0
        self._reader = threading.Thread(
            target=self._read, args=(self.process.stdout,), name="codex-app-server", daemon=True
        )
        self._reader.start()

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

    def register_thread(self, thread_id: str, model: str) -> None:
        with self._lock:
            self._model = model
            self.thread_id = thread_id
            self._events.append(DriverEvent("thread/configured"))

    def start_turn(self, params: Wire, deadline: float) -> Wire:
        with self._turn_lock:
            with self._lock:
                self._submitting = True
                self._turn_generation += 1
            turn_id = None
            definitive_refusal = False
            try:
                result = self.call("turn/start", params, deadline)
                candidate = wire_object(result.get("turn")).get("id")
                if isinstance(candidate, str) and safe_identifier(candidate, 256):
                    turn_id = candidate
                return result
            except _Unsent:
                definitive_refusal = True
                raise
            except _Rejected as exc:
                definitive_refusal = exc.definitive
                raise
            finally:
                with self._lock:
                    if turn_id is not None:
                        if turn_id not in self._early_completions:
                            self._turns.add(turn_id)
                    elif not definitive_refusal:
                        self._turn_unknown = True
                    self._early_completions.clear()
                    self._submitting = False
                    self._turn_generation += 1

    def _running(self) -> bool:
        return not self._closed and self._input_usable and self.process.poll() is None

    def running(self) -> bool:
        with self._lock:
            return self._running()

    def inspect(self) -> DriverInspection:
        with self._lock:
            busy = self._submitting or self._turn_unknown or bool(self._turns)
            activity = TurnActivity(self._turn_generation, busy)
            return DriverInspection(
                self._running(), tuple(self._events), activity, usage=self._usage, model=self._model
            )

    def drain_usage(self, timeout_s: float) -> bool:
        if self.process.poll() is None:
            return False
        self._reader.join(timeout_s)
        return not self._reader.is_alive() and self._output_drained

    def _observe_usage(self, value: object) -> None:
        if not isinstance(value, dict):
            return
        usage = wire_object(value)
        raw_total = usage.get("total")
        raw_last = usage.get("last")
        total = wire_object(raw_total) if isinstance(raw_total, dict) else {}
        last = wire_object(raw_last) if isinstance(raw_last, dict) else {}
        with self._lock:
            previous = self._usage or UsageSnapshot()
            # Thread totals can arrive out of order, while context is a reading from this frame.
            observed = UsageSnapshot(
                input_tokens=_cumulative_count(total.get("inputTokens"), previous.input_tokens),
                output_tokens=_cumulative_count(total.get("outputTokens"), previous.output_tokens),
                context_tokens=usage_count(last.get("totalTokens")),
                context_capacity=usage_count(usage.get("modelContextWindow")),
            )
            self._usage = observed if observed != UsageSnapshot() else None

    def _close_input(self) -> None:
        with self._lock:
            self._input_usable = False
        self._input.close()

    def close(self) -> None:
        with self._stop_lock:
            # EOF lets the provider finish protocol cleanup before a forced stop.
            with self._write_lock:
                self._close_input()
            try:
                self.process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=0.5)

    def _schedule_shutdown(self) -> None:
        with self._lock:
            if self._shutdown_started:
                return
            self._shutdown_started = True
        threading.Thread(
            target=self._shutdown_unusable_channel, name="codex-app-server-stop", daemon=True
        ).start()

    def _shutdown_unusable_channel(self) -> None:
        try:
            self.close()
        except (OSError, subprocess.SubprocessError):
            log.warning("could not stop Codex App Server after control channel loss")

    def _send(self, frame: Wire, deadline: float) -> None:
        data = encode(frame)
        view = memoryview(data)
        if len(view) > _MAX_FRAME:
            raise CodexDriverError("Codex App Server request is too large")
        if not self._write_lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise _Unsent("Codex App Server write deadline exceeded")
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
            if len(view) == len(data):
                raise _Unsent("Codex App Server write deadline exceeded") from None
            # A truncated JSONL frame cannot share a pipe with further requests.
            self._close_input()
            self._schedule_shutdown()
            raise
        except (OSError, ValueError):
            self._close_input()
            self._schedule_shutdown()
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
        else:
            self._output_drained = True
        finally:
            with self._lock:
                self._closed = True
                for future in self._pending.values():
                    if not future.done():
                        future.set_exception(CodexDriverError("Codex App Server response lost"))
            self._schedule_shutdown()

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
        thread_id = self.thread_id
        if (
            method not in ("item/completed", "turn/completed", "thread/tokenUsage/updated")
            or thread_id is None
        ):
            return
        raw_params = frame.get("params")
        if not isinstance(raw_params, dict):
            return
        params = wire_object(raw_params)
        if params.get("threadId") != thread_id:
            return
        if method == "thread/tokenUsage/updated":
            self._observe_usage(params.get("tokenUsage"))
            return
        if method == "turn/completed":
            turn = wire_object(params.get("turn"))
            status, turn_id = turn.get("status"), turn.get("id")
            if isinstance(status, str) and status in {"completed", "interrupted", "failed"}:
                with self._lock:
                    self._events.append(DriverEvent(f"turn/{status}"))
                    if isinstance(turn_id, str) and safe_identifier(turn_id, 256):
                        if turn_id in self._turns:
                            self._turns.remove(turn_id)
                            self._turn_generation += 1
                        elif self._submitting:
                            self._early_completions.append(turn_id)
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


def _renew_mcp(
    path: Path, app_pid: int, deadline: float, last_verified: ProcessIdentity | None
) -> ProcessIdentity:
    child = _recorded_process(path)
    current = ProcessIdentity.capture(child.pid)
    if current is None and child == last_verified:
        # Reload may have been interrupted after stopping this previously verified child.
        return child
    if child != current or child.pid == app_pid:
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


def _launch_parameters(request: LaunchRequest) -> Wire:
    cwd = str(request.workspace.path)
    permission = f"mz-relay-{request.attempt.attempt_id}"
    mode = "read" if request.profile.scope is ProfileScope.READ_ONLY else "write"
    runner = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from mz_relay.managed.codex_driver import _exec_mcp; _exec_mcp(sys.argv[2:])"
    )
    approved_tools: tuple[str, ...] = (
        "ack",
        "notes_add",
        "notes_add_links",
        "board_get",
        "board_claim",
        "board_update",
        "board_request_test",
        "board_review",
    )
    if request.peer_requests:
        approved_tools += ("send",)
    mcp: Wire = {
        "command": sys.executable,
        "args": [
            "-I",
            "-B",
            "-c",
            runner,
            str(Path(__file__).resolve().parents[2]),
            *relay_command("mcp", "--harness", "codex"),
        ],
        "cwd": cwd,
        "env": request.auth_environment(),
        "env_vars": sorted(ENV_NAMES),
        # Relay still checks each call against the worker's authenticated grants.
        "tools": {name: {"approval_mode": "approve"} for name in approved_tools},
    }
    if request.profile.tools is ToolMode.READ_ONLY and not request.peer_requests:
        # Preserve explicit ACK and the Board/Notes catalog granted by the relay.
        mcp["disabled_tools"] = ["send"]
    context = [guide.content for guide in request.resources.guides]
    context.extend(
        f"Request the skill {skill.reference} at {skill.path} if relevant."
        for skill in request.resources.skills
        if skill.mode is SkillMode.REQUEST
    )
    return {
        "model": request.profile.model,
        "cwd": cwd,
        "runtimeWorkspaceRoots": [cwd],
        "approvalPolicy": "never",
        "permissions": permission,
        "developerInstructions": "\n\n".join(context),
        "config": {
            "mcp_servers": {_SERVER: mcp},
            "default_permissions": permission,
            "permissions": {
                permission: {
                    "filesystem": {":minimal": "read", ":workspace_roots": {".": mode}},
                    "network": {"enabled": False},
                }
            },
            "shell_environment_policy": {"inherit": "none"},
        },
    }


def _verify_policy(response: Wire, params: Wire, scope: ProfileScope) -> None:
    expected = "readOnly" if scope is ProfileScope.READ_ONLY else "workspaceWrite"
    sandbox = response.get("sandbox")
    profile = response.get("activePermissionProfile")
    if (
        not isinstance(sandbox, dict)
        or sandbox.get("type") != expected
        or sandbox.get("networkAccess") is not False
        or not isinstance(profile, dict)
        or profile.get("id") != params["permissions"]
        or response.get("model") != params["model"]
        or response.get("approvalPolicy") != "never"
        or response.get("cwd") != params["cwd"]
        or response.get("runtimeWorkspaceRoots") != params["runtimeWorkspaceRoots"]
    ):
        raise CodexDriverError("Codex App Server applied unexpected thread settings")


def _validate_model(app: _AppServer, model: str, deadline: float) -> None:
    params: Wire = {"limit": 100, "includeHidden": True}
    for _ in range(16):
        page = app.call("model/list", params, deadline)
        if any(wire_object(entry).get("model") == model for entry in wire_items(page.get("data"))):
            return
        cursor = page.get("nextCursor")
        if not isinstance(cursor, str) or not cursor or cursor == params.get("cursor"):
            break
        params["cursor"] = cursor
    raise CodexDriverError("configured Codex model is unavailable")


def _preload_candidates(request: LaunchRequest) -> list[ResolvedSkill]:
    skills: list[ResolvedSkill] = []
    for skill in request.resources.skills:
        if skill.mode is not SkillMode.PRELOAD:
            continue
        try:
            matches = (
                skill.path.is_absolute()
                and _read_file(skill.path.parent, (skill.path.name,)) == skill.content
            )
        except ResourceError:
            matches = False
        if matches:
            skills.append(skill)
        elif skill.required:
            raise CodexDriverError("required Codex preload is missing or changed")
        else:
            log.warning("optional Codex preload is missing or changed")
    return skills


def _typed_preloads(
    app: _AppServer, request: LaunchRequest, candidates: list[ResolvedSkill], deadline: float
) -> list[Wire]:
    if not candidates:
        return []
    cwd = str(request.workspace.path)
    result = app.call("skills/list", {"cwds": [cwd], "forceReload": True}, deadline)
    indexed: dict[str, str] = {}
    for entry in map(wire_object, wire_items(result.get("data"))):
        if entry.get("cwd") == cwd:
            for skill in map(wire_object, wire_items(entry.get("skills"))):
                if skill.get("enabled") is True:
                    indexed[wire_text(skill.get("path"))] = wire_text(skill.get("name"))
    selected: list[Wire] = []
    for candidate in candidates:
        path = str(candidate.path)
        if name := indexed.get(path):
            selected.append({"type": "skill", "name": name, "path": path})
        elif candidate.required:
            raise CodexDriverError("required preload is not an enabled Codex skill")
        else:
            log.warning("optional preload is not an enabled Codex skill")
    return selected


@dataclass(frozen=True)
class _Session:
    app: _AppServer
    native: NativeSession
    params: Wire
    scope: ProfileScope
    record: Path


class CodexDriver:
    """Control a single App Server thread, independently of the legacy Codex TUI queue."""

    def __init__(self) -> None:
        self._session: _Session | None = None
        self._mcp_identity: ProcessIdentity | None = None
        self._initial: list[Wire] = []
        self._initial_lock = threading.Lock()
        self._initial_ready = threading.Event()

    def validate(self, profile: HarnessProfile) -> DriverCapabilities:
        home = Path(profile.account)
        if profile.harness is not Harness.CODEX or not home.is_absolute() or not home.is_dir():
            raise CodexDriverError("Codex profile needs a local absolute account directory")
        if (
            not profile.executable.is_absolute()
            or not profile.executable.is_file()
            or not os.access(profile.executable, os.X_OK)
            or not safe_identifier(profile.model, 160)
        ):
            raise CodexDriverError("Codex profile executable or model is invalid")
        return DriverCapabilities(
            native_preload=True,
            delivery=True,
            inspection=True,
            readiness_probe=True,
            turn_activity=True,
        )

    def start(self, request: LaunchRequest) -> NativeSession:
        if self._session is not None:
            raise CodexDriverError("this Codex driver already owns a native session")
        self.validate(request.profile)
        candidates = _preload_candidates(request)
        if request.auth_file is None:
            raise CodexDriverError("Codex launch requires an attempt capability")
        params = _launch_parameters(request)
        env = daemon_env(os.environ, user_home())
        excluded = {MANAGED_AUTH_FILE, ORCHESTRATOR_AUTH_FILE}
        env.update(
            {
                key: os.environ[key]
                for key in request.profile.environment - excluded
                if key in os.environ
            }
        )
        env["CODEX_HOME"] = request.profile.account
        deadline = time.monotonic() + _STARTUP_S
        app = _AppServer(request, env)
        try:
            app.call(
                "initialize",
                {
                    "clientInfo": {"name": "mz-relay", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
                deadline,
            )
            app.notify("initialized", deadline)
            account = app.call("account/read", {"refreshToken": False}, deadline)
            account_data = account.get("account")
            account_type = account_data.get("type") if isinstance(account_data, dict) else None
            if account_type not in ("apiKey", "chatgpt", "chatgptAuthTokens", "amazonBedrock"):
                raise CodexDriverError("configured Codex account is not available")
            app.note(DriverEvent("account/validated"))
            _validate_model(app, request.profile.model, deadline)
            skills = _typed_preloads(app, request, candidates, deadline)
            response = app.call("thread/start", params, deadline)
            _verify_policy(response, params, request.profile.scope)
            thread_id = wire_text(wire_object(response.get("thread")).get("id"))
            model = wire_text(response.get("model"))
            native = NativeSession(thread_id, app.process.pid)
        except BaseException:
            app.close()
            raise
        app.register_thread(thread_id, model)
        self._session = _Session(
            app, native, params, request.profile.scope, request.auth_file.with_name(_PROCESS_RECORD)
        )
        if request.initial_prompt or skills:
            self._initial = [
                {
                    "type": "text",
                    "text": request.initial_prompt or "Load the attached skills for this worker.",
                },
                *skills,
            ]
        else:
            self._initial_ready.set()
        log.info("started configured Codex App Server thread")
        return native

    def _active(self, reference: NativeSession) -> _Session | None:
        session = self._session
        if session is None or session.native != reference or not session.app.running():
            return None
        return session

    def attach(self, reference: NativeSession) -> bool:
        session = self._active(reference)
        if session is None:
            return False
        deadline = time.monotonic() + _CONTROL_S
        try:
            view = session.app.call(
                "thread/read", {"threadId": reference.reference, "includeTurns": False}, deadline
            )
            thread = wire_object(view.get("thread"))
            if thread.get("id") != reference.reference:
                return False
            # Empty threads are loaded but are not yet backed by a resumable rollout.
            if thread.get("path") is None:
                return True
            resumed = session.app.call(
                "thread/resume",
                {
                    **session.params,
                    "threadId": reference.reference,
                    "excludeTurns": True,
                },
                deadline,
            )
            _verify_policy(resumed, session.params, session.scope)
            if wire_object(resumed.get("thread")).get("id") != reference.reference:
                return False
        except (CodexDriverError, TimeoutError, ValueError):
            log.debug("could not verify existing Codex thread")
            return False
        session.app.note(DriverEvent("thread/resume"))
        return True

    def _submit_initial(self, session: _Session, deadline: float) -> bool:
        with self._initial_lock:
            if not self._initial:
                return self._initial_ready.is_set()
            try:
                result = session.app.start_turn(
                    {"threadId": session.native.reference, "input": self._initial},
                    deadline,
                )
                turn_id = wire_text(wire_object(result.get("turn")).get("id"))
                if safe_identifier(turn_id, 256):
                    self._initial = []
                    self._initial_ready.set()
                    return True
            except _Unsent:
                raise
            except _Rejected as exc:
                if exc.definitive:
                    session.app.note(DriverEvent("initial/rejected"))
                    return False
            except TimeoutError:
                self._initial = []
                session.app.note(DriverEvent("initial/unknown"))
                raise
            except (CodexDriverError, ValueError):
                log.debug("Codex initial turn receipt was unavailable")
            # Never replay a turn when its provider admission is uncertain.
            self._initial = []
            session.app.note(DriverEvent("initial/unknown"))
            return False

    def deliver(self, request: DeliveryRequest) -> DeliveryAcceptance:
        session = self._active(request.session)
        if session is None or not self._initial_ready.is_set():
            return DeliveryAcceptance.REJECTED
        try:
            result = session.app.start_turn(
                {
                    "threadId": request.session.reference,
                    "input": [{"type": "text", "text": request.body}],
                },
                time.monotonic() + _CONTROL_S,
            )
            turn = wire_object(result.get("turn"))
            turn_id = wire_text(turn.get("id"))
            return (
                DeliveryAcceptance.ACCEPTED
                if safe_identifier(turn_id, 256)
                else (DeliveryAcceptance.UNKNOWN)
            )
        except _Unsent:
            return DeliveryAcceptance.REJECTED
        except _Rejected as exc:
            return DeliveryAcceptance.REJECTED if exc.definitive else DeliveryAcceptance.UNKNOWN
        except (CodexDriverError, TimeoutError, ValueError):
            log.debug("Codex turn acceptance is unknown")
            return DeliveryAcceptance.UNKNOWN

    def inspect(self, reference: NativeSession) -> DriverInspection:
        session = self._session
        if session is None or session.native != reference:
            return DriverInspection(False)
        return session.app.inspect()

    def drain_usage(self, reference: NativeSession, timeout_s: float) -> bool:
        session = self._session
        if session is None or session.native != reference:
            return False
        return session.app.drain_usage(timeout_s)

    def probe(self, request: ProbeRequest) -> bool:
        session = self._active(request.session)
        if session is None:
            return False
        app, deadline = session.app, request.deadline
        thread_id = request.session.reference
        try:
            previous = None
            if request.refresh:
                previous = _renew_mcp(session.record, app.process.pid, deadline, self._mcp_identity)
                app.call("config/mcpServer/reload", None, deadline)
            listed = app.call(
                "mcpServerStatus/list",
                {
                    "threadId": thread_id,
                    "serverName": _SERVER,
                    "detail": "toolsAndAuthOnly",
                },
                deadline,
            )
            servers = [
                server
                for server in map(wire_object, wire_items(listed.get("data")))
                if server.get("name") == _SERVER
            ]
            if len(servers) != 1:
                return False
            server = servers[0]
            if server.get("serverCapabilities") is None or "peers" not in wire_object(
                server.get("tools")
            ):
                return False
            active = _recorded_process(session.record)
            if (
                active == previous
                or active.pid == app.process.pid
                or not _descends_from(active.pid, app.process.pid)
                or not active.is_current()
            ):
                return False
            result = app.call(
                "mcpServer/tool/call",
                {
                    "threadId": thread_id,
                    "server": _SERVER,
                    "tool": "peers",
                    "arguments": {},
                },
                deadline,
            )
            if result.get("isError") is True or not wire_items(result.get("content")):
                return False
            self._mcp_identity = active
            if not self._submit_initial(session, deadline):
                return False
        except TimeoutError:
            raise
        except (OSError, IndexError, RelayError, ValueError):
            log.debug("Codex MCP readiness probe failed")
            return False
        log.debug("Codex MCP peers probe succeeded")
        return True

    def stop(self, reference: NativeSession) -> None:
        session = self._session
        if session is not None and session.native == reference:
            session.app.close()
