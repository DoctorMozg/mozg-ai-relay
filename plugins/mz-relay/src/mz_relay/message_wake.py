"""Durable launch coordination for operator-enrolled static sessions."""

from __future__ import annotations

import fcntl
import logging
import os
import sqlite3
import subprocess
import threading
import tomllib
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from mz_relay.agy_wake import launch_agy_wake
from mz_relay.clock import Clock
from mz_relay.errors import RelayError
from mz_relay.install import toml_string
from mz_relay.launcher import daemon_env
from mz_relay.managed.config import ManagedConfigError, _read_private
from mz_relay.managed.keeper_client import ProcessIdentity, write_record
from mz_relay.opencode_wake import launch_wake
from mz_relay.paths import Paths
from mz_relay.roster import BOARD_SIGNAL_SOURCE, NAME_RE, AgentSpec, Harness, Roster
from mz_relay.wake_enrollment import (
    NativeBinding,
    build_agy_wake,
    native_command,
    start_opencode,
)

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_S = 30.0
REGISTRATION_S = 60.0
CONFIG_LIMIT = 64 * 1024
BOARD_WAKE_PAGE_SIZE = 32
CODEX_QUEUE_RECEIPT = "Codex confirmed native enqueue"
SCHEMA = """CREATE TABLE IF NOT EXISTS message_wakes (
    agent TEXT PRIMARY KEY, state TEXT NOT NULL,
    tries INTEGER NOT NULL, changed_at REAL NOT NULL,
    pid INTEGER, birth_ticks INTEGER, boot_id TEXT,
    message_changed_at REAL, board_operation_id TEXT
)"""
BATCH_SCHEMA = """CREATE TABLE IF NOT EXISTS message_wake_batch (
    agent TEXT NOT NULL, source TEXT NOT NULL, id TEXT NOT NULL, sequence INTEGER NOT NULL,
    PRIMARY KEY (agent, source, id)
)"""
BOARD_WAKE_SCHEMA = """CREATE TABLE IF NOT EXISTS board_wake_attempts (
    operation_id TEXT PRIMARY KEY, tries INTEGER NOT NULL, changed_at REAL NOT NULL
)"""

# Native workers get the first chance to deliver. An accepted Codex enqueue needs a
# running thread, but its row must stay under native confirmation even if wake fails.
_ELIGIBLE = f"""source != '{BOARD_SIGNAL_SOURCE}' AND created_at + ttl_s >= ?
    AND (status = 'fallback' OR (status = 'queued' AND next_attempt_at IS NULL)
        OR (status = 'handed_off' AND reason = '{CODEX_QUEUE_RECEIPT}'))
"""
_PENDING = f"""SELECT source, id, rowid AS sequence FROM messages
    WHERE recipient = ? AND {_ELIGIBLE}
"""
# An attempted message still owns its budget while native delivery is in progress.
_OUTSTANDING_BATCH = """SELECT 1 FROM message_wake_batch AS batch
    JOIN messages AS msg ON msg.source = batch.source AND msg.id = batch.id
    WHERE batch.agent = ? AND msg.recipient = batch.agent
        AND msg.created_at + msg.ttl_s >= ?
        AND msg.status IN ('queued', 'delivering', 'handed_off', 'fallback', 'leased')
"""
_BOARD_ONLY_WAKE = "board_operation_id IS NOT NULL AND message_changed_at IS NULL AND tries = 0"
_ONLINE = "SELECT 1 FROM registrations WHERE name = ? AND online = 1 AND attempt_id IS NULL"


class WakeLauncher(Protocol):
    def __call__(self, spec: AgentSpec, argv: tuple[str, ...], /) -> ProcessIdentity:
        """Return the foreground process receipt. OSError means a known launch failure."""


type BoardWakeCursor = tuple[int, str, int]


@dataclass(frozen=True)
class BoardWakePage:
    operations: tuple[str, ...] = ()
    after: BoardWakeCursor | None = None


@dataclass(frozen=True)
class Wake:
    state: str
    changed_at: float
    process: ProcessIdentity | None


@dataclass(frozen=True)
class _PendingMessage:
    source: str
    id: str
    sequence: int


@dataclass(frozen=True)
class _Claim:
    tries: int
    batch: tuple[_PendingMessage, ...] = ()


