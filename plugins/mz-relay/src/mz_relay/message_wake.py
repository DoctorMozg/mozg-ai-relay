"""Durable launch coordination for operator-enrolled static sessions."""

from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import threading
import tomllib
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from mz_relay.clock import Clock
from mz_relay.launcher import daemon_env
from mz_relay.managed.config import ManagedConfigError, _read_private
from mz_relay.managed.keeper_client import ProcessIdentity
from mz_relay.paths import Paths
from mz_relay.roster import NAME_RE, AgentSpec, Harness, Roster

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_S = 30.0
REGISTRATION_S = 60.0
CONFIG_LIMIT = 64 * 1024
CODEX_QUEUE_RECEIPT = "Codex confirmed native enqueue"
SCHEMA = """CREATE TABLE IF NOT EXISTS message_wakes (
    agent TEXT PRIMARY KEY, state TEXT NOT NULL,
    tries INTEGER NOT NULL, changed_at REAL NOT NULL,
    pid INTEGER, birth_ticks INTEGER, boot_id TEXT
)"""

# Native workers get the first chance to deliver. An accepted Codex enqueue needs a
# running thread, but its row must stay under native confirmation even if wake fails.
_PENDING = f"""SELECT 1 FROM messages WHERE recipient = ? AND created_at + ttl_s >= ?
    AND (status = 'fallback' OR (status = 'queued' AND next_attempt_at IS NULL)
        OR (status = 'handed_off' AND reason = '{CODEX_QUEUE_RECEIPT}'))
"""
_ONLINE = "SELECT 1 FROM registrations WHERE name = ? AND online = 1 AND attempt_id IS NULL"


class WakeLauncher(Protocol):
    def __call__(self, spec: AgentSpec, argv: tuple[str, ...], /) -> ProcessIdentity:
        """Return the foreground process receipt. OSError means a known launch failure."""


@dataclass(frozen=True)
class Wake:
    state: str
    tries: int
    changed_at: float
    process: ProcessIdentity | None


class WakeRecords:
    def __init__(
        self,
        db: sqlite3.Connection,
        lock: AbstractContextManager[object],
        transaction: Callable[[], AbstractContextManager[sqlite3.Connection]],
    ) -> None:
        self._db = db
        self._lock = lock
        self._transaction = transaction

    def states(self) -> dict[str, str]:
        with self._lock:
            return dict(self._db.execute("SELECT agent, state FROM message_wakes"))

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
        return Wake(row["state"], row["tries"], row["changed_at"], process)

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
                "UPDATE message_wakes SET state = 'failed', tries = 0 "
                "WHERE state = 'uncertain' AND boot_id <> ?",
                (boot_id,),
            )
        if changed:
            log.warning("%d message wakes interrupted before recording a launch receipt", changed)

    def claim(self, name: str, now: float, boot_id: str | None) -> bool:
        with self._transaction() as db:
            return bool(
                db.execute(
                    f"""INSERT INTO message_wakes(agent, state, tries, changed_at, boot_id)
                        SELECT ?, 'dispatching', 1, ?, ? WHERE EXISTS ({_PENDING})
                            AND NOT EXISTS ({_ONLINE})
                        ON CONFLICT(agent) DO UPDATE SET state = 'dispatching',
                            tries = tries + 1, changed_at = excluded.changed_at,
                            boot_id = excluded.boot_id
                        WHERE state = 'failed' AND tries < ? AND changed_at + ? <= ?""",
                    (name, now, boot_id, name, now, name, MAX_ATTEMPTS, RETRY_S, now),
                ).rowcount
            )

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
                "boot_id = coalesce(?, boot_id) WHERE agent = ? AND state = ?",
                (state, now, *receipt, name, previous),
            )

    def clear_drained(self, name: str, state: str, now: float) -> bool:
        with self._transaction() as db:
            return bool(
                db.execute(
                    f"DELETE FROM message_wakes WHERE agent = ? AND state = ? "
                    f"AND NOT EXISTS ({_PENDING})",
                    (name, state, name, now),
                ).rowcount
            )

    def cancel_before_spawn(self, name: str) -> None:
        with self._transaction() as db:
            db.execute(
                "DELETE FROM message_wakes WHERE agent = ? AND state = 'dispatching'", (name,)
            )


def launch_static(paths: Paths, spec: AgentSpec, argv: tuple[str, ...]) -> ProcessIdentity:
    """Start the enrolled foreground command without forwarding Relay message text."""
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
    ) -> None:
        self._path = paths.config_dir / "wake.toml"
        self._records = records
        self._clock = clock
        self._launch = launch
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
        for name, enrollment in self._config().items():
            if stopping():
                return
            spec = roster.agents.get(name)
            if (
                spec is None
                or spec.harness not in {Harness.CLAUDE, Harness.CODEX}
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
            if not self._records.pending(name, now):
                if record is not None:
                    self._records.clear_drained(name, "failed", now)
                continue
            if enrollment.stopped or self._records.online(name):
                continue
            if record is not None and (
                record.tries >= MAX_ATTEMPTS or record.changed_at + RETRY_S > now
            ):
                continue
            if not self._records.claim(name, now, self._boot_id):
                continue
            if (
                stopping()
                or self._config().get(name) != enrollment
                or self._records.online(name)
                or not self._records.pending(name, self._clock.now())
            ):
                self._records.cancel_before_spawn(name)
                continue
            self._start(spec, enrollment.command)

    def _observe(self, name: str, record: Wake, now: float, *, online: bool) -> None:
        process = record.process
        assert process is not None
        state = record.state
        if (self._boot_id is not None and process.boot_id != self._boot_id) or _gone(process):
            if state == "registered" and self._records.clear_drained(name, state, now):
                log.info("message wake session for %s released after processing its queue", name)
                return
            self._records.transition(name, state, "failed", now)
            log.warning("message wake foreground process for %s exited", name)
        elif online and state != "registered":
            self._records.transition(name, state, "registered", now, process=process)
        elif state == "started" and record.changed_at + REGISTRATION_S <= now:
            self._records.transition(name, state, "unregistered", now, process=process)
            log.warning("message wake for %s started without a Relay registration", name)

    def _start(self, spec: AgentSpec, argv: tuple[str, ...]) -> None:
        try:
            process = self._launch(spec, argv)
        except OSError as exc:
            self._records.transition(spec.name, "dispatching", "failed", self._clock.now())
            log.warning("message wake for %s failed (%s)", spec.name, type(exc).__name__)
        except Exception as exc:
            self._records.transition(spec.name, "dispatching", "uncertain", self._clock.now())
            log.warning(
                "message wake for %s has an uncertain outcome (%s)", spec.name, type(exc).__name__
            )
        else:
            self._records.transition(
                spec.name,
                "dispatching",
                "started",
                self._clock.now(),
                process=process,
            )
            log.info("message wake started for %s", spec.name)
