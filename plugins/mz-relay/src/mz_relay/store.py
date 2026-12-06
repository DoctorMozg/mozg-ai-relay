"""The SQLite store: messages and their status machine, registrations and contexts."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from mz_relay.clock import Clock, iso_utc
from mz_relay.dashboard_history import (
    UsageObservation,
    initialize_history,
    prune_history,
    reconcile_presence,
    record_usage,
    restart_boundary,
)
from mz_relay.envelope import TERMINAL, Envelope, Kind, Status
from mz_relay.errors import NotFound, PolicyViolation, StoreError
from mz_relay.human_decisions import SCHEMA as DECISION_SCHEMA
from mz_relay.human_decisions import DecisionQueue
from mz_relay.managed.contracts import AttemptRef
from mz_relay.message_wake import BATCH_SCHEMA as WAKE_BATCH_SCHEMA
from mz_relay.message_wake import BOARD_WAKE_SCHEMA, WakeRecords
from mz_relay.message_wake import SCHEMA as WAKE_SCHEMA
from mz_relay.roster import (
    BOARD_SIGNAL_SOURCE,
    MANAGED_PREFIX,
    REQUEST_REMINDER_SOURCE,
    USER_NAME,
    Harness,
    Label,
)

log = logging.getLogger(__name__)

SCHEMA_VERSION = 10
BUSY_TIMEOUT_MS = 5000
TTL_REASON = "ttl"

CONTEXT_INDEX = "CREATE INDEX IF NOT EXISTS messages_context ON messages(context_id, created_at)"
WORK_EVENT_SOURCE = "work"
CODEX_CUTOVER_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS codex_cutovers("
    "source TEXT PRIMARY KEY, destination TEXT NOT NULL UNIQUE, native_id TEXT NOT NULL UNIQUE, "
    "proof_digest BLOB NOT NULL)"
)
WORK_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS work_reports("
    "agent TEXT PRIMARY KEY, summary TEXT NOT NULL, project TEXT, reference TEXT, "
    "attempt_id TEXT, updated_at REAL NOT NULL, zone TEXT)"
)
STATIC_USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS static_session_usage(
    harness TEXT NOT NULL, session_id TEXT NOT NULL, agent TEXT NOT NULL,
    input_tokens INTEGER, output_tokens INTEGER,
    PRIMARY KEY (harness, session_id)
)
"""
MANAGED_CLOSE_SCHEMA = """CREATE TABLE IF NOT EXISTS managed_closures(
    attempt_id TEXT PRIMARY KEY, generation INTEGER
)"""
_ACTIVE_REQUEST_STATUSES = "('delivering','handed_off','delivered','leased','acked')"
REQUEST_ACTIVE_INDEX = (
    "CREATE INDEX IF NOT EXISTS messages_active_request ON messages(recipient) "
    f"WHERE requires_finish=1 AND status IN {_ACTIVE_REQUEST_STATUSES}"
)
REQUEST_ESCALATION_S = 1800
_REQUEST_REMINDER_DELAYS = (900, REQUEST_ESCALATION_S)
_REQUEST_REMINDER_SCHEMA = """CREATE TABLE IF NOT EXISTS request_reminders(
    request_source TEXT NOT NULL, request_id TEXT NOT NULL,
    stage INTEGER NOT NULL CHECK(stage IN (1, 2)),
    PRIMARY KEY(request_source, request_id, stage),
    FOREIGN KEY(request_source, request_id) REFERENCES messages(source, id)
)"""
_REQUEST_REMINDER_INDEX = (
    "CREATE INDEX IF NOT EXISTS messages_unfinished_ack ON messages(updated_at) "
    "WHERE requires_finish=1 AND status='acked'"
)
_REQUEST_AVAILABLE = (
    "(messages.requires_finish=0 OR NOT EXISTS (SELECT 1 FROM messages AS active "
    "WHERE active.recipient=messages.recipient AND active.requires_finish=1 "
    f"AND active.status IN {_ACTIVE_REQUEST_STATUSES}))"
)
_MANAGED_PENDING = (
    "SELECT 1 FROM messages WHERE recipient=? AND "
    "(status IN ('delivering','handed_off','leased') OR "
    "(requires_finish=1 AND status IN ('delivered','acked')) OR "
    "(status IN ('queued','fallback') AND created_at + ttl_s >= ?)) LIMIT 1"
)

SCHEMA = f"""
CREATE TABLE messages(source TEXT NOT NULL, id TEXT NOT NULL, recipient TEXT NOT NULL,
  kind TEXT NOT NULL, context_id TEXT NOT NULL, in_reply_to TEXT, hop INTEGER NOT NULL,
  created_at REAL NOT NULL, ttl_s INTEGER NOT NULL, label TEXT NOT NULL,
  ack_required INTEGER NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL, reason TEXT, via TEXT,
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL, handed_off_at REAL, lease_until REAL,
  updated_at REAL NOT NULL, notified INTEGER NOT NULL DEFAULT 0,
  requires_finish INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(source, id));
CREATE INDEX messages_id ON messages(id);
CREATE INDEX messages_recipient_status ON messages(recipient, status);
CREATE INDEX messages_due ON messages(status, next_attempt_at);
{REQUEST_ACTIVE_INDEX};
{_REQUEST_REMINDER_SCHEMA};
{_REQUEST_REMINDER_INDEX};
{CONTEXT_INDEX};
CREATE TABLE contexts(context_id TEXT PRIMARY KEY, turns INTEGER NOT NULL, turn_cap INTEGER,
  closed_at REAL, closed_by TEXT);
CREATE TABLE registrations(token TEXT PRIMARY KEY, name TEXT NOT NULL, harness TEXT NOT NULL,
  client TEXT NOT NULL, delivery_mode TEXT, binding TEXT, pid INTEGER, created_at REAL NOT NULL,
  last_seen REAL NOT NULL, online INTEGER NOT NULL);
"""

MESSAGE_COLUMNS = (
    "source, id, recipient, kind, context_id, in_reply_to, hop, created_at, ttl_s, label, "
    "ack_required, body, status, reason, via, attempts, next_attempt_at, handed_off_at, "
    "lease_until, updated_at, delivery_attempt_id, source_zone, recipient_zone, zone_approved, "
    "requires_finish"
)
EVENTS_KEPT = 10_000
EVENT_COLUMNS = "seq, at, kind, source, id, recipient, status, agent, online"
# Triggers fill events inside the writing transaction, so no write path can skip one; no body.
EVENT_STATEMENTS = (
    "CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, "
    "kind TEXT NOT NULL, source TEXT, id TEXT, recipient TEXT, status TEXT, agent TEXT, "
    "online INTEGER)",
    "CREATE TRIGGER IF NOT EXISTS events_message_insert AFTER INSERT ON messages BEGIN "
    "INSERT INTO events(at, kind, source, id, recipient, status) "
    "VALUES(NEW.created_at, 'message', NEW.source, NEW.id, NEW.recipient, NEW.status); END",
    "CREATE TRIGGER IF NOT EXISTS events_message_status AFTER UPDATE OF status ON messages "
    "WHEN NEW.status IS NOT OLD.status BEGIN "
    "INSERT INTO events(at, kind, source, id, recipient, status) "
    "VALUES(NEW.updated_at, 'message', NEW.source, NEW.id, NEW.recipient, NEW.status); END",
    # A managed disconnect writes its event explicitly under the board attempt fence.
    "CREATE TRIGGER IF NOT EXISTS events_presence_insert AFTER INSERT ON registrations "
    "WHEN NEW.online = 1 BEGIN INSERT INTO events(at, kind, agent, online) "
    "VALUES(NEW.last_seen, 'presence', NEW.name, 1); END",
    "CREATE TRIGGER IF NOT EXISTS events_presence_update AFTER UPDATE OF online ON registrations "
    "WHEN NEW.online IS NOT OLD.online AND NEW.attempt_id IS NULL "
    "BEGIN INSERT INTO events(at, kind, agent, online) "
    "VALUES(NEW.last_seen, 'presence', NEW.name, EXISTS(SELECT 1 FROM registrations "
    "WHERE name = NEW.name AND online = 1 AND attempt_id IS NULL)); END",
    f"CREATE TRIGGER IF NOT EXISTS events_prune AFTER INSERT ON events BEGIN "
    f"DELETE FROM events WHERE seq <= NEW.seq - {EVENTS_KEPT}; END",
)
REGISTRATION_COLUMNS = (
    "token, name, harness, client, delivery_mode, binding, pid, created_at, last_seen, online, "
    "attempt_id, zone"
)
OPEN_STATUSES = (
    Status.QUEUED,
    Status.DELIVERING,
    Status.HANDED_OFF,
    Status.FALLBACK,
    Status.LEASED,
)
PULLABLE = frozenset({Status.QUEUED, Status.FALLBACK})
BOARD_SIGNAL_PAGE_SIZE = 32
AWAITING_ACK = frozenset({Status.DELIVERED, Status.HANDED_OFF, Status.LEASED})
FALLBACK_MODE = "fallback"
UNREACHABLE_PREFIX = "unreachable:"
# Terminal statuses a sender hears about once; unreachable parked rows are notices too.
NOTICE_STATUSES = frozenset({Status.UNDELIVERABLE, Status.EXPIRED, Status.DENIED})