class WakeRecords:
    def __init__(
        self,
        db: sqlite3.Connection,
        lock: AbstractContextManager[object],
        transaction: Callable[[], AbstractContextManager[sqlite3.Connection]],
        registration_lock: AbstractContextManager[object],
    ) -> None:
        self._db = db
        self._lock = lock
        self._transaction = transaction
        self.registration_lock = registration_lock

    def states(self, now: float) -> dict[str, str]:
        with self._lock:
            return dict(
                self._db.execute(
                    "SELECT agent, state FROM message_wakes WHERE state <> 'failed' "
                    "OR (tries > 0 AND EXISTS (SELECT 1 FROM messages "
                    f"WHERE recipient = message_wakes.agent AND {_ELIGIBLE}))",
                    (now,),
                )
            )

    def get(self, name: str) -> Wake | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM message_wakes WHERE agent = ?", (name,)
            ).fetchone()
        if row is None:
            return None
        process = (
            None
            if row["pid"] is None
            else ProcessIdentity(row["pid"], row["birth_ticks"], row["boot_id"])
        )
        return Wake(row["state"], row["changed_at"], process)

    def pending(self, name: str, now: float) -> bool:
        with self._lock:
            return self._db.execute(_PENDING, (name, now)).fetchone() is not None

    def online(self, name: str) -> bool:
        with self._lock:
            return self._db.execute(_ONLINE, (name,)).fetchone() is not None

    def recover(self, boot_id: str | None) -> None:
        with self._transaction() as db:
            changed = db.execute(
                "UPDATE message_wakes SET state = 'uncertain' WHERE state = 'dispatching'"
            ).rowcount
            # A host reboot proves that an unrecorded process from the old boot is gone.
            db.execute(
                "UPDATE message_wakes SET state = 'failed', "
                "tries = CASE WHEN board_operation_id IS NULL THEN 0 ELSE tries END "
                "WHERE state = 'uncertain' AND boot_id <> ?",
                (boot_id,),
            )
        if changed:
            log.warning("%d message wakes interrupted before recording a launch receipt", changed)

    def claim(self, name: str, now: float, boot_id: str | None) -> bool:
        # A skipped reconciliation must not generate its own commit notification.
        with self._lock:
            if self._plan_claim(self._db, name, now) is None:
                return False
        with self._transaction() as db:
            claim = self._plan_claim(db, name, now)
            if claim is None:
                return False
            if claim.batch:
                db.execute("DELETE FROM message_wake_batch WHERE agent = ?", (name,))
                db.executemany(
                    "INSERT INTO message_wake_batch(agent,source,id,sequence) VALUES(?,?,?,?)",
                    ((name, msg.source, msg.id, msg.sequence) for msg in claim.batch),
                )
            db.execute(
                """INSERT INTO message_wakes
                    (agent, state, tries, changed_at, boot_id, message_changed_at)
                    VALUES (?, 'dispatching', ?, ?, ?, ?)
                    ON CONFLICT(agent) DO UPDATE SET state = 'dispatching',
                        tries = excluded.tries, changed_at = excluded.changed_at,
                        boot_id = excluded.boot_id,
                        message_changed_at = excluded.message_changed_at,
                        board_operation_id = NULL""",
                (name, claim.tries + 1, now, boot_id, now),
            )
            return True

    def claim_board(self, name: str, operation_id: str, now: float, boot_id: str | None) -> bool:
        # Reservation attempts keep their own budget, but share the message process fence.
        with self._lock:
            if not self._board_claimable(self._db, name, operation_id, now):
                return False
        with self._transaction() as db:
            if not self._board_claimable(db, name, operation_id, now):
                return False
            db.execute(
                "INSERT INTO board_wake_attempts(operation_id,tries,changed_at) VALUES(?,1,?) "
                "ON CONFLICT(operation_id) DO UPDATE SET "
                "tries=tries+1, changed_at=excluded.changed_at",
                (operation_id, now),
            )
            db.execute(
                "INSERT INTO message_wakes "
                "(agent,state,tries,changed_at,boot_id,board_operation_id) "
                "VALUES(?,'dispatching',0,?,?,?) ON CONFLICT(agent) DO UPDATE SET "
                "state=excluded.state, changed_at=excluded.changed_at, boot_id=excluded.boot_id, "
                "message_changed_at=CASE WHEN message_wakes.board_operation_id IS NULL "
                "THEN coalesce(message_wakes.message_changed_at,message_wakes.changed_at) "
                "ELSE message_wakes.message_changed_at END, "
                "board_operation_id=excluded.board_operation_id",
                (name, now, boot_id, operation_id),
            )
            return True

    @staticmethod
    def _board_claimable(db: sqlite3.Connection, name: str, operation_id: str, now: float) -> bool:
        record = db.execute("SELECT state FROM message_wakes WHERE agent=?", (name,)).fetchone()
        if record is not None and record["state"] != "failed":
            return False
        if db.execute(_ONLINE, (name,)).fetchone() is not None:
            return False
        attempt = db.execute(
            "SELECT tries, changed_at FROM board_wake_attempts WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        return attempt is None or (
            attempt["tries"] < MAX_ATTEMPTS and attempt["changed_at"] + RETRY_S <= now
        )

    def cancel_board_before_spawn(self, name: str, operation_id: str) -> None:
        with self._transaction() as db:
            changed = db.execute(
                "UPDATE message_wakes SET state='failed' WHERE agent=? AND state='dispatching' "
                "AND board_operation_id=?",
                (name, operation_id),
            ).rowcount
            if changed:
                db.execute(
                    "UPDATE board_wake_attempts SET tries=tries-1, changed_at=changed_at-? "
                    "WHERE operation_id=?",
                    (RETRY_S, operation_id),
                )

    @staticmethod
    def _plan_claim(db: sqlite3.Connection, name: str, now: float) -> _Claim | None:
        record = db.execute(
            "SELECT state, tries, coalesce(message_changed_at, changed_at) AS retry_time, "
            f"({_BOARD_ONLY_WAKE}) AS board_only FROM message_wakes WHERE agent = ?",
            (name,),
        ).fetchone()
        if record is not None and record["state"] != "failed":
            return None
        if db.execute(_ONLINE, (name,)).fetchone() is not None:
            return None
        pending = tuple(
            _PendingMessage(row["source"], row["id"], row["sequence"])
            for row in db.execute(_PENDING, (name, now))
        )
        if not pending:
            return None
        if record is None:
            return _Claim(0, pending)
        cutoff = db.execute(
            "SELECT max(sequence) FROM message_wake_batch WHERE agent = ?", (name,)
        ).fetchone()[0]
        if cutoff is None:
            # A Board-only process has never owned a message budget.
            return _Claim(0, pending) if record["board_only"] else None
        # Use insertion order so equal wall-clock timestamps cannot inherit an old budget.
        has_newer = any(msg.sequence > cutoff for msg in pending)
        old_remains = db.execute(_OUTSTANDING_BATCH, (name, now)).fetchone() is not None
        if has_newer and not old_remains:
            return _Claim(0, pending)
        tries = int(record["tries"])
        if tries >= MAX_ATTEMPTS or (tries and record["retry_time"] + RETRY_S > now):
            return None
        return _Claim(tries)

    def transition(
        self,
        name: str,
        previous: str,
        state: str,
        now: float,
        *,
        process: ProcessIdentity | None = None,
    ) -> None:
        receipt = (
            (None, None, None)
            if process is None
            else (process.pid, process.birth_ticks, process.boot_id)
        )
        with self._transaction() as db:
            db.execute(
                "UPDATE message_wakes SET state = ?, changed_at = ?, pid = ?, birth_ticks = ?, "
                "boot_id = coalesce(?, boot_id), message_changed_at = "
                "CASE WHEN board_operation_id IS NULL THEN ? ELSE message_changed_at END "
                "WHERE agent = ? AND state = ?",
                (state, now, *receipt, now, name, previous),
            )

    def clear_drained(self, name: str, now: float) -> bool:
        with self._transaction() as db:
            removed = db.execute(
                f"DELETE FROM message_wakes WHERE agent = ? AND state = 'registered' "
                f"AND (({_BOARD_ONLY_WAKE}) OR EXISTS "
                "(SELECT 1 FROM message_wake_batch WHERE agent = message_wakes.agent)) "
                f"AND NOT EXISTS ({_PENDING}) AND NOT EXISTS ({_OUTSTANDING_BATCH})",
                (name, name, now, name, now),
            ).rowcount
            if removed:
                db.execute("DELETE FROM message_wake_batch WHERE agent = ?", (name,))
            return bool(removed)

    def cancel_before_spawn(self, name: str) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE message_wakes SET state = 'failed', tries = tries - 1, "
                "changed_at = changed_at - ?, "
                "message_changed_at = coalesce(message_changed_at, changed_at) - ? "
                "WHERE agent = ? AND state = 'dispatching' AND board_operation_id IS NULL",
                (RETRY_S, RETRY_S, name),
            )


