"""Detached, single-attempt owner of a native driver and its control transport."""

from __future__ import annotations

import hmac
import logging
import os
import socket
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from typing import cast

from mz_relay.managed.contracts import AttemptRef, SkillMode
from mz_relay.managed.driver import (
    OBSERVATION_LIMIT,
    DeliveryAcceptance,
    DeliveryRequest,
    DriverInspection,
    DriverRegistry,
    HarnessDriver,
    IdleReleaseGuard,
    LaunchRequest,
    NativeSession,
    ProbeRequest,
    ProbeState,
    TerminalUsageDrain,
    TurnActivity,
    incomplete_usage,
    safe_identifier,
    wire_object,
    wire_text,
)
from mz_relay.managed.keeper_client import (
    IO_TIMEOUT_S,
    KeeperClient,
    KeeperError,
    KeeperPhase,
    KeeperStatus,
    ProcessIdentity,
    attempt_lock,
    encode,
    peer_identity,
    read_frame,
    read_record,
    socket_address,
    write_record,
)
from mz_relay.presence import AttemptAuth
from mz_relay.roster import Harness

log = logging.getLogger(__name__)
_TERMINAL_USAGE_DRAIN_S = 0.5


@dataclass(frozen=True)
class _Probe:
    deadline: float
    result: Future[tuple[ProbeState, float]]