@dataclass(frozen=True)
class WorkReport:
    agent: str
    summary: str
    project: str | None
    reference: str | None
    attempt_id: str | None
    updated_at: float
    zone: str | None = None


@dataclass(frozen=True)
class ManagedClose:
    # No generation means the operator requested a stop regardless of activity.
    generation: int | None


@dataclass(frozen=True)
class RouteZones:
    source: str
    recipient: str


@dataclass(frozen=True)
class StoredMessage:
    envelope: Envelope
    status: Status
    reason: str | None
    via: str | None
    attempts: int
    next_attempt_at: float | None
    handed_off_at: float | None
    lease_until: float | None
    created_at: float
    updated_at: float
    delivery_attempt_id: str | None = None
    route_zones: RouteZones | None = None
    zone_approved: bool = False
    requires_finish: bool = False


DeliveryGuard = Callable[[StoredMessage], str | None]


@dataclass(frozen=True)
class StatusChange:
    """A status write; None preserves delivery metadata and clears transient scheduling."""

    status: Status
    reason: str | None = None
    via: str | None = None
    attempts: int | None = None
    next_attempt_at: float | None = None
    handed_off_at: float | None = None
    lease_until: float | None = None
    delivery_attempt_id: str | None = None
    zone_approved: bool | None = None


@dataclass(frozen=True)
class ContextState:
    turns: int
    turn_cap: int | None
    closed_by: str | None


@dataclass(frozen=True)
class Registration:
    token: str
    name: str
    harness: Harness
    client: str
    delivery_mode: str | None
    binding: dict[str, object] | None
    pid: int
    created_at: float
    last_seen: float
    online: bool
    attempt_id: str | None = None
    zone: str | None = None


@dataclass(frozen=True)
class Event:
    """One change: a message row's status (kind "message") or an agent going on or offline."""

    seq: int
    at: float
    kind: str
    source: str | None
    id: str | None
    recipient: str | None
    status: str | None
    agent: str | None
    online: bool | None


@dataclass(frozen=True)
class EventPage:
    events: list[Event]
    last_seq: int
    # The newest retained sequence at the same read, even when the page ends earlier.
    head: int
    # True when events after `since` were pruned, so a reader must reload its state.
    gap: bool


class DuplicateMessage(Exception):
    """A message with this source and id is already stored."""


def _placeholders(count: int) -> str:
    return ", ".join("?" * count)


def _status_set(statuses: Status | frozenset[Status], what: str) -> tuple[str, ...]:
    if isinstance(statuses, Status):
        return (statuses.value,)
    if not isinstance(statuses, frozenset) or not statuses:
        raise ValueError(
            f"{what} must be a Status or a non-empty frozenset of them, got {statuses!r}"
        )
    if not all(isinstance(status, Status) for status in statuses):
        raise ValueError(f"{what} holds a value that is not a Status: {statuses!r}")
    return tuple(sorted(status.value for status in statuses))


def _check_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError(f"limit must be a positive int, got {limit!r}")