def launch_static(paths: Paths, spec: AgentSpec, argv: tuple[str, ...]) -> ProcessIdentity:
    """Start the enrolled foreground command without forwarding Relay message text."""
    if spec.harness is Harness.OPENCODE:
        executable, session, message = argv
        enrollment = _enrollments(
            _read_private(paths.config_dir / "wake.toml", "wake.toml", CONFIG_LIMIT)
        ).get(spec.name)
        if (
            enrollment is None
            or enrollment.stopped
            or enrollment.native is None
            or enrollment.native.session != session
            or spec.cwd is None
        ):
            raise OSError("OpenCode wake enrollment changed")
        server = start_opencode(paths, spec, enrollment.native, Path(executable))
        return launch_wake(
            server,
            spec.cwd,
            session,
            message,
            planner=enrollment.native.orchestrator_auth is not None,
        )
    if spec.harness is Harness.AGY:
        executable, session, kind = argv
        enrollment = _enrollments(
            _read_private(paths.config_dir / "wake.toml", "wake.toml", CONFIG_LIMIT)
        ).get(spec.name)
        if (
            enrollment is None
            or enrollment.stopped
            or enrollment.native is None
            or enrollment.native.session != session
            or spec.cwd is None
        ):
            raise OSError("Antigravity wake enrollment changed")
        wake_config = build_agy_wake(
            paths,
            spec,
            enrollment.native,
            Path(executable),
            watcher=kind == "watcher",
        )
        return launch_agy_wake(wake_config)
    env = daemon_env(os.environ, paths.pw_home)
    env["MZ_RELAY_NAME"] = spec.name
    if spec.codex_home is not None:
        env["CODEX_HOME"] = str(spec.codex_home)
    if spec.claude_config_dir is not None:
        env["CLAUDE_CONFIG_DIR"] = str(spec.claude_config_dir)
    child = subprocess.Popen(
        argv,
        cwd=spec.cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    identity = ProcessIdentity.capture(child.pid)
    if child.poll() is None:
        threading.Thread(target=child.wait, name=f"wake-child-{spec.name}", daemon=True).start()
    if identity is not None:
        return identity
    if child.returncode is not None and not _group_exists(child.pid):
        raise ChildProcessError("foreground command exited during launch")
    raise RuntimeError("could not capture the launched process identity")


@dataclass(frozen=True)
class Enrollment:
    command: tuple[str, ...]
    stopped: bool
    native: NativeBinding | None = None


def _enrollments(data: bytes | None) -> dict[str, Enrollment]:
    if data is None:
        return {}
    doc = tomllib.loads(data.decode())
    agents = doc.get("agents")
    if set(doc) != {"agents"} or not isinstance(agents, dict):
        raise ValueError("expected an agents table")
    enrolled = {}
    for name, entry in agents.items():
        if not NAME_RE.fullmatch(name) or not isinstance(entry, dict):
            raise ValueError("invalid agent enrollment")
        command = entry.get("command")
        stopped = entry.get("stopped", False)
        if "native" in entry:
            if set(entry) - {"native", "stopped"} or not isinstance(stopped, bool):
                raise ValueError(f"invalid native binding or stop setting for {name}")
            enrolled[name] = Enrollment((), stopped, NativeBinding.parse(entry["native"]))
            continue
        if (
            set(entry) - {"command", "stopped"}
            or not isinstance(stopped, bool)
            or not isinstance(command, list)
            or not command
            or not all(isinstance(arg, str) and "\0" not in arg for arg in command)
            or not Path(command[0]).is_absolute()
        ):
            raise ValueError(f"invalid command or stop setting for {name}")
        enrolled[name] = Enrollment(tuple(command), stopped)
    return enrolled


@contextmanager
def _enrollment_lock(directory: Path, *, shared: bool) -> Iterator[None]:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def store_enrollment(
    paths: Paths, name: str, *, binding: NativeBinding | None = None, stopped: bool | None = None
) -> bool:
    if not NAME_RE.fullmatch(name) or (binding is None) == (stopped is None):
        raise ValueError("expected an exact agent and one enrollment action")
    path = paths.config_dir / "wake.toml"
    with _enrollment_lock(path.parent, shared=False):
        enrollments = _enrollments(_read_private(path, "wake.toml", CONFIG_LIMIT))
        previous = enrollments.get(name)
        if binding is not None:
            if any(
                worker != name
                and entry.native is not None
                and entry.native.session == binding.session
                for worker, entry in enrollments.items()
            ):
                raise RelayError(
                    "wake_enrollment_refused", "native session belongs to another enrollment"
                )
            updated = Enrollment((), previous is not None and previous.stopped, binding)
        elif previous is not None and stopped is not None:
            updated = replace(previous, stopped=stopped)
        else:
            raise RelayError("wake_enrollment_refused", "the exact roster identity is not enrolled")
        if updated == previous:
            return updated.stopped
        enrollments[name] = updated
        lines: list[str] = []
        for worker, entry in sorted(enrollments.items()):
            lines.extend(
                (f"[agents.{toml_string(worker)}]", f"stopped = {str(entry.stopped).lower()}")
            )
            if entry.native is not None:
                native = entry.native
                lines.extend(
                    (
                        f"[agents.{toml_string(worker)}.native]",
                        f"repository = {toml_string(native.repository)}",
                        f"profile = {toml_string(native.profile)}",
                        f"session = {toml_string(native.session)}",
                        f"authorization = {toml_string(native.authorization)}",
                    )
                )
                if native.orchestrator_auth is not None:
                    auth_path = toml_string(str(native.orchestrator_auth))
                    lines.append(f"orchestrator_auth = {auth_path}")
            else:
                lines.append("command = [" + ", ".join(map(toml_string, entry.command)) + "]")
        data = ("\n".join(lines) + "\n").encode()
        if len(data) > CONFIG_LIMIT:
            raise RelayError("wake_enrollment_refused", "wake.toml would exceed its size limit")
        write_record(path, data)
        return updated.stopped


def _group_exists(pid: int) -> bool:
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _gone(process: ProcessIdentity) -> bool:
    current = ProcessIdentity.capture(process.pid)
    if current is not None:
        return current != process
    # Keep the fence while the foreground command's group survives its leader.
    return not _group_exists(process.pid)


class MessageWake:
    def __init__(
        self,
        paths: Paths,
        records: WakeRecords,
        clock: Clock,
        launch: WakeLauncher,
        *,
        board_work: Callable[[AgentSpec, BoardWakeCursor | None], BoardWakePage] | None = None,
        board_admission: Callable[[AgentSpec, str], AbstractContextManager[bool]] | None = None,
        project_lock: Callable[[], AbstractContextManager[object]] = nullcontext,
    ) -> None:
        self._paths = paths
        self._path = paths.config_dir / "wake.toml"
        self._records = records
        self._clock = clock
        self._launch = launch
        self._board_work = board_work
        self._board_admission = board_admission
        self._project_lock = project_lock
        self._board_after: dict[str, BoardWakeCursor] = {}
        self._board_worker = ""
        self._config_error = False
        current = ProcessIdentity.capture(os.getpid())
        self._boot_id = None if current is None else current.boot_id

    def recover(self) -> None:
        self._records.recover(self._boot_id)

    def _config(self) -> Mapping[str, Enrollment]:
        try:
            enrolled = _enrollments(_read_private(self._path, "wake.toml", CONFIG_LIMIT))
        except (ManagedConfigError, ValueError):
            if not self._config_error:
                log.warning("invalid wake.toml; static message wake is disabled")
            self._config_error = True
            return {}
        self._config_error = False
        return enrolled

    def run_once(self, roster: Roster, stopping: Callable[[], bool]) -> None:
        board_workers: dict[str, tuple[AgentSpec, Enrollment]] = {}
        for name, enrollment in self._config().items():
            if stopping():
                return
            spec = roster.agents.get(name)
            if (
                spec is None
                or spec.harness
                not in {Harness.CLAUDE, Harness.CODEX, Harness.OPENCODE, Harness.AGY}
                or (spec.harness in {Harness.OPENCODE, Harness.AGY} and enrollment.native is None)
                or spec.cwd is None
            ):
                continue
            now = self._clock.now()
            record = self._records.get(name)
            if record is not None and record.process is not None:
                self._observe(name, record, now, online=self._records.online(name))
                continue
            if record is not None and record.state != "failed":
                continue
            if enrollment.stopped:
                continue
            if not self._records.claim(name, now, self._boot_id):
                if self._board_work is not None and not self._records.online(name):
                    board_workers[name] = (spec, enrollment)
                continue
            if not self._start(spec, enrollment, stopping):
                self._records.cancel_before_spawn(name)
        if board_workers and not stopping():
            # One raw page per pass, rotating over enrolled workers with no message launch.
            name = min(board_workers, key=lambda worker: (worker <= self._board_worker, worker))
            self._board_worker = name
            spec, enrollment = board_workers[name]
            self._wake_board(spec, enrollment, self._clock.now(), stopping)

    def _wake_board(
        self, spec: AgentSpec, enrollment: Enrollment, now: float, stopping: Callable[[], bool]
    ) -> None:
        read_work = self._board_work
        admit = self._board_admission
        if read_work is None or admit is None:
            return
        page = read_work(spec, self._board_after.get(spec.name))
        for operation in page.operations:
            if self._records.claim_board(spec.name, operation, now, self._boot_id):
                break
        else:
            if page.after is None:
                self._board_after.pop(spec.name, None)
            else:
                self._board_after[spec.name] = page.after
            return

        if not self._start(
            spec, enrollment, stopping, admission=admit(spec, operation), operation=operation
        ):
            self._records.cancel_board_before_spawn(spec.name, operation)

    def _observe(self, name: str, record: Wake, now: float, *, online: bool) -> None:
        process = record.process
        assert process is not None
        state = record.state
        if (self._boot_id is not None and process.boot_id != self._boot_id) or _gone(process):
            if state == "registered" and self._records.clear_drained(name, now):
                log.info("message wake session for %s released after processing its queue", name)
                return
            self._records.transition(name, state, "failed", now)
            log.warning("message wake foreground process for %s exited", name)
        elif online and state != "registered":
            self._records.transition(name, state, "registered", now, process=process)
        elif state == "started" and record.changed_at + REGISTRATION_S <= now:
            self._records.transition(name, state, "unregistered", now, process=process)
            log.warning("message wake for %s started without a Relay registration", name)

    def _start(
        self,
        spec: AgentSpec,
        enrollment: Enrollment,
        stopping: Callable[[], bool],
        *,
        admission: AbstractContextManager[bool] | None = None,
        operation: str | None = None,
    ) -> bool:
        attempted = False
        process: ProcessIdentity | None = None
        # Match Board tool handlers, including proof-scoped feeds: project, registration, Board.
        project = self._project_lock() if enrollment.native is not None else nullcontext()
        registration = (
            self._records.registration_lock if enrollment.native is not None else nullcontext()
        )
        try:
            with (
                project,
                _enrollment_lock(self._path.parent, shared=True),
                registration,
                admission if admission is not None else nullcontext(True) as eligible,
            ):
                if (
                    not eligible
                    or stopping()
                    or self._config().get(spec.name) != enrollment
                    or self._records.online(spec.name)
                    or (
                        admission is None
                        and not self._records.pending(spec.name, self._clock.now())
                    )
                ):
                    return False
                argv = enrollment.command
                if enrollment.native is not None:
                    try:
                        native = native_command(
                            self._paths, spec, enrollment.native, operation=operation
                        )
                        if stopping():
                            return False
                        argv = native.argv
                        native.check_executable()
                    except (RelayError, OSError) as exc:
                        log.warning(
                            "native wake enrollment unavailable for %s (%s)", spec.name, exc
                        )
                        return False
                attempted = True
                process = self._launch(spec, argv)
        except Exception as exc:
            if not attempted:
                log.exception("wake admission failed for %s", spec.name)
                return False
            if process is not None:
                log.exception("wake admission failed after launch for %s", spec.name)
            elif isinstance(exc, OSError):
                self._records.transition(spec.name, "dispatching", "failed", self._clock.now())
                log.warning("message wake for %s failed (%s)", spec.name, type(exc).__name__)
            else:
                self._records.transition(spec.name, "dispatching", "uncertain", self._clock.now())
                log.warning(
                    "message wake for %s has an uncertain outcome (%s)",
                    spec.name,
                    type(exc).__name__,
                )
        if process is not None:
            self._records.transition(
                spec.name,
                "dispatching",
                "started",
                self._clock.now(),
                process=process,
            )
            log.info("message wake started for %s", spec.name)
        return True
