"""One-attempt keeper records, detached spawning, and authenticated local control."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import secrets
import socket
import stat
import struct
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import Protocol, cast

from mz_relay.errors import RelayError
from mz_relay.launcher import daemon_env, relay_command
from mz_relay.managed.config import ManagedConfigError, _read_private
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.driver import (
    DELIVERY_BYTES,
    OBSERVATION_LIMIT,
    DeliveryAcceptance,
    DriverCapabilities,
    DriverEvent,
    LaunchRequest,
    NativeSession,
    ProbeState,
    UsageSnapshot,
    load_launch_request,
    safe_identifier,
    usage_count,
    wire_items,
    wire_object,
    wire_text,
)
from mz_relay.paths import user_home
from mz_relay.presence import (
    MANAGED_AUTH_FILE,
    ORCHESTRATOR_AUTH_FILE,
    AttemptAuth,
    read_attempt_auth,
)
from mz_relay.roster import MANAGED_PREFIX

log = logging.getLogger(__name__)
KEEPER_COMMAND = "_managed-keeper"
MAX_FRAME = DELIVERY_BYTES * 6 + 4096
MAX_LAUNCH_BYTES = 16 * 1024 * 1024
IO_TIMEOUT_S = 5.0
_SOCKET_NAME = "control.sock"


class KeeperError(RelayError):
    def __init__(self, message: str) -> None:
        super().__init__("managed_keeper", message)


class KeeperUnavailable(KeeperError):
    """The Keeper request could not have been sent."""


class KeeperPhase(StrEnum):
    INTENT = "intent"
    STARTING = "starting"
    SPAWN_FAILED = "spawn_failed"
    START_FAILED = "start_failed"
    START_UNKNOWN = "start_unknown"
    RUNNING = "running"
    RELEASING = "releasing"
    STOPPING = "stopping"
    RELEASED = "released"
    EXITED = "exited"
    STOPPED = "stopped"


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    birth_ticks: int
    boot_id: str

    def __post_init__(self) -> None:
        if (
            type(self.pid) is not int
            or self.pid <= 0
            or type(self.birth_ticks) is not int
            or self.birth_ticks < 0
            or not isinstance(self.boot_id, str)
            or len(self.boot_id) != 36
        ):
            raise ValueError("invalid Linux process identity")

    @classmethod
    def capture(cls, pid: int) -> ProcessIdentity | None:
        if type(pid) is not int or pid <= 0:
            return None
        try:
            # The comm field can contain spaces and parentheses. starttime is field 22.
            fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
            if fields[0] in (b"Z", b"X"):
                return None
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            return cls(pid, int(fields[19]), boot)
        except (OSError, IndexError, ValueError):
            return None

    def is_current(self) -> bool:
        return self == self.capture(self.pid)


@dataclass(frozen=True)
class KeeperIdentity:
    attempt: AttemptRef
    keeper: ProcessIdentity | None
    native: NativeSession | None
    native_process: ProcessIdentity | None


@dataclass(frozen=True)
class KeeperStatus:
    attempt: AttemptRef
    phase: KeeperPhase
    keeper: ProcessIdentity | None = None
    native: NativeSession | None = None
    native_process: ProcessIdentity | None = None
    probe: ProbeState = ProbeState.UNSUPPORTED
    capabilities: DriverCapabilities | None = None
    events: tuple[DriverEvent, ...] = ()
    usage: UsageSnapshot | None = None
    model: str | None = None
    idle_generation: int | None = None

    @property
    def identity(self) -> KeeperIdentity:
        return KeeperIdentity(self.attempt, self.keeper, self.native, self.native_process)

    @property
    def keeper_pid(self) -> int | None:
        return self.keeper.pid if self.keeper is not None else None


def _construct[T](constructor: Callable[..., T], raw: object) -> T:
    return constructor(**wire_object(raw))


def _decode_status(raw: object) -> KeeperStatus:
    data = wire_object(raw)
    raw_usage = data.get("usage")
    usage = None
    if isinstance(raw_usage, dict):
        fields = wire_object(raw_usage)
        usage = UsageSnapshot(
            input_tokens=usage_count(fields.get("input_tokens")),
            output_tokens=usage_count(fields.get("output_tokens")),
            context_tokens=usage_count(fields.get("context_tokens")),
            context_capacity=usage_count(fields.get("context_capacity")),
            input_incomplete=fields.get("input_incomplete") is True,
            output_incomplete=fields.get("output_incomplete") is True,
        )
    model = data.get("model")
    try:
        generation = data.get("idle_generation")
        if generation is not None and (type(generation) is not int or generation < 0):
            raise ValueError("invalid idle generation")
        return KeeperStatus(
            _construct(AttemptRef, data["attempt"]),
            KeeperPhase(wire_text(data["phase"])),
            _construct(ProcessIdentity, data["keeper"]) if data["keeper"] is not None else None,
            _construct(NativeSession, data["native"]) if data["native"] is not None else None,
            _construct(ProcessIdentity, data["native_process"])
            if data["native_process"] is not None
            else None,
            ProbeState(wire_text(data["probe"])),
            _construct(DriverCapabilities, data["capabilities"])
            if data["capabilities"] is not None
            else None,
            tuple(
                _construct(DriverEvent, event)
                for event in wire_items(data["events"])[:OBSERVATION_LIMIT]
            ),
            idle_generation=generation,
            usage=usage,
            model=model if isinstance(model, str) and safe_identifier(model, 80) else None,
        )
    except (KeyError, TypeError, ValueError):
        raise KeeperError("invalid keeper status") from None


def _json_default(value: object) -> object:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, frozenset) and all(isinstance(item, str) for item in value):
        return sorted(cast(frozenset[str], value))
    raise TypeError("unsupported keeper value")


def encode(raw: object) -> bytes:
    return json.dumps(raw, default=_json_default, sort_keys=True, allow_nan=False).encode() + b"\n"


def _load(raw: bytes) -> object:
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise KeeperError("invalid keeper JSON") from None


def read_record(path: Path, limit: int = MAX_FRAME) -> bytes | None:
    try:
        return _read_private(path, "keeper record", limit)
    except ManagedConfigError:
        raise KeeperError("cannot read private keeper record") from None


def write_record(path: Path, wire: bytes) -> None:
    fd, staging = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(wire)
            file.flush()
            os.fsync(file.fileno())
        os.replace(staging, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(staging).unlink(missing_ok=True)


@contextmanager
def private_directory(path: Path) -> Iterator[Path]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    except OSError:
        raise KeeperError("keeper directory is missing or unsafe") from None
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise KeeperError("keeper directory must be owner-only")
        # The kernel resolves the socket relative to this pinned directory before lookup.
        yield Path(f"/proc/self/fd/{fd}")
    finally:
        os.close(fd)


@contextmanager
def attempt_lock(directory: Path) -> Iterator[None]:
    fd = os.open(directory / "lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise KeeperError("invalid keeper lock ownership")
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def socket_address(directory: Path, *, existing: bool = True) -> str:
    path = directory / _SOCKET_NAME
    if existing:
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise KeeperError("invalid keeper endpoint ownership")
    return str(path)


def peer_identity(sock: socket.socket) -> tuple[int, int]:
    fmt = struct.Struct("3i")
    pid, uid, _ = cast(
        tuple[int, int, int],
        fmt.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, fmt.size)),
    )
    return pid, uid


def read_frame(sock: socket.socket) -> dict[str, object]:
    with sock.makefile("rb") as stream:
        frame = stream.readline(MAX_FRAME + 1)
    if len(frame) > MAX_FRAME or not frame.endswith(b"\n"):
        raise KeeperError("incomplete or oversized keeper frame")
    try:
        return wire_object(_load(frame))
    except ValueError:
        raise KeeperError("invalid keeper frame") from None


def _request_bytes(request: LaunchRequest) -> bytes:
    data = asdict(request)
    data.pop("auth_file")
    if request.executable_identity is None:
        data.pop("executable_identity")
    for grant in ("peer_requests", "web_research"):
        if not data[grant]:
            data.pop(grant)
    return encode(data)


class KeeperCommand(Protocol):
    def __call__(self, *args: str) -> list[str]: ...


class KeeperClient:
    def __init__(
        self,
        root: Path,
        attempt: AttemptRef,
        *,
        command: KeeperCommand = relay_command,
        env: Mapping[str, str] | None = None,
    ) -> None:
        if (
            not root.is_absolute()
            or ".." in root.parts
            or not attempt.worker_id.startswith(MANAGED_PREFIX)
        ):
            raise ValueError("expected an absolute keeper root and managed attempt")
        self.root = root
        self.attempt = attempt
        self.command = command
        self._env = dict(os.environ if env is None else env)
        key = sha256(encode(asdict(attempt))).hexdigest()
        self.directory = root / key
        self.auth_file = self.directory / "attempt.auth"
        self.status_file = self.directory / "status.json"

    @contextmanager
    def open_directory(self) -> Iterator[Path]:
        with (
            private_directory(self.root) as root,
            private_directory(root / self.directory.name) as directory,
        ):
            yield directory

    def prepare(self, request: LaunchRequest) -> AttemptAuth:
        """Commit immutable launch inputs and mint the capability before registering its digest."""
        if request.attempt != self.attempt or request.auth_file is not None:
            raise KeeperError("launch facts do not belong to this keeper")
        raw = _request_bytes(request)
        if len(raw) > MAX_LAUNCH_BYTES:
            raise KeeperError("keeper launch facts are too large")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with private_directory(self.root) as root:
            (root / self.directory.name).mkdir(mode=0o700, exist_ok=True)
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        with self.open_directory() as directory, attempt_lock(directory):
            launch = directory / "launch.json"
            existing = read_record(launch, MAX_LAUNCH_BYTES)
            if existing is not None and existing != raw:
                raise KeeperError("attempt already has different launch facts")
            if existing is None and read_record(directory / self.status_file.name) is not None:
                raise KeeperError("attempt lost its original launch facts")
            capability = directory / self.auth_file.name
            if read_record(capability) is None:
                if existing is not None:
                    raise KeeperError("attempt lost its original capability")
                write_record(
                    capability,
                    encode({**asdict(self.attempt), "credential": secrets.token_urlsafe(32)}),
                )
            # The launch facts commit preparation. An interrupted writer can reuse its proof.
            auth = self.read_auth(directory)
            if existing is None:
                write_record(launch, raw)
            return auth

    def read_auth(self, directory: Path) -> AttemptAuth:
        try:
            auth = read_attempt_auth(directory / self.auth_file.name)
        except RelayError:
            raise KeeperError("cannot authenticate keeper attempt") from None
        if auth.attempt != self.attempt or not auth.credential.isascii():
            raise KeeperError("keeper capability belongs to a different or invalid attempt")
        return auth

    def read_launch(self, directory: Path) -> LaunchRequest:
        raw = read_record(directory / "launch.json", MAX_LAUNCH_BYTES)
        if raw is None:
            raise KeeperError("keeper launch has not been prepared")
        try:
            request = load_launch_request(_load(raw), self.auth_file)
        except (KeyError, TypeError, ValueError):
            raise KeeperError("invalid keeper launch facts") from None
        if request.attempt != self.attempt:
            raise KeeperError("keeper launch belongs to a different attempt")
        return request

    @staticmethod
    def read_status(path: Path) -> KeeperStatus:
        raw = read_record(path)
        if raw is None:
            raise KeeperError("keeper has no launch intent")
        return _decode_status(_load(raw))

    def snapshot(self) -> KeeperStatus:
        with self.open_directory() as directory:
            state = self.read_status(directory / self.status_file.name)
        if state.attempt != self.attempt:
            raise KeeperError("keeper status belongs to a different attempt")
        return state

    def start(self) -> bool:
        """Spawn once. A durable intent with missing identity requires reconciliation."""
        with self.open_directory() as directory, attempt_lock(directory):
            status = directory / self.status_file.name
            if read_record(status) is not None:
                return False
            request = self.read_launch(directory)
            self.read_auth(directory)
            env = daemon_env(self._env, user_home())
            env.update(
                {
                    entry: self._env[entry]
                    for entry in request.profile.environment
                    if entry in self._env
                    and entry not in {MANAGED_AUTH_FILE, ORCHESTRATOR_AUTH_FILE}
                }
            )
            command = self.command(
                KEEPER_COMMAND,
                str(self.root),
                self.attempt.worker_id,
                self.attempt.attempt_id,
            )
            write_record(status, encode(asdict(KeeperStatus(self.attempt, KeeperPhase.INTENT))))
            try:
                proc = subprocess.Popen(
                    command,
                    env=env,
                    cwd="/",
                    start_new_session=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                write_record(
                    status, encode(asdict(KeeperStatus(self.attempt, KeeperPhase.SPAWN_FAILED)))
                )
                log.warning("could not spawn keeper for %s", self.attempt.attempt_id)
                raise KeeperError("could not spawn keeper") from None
            threading.Thread(target=proc.wait, daemon=True, name="keeper-reap").start()
            log.info("spawned keeper for %s", self.attempt.attempt_id)
            return True

    def attach(self) -> KeeperStatus:
        return self._status_operation("attach")

    def inspect(self) -> KeeperStatus:
        return self._status_operation("inspect")

    def inspect_drained(self, drained: bool) -> KeeperStatus:
        return self._status_operation("inspect", drained=drained)

    def stop(self, *, expected: KeeperIdentity | None = None) -> KeeperStatus:
        status = self.snapshot()
        if expected is not None and status.identity != expected:
            raise KeeperError("keeper close identity changed before stop")
        if status.phase is KeeperPhase.STOPPED:
            return status
        return self._status_operation("stop", expected=status.identity)

    def release(self, generation: int, *, expected: KeeperIdentity | None = None) -> KeeperStatus:
        return self._status_operation("release", expected=expected, generation=generation)

    def defer_idle(self, *, expected: KeeperIdentity | None = None) -> KeeperStatus:
        return self._status_operation("defer_idle", expected=expected)

    def probe(self) -> ProbeState:
        """Request a fresh probe. BUSY means the previous call is still in flight."""
        return ProbeState(wire_text(self._call("probe")["probe"]))

    def deliver(self, message_id: str, body: str, *, source: str) -> DeliveryAcceptance:
        if len(body.encode()) > DELIVERY_BYTES or len(source) > 64 or len(message_id) > 64:
            raise KeeperError("keeper delivery is too large")
        reply = self._call("deliver", source=source, message_id=message_id, body=body)
        return DeliveryAcceptance(wire_text(reply["delivery"]))

    def _status_operation(
        self, operation: str, *, expected: KeeperIdentity | None = None, **args: object
    ) -> KeeperStatus:
        status = _decode_status(self._call(operation, expected=expected, **args)["status"])
        if status.attempt != self.attempt:
            raise KeeperError("unexpected keeper attempt in response")
        if expected is not None and status.identity != expected:
            raise KeeperError("keeper close identity changed in response")
        return status

    def _call(
        self, operation: str, *, expected: KeeperIdentity | None = None, **args: object
    ) -> dict[str, object]:
        sending = False
        try:
            identity = self.snapshot().identity
            if expected is not None and identity != expected:
                raise KeeperError("keeper control identity changed before request")
            process = identity.keeper
            if process is None or not process.is_current():
                raise KeeperError("keeper process identity is missing or no longer current")
            if expected is not None:
                args["expected_identity"] = asdict(expected)
            with self.open_directory() as directory, socket.socket(socket.AF_UNIX) as conn:
                auth = self.read_auth(directory)
                conn.settimeout(IO_TIMEOUT_S)
                conn.connect(socket_address(directory))
                if peer_identity(conn) != (process.pid, os.getuid()) or not process.is_current():
                    raise KeeperError("keeper endpoint identity mismatch")
                request = encode(
                    {
                        "attempt": asdict(self.attempt),
                        "proof": auth.credential,
                        "operation": operation,
                        **args,
                    }
                )
                # A failed sendall can have written some or all of the request.
                sending = True
                conn.sendall(request)
                result = read_frame(conn)
        except OSError:
            error = KeeperError if sending else KeeperUnavailable
            raise error("keeper control channel unavailable") from None
        except KeeperError as error:
            if sending:
                raise
            raise KeeperUnavailable(error.message) from error
        if result.get("ok") is not True:
            raise KeeperError("keeper rejected the control request")
        return result