def _check_name(value: str, what: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{what} must be a non-empty string, got {value!r}")


def _usage_total(rows: list[sqlite3.Row], key: str) -> str | None:
    total = 0
    for row in rows:
        value = row[key]
        if type(value) is not int:
            return None
        total += value
    return str(total) if rows and total < 2**63 else None


def _check_recipients(recipients: Collection[str]) -> tuple[str, ...]:
    # A bare string is a Collection too, and would be read as one recipient per character.
    if isinstance(recipients, str):
        raise ValueError(f"recipients must be a collection of names, got the string {recipients!r}")
    names = tuple(recipients)
    for name in names:
        _check_name(name, "recipient")
    return names


def _check_change(change: StatusChange, expected: Status | frozenset[Status]) -> tuple[str, ...]:
    if not isinstance(change, StatusChange) or not isinstance(change.status, Status):
        raise ValueError(f"change must be a StatusChange with a Status, got {change!r}")
    return _status_set(expected, "expected")


def _message(row: sqlite3.Row) -> StoredMessage:
    created_at = float(row["created_at"])
    # The schema keeps no time column; the envelope was stamped at insert time.
    env = Envelope(
        id=row["id"],
        source=row["source"],
        to=row["recipient"],
        kind=Kind(row["kind"]),
        context_id=row["context_id"],
        in_reply_to=row["in_reply_to"],
        hop=int(row["hop"]),
        time=iso_utc(created_at),
        ttl_s=int(row["ttl_s"]),
        label=Label(row["label"]),
        ack_required=bool(row["ack_required"]),
        body=row["body"],
    )
    source_zone, recipient_zone = row["source_zone"], row["recipient_zone"]
    return StoredMessage(
        envelope=env,
        status=Status(row["status"]),
        reason=row["reason"],
        via=row["via"],
        attempts=int(row["attempts"]),
        next_attempt_at=row["next_attempt_at"],
        handed_off_at=row["handed_off_at"],
        lease_until=row["lease_until"],
        created_at=created_at,
        updated_at=float(row["updated_at"]),
        delivery_attempt_id=row["delivery_attempt_id"],
        route_zones=(
            RouteZones(source_zone, recipient_zone)
            if source_zone is not None and recipient_zone is not None
            else None
        ),
        zone_approved=bool(row["zone_approved"]),
        requires_finish=bool(row["requires_finish"]),
    )


def _event(row: sqlite3.Row) -> Event:
    return Event(
        seq=int(row["seq"]),
        at=float(row["at"]),
        kind=str(row["kind"]),
        source=row["source"],
        id=row["id"],
        recipient=row["recipient"],
        status=row["status"],
        agent=row["agent"],
        online=None if row["online"] is None else bool(row["online"]),
    )


def _registration(row: sqlite3.Row) -> Registration:
    binding: dict[str, object] | None = None
    if row["binding"] is not None:
        loaded = json.loads(row["binding"])
        if not isinstance(loaded, dict):
            raise StoreError(f"registration binding is not a JSON object: {row['binding']!r}")
        binding = loaded
    return Registration(
        token=row["token"],
        name=row["name"],
        harness=Harness(row["harness"]),
        client=row["client"],
        delivery_mode=row["delivery_mode"],
        binding=binding,
        pid=int(row["pid"]),
        created_at=float(row["created_at"]),
        last_seen=float(row["last_seen"]),
        online=bool(row["online"]),
        attempt_id=row["attempt_id"],
        zone=row["zone"],
    )


@dataclass(frozen=True)
class CodexCutover:
    source: str
    destination: str
    native_id: str
    proof_digest: bytes = field(repr=False)


class Store:
    """One SQLite connection for all threads; an RLock orders threads, BEGIN IMMEDIATE processes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        # A native submission and an identity cutover must have a single order.
        self.codex_cutover_lock = threading.RLock()
        self.registration_lock = threading.RLock()
        # Waiters hold only this condition, never _lock, so writers may notify under _lock.
        self._commits = threading.Condition()
        self._generation = 0
        try:
            self._conn = sqlite3.connect(
                path, isolation_level=None, check_same_thread=False, timeout=BUSY_TIMEOUT_MS / 1000
            )
        except sqlite3.Error as exc:
            raise StoreError(f"cannot open database {path}: {exc}") from exc
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._migrate()
            self.decisions = DecisionQueue(self._conn, self._lock, self._transaction)
            self.wakes = WakeRecords(
                self._conn, self._lock, self._transaction, self.registration_lock
            )
        except StoreError:
            self._conn.close()
            raise
        except sqlite3.DatabaseError as exc:
            self._conn.close()
            raise StoreError(f"cannot open database {path}: {exc}") from exc

    def _migrate(self) -> None:
        with self._transaction() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute(WAKE_SCHEMA)
            conn.execute(WAKE_BATCH_SCHEMA)
            conn.execute(BOARD_WAKE_SCHEMA)
            wake_columns = {row["name"] for row in conn.execute("PRAGMA table_info(message_wakes)")}
            if "message_changed_at" not in wake_columns:
                conn.execute("ALTER TABLE message_wakes ADD COLUMN message_changed_at REAL")
            if "board_operation_id" not in wake_columns:
                conn.execute("ALTER TABLE message_wakes ADD COLUMN board_operation_id TEXT")
            conn.execute(CODEX_CUTOVER_SCHEMA)
            conn.execute(MANAGED_CLOSE_SCHEMA)
            conn.execute(STATIC_USAGE_SCHEMA)
            row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row is None:
                for statement in SCHEMA.split(";"):
                    if statement.strip():
                        conn.execute(statement)
                self._migrate_managed_columns(conn)
                self._add_route_zones(conn)
                conn.execute(WORK_SCHEMA)
                for statement in EVENT_STATEMENTS:
                    conn.execute(statement)
                initialize_history(conn)
                for statement in DECISION_SCHEMA:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
                log.info("created store schema %d in %s", SCHEMA_VERSION, self.path)
                return
            try:
                version = int(row["value"])
            except ValueError as exc:
                raise StoreError(
                    f"database schema version is not a number: {row['value']!r}"
                ) from exc
            if version > SCHEMA_VERSION:
                raise StoreError(
                    f"database schema {version} is newer than supported {SCHEMA_VERSION}"
                )
            if version < 2:
                conn.execute(CONTEXT_INDEX)
            self._migrate_managed_columns(conn)
            if version < 7:
                self._add_route_zones(conn)
            conn.execute(WORK_SCHEMA)
            if (
                version < 8
                and not conn.execute(
                    "SELECT 1 FROM pragma_table_info('work_reports') WHERE name='zone'"
                ).fetchone()
            ):
                conn.execute("ALTER TABLE work_reports ADD COLUMN zone TEXT")
            # Already-started legacy work may run concurrently. Apply the new rule only
            # to work still waiting for delivery, leaving historical acknowledgments alone.
            if (
                version < 9
                and not conn.execute(
                    "SELECT 1 FROM pragma_table_info('messages') WHERE name='requires_finish'"
                ).fetchone()
            ):
                conn.execute(
                    "ALTER TABLE messages ADD COLUMN requires_finish INTEGER NOT NULL DEFAULT 0"
                )
                conn.execute(
                    "UPDATE messages SET requires_finish=1 "
                    "WHERE kind='request' AND recipient!=? AND source!=? "
                    "AND status IN ('queued','held','fallback')",
                    (USER_NAME, BOARD_SIGNAL_SOURCE),
                )
            conn.execute(REQUEST_ACTIVE_INDEX)
            conn.execute(_REQUEST_REMINDER_SCHEMA)
            conn.execute(_REQUEST_REMINDER_INDEX)
            for statement in EVENT_STATEMENTS:
                conn.execute(statement)
            initialize_history(conn)
            if version < 4:
                for statement in DECISION_SCHEMA:
                    conn.execute(statement)
            elif version == 4:
                conn.execute("ALTER TABLE human_decisions ADD COLUMN operator TEXT")
                conn.execute("ALTER TABLE human_decisions ADD COLUMN reason TEXT")
            if version < SCHEMA_VERSION:
                conn.execute(
                    "UPDATE meta SET value = ? WHERE key = 'schema_version'",
                    (str(SCHEMA_VERSION),),
                )
                log.info("migrated store schema %d to %d in %s", version, SCHEMA_VERSION, self.path)

    @staticmethod
    def _add_route_zones(db: sqlite3.Connection) -> None:
        columns = {row["name"] for row in db.execute("PRAGMA table_info(messages)")}
        if "source_zone" not in columns:
            db.execute("ALTER TABLE messages ADD COLUMN source_zone TEXT")
            db.execute("ALTER TABLE messages ADD COLUMN recipient_zone TEXT")
            db.execute("ALTER TABLE messages ADD COLUMN zone_approved INTEGER NOT NULL DEFAULT 0")
            # Pending peer data has no verifiable source or destination zone on upgrade.
            db.execute(
                "UPDATE messages SET status=?, reason=?, notified=0, next_attempt_at=NULL, "
                "lease_until=NULL, updated_at=CAST(strftime('%s', 'now') AS REAL) "
                "WHERE source NOT IN (?, ?) AND recipient != ? "
                "AND status IN ('queued','held','fallback','leased','delivering','handed_off')",
                (
                    Status.DENIED.value,
                    "pending message predates zone assignment",
                    USER_NAME,
                    BOARD_SIGNAL_SOURCE,
                    USER_NAME,
                ),
            )
        registrations = {row["name"] for row in db.execute("PRAGMA table_info(registrations)")}
        if "zone" not in registrations:
            db.execute("ALTER TABLE registrations ADD COLUMN zone TEXT")

    @staticmethod
    def _migrate_managed_columns(db: sqlite3.Connection) -> None:
        # The managed columns are an additive extension of the legacy message schema.
        columns = {row["name"] for row in db.execute("PRAGMA table_info(registrations)")}
        if "attempt_id" not in columns:
            db.execute("ALTER TABLE registrations ADD COLUMN attempt_id TEXT")
            db.execute("ALTER TABLE registrations ADD COLUMN mcp_probe INTEGER NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE registrations ADD COLUMN mcp_ready INTEGER NOT NULL DEFAULT 0")
            db.execute("DROP TRIGGER IF EXISTS events_presence_update")
        message_columns = {row["name"] for row in db.execute("PRAGMA table_info(messages)")}
        if "delivery_attempt_id" not in message_columns:
            db.execute("ALTER TABLE messages ADD COLUMN delivery_attempt_id TEXT")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
                with self._commits:
                    self._generation += 1
                    self._commits.notify_all()
            except BaseException:
                # A failed COMMIT may already have rolled back; a second ROLLBACK would mask it.
                if self._conn.in_transaction:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.Error as exc:
                        # The original failure is the one worth reporting; re-raised below.
                        log.warning("rollback failed in %s: %s", self.path, exc)
                raise

    def _select(
        self, where: str, params: tuple[object, ...], tail: str = ""
    ) -> list[StoredMessage]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE {where} {tail}", params
            ).fetchall()
        return [_message(row) for row in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def generation(self) -> int:
        """Counts commits; read it before a query, then wait_commit for the next change."""
        with self._commits:
            return self._generation

    def wait_commit(self, generation: int, timeout_s: float) -> int:
        """Waits until a commit moves past generation or timeout_s passes; the generation now."""
        if not timeout_s >= 0:
            raise ValueError(f"timeout_s must be zero or positive, got {timeout_s!r}")
        with self._commits:
            self._commits.wait_for(lambda: self._generation != generation, timeout_s)
            return self._generation

    def events_after(self, since: int | None, limit: int) -> EventPage:
        """Events with seq above since, oldest first; since None starts at the newest event."""
        _check_limit(limit)
        with self._lock:
            head_row = self._conn.execute("SELECT min(seq), max(seq) FROM events").fetchone()
            oldest = None if head_row[0] is None else int(head_row[0])
            newest = 0 if head_row[1] is None else int(head_row[1])
            if since is None:
                return EventPage(events=[], last_seq=newest, head=newest, gap=False)
            if isinstance(since, bool) or not isinstance(since, int) or since < 0:
                raise ValueError(f"since must be a non-negative int, got {since!r}")
            if since > newest:
                # Only a recreated database counts backwards; the reader restarts at its head.
                return EventPage(events=[], last_seq=newest, head=newest, gap=True)
            rows = self._conn.execute(
                f"SELECT {EVENT_COLUMNS} FROM events WHERE seq > ? ORDER BY seq LIMIT ?",
                (since, limit),
            ).fetchall()
        events = [_event(row) for row in rows]
        gap = oldest is not None and since + 1 < oldest
        return EventPage(
            events=events, last_seq=events[-1].seq if events else since, head=newest, gap=gap
        )

    def insert_message(
        self,
        env: Envelope,
        status: Status,
        now: float,
        *,
        next_attempt_at: float | None,
        close_by: str | None = None,
        route_zones: RouteZones | None = None,
        zone_approved: bool = False,
    ) -> None:
        """Inserts the row and counts a turn; close_by also closes the context, as a done does."""
        if not isinstance(env, Envelope):
            raise ValueError(f"env must be an Envelope, got {type(env).__name__}")
        if not isinstance(status, Status):
            raise ValueError(f"status must be a Status, got {status!r}")
        with self._transaction():
            self._insert_message(
                env,
                status,
                now,
                next_attempt_at=next_attempt_at,
                route_zones=route_zones,
                zone_approved=zone_approved,
            )
            if close_by is not None:
                self._close_context(env.context_id, close_by, now)

    def _insert_message(
        self,
        env: Envelope,
        status: Status,
        now: float,
        *,
        next_attempt_at: float | None,
        route_zones: RouteZones | None = None,
        zone_approved: bool = False,
    ) -> None:
        requires_finish = (
            env.kind is Kind.REQUEST and env.to != USER_NAME and env.source != BOARD_SIGNAL_SOURCE
        )
        inserted = self._conn.execute(
            "INSERT INTO messages(source, id, recipient, kind, context_id, in_reply_to, "
            "hop, created_at, ttl_s, label, ack_required, body, status, next_attempt_at, "
            "updated_at, source_zone, recipient_zone, zone_approved, requires_finish) "
            f"VALUES({_placeholders(19)}) ON CONFLICT(source, id) DO NOTHING",
            (
                env.source,
                env.id,
                env.to,
                env.kind.value,
                env.context_id,
                env.in_reply_to,
                env.hop,
                now,
                env.ttl_s,
                env.label.value,
                int(env.ack_required),
                env.body,
                status.value,
                next_attempt_at,
                now,
                None if route_zones is None else route_zones.source,
                None if route_zones is None else route_zones.recipient,
                int(zone_approved),
                int(requires_finish),
            ),
        )
        if inserted.rowcount == 0:
            log.warning("duplicate message %s from %s", env.id, env.source)
            raise DuplicateMessage(f"message {env.id} from {env.source} is already stored")
        self._conn.execute(
            "INSERT INTO contexts(context_id, turns) VALUES(?, 1) "
            "ON CONFLICT(context_id) DO UPDATE SET turns = turns + 1",
            (env.context_id,),
        )

    def get(self, source: str, msg_id: str) -> StoredMessage | None:
        found = self._select("source = ? AND id = ?", (source, msg_id))
        return found[0] if found else None

    def find_by_id(self, msg_id: str, *, recipient: str | None = None) -> StoredMessage | None:
        _check_name(msg_id, "msg_id")
        where: str = "id = ?"
        params: tuple[object, ...] = (msg_id,)
        if recipient is not None:
            where, params = "id = ? AND recipient = ?", (msg_id, recipient)
        found = self._select(where, params, "ORDER BY created_at DESC LIMIT 1")
        return found[0] if found else None

    def update(
        self,
        source: str,
        msg_id: str,
        change: StatusChange,
        now: float,
        *,
        expected: Status | frozenset[Status],
        expected_attempt: str | None = None,
    ) -> bool:
        """Compare and set the row's status and, for managed outcomes, its delivery attempt."""
        allowed = _check_change(change, expected)
        with self._transaction():
            return self._apply(source, msg_id, change, now, allowed, expected_attempt)

    def update_board_signal(
        self,
        row: StoredMessage,
        change: StatusChange,
        clock: Clock,
        *,
        expected: Status,
        lease_for: float | None = None,
    ) -> bool:
        """Settle an exact Board signal against its original deadline under the writer lock."""
        if row.envelope.source != BOARD_SIGNAL_SOURCE:
            raise ValueError("update_board_signal requires a Board signal")
        if expected is Status.HANDED_OFF and change.status not in {
            Status.HANDED_OFF,
            Status.DELIVERED,
            Status.EXPIRED,
        }:
            raise ValueError("handed-off Board signals can only be confirmed or expire")
        allowed = _check_change(change, expected)
        with self._transaction():
            now = clock.now()
            if row.created_at + row.envelope.ttl_s < now:
                expired = StatusChange(Status.EXPIRED, reason=TTL_REASON)
                changed = self._apply(BOARD_SIGNAL_SOURCE, row.envelope.id, expired, now, allowed)
                return changed and change.status is Status.EXPIRED
            if lease_for is not None:
                change = replace(change, lease_until=now + lease_for)
            return self._apply(BOARD_SIGNAL_SOURCE, row.envelope.id, change, now, allowed)

    def record_acked_delivery(
        self, source: str, msg_id: str, via: str, now: float, *, attempt_id: str
    ) -> None:
        """Keep late native delivery evidence without changing progress or its notification."""
        with self._transaction() as conn:
            row = conn.execute(
                "UPDATE messages SET via=? WHERE source=? AND id=? AND status IN (?,?) "
                "AND delivery_attempt_id=? AND via IS NULL RETURNING recipient,status",
                (via, source, msg_id, Status.ACKED.value, Status.FINISHED.value, attempt_id),
            ).fetchone()
            if row is not None:
                conn.execute(
                    "INSERT INTO events(at,kind,source,id,recipient,status) "
                    "VALUES(?,'message',?,?,?,?)",
                    (now, source, msg_id, row["recipient"], row["status"]),
                )

    def finish_request(self, source: str, msg_id: str, now: float) -> bool:
        """Mark an acknowledged request complete, with idempotent retries."""
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT status FROM messages WHERE source=? AND id=? "
                "AND kind='request' AND recipient!=? AND source!=?",
                (source, msg_id, USER_NAME, BOARD_SIGNAL_SOURCE),
            ).fetchone()
            if row is None:
                return False
            if row["status"] == Status.FINISHED:
                return True
            return self._apply(
                source, msg_id, StatusChange(Status.FINISHED), now, (Status.ACKED.value,)
            )

    def due_request_reminders(self, now: float) -> list[tuple[StoredMessage, int]]:
        """Return unqueued reminder stages in deadline order, timed from receipt."""
        with self._lock:
            rows = self._conn.execute(
                "WITH deadlines(stage, delay) AS (VALUES (1, ?), (2, ?)) "
                f"SELECT {MESSAGE_COLUMNS}, deadlines.stage FROM deadlines CROSS JOIN messages "
                "WHERE requires_finish=1 AND status='acked' AND updated_at <= ? - deadlines.delay "
                "AND NOT EXISTS (SELECT 1 FROM request_reminders "
                "WHERE request_source=messages.source AND request_id=messages.id "
                "AND stage=deadlines.stage) "
                "ORDER BY updated_at + deadlines.delay, messages.rowid, deadlines.stage",
                (*_REQUEST_REMINDER_DELAYS, now),
            ).fetchall()
        return [(_message(row), int(row["stage"])) for row in rows]

    def enqueue_request_reminder(
        self, row: StoredMessage, stage: int, env: Envelope, now: float, *, route_zones: RouteZones
    ) -> bool:
        """Recheck that the request is open and record the notification in one transaction."""
        if type(stage) is not int or not 1 <= stage <= len(_REQUEST_REMINDER_DELAYS):
            raise ValueError("invalid request reminder stage")
        if (
            env.source != REQUEST_REMINDER_SOURCE
            or env.kind is not Kind.INFORM
            or env.ack_required
            or env.context_id != env.id
            or env.in_reply_to is not None
            or (stage == 1 and env.to != row.envelope.to)
        ):
            raise ValueError("request reminders must be standalone informational messages")
        source, msg_id = row.envelope.source, row.envelope.id
        deadline = now - _REQUEST_REMINDER_DELAYS[stage - 1]
        with self._transaction() as conn:
            inserted = conn.execute(
                "INSERT INTO request_reminders(request_source, request_id, stage) "
                "SELECT source, id, ? FROM messages "
                "WHERE source=? AND id=? AND requires_finish=1 AND status='acked' "
                "AND updated_at <= ? ON CONFLICT(request_source, request_id, stage) DO NOTHING",
                (stage, source, msg_id, deadline),
            )
            if inserted.rowcount == 0:
                return False
            self._insert_message(
                env, Status.QUEUED, now, next_attempt_at=now, route_zones=route_zones
            )
        log.info("enqueued stage %d reminder for request %s from %s", stage, msg_id, source)
        return True

    def has_active_request_for_reminders(self, ack_since: float) -> bool:
        """Keep a delivery window open after reminder stages have been enqueued."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM messages WHERE requires_finish=1 AND status='acked' "
                "AND updated_at >= ? LIMIT 1",
                (ack_since,),
            ).fetchone()
        return row is not None

    def update_closing_context(
        self,
        source: str,
        msg_id: str,
        change: StatusChange,
        now: float,
        *,
        expected: Status | frozenset[Status],
    ) -> bool:
        """update, and when it writes, closes the row's context naming its source, as one commit."""
        allowed = _check_change(change, expected)
        with self._transaction() as conn:
            if not self._apply(source, msg_id, change, now, allowed):
                return False
            row = conn.execute(
                "SELECT context_id FROM messages WHERE source = ? AND id = ?", (source, msg_id)
            ).fetchone()
            self._close_context(str(row["context_id"]), source, now)
        return True

    def _apply(
        self,
        source: str,
        msg_id: str,
        change: StatusChange,
        now: float,
        allowed: tuple[str, ...],
        expected_attempt: str | None = None,
    ) -> bool:
        sets = [
            "status = ?",
            "reason = ?",
            "next_attempt_at = ?",
            "lease_until = ?",
            "updated_at = ?",
        ]
        # A row reaching a terminal status is news to its sender, even after an earlier notice.
        if change.status in TERMINAL:
            sets.append("notified = 0")
        params: list[object] = [
            change.status.value,
            change.reason,
            change.next_attempt_at,
            change.lease_until,
            now,
        ]
        for column in ("via", "attempts", "handed_off_at", "delivery_attempt_id", "zone_approved"):
            value = getattr(change, column)
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(value)
        where = f"source = ? AND id = ? AND status IN ({_placeholders(len(allowed))})"
        params.extend((source, msg_id, *allowed))
        if change.status in {Status.DELIVERING, Status.HANDED_OFF, Status.DELIVERED, Status.LEASED}:
            # The same transaction protects native deliveries, inbox pulls, and waiter leases.
            where += f" AND (status NOT IN ('queued','fallback') OR {_REQUEST_AVAILABLE})"
        if expected_attempt is not None:
            where += " AND delivery_attempt_id = ?"
            params.append(expected_attempt)
        cursor = self._conn.execute(f"UPDATE messages SET {', '.join(sets)} WHERE {where}", params)
        return cursor.rowcount == 1

    def due(self, now: float, recipients: Collection[str], limit: int = 50) -> list[StoredMessage]:
        return self._scheduled(Status.QUEUED, now, recipients, limit)

    def confirm_due(self, now: float, recipients: Collection[str]) -> list[StoredMessage]:
        # HANDED_OFF rows reuse next_attempt_at as their next confirm time.
        return self._scheduled(Status.HANDED_OFF, now, recipients, None)

    def _scheduled(
        self, status: Status, now: float, recipients: Collection[str], limit: int | None
    ) -> list[StoredMessage]:
        names = _check_recipients(recipients)
        if limit is not None:
            _check_limit(limit)
        if not names:
            return []
        where = (
            f"status = ? AND next_attempt_at <= ? AND recipient IN ({_placeholders(len(names))})"
        )
        if status is Status.QUEUED:
            where += f" AND {_REQUEST_AVAILABLE}"
        params: tuple[object, ...] = (status.value, now, *names)
        # rowid breaks created_at ties in insert order; ULIDs minted in one ms sort randomly.
        tail = "ORDER BY created_at, rowid"
        if limit is not None:
            tail += " LIMIT ?"
            params = (*params, limit)
        return self._select(where, params, tail)

    def with_status(
        self, statuses: frozenset[Status], *, recipient: str | None = None
    ) -> list[StoredMessage]:
        allowed = _status_set(statuses, "statuses")
        where = f"status IN ({_placeholders(len(allowed))})"
        params: tuple[object, ...] = allowed
        if recipient is not None:
            where += " AND recipient = ?"
            params = (*allowed, recipient)
        return self._select(where, params, "ORDER BY created_at, rowid")

    def earliest_due(
        self, statuses: frozenset[Status], recipients: Collection[str]
    ) -> float | None:
        """The smallest next_attempt_at among the recipients' rows in the statuses."""
        allowed = _status_set(statuses, "statuses")
        names = _check_recipients(recipients)
        if not names:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT min(next_attempt_at) FROM messages "
                f"WHERE status IN ({_placeholders(len(allowed))}) "
                f"AND recipient IN ({_placeholders(len(names))}) "
                f"AND (status != 'queued' OR {_REQUEST_AVAILABLE})",
                (*allowed, *names),
            ).fetchone()
        return None if row[0] is None else float(row[0])

    def open_count(self, recipient: str) -> int:
        """Messages awaiting delivery or acknowledgment, plus requests still in progress."""
        _check_name(recipient, "recipient")
        open_values = tuple(status.value for status in OPEN_STATUSES)
        with self._lock:
            row = self._conn.execute(
                "SELECT count(*) FROM messages WHERE recipient = ? AND "
                f"source != '{BOARD_SIGNAL_SOURCE}' AND "
                f"(status IN ({_placeholders(len(open_values))}) "
                "OR (status = ? AND ack_required = 1) "
                "OR (status = 'acked' AND requires_finish = 1))",
                (recipient, *open_values, Status.DELIVERED.value),
            ).fetchone()
        return int(row[0])

    def managed_close(self, ref: AttemptRef) -> ManagedClose | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT generation FROM managed_closures WHERE attempt_id=?", (ref.attempt_id,)
            ).fetchone()
        return None if row is None else ManagedClose(row["generation"])

    def managed_closing(self, ref: AttemptRef) -> bool:
        return self.managed_close(ref) is not None

    def managed_wake_mail(self, worker: str, now: float) -> dict[tuple[str, str], Status]:
        """Return unexpired inbox work without acquiring delivery or reading message bodies."""
        with self._lock:
            return {
                (row["source"], row["id"]): Status(row["status"])
                for row in self._conn.execute(
                    """SELECT source,id,status FROM messages
                       WHERE recipient=? AND created_at + ttl_s >= ?
                       AND status IN ('queued','fallback','delivering','handed_off','leased')""",
                    (worker, now),
                )
            }

    def managed_work_pending(self, ref: AttemptRef, now: float) -> bool:
        with self._lock:
            return self._conn.execute(_MANAGED_PENDING, (ref.worker_id, now)).fetchone() is not None

    def reserve_managed_close(self, ref: AttemptRef, now: float, *, generation: int | None) -> bool:
        """Order idle closure against committed inbox and in-flight work."""
        with self._transaction() as db:
            if (
                generation is not None
                and db.execute(
                    _MANAGED_PENDING,
                    (ref.worker_id, now),
                ).fetchone()
            ):
                return False
            return bool(
                db.execute(
                    "INSERT INTO managed_closures(attempt_id,generation) VALUES (?,?) "
                    "ON CONFLICT(attempt_id) DO UPDATE SET generation=NULL "
                    "WHERE excluded.generation IS NULL",
                    (ref.attempt_id, generation),
                ).rowcount
            )

    def cancel_idle_close(self, ref: AttemptRef, generation: int) -> None:
        with self._transaction() as db:
            db.execute(
                "DELETE FROM managed_closures WHERE attempt_id=? AND generation=?",
                (ref.attempt_id, generation),
            )

    def past_ttl(self, statuses: frozenset[Status], now: float) -> list[StoredMessage]:
        """Rows in the statuses whose own ttl ended before now."""
        allowed = _status_set(statuses, "statuses")
        return self._select(
            f"status IN ({_placeholders(len(allowed))}) AND created_at + ttl_s < ?",
            (*allowed, now),
            "ORDER BY created_at, rowid",
        )

    def wake_recipient(self, recipient: str, now: float) -> int:
        """Makes the recipient's parked QUEUED rows due now; returns how many."""
        _check_name(recipient, "recipient")
        with self._transaction() as conn:
            woken = conn.execute(
                "UPDATE messages SET next_attempt_at = ?, updated_at = ? "
                "WHERE recipient = ? AND status = ? AND next_attempt_at IS NULL",
                (now, now, recipient, Status.QUEUED.value),
            ).rowcount
        if woken:
            log.info("woke %d parked messages for %s", woken, recipient)
        return woken

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, count(*) FROM messages GROUP BY status"
            ).fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

    def pull_for(
        self,
        recipient: str,
        limit: int,
        now: float,
        *,
        attempt_id: str | None = None,
        guard: DeliveryGuard | None = None,
    ) -> list[StoredMessage]:
        """Delivers the oldest QUEUED and FALLBACK rows via inbox, in one transaction."""
        _check_name(recipient, "recipient")
        _check_limit(limit)
        pullable = _status_set(PULLABLE, "pullable")
        change = StatusChange(Status.DELIVERED, via="inbox")
        with self._transaction() as conn:
            if (
                attempt_id is not None
                and conn.execute(
                    "SELECT 1 FROM managed_closures WHERE attempt_id=?", (attempt_id,)
                ).fetchone()
            ):
                return []
            rows = conn.execute(
                f"SELECT {MESSAGE_COLUMNS} FROM messages "
                f"WHERE recipient = ? AND status IN ({_placeholders(len(pullable))}) "
                f"AND source != '{BOARD_SIGNAL_SOURCE}' "
                "AND created_at + ttl_s >= ? "
                f"AND {_REQUEST_AVAILABLE} "
                "ORDER BY created_at, rowid",
                (recipient, *pullable, now),
            ).fetchall()
            pulled = []
            for raw in rows:
                claimed = self._claim_for_read(_message(raw), change, now, guard)
                if claimed is not None:
                    pulled.append(claimed)
                    if len(pulled) == limit:
                        break
        if pulled:
            log.info("inbox pulled %d messages for %s", len(pulled), recipient)
        return pulled

    def lease_fallback(
        self,
        recipient: str,
        now: float,
        lease_s: float,
        *,
        attempt_id: str | None = None,
        guard: DeliveryGuard | None = None,
    ) -> StoredMessage | None:
        """Leases the oldest FALLBACK row to the rewake waiter, in one transaction."""
        _check_name(recipient, "recipient")
        if not lease_s > 0:
            raise ValueError(f"lease_s must be positive, got {lease_s!r}")
        with self._transaction() as conn:
            if (
                attempt_id is not None
                and conn.execute(
                    "SELECT 1 FROM managed_closures WHERE attempt_id=?", (attempt_id,)
                ).fetchone()
            ):
                return None
            rows = conn.execute(
                f"SELECT {MESSAGE_COLUMNS} FROM messages WHERE recipient = ? AND status = ? "
                f"AND source != '{BOARD_SIGNAL_SOURCE}' "
                f"AND {_REQUEST_AVAILABLE} "
                "ORDER BY created_at, rowid LIMIT ?",
                (recipient, Status.FALLBACK.value, 1 if guard is None else -1),
            ).fetchall()
            change = StatusChange(
                Status.LEASED, lease_until=now + lease_s, delivery_attempt_id=attempt_id
            )
            for raw in rows:
                leased = self._claim_for_read(_message(raw), change, now, guard)
                if leased is not None:
                    log.info(
                        "leased %s to the waiter of %s until %.3f",
                        leased.envelope.id,
                        recipient,
                        now + lease_s,
                    )
                    return leased
        return None

    def _claim_for_read(
        self, row: StoredMessage, change: StatusChange, now: float, guard: DeliveryGuard | None
    ) -> StoredMessage | None:
        env = row.envelope
        expected = (row.status.value,)
        reason = guard(row) if guard is not None else None
        if reason is not None:
            rejected = StatusChange(Status.DENIED, reason=reason)
            self._apply(env.source, env.id, rejected, now, expected)
            log.info("inbox refused %s to %s: %s", env.id, env.to, reason)
            return None
        if self._apply(env.source, env.id, change, now, expected):
            [claimed] = self._select("source = ? AND id = ?", (env.source, env.id))
            return claimed
        return None

    def awaiting_ack(self, recipient: str) -> list[StoredMessage]:
        _check_name(recipient, "recipient")
        awaiting = _status_set(AWAITING_ACK, "awaiting")
        return self._select(
            f"recipient = ? AND ack_required = 1 AND status IN ({_placeholders(len(awaiting))})",
            (recipient, *awaiting),
            "ORDER BY created_at, rowid",
        )

    def active_request(self, recipient: str) -> StoredMessage | None:
        """An acknowledged request this agent still owes a finish for."""
        _check_name(recipient, "recipient")
        rows = self._select(
            "recipient = ? AND requires_finish = 1 AND status = ?",
            (recipient, Status.ACKED.value),
            "ORDER BY created_at, rowid LIMIT 1",
        )
        return rows[0] if rows else None

    def pullable_board_signals(
        self,
        recipient: str,
        now: float,
        *,
        waiter: bool,
        after: tuple[float, str] = (0, ""),
    ) -> list[StoredMessage]:
        statuses = (Status.FALLBACK.value,) if waiter else _status_set(PULLABLE, "pullable")
        return self._select(
            f"source=? AND recipient=? AND status IN ({_placeholders(len(statuses))}) "
            "AND created_at + ttl_s >= ? AND (created_at, id) > (?, ?)",
            (BOARD_SIGNAL_SOURCE, recipient, *statuses, now, *after, BOARD_SIGNAL_PAGE_SIZE),
            "ORDER BY created_at, id LIMIT ?",
        )

    def board_signal_capacity(self, recipient: str, now: float) -> bool:
        """Bound warm signals separately from ordinary inbox work."""
        with self._lock:
            pending = self._conn.execute(
                "SELECT 1 FROM messages WHERE source=? AND recipient=? AND created_at+ttl_s>=? "
                "AND status IN ('queued','fallback','leased','delivering','handed_off') "
                "LIMIT 1 OFFSET ?",
                (BOARD_SIGNAL_SOURCE, recipient, now, BOARD_SIGNAL_PAGE_SIZE - 1),
            ).fetchone()
        return pending is None

    def sent_by(self, source: str, limit: int = 20) -> list[StoredMessage]:
        """The sender's newest messages first."""
        _check_name(source, "source")
        _check_limit(limit)
        return self._select(
            "source = ?", (source, limit), "ORDER BY created_at DESC, rowid DESC LIMIT ?"
        )

    def log(self, context_id: str | None, limit: int) -> list[StoredMessage]:
        """The newest `limit` rows of one context, or of all, returned oldest first."""
        _check_limit(limit)
        params: tuple[object, ...]
        if context_id is None:
            where, params = "1", (limit,)
        else:
            _check_name(context_id, "context_id")
            where, params = "context_id = ?", (context_id, limit)
        newest = self._select(where, params, "ORDER BY created_at DESC, rowid DESC LIMIT ?")
        return newest[::-1]

    def _notice_where(self, source: str) -> tuple[str, tuple[object, ...]]:
        _check_name(source, "source")
        statuses = _status_set(NOTICE_STATUSES, "notice statuses")
        # GLOB, unlike LIKE, matches the prefix case-sensitively and without wildcards.
        where = (
            f"source = ? AND notified = 0 AND (status IN ({_placeholders(len(statuses))}) "
            "OR (status = ? AND reason GLOB ?))"
        )
        return where, (source, *statuses, Status.QUEUED.value, UNREACHABLE_PREFIX + "*")

    def notices_for(self, source: str) -> list[StoredMessage]:
        """The sender's rows it has not been told about yet, oldest first."""
        where, params = self._notice_where(source)
        return self._select(where, params, "ORDER BY created_at, rowid")

    def pending_notices(self, source: str) -> int:
        where, params = self._notice_where(source)
        with self._lock:
            row = self._conn.execute(
                f"SELECT count(*) FROM messages WHERE {where}", params
            ).fetchone()
        return int(row[0])

    def mark_notified(self, rows: Sequence[StoredMessage]) -> int:
        """Marks rows shown to their sender; a row that changed since it was read stays unmarked."""
        if not all(isinstance(row, StoredMessage) for row in rows):
            raise ValueError(f"rows must be StoredMessages, got {rows!r}")
        if not rows:
            return 0
        with self._transaction() as conn:
            marked = sum(
                conn.execute(
                    "UPDATE messages SET notified = 1 "
                    "WHERE source = ? AND id = ? AND status = ? AND reason IS ?",
                    (row.envelope.source, row.envelope.id, row.status.value, row.reason),
                ).rowcount
                for row in rows
            )
        if marked:
            log.debug("marked %d notices as shown", marked)
        return marked

    def upsert_registration(self, reg: Registration) -> None:
        if not isinstance(reg, Registration):
            raise ValueError(f"reg must be a Registration, got {type(reg).__name__}")
        _check_name(reg.token, "token")
        binding = None if reg.binding is None else json.dumps(reg.binding, sort_keys=True)
        with self._transaction() as conn:
            conn.execute(
                f"INSERT INTO registrations({REGISTRATION_COLUMNS}) VALUES({_placeholders(12)}) "
                "ON CONFLICT(token) DO UPDATE SET name = excluded.name, "
                "harness = excluded.harness, "
                "client = excluded.client, delivery_mode = excluded.delivery_mode, "
                "binding = excluded.binding, pid = excluded.pid, created_at = excluded.created_at, "
                "last_seen = excluded.last_seen, online = excluded.online, "
                "attempt_id = excluded.attempt_id, zone = excluded.zone, "
                "mcp_probe = 0, mcp_ready = 0",
                (
                    reg.token,
                    reg.name,
                    reg.harness.value,
                    reg.client,
                    reg.delivery_mode,
                    binding,
                    reg.pid,
                    reg.created_at,
                    reg.last_seen,
                    int(reg.online),
                    reg.attempt_id,
                    reg.zone,
                ),
            )
        log.info(
            "registration of %s (%s, %s) mode %s online=%s",
            reg.name,
            reg.harness.value,
            reg.client,
            reg.delivery_mode,
            reg.online,
        )

    def registration(self, token: str) -> Registration | None:
        found = self._registrations("token = ?", (token,))
        return found[0] if found else None

    def codex_cutover_for(self, name: str) -> CodexCutover | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT source, destination, native_id, proof_digest FROM codex_cutovers "
                "WHERE source = ? OR destination = ?",
                (name, name),
            ).fetchone()
        return None if row is None else CodexCutover(*row)

    def codex_thread_owner(self, native_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT destination FROM codex_cutovers WHERE native_id = ?", (native_id,)
            ).fetchone()
        return None if row is None else str(row["destination"])

    def cutover_codex(self, cutover: CodexCutover, now: float) -> bool:
        """Record the binding and retire source credentials in the same transaction."""
        with self.codex_cutover_lock, self.registration_lock, self._transaction() as db:
            source, destination = cutover.source, cutover.destination
            previous = self.codex_cutover_for(source)
            if previous == cutover:
                return False
            if (
                previous is not None
                or self.codex_cutover_for(destination) is not None
                or self.codex_thread_owner(cutover.native_id) is not None
                or db.execute(
                    "SELECT 1 FROM registrations WHERE name = ? AND online = 1", (destination,)
                ).fetchone()
                is not None
            ):
                raise PolicyViolation(
                    "not_allowed", "Codex cutover conflicts with an existing route"
                )
            db.execute(
                "INSERT INTO codex_cutovers VALUES(?, ?, ?, ?)",
                (source, destination, cutover.native_id, cutover.proof_digest),
            )
            # Previously issued destination credentials have never presented the new proof.
            db.execute(
                "UPDATE registrations SET online = 0, last_seen = ? "
                "WHERE name IN (?, ?) AND online = 1",
                (now, source, destination),
            )
            db.execute("DELETE FROM registrations WHERE name IN (?, ?)", (source, destination))
        return True

    def latest_delivery_registration(
        self, name: str, attempt_id: str | None = None
    ) -> Registration | None:
        """The online binding to deliver through; a waiter's fallback never beats a live one."""
        _check_name(name, "name")
        found = self._registrations(
            "name = ? AND attempt_id IS ? AND online = 1 AND delivery_mode IS NOT NULL",
            (name, attempt_id, FALLBACK_MODE),
            "ORDER BY delivery_mode = ?, created_at DESC, rowid DESC LIMIT 1",
        )
        return found[0] if found else None

    def _registrations(
        self, where: str, params: tuple[object, ...], tail: str = ""
    ) -> list[Registration]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {REGISTRATION_COLUMNS} FROM registrations WHERE {where} {tail}", params
            ).fetchall()
        return [_registration(row) for row in rows]

    def set_online(
        self, token: str, online: bool, now: float, *, current_attempt: str | None = None
    ) -> None:
        _check_name(token, "token")
        with self._transaction() as db:
            row = db.execute(
                "UPDATE registrations SET online=?, last_seen=?, "
                "mcp_probe=CASE WHEN ? THEN mcp_probe ELSE 0 END, "
                "mcp_ready=CASE WHEN ? THEN mcp_ready ELSE 0 END WHERE token=? "
                "RETURNING name, attempt_id",
                (int(online), now, int(online), int(online), token),
            ).fetchone()
            if (
                row is not None
                and current_attempt is not None
                and row["attempt_id"] == current_attempt
            ):
                db.execute(
                    "INSERT INTO events(at, kind, agent, online) "
                    "VALUES(?, 'presence', ?, EXISTS(SELECT 1 FROM registrations "
                    "WHERE name=? AND attempt_id=? AND online=1))",
                    (now, row["name"], row["name"], current_attempt),
                )

    def record_ext_change(
        self, ext: str, actor: str, now: float, *, action: str | None = None
    ) -> None:
        """An `ext` event: an extension changed its own state, so watchers reload it."""
        _check_name(ext, "ext")
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO events(at, kind, source, agent, status) VALUES(?, 'ext', ?, ?, ?)",
                (now, ext, actor, action),
            )

    def replace_work_report(self, report: WorkReport) -> None:
        """Replace the identity's report and publish an anonymous invalidation atomically."""
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO work_reports(agent, summary, project, reference, attempt_id, "
                "updated_at, zone) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(agent) DO UPDATE SET summary=excluded.summary, "
                "project=excluded.project, reference=excluded.reference, "
                "attempt_id=excluded.attempt_id, updated_at=excluded.updated_at, "
                "zone=excluded.zone",
                (
                    report.agent,
                    report.summary,
                    report.project,
                    report.reference,
                    report.attempt_id,
                    report.updated_at,
                    report.zone,
                ),
            )
            conn.execute(
                "INSERT INTO events(at, kind, source) VALUES(?, 'ext', ?)",
                (report.updated_at, WORK_EVENT_SOURCE),
            )

    def static_usage_totals(
        self,
        agent: str,
        harness: Harness,
        observed: tuple[str, int | None, int | None] | None,
        *,
        history: UsageObservation | None = None,
    ) -> tuple[str | None, str | None]:
        """Keep one monotonic sample per native session, including after agent reconnects."""
        with self._transaction() as db:
            if observed is not None:
                row = db.execute(
                    """INSERT INTO static_session_usage
                    (agent, harness, session_id, input_tokens, output_tokens)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(harness, session_id) DO UPDATE SET
                        input_tokens = COALESCE(MAX(input_tokens, excluded.input_tokens),
                                                input_tokens, excluded.input_tokens),
                        output_tokens = COALESCE(MAX(output_tokens, excluded.output_tokens),
                                                 output_tokens, excluded.output_tokens)
                    WHERE static_session_usage.agent = excluded.agent
                    RETURNING agent""",
                    (agent, harness.value, *observed),
                ).fetchone()
                if row is None:
                    return None, None
                if history is not None:
                    record_usage(db, history)
            rows = db.execute(
                "SELECT input_tokens, output_tokens FROM static_session_usage "
                "WHERE agent = ? AND harness = ?",
                (agent, harness.value),
            ).fetchall()
        return _usage_total(rows, "input_tokens"), _usage_total(rows, "output_tokens")

    def work_report(self, agent: str) -> WorkReport | None:
        return self.work_reports((agent,)).get(agent)

    def work_reports(self, agents: Sequence[str]) -> dict[str, WorkReport]:
        if not agents:
            return {}
        with self._lock:
            rows = self._conn.execute(
                "SELECT agent, summary, project, reference, attempt_id, updated_at, zone "
                f"FROM work_reports WHERE agent IN ({_placeholders(len(agents))})",
                tuple(agents),
            ).fetchall()
        return {
            row["agent"]: WorkReport(
                row["agent"],
                row["summary"],
                row["project"],
                row["reference"],
                row["attempt_id"],
                row["updated_at"],
                row["zone"],
            )
            for row in rows
        }

    def maintain_dashboard(
        self,
        now: float,
        *,
        agents: Collection[str] | None = None,
        attempts: Mapping[str, str] | None = None,
    ) -> None:
        with self._transaction() as db:
            if agents is not None:
                reconcile_presence(db, now, agents, self.online_names(attempts))
            prune_history(db, now)

    def mark_all_offline(self, now: float | None = None) -> None:
        with self._transaction() as conn:
            if now is not None:
                restart_boundary(conn, now)
            changed = conn.execute(
                "UPDATE registrations SET online=0, mcp_probe=0, mcp_ready=0, "
                "last_seen=COALESCE(?,last_seen) WHERE online=1",
                (now,),
            ).rowcount
        log.info("marked %d registrations offline", changed)

    def record_mcp_probe(self, token: str) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE registrations SET mcp_probe=1 WHERE token=? "
                "AND online=1 AND client='mcp' AND attempt_id IS NOT NULL",
                (token,),
            )

    def mark_mcp_ready(self, token: str, now: float) -> bool:
        with self._transaction() as db:
            row = db.execute(
                "SELECT name, mcp_ready FROM registrations WHERE token=? "
                "AND online=1 AND client='mcp' AND mcp_probe=1 AND attempt_id IS NOT NULL",
                (token,),
            ).fetchone()
            if row is None:
                return False
            if not row["mcp_ready"]:
                db.execute("UPDATE registrations SET mcp_ready=1 WHERE token=?", (token,))
                db.execute(
                    "INSERT INTO events(at, kind, source, agent) VALUES(?, 'ext', 'managed', ?)",
                    (now, row["name"]),
                )
            return True

    def online_names(self, attempts: Mapping[str, str] | None = None) -> set[str]:
        return self._present_names(attempts or {}, ready=False)

    def ready_names(self, attempts: Mapping[str, str]) -> set[str]:
        return self._present_names(attempts, ready=True)

    def _present_names(self, attempts: Mapping[str, str], *, ready: bool) -> set[str]:
        where = "online=1 AND mcp_ready=1" if ready else "online=1"
        with self._lock:
            rows = self._conn.execute(
                f"SELECT DISTINCT name, attempt_id FROM registrations WHERE {where}"
            ).fetchall()
        return {
            name
            for name, attempt in rows
            if (attempt is not None and attempts.get(name) == attempt)
            or (attempt is None and not name.startswith(MANAGED_PREFIX) and not ready)
        }

    def context_state(self, context_id: str) -> ContextState:
        """Turns, turn-cap override and closer; a context never written has no turns."""
        _check_name(context_id, "context_id")
        with self._lock:
            row = self._conn.execute(
                "SELECT turns, turn_cap, closed_at, closed_by FROM contexts WHERE context_id = ?",
                (context_id,),
            ).fetchone()
        if row is None:
            return ContextState(turns=0, turn_cap=None, closed_by=None)
        turn_cap = None if row["turn_cap"] is None else int(row["turn_cap"])
        closed_by = None if row["closed_at"] is None else str(row["closed_by"])
        return ContextState(turns=int(row["turns"]), turn_cap=turn_cap, closed_by=closed_by)

    def _close_context(self, context_id: str, by: str, now: float) -> None:
        # Runs inside the caller's transaction; the first closer stays the one named.
        _check_name(by, "closer")
        closed = self._conn.execute(
            "UPDATE contexts SET closed_at = ?, closed_by = ? "
            "WHERE context_id = ? AND closed_at IS NULL",
            (now, by, context_id),
        ).rowcount
        if closed:
            log.info("context %s closed by %s", context_id, by)

    def extend_context(self, context_id: str, by: int, default_cap: int) -> int:
        """Adds `by` to the context's cap, or to default_cap without an override; the new cap."""
        _check_name(context_id, "context_id")
        for value, what in ((by, "by"), (default_cap, "default_cap")):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{what} must be a positive int, got {value!r}")
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT turn_cap FROM contexts WHERE context_id = ?", (context_id,)
            ).fetchone()
            if row is None:
                raise NotFound("not_found", f"no context {context_id}")
            base = default_cap if row["turn_cap"] is None else int(row["turn_cap"])
            conn.execute(
                "UPDATE contexts SET turn_cap = ? WHERE context_id = ?", (base + by, context_id)
            )
        log.info("context %s turn cap raised by %d to %d", context_id, by, base + by)
        return base + by