class _Keeper:
    def __init__(
        self,
        directory: Path,
        status: KeeperStatus,
        request: LaunchRequest,
        auth: AttemptAuth,
        *,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self.directory = directory
        self.status = status
        self.request = request
        self.auth = auth
        self.probe: _Probe | None = None
        self.native_launch_attempted = False
        self._now = now
        self._idle: tuple[int, float] | None = None

    def update(self, status: KeeperStatus) -> None:
        if status != self.status:
            write_record(self.directory / "status.json", encode(asdict(status)))
            self.status = status

    def start(self, driver: HarnessDriver) -> None:
        self.request.check_executable()
        capabilities = driver.validate(self.request.profile)
        if not capabilities.native_preload and any(
            skill.required and skill.mode is SkillMode.PRELOAD
            for skill in self.request.resources.skills
        ):
            raise KeeperError("driver cannot preload the required skills")
        self.native_launch_attempted = True
        native = driver.start(self.request)
        if self.auth.credential in native.reference:
            raise KeeperError("unsafe native reference")
        identity = None
        if native.pid is not None:
            identity = ProcessIdentity.capture(native.pid)
            if (
                identity is None
                or os.getpgid(native.pid) != os.getpid()
                or not identity.is_current()
            ):
                raise KeeperError("native transport has no verified keeper process identity")
        self.update(
            replace(
                self.status,
                phase=KeeperPhase.RUNNING,
                native=native,
                native_process=identity,
                capabilities=capabilities,
            )
        )
        self.schedule_probe(driver, native, refresh=False)

    def schedule_probe(
        self, driver: HarnessDriver, native: NativeSession, *, refresh: bool
    ) -> ProbeState:
        capabilities = self.status.capabilities
        if capabilities is None or not capabilities.readiness_probe:
            return ProbeState.UNSUPPORTED
        if self.probe is not None and not self.probe.result.done():
            return ProbeState.BUSY
        deadline = time.monotonic() + self.request.probe_timeout_s
        result: Future[tuple[ProbeState, float]] = Future()
        request = ProbeRequest(native, deadline, refresh)
        self.probe = _Probe(deadline, result)
        self._idle = None
        self.update(replace(self.status, probe=ProbeState.PENDING, idle_generation=None))

        def run() -> None:
            try:
                outcome = driver.probe(request)
                if outcome is ProbeState.DEFERRED:
                    state = ProbeState.DEFERRED
                else:
                    state = ProbeState.SUCCEEDED if outcome is True else ProbeState.FAILED
            except TimeoutError:
                state = ProbeState.TIMED_OUT
            except Exception:
                # Driver errors can contain operator credentials or provider output.
                log.warning("native MCP probe failed for %s", self.auth.attempt.attempt_id)
                state = ProbeState.FAILED
            result.set_result((state, time.monotonic()))

        threading.Thread(target=run, daemon=True, name="keeper-probe").start()
        return ProbeState.PENDING

    def settle_probe(self) -> None:
        probe = self.probe
        if probe is None or self.status.probe is not ProbeState.PENDING:
            return
        if probe.result.done():
            state, ended = probe.result.result()
            if ended >= probe.deadline:
                state = ProbeState.TIMED_OUT
        elif time.monotonic() >= probe.deadline:
            state = ProbeState.TIMED_OUT
        else:
            return
        self.update(replace(self.status, probe=state))

    def native(self, driver: HarnessDriver | None = None) -> NativeSession:
        state = self.status
        if state.phase is not KeeperPhase.RUNNING or state.native is None:
            raise KeeperError("keeper has no running native session")
        if state.native_process is not None and not state.native_process.is_current():
            self._terminal(driver, KeeperPhase.EXITED)
            raise KeeperError("native process identity is no longer current")
        return state.native

    def _observation(self, view: DriverInspection, phase: KeeperPhase) -> KeeperStatus:
        state = self.status
        events = tuple(
            event
            for event in view.events[-OBSERVATION_LIMIT:]
            if self.safe(event.kind) and (event.tool is None or self.safe(event.tool))
        )
        model = view.model if view.model is not None and self.safe(view.model) else None
        usage = view.usage
        terminal = phase in {KeeperPhase.EXITED, KeeperPhase.STOPPED, KeeperPhase.RELEASED}
        if usage is None and terminal:
            usage = state.usage
        return replace(
            state, phase=phase, events=events, usage=usage, model=model, idle_generation=None
        )

    def _has_cached_inspection(self) -> bool:
        return self.request.profile.harness in (Harness.CODEX, Harness.CLAUDE, Harness.AGY)

    def _terminal(self, driver: HarnessDriver | None, phase: KeeperPhase) -> None:
        state = replace(self.status, phase=phase, idle_generation=None)
        native, capabilities = state.native, state.capabilities
        if (
            self._has_cached_inspection()
            and self.status.phase
            in {KeeperPhase.RUNNING, KeeperPhase.RELEASING, KeeperPhase.STOPPING}
            and native is not None
            and capabilities is not None
            and capabilities.inspection
        ):
            view = None
            try:
                if isinstance(driver, TerminalUsageDrain) and driver.drain_usage(
                    native, _TERMINAL_USAGE_DRAIN_S
                ):
                    view = driver.inspect(native)
            except Exception:
                log.warning("final native inspection failed for %s", self.auth.attempt.attempt_id)
            if view is not None:
                state = self._observation(view, phase)
            else:
                # A timed-out decoder may still hold the observation lock.
                log.debug("terminal native usage unverified for %s", self.auth.attempt.attempt_id)
                state = replace(state, usage=incomplete_usage(state.usage))
        self.update(state)

    def inspect(self, driver: HarnessDriver, *, drained: bool = True) -> KeeperStatus:
        state = self.status
        if state.phase is not KeeperPhase.RUNNING:
            return state
        if state.native_process is not None and not state.native_process.is_current():
            self._terminal(driver, KeeperPhase.EXITED)
        elif state.capabilities is not None and state.capabilities.inspection:
            view = driver.inspect(self.native(driver))
            if view.running:
                probe_ready = (
                    not state.capabilities.readiness_probe or state.probe is ProbeState.SUCCEEDED
                )
                activity = (
                    view.activity
                    if drained and state.capabilities.turn_activity and probe_ready
                    else None
                )
                self.update(
                    replace(
                        self._observation(view, KeeperPhase.RUNNING),
                        idle_generation=self._observe_idle(activity),
                    )
                )
            elif self._has_cached_inspection():
                self._terminal(driver, KeeperPhase.EXITED)
            else:
                self.update(self._observation(view, KeeperPhase.EXITED))
        return self.status

    def _observe_idle(self, activity: TurnActivity | None) -> int | None:
        if activity is None or activity.busy:
            self._idle = None
            return None
        now = self._now()
        if self._idle is None or self._idle[0] != activity.generation:
            self._idle = (activity.generation, now)
        return (
            activity.generation
            if now - self._idle[1] >= self.request.profile.keep_alive_s
            else None
        )

    def release(self, driver: HarnessDriver, generation: int) -> None:
        state = self.inspect(driver)
        if state.phase is not KeeperPhase.RUNNING or state.idle_generation != generation:
            return
        if isinstance(driver, IdleReleaseGuard):
            if state.native is None:
                return
            with driver.idle_release(state.native, generation) as verified:
                if verified:
                    self._close(driver, idle=True)
                else:
                    self._idle = None
                    self.update(replace(self.status, idle_generation=None))
            return
        self._close(driver, idle=True)

    def _close(self, driver: HarnessDriver, *, idle: bool) -> None:
        phase = self.status.phase
        if phase in {KeeperPhase.RELEASED, KeeperPhase.STOPPED}:
            return
        process = self.status.native_process
        if phase is KeeperPhase.EXITED:
            if process is not None and process.is_current():
                raise KeeperError("native transport still running")
        else:
            cached_exit = (
                not idle
                and phase is KeeperPhase.RUNNING
                and self._has_cached_inspection()
                and process is not None
                and not process.is_current()
            )
            native = self.status.native if cached_exit else self.native(driver)
            if native is None or (not cached_exit and not driver.attach(native)):
                raise KeeperError("driver cannot confirm the session to stop")
            closing = KeeperPhase.RELEASING if idle else KeeperPhase.STOPPING
            # A crash after this receipt is an unresolved close, never a clean release.
            self.update(replace(self.status, phase=closing, idle_generation=None))
            if not cached_exit:
                driver.stop(native)
            if process is not None and process.is_current():
                raise KeeperError("native transport still running")
        final = KeeperPhase.RELEASED if idle else KeeperPhase.STOPPED
        self._terminal(driver, final)

    def safe(self, value: str) -> bool:
        return safe_identifier(value, 80) and self.auth.credential not in value

    def deliver(self, driver: HarnessDriver, message: dict[str, object]) -> DeliveryAcceptance:
        capabilities = self.status.capabilities
        if capabilities is None or not capabilities.delivery:
            return DeliveryAcceptance.UNSUPPORTED
        source = wire_text(message.get("source"))
        message_id = wire_text(message.get("message_id"))
        body = wire_text(message.get("body"))
        directory = self.directory / "deliveries"
        receipt = directory / sha256(encode([source, message_id])).hexdigest()
        digest = sha256(body.encode()).hexdigest()
        # Leave UNKNOWN across disconnect or a driver error. Replaying could submit the same turn.
        previous = read_record(receipt, 128)
        if previous is not None:
            recorded = previous.decode("ascii").split()
            if len(recorded) not in (2, 3) or recorded[0] != digest:
                raise KeeperError("delivery ID already used for different content")
            acceptance = DeliveryAcceptance(recorded[1])
            if acceptance is not DeliveryAcceptance.REJECTED:
                return acceptance

        accepted_by_callback = False

        def record_acceptance() -> None:
            nonlocal accepted_by_callback
            try:
                stamp = time.time()
                write_record(
                    receipt, f"{digest} {DeliveryAcceptance.ACCEPTED.value} {stamp}\n".encode()
                )
                accepted_by_callback = True
            except OSError:
                log.exception("could not persist asynchronous native delivery receipt")

        request = DeliveryRequest(self.native(driver), source, message_id, body, record_acceptance)
        directory.mkdir(mode=0o700, exist_ok=True)
        write_record(receipt, f"{digest} {DeliveryAcceptance.UNKNOWN.value}\n".encode())
        try:
            acceptance = driver.deliver(request)
        except Exception:
            log.warning("native delivery outcome is unknown")
            return DeliveryAcceptance.UNKNOWN
        # UNKNOWN is already persisted. Rewriting it could erase a concurrent acceptance.
        if acceptance is not DeliveryAcceptance.UNKNOWN and not accepted_by_callback:
            write_record(receipt, f"{digest} {acceptance.value}\n".encode())
        return acceptance

    def dispatch(self, driver: HarnessDriver, message: dict[str, object]) -> dict[str, object]:
        proof = wire_text(message.get("proof"))
        if (
            wire_object(message.get("attempt")) != asdict(self.auth.attempt)
            or not proof.isascii()
            or not hmac.compare_digest(proof, self.auth.credential)
        ):
            raise KeeperError("keeper control authentication failed")
        if "expected_identity" in message and message["expected_identity"] != asdict(
            self.status.identity
        ):
            raise KeeperError("keeper control identity changed before dispatch")
        self.settle_probe()
        match message.get("operation"):
            case "attach":
                if not driver.attach(self.native(driver)):
                    raise KeeperError("driver cannot attach the verified native session")
            case "inspect":
                self.inspect(driver, drained=message.get("drained") is True)
            case "deliver":
                return {"delivery": self.deliver(driver, message).value}
            case "probe":
                state = self.schedule_probe(driver, self.native(driver), refresh=True)
                return {"probe": state.value}
            case "defer_idle":
                self._idle = None
                self.update(replace(self.status, idle_generation=None))
            case "release":
                generation = message.get("generation")
                if type(generation) is not int or generation < 0:
                    raise KeeperError("invalid idle release generation")
                self.release(driver, generation)
            case "stop":
                self._close(driver, idle=False)
            case _:
                raise KeeperError("unknown keeper operation")
        return {"status": asdict(self.status)}


def _serve(keeper: _Keeper, listener: socket.socket, driver: HarnessDriver) -> None:
    while keeper.status.phase not in {KeeperPhase.STOPPED, KeeperPhase.RELEASED}:
        keeper.settle_probe()
        listener.settimeout(0.05 if keeper.status.probe is ProbeState.PENDING else None)
        try:
            conn, _ = listener.accept()
        except TimeoutError:
            continue
        with conn:
            conn.settimeout(IO_TIMEOUT_S)
            try:
                if peer_identity(conn)[1] != os.getuid():
                    continue
                response = {"ok": True, **keeper.dispatch(driver, read_frame(conn))}
            except Exception:
                # A driver error must not kill the keeper or serialize native output to clients.
                log.warning("keeper control request failed for %s", keeper.auth.attempt.attempt_id)
                response = {"ok": False}
            try:
                conn.sendall(encode(response))
            except OSError:
                log.debug("keeper client disconnected before receiving the response")


def _production_drivers() -> DriverRegistry:
    # The detached process has its own composition boundary and imports it only on keeper startup.
    name = "mz_relay.managed.compose"
    try:
        compose = import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        return {}
    factories = cast(Callable[[], DriverRegistry], compose.keeper_drivers)
    return factories()


def run_keeper(root: Path, attempt: AttemptRef, drivers: DriverRegistry | None = None) -> int:
    """Claim an existing durable intent; run only as the leader of a detached process group."""
    if os.getpid() != os.getsid(0) or os.getpid() != os.getpgrp():
        raise KeeperError("keeper is not an independent session and group leader")
    owner = ProcessIdentity.capture(os.getpid())
    if owner is None:
        raise KeeperError("cannot establish keeper process identity")
    client = KeeperClient(root, attempt)
    with client.open_directory() as directory:
        status_file = directory / client.status_file.name
        with attempt_lock(directory):
            status = client.read_status(status_file)
            if status.attempt != attempt or status.phase is not KeeperPhase.INTENT:
                raise KeeperError("keeper has no unclaimed launch intent")
            status = replace(status, phase=KeeperPhase.STARTING, keeper=owner)
            write_record(status_file, encode(asdict(status)))

        address = socket_address(directory, existing=False)
        with socket.socket(socket.AF_UNIX) as listener:
            keeper = None
            try:
                request = client.read_launch(directory)
                keeper = _Keeper(directory, status, request, client.read_auth(directory))
                registry = _production_drivers() if drivers is None else drivers
                driver_factory = registry.get(request.profile.harness)
                if driver_factory is None:
                    raise KeeperError("no registered driver for this harness")
                driver = driver_factory()
                # Bind before launching native work so an endpoint failure cannot orphan a child.
                listener.bind(address)
                Path(address).chmod(0o600)
                listener.listen()
                keeper.start(driver)
            except Exception:
                current = client.read_status(status_file)
                # Once the driver has been called it may have spawned a native session.
                phase = (
                    KeeperPhase.START_UNKNOWN
                    if keeper is not None and keeper.native_launch_attempted
                    else KeeperPhase.START_FAILED
                )
                write_record(status_file, encode(asdict(replace(current, phase=phase))))
                log.warning("keeper launch ended in %s for %s", phase, attempt.attempt_id)
                return 1
            log.info("keeper controls native attempt %s", attempt.attempt_id)
            _serve(keeper, listener, driver)
    return 0
