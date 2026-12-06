"""Static message wake through daemon startup, workers, and request dispatch."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from functools import partial

import pytest
from mz_relay.delivery import DeliveryJob, DeliveryResult, Outcome
from mz_relay.envelope import Envelope, Kind, Status
from mz_relay.errors import RelayError
from mz_relay.ext import board_data
from mz_relay.ids import new_id
from mz_relay.managed.keeper_client import ProcessIdentity
from mz_relay.message_wake import (
    BOARD_WAKE_PAGE_SIZE,
    CODEX_QUEUE_RECEIPT,
    MAX_ATTEMPTS,
    RETRY_S,
    WakeRecords,
)
from mz_relay.paths import Paths
from mz_relay.protocol import PROTOCOL_VERSION, Request
from mz_relay.relayd import EXIT_CONFIG, DaemonConfig, RelayDaemon
from mz_relay.roster import AgentSpec, Harness
from mz_relay.service import ConnState
from mz_relay.store import BOARD_SIGNAL_PAGE_SIZE, Registration, StatusChange, Store
from relay_rig import FakeAdapter, FakeClock, InThread, envelope, result, wait_until

OPERATOR = "fixture-board-wake-proof"
PLANNER_PROOF = "fixture-planner-wake-proof"


@dataclass
class Launcher:
    error: Exception | None = None
    calls: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

    def __call__(self, spec: AgentSpec, argv: tuple[str, ...]) -> ProcessIdentity:
        self.calls.append((spec.name, argv))
        if self.error is not None:
            raise self.error
        identity = ProcessIdentity.capture(os.getpid())
        assert identity is not None
        return identity


class Daemon(RelayDaemon):
    """Run the real daemon workers and service without binding a socket."""

    listening: threading.Event
    run_delivery: bool
    run_wake: bool

    def _serve_listeners(self) -> int:
        harness = next(iter(self._adapters))
        delivery = InThread(lambda: self._work(harness)) if self.run_delivery else None
        wake = InThread(self._wake_messages) if self.run_wake else None
        self.listening.set()
        self._stop.wait()
        if delivery is not None:
            delivery.result()
        if wake is not None:
            wake.result()
        return 0

    def call(self, conn: ConnState, op: str, args: dict[str, object]) -> dict[str, object]:
        return self._service.dispatch(conn, Request(rid=1, op=op, args=args))

    def reconcile_wake(self) -> None:
        self._message_wake.run_once(self._wake_roster.current(), self._stop.is_set)


@dataclass(frozen=True)
class Client:
    daemon: Daemon
    conn: ConnState

    def call(self, op: str, args: dict[str, object]) -> dict[str, object]:
        return self.daemon.call(self.conn, op, args)


@dataclass
class Rig:
    paths: Paths
    harness: Harness
    launcher: Launcher = field(default_factory=Launcher)
    clock: FakeClock = field(default_factory=FakeClock)
    running: Daemon = field(init=False)
    adapter: FakeAdapter = field(init=False)

    def enroll(
        self, *, stopped: bool = False, command: tuple[str, ...] = ("/fake/resume", "session-7")
    ) -> None:
        path = self.paths.config_dir / "wake.toml"
        path.touch(mode=0o600)
        path.write_text(
            f"[agents.bob]\ncommand = {json.dumps(command)}\nstopped = {str(stopped).lower()}\n",
            encoding="utf-8",
        )

    @contextmanager
    def daemon(
        self,
        *,
        outcome: Outcome = Outcome.PULL_ONLY,
        detail: str = "",
        production: bool = False,
        board: bool = False,
        notes: bool = True,
        planner: str | None = None,
        run_delivery: bool = True,
        run_wake: bool = True,
    ) -> Iterator[Client]:
        if board:
            files = [
                ("operator.key", f"{OPERATOR}\n"),
                ("managed.toml", 'operator_capability = "operator.key"\n'),
            ]
            if planner is not None:
                files[1] = (
                    "managed.toml",
                    files[1][1]
                    + (
                        f'\n[orchestrators.{planner}]\ncapability="planner.key"\n'
                        "projects=[]\nprofiles=[]\nrepositories=[]\nactions=[]\n"
                    ),
                )
                files.append(("planner.key", PLANNER_PROOF + "\n"))
            for name, contents in files:
                path = self.paths.config_dir / name
                path.touch(mode=0o600)
                path.write_text(contents)
        auditor_zone = "personal" if board else "company-a"
        enabled = json.dumps(["board", "notes"] if notes else ["board"])
        self.paths.roster.write_text(
            f'''version = 1
[policy.zone_routes.company-a]
personal = "hold"

[agents.bob]
harness = "{self.harness}"
label = "personal"
zone = "personal"
role = "builder"
description = "Builds planned changes."
cwd = "{self.paths.config_dir}"
'''
            + (
                f'claude_config_dir = "{self.paths.config_dir}"\n'
                if self.harness is Harness.CLAUDE
                else 'codex_thread = "worker"\n'
                if self.harness is Harness.CODEX
                else ""
            )
            + f"""
[agents.carol]
harness = "opencode"
label = "corporate"
zone = "{auditor_zone}"
role = "auditor"
description = "Audits changes."
may_send_to = ["bob"]
"""
            + (f"\n[extensions]\nenabled = {enabled}\n" if board else "")
            + (f'\n[planner]\nprincipal="{planner}"\nproject="work"\n' if planner else ""),
            encoding="utf-8",
        )
        adapter = FakeAdapter(
            roster_binding=self.harness is Harness.CODEX or outcome is Outcome.CONFIRMED,
            outcomes=[result(outcome, detail)] * 10,
            confirms=[result(Outcome.HANDED_OFF)] * 10,
        )
        self.adapter = adapter
        daemon = Daemon(
            DaemonConfig(
                paths=self.paths,
                clock=self.clock,
                wake_launcher=None if production else self.launcher,
            ),
            {self.harness: adapter},
        )
        daemon.listening = threading.Event()
        daemon.run_delivery = run_delivery
        daemon.run_wake = run_wake
        self.running = daemon
        runner = InThread(daemon.serve_forever)
        try:
            assert daemon.listening.wait(3)
            with self.client("cli") as client:
                yield client
        finally:
            daemon.request_stop()
            assert runner.result() == 0

    @contextmanager
    def client(self, kind: str) -> Iterator[Client]:
        conn = ConnState(conn_id=next(self.running._conn_ids), peer_uid=os.getuid())
        client = Client(self.running, conn)
        client.call("hello", {"client": kind, "protocol": PROTOCOL_VERSION, "pid": os.getpid()})
        try:
            yield client
        finally:
            self.running._service.connection_closed(conn)

    def register(self, client: Client, name: str = "bob", **extra: object) -> object:
        args: dict[str, object] = {
            "name": name,
            "harness": self.harness if name == "bob" else "opencode",
            "cwd": str(self.paths.config_dir),
            "pid": os.getpid(),
        }
        if name == "bob" and self.harness is Harness.CLAUDE:
            args["config_dir"] = str(self.paths.config_dir)
        args.update(extra)
        return client.call("register", args)["token"]

    def send(self, *, kind: Kind = Kind.REQUEST) -> str:
        msg_id = new_id()
        with self.client("cli") as client:
            client.call(
                "send_as_user",
                {"to": "bob", "id": msg_id, "kind": kind.value, "body": "work from inbox"},
            )
        return msg_id

    def message_status(self, msg_id: str, source: str = "user") -> Status | None:
        with closing(Store(self.paths.db)) as store:
            row = store.get(source, msg_id)
            return None if row is None else row.status

    def parked(self, msg_id: str) -> bool:
        with closing(Store(self.paths.db)) as store:
            row = store.get("user", msg_id)
            return row is not None and row.status is Status.QUEUED and row.next_attempt_at is None

    def inbox(self, client: Client, *, count: int = 1) -> list[str]:
        token = self.register(client)
        ids: list[str] = []

        def pull() -> bool:
            inbox = client.call("inbox", {"token": token})["messages"]
            assert isinstance(inbox, list)
            ids.extend(str(message["envelope"]["id"]) for message in inbox)
            return len(ids) >= count

        # Register wakes parked native delivery. Inbox may race that finite attempt.
        assert wait_until(pull, 3)
        return ids

    def wake_state(self, client: Client) -> object:
        reply = client.call("status", {})
        agents = reply["agents"]
        assert isinstance(agents, list)
        return next(agent.get("wake") for agent in agents if agent["name"] == "bob")

    @staticmethod
    def board_action(client: Client, action: str, **args: object) -> dict[str, object]:
        return client.call(
            "ext_human",
            {"ext": "board", "action": action, "args": args, "operator_credential": OPERATOR},
        )

    def change_zone(self, agent: str, zone: str) -> None:
        prefix, suffix = self.paths.roster.read_text().split(f"[agents.{agent}]\n", 1)
        stanza, separator, following = suffix.partition("\n[")
        assignment = f'zone = "{zone}"'
        lines = [assignment if line.startswith("zone = ") else line for line in stanza.splitlines()]
        self.paths.roster.write_text(
            f"{prefix}[agents.{agent}]\n" + "\n".join(lines) + separator + following
        )

    def board_ticket(self, **extra: object) -> str:
        with self.client("mcp") as planner:
            token = self.register(planner, "carol")
            response = planner.call(
                "ext_call",
                {
                    "token": token,
                    "tool": "board_post",
                    "args": {
                        "project": "work",
                        "title": "Implement",
                        "body": "Ticket text must not reach the launcher",
                        "acceptance": "The worker claims this exact ID",
                        **extra,
                    },
                },
            )
        return str(response["id"])


@pytest.fixture(params=[Harness.CODEX, Harness.CLAUDE])
def rig(request: pytest.FixtureRequest, relay_paths: Paths) -> Rig:
    return Rig(relay_paths, Harness(request.param))


def test_board_only_wake_preserves_exact_claim_and_fence_on_restart(rig: Rig) -> None:
    with rig.daemon(board=True) as client:
        rig.enroll(stopped=True)
        rig.board_action(client, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        rig.board_action(
            client, "reserve", project="work", id=ticket, agent="bob", operation_id="reservation-1"
        )
        rig.running.reconcile_wake()
        assert not rig.launcher.calls
        rig.enroll()
        assert wait_until(lambda: len(rig.launcher.calls) == 1, 3)
        assert rig.launcher.calls == [("bob", ("/fake/resume", "session-7"))]

    with rig.daemon(board=True):
        rig.send()
        rig.running.reconcile_wake()
        with rig.client("mcp") as worker:
            token = rig.register(worker)
            reserved = worker.call(
                "ext_call", {"token": token, "tool": "board_reservation", "args": {}}
            )
            assert reserved["reservation"] == {
                "project": "work",
                "ticket_id": ticket,
                "worker": "bob",
                "operation_id": "reservation-1",
            }
            claimed = worker.call(
                "ext_call", {"token": token, "tool": "board_claim", "args": {"id": ticket}}
            )
            assert claimed["id"] == ticket
            assert len(rig.launcher.calls) == 1


@pytest.mark.parametrize("uncertain", [False, True], ids=["known-failure", "uncertain"])
def test_board_wake_preserves_failed_work_and_retries_only_known_failure(
    rig: Rig, uncertain: bool
) -> None:
    rig.launcher.error = RuntimeError("missing receipt") if uncertain else OSError("launch failed")
    expected = "uncertain" if uncertain else "failed"
    rig.enroll()
    with rig.daemon(board=True) as client:
        rig.board_action(client, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        rig.board_action(
            client, "reserve", project="work", id=ticket, agent="bob", operation_id="reservation-1"
        )
        assert wait_until(lambda: len(rig.launcher.calls) == 1, 3)
        assert wait_until(
            lambda: (
                (record := rig.running._store.wakes.get("bob")) is not None
                and record.state == expected
            ),
            3,
        )
        view = rig.board_action(client, "task", id=ticket)["task"]
        assert isinstance(view, dict)
        assert view["designated_worker"] == "bob"
        assert view["state"] == "open"

    rig.launcher.error = None
    with rig.daemon(board=True):
        rig.running.reconcile_wake()
        assert len(rig.launcher.calls) == 1
        rig.clock.advance(RETRY_S)
        rig.running.reconcile_wake()
        if uncertain:
            assert len(rig.launcher.calls) == 1
        else:
            assert wait_until(lambda: len(rig.launcher.calls) == 2, 3)


def test_message_and_board_share_one_launch_when_both_are_ready(rig: Rig) -> None:
    rig.enroll(stopped=True)
    with rig.daemon(board=True) as client:
        rig.board_action(client, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        rig.board_action(
            client, "reserve", project="work", id=ticket, agent="bob", operation_id="reservation-1"
        )
        message = new_id()
        now = rig.clock.now()
        with closing(Store(rig.paths.db)) as store:
            store.insert_message(
                envelope(message, source="user", label="local", at=now),
                Status.QUEUED,
                now,
                next_attempt_at=None,
            )
        rig.enroll()
        assert wait_until(lambda: len(rig.launcher.calls) == 1, 3)
        rig.running.reconcile_wake()
        assert rig.launcher.calls == [("bob", ("/fake/resume", "session-7"))]
        assert rig.parked(message)


def test_exhausted_board_reservation_does_not_hide_later_ready_work(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.enroll()
    rig.launcher.error = OSError("launch failed")
    with rig.daemon(board=True) as client:
        rig.board_action(client, "create_project", name="work", zone="personal")
        first, second = rig.board_ticket(priority=10), rig.board_ticket()
        rig.board_action(
            client, "reserve", project="work", id=first, agent="bob", operation_id="first"
        )

        def failed(expected: int) -> bool:
            record = rig.running._store.wakes.get("bob")
            return (
                len(rig.launcher.calls) == expected
                and record is not None
                and record.state == "failed"
            )

        for attempt in range(1, MAX_ATTEMPTS + 1):
            assert wait_until(partial(failed, attempt), 3)
            if attempt < MAX_ATTEMPTS:
                rig.clock.advance(RETRY_S)
        rig.launcher.error = None
        rechecked: list[str] = []
        admit = rig.running._board_wake_admission

        @contextmanager
        def track_exact_recheck(spec: AgentSpec, operation: str) -> Iterator[bool]:
            rechecked.append(operation)
            with admit(spec, operation) as eligible:
                yield eligible

        monkeypatch.setattr(rig.running._message_wake, "_board_admission", track_exact_recheck)
        rig.board_action(
            client, "reserve", project="work", id=second, agent="bob", operation_id="second"
        )
        assert wait_until(lambda: len(rig.launcher.calls) == MAX_ATTEMPTS + 1, 3)
        assert rechecked == ["second"]
        with closing(sqlite3.connect(rig.paths.db)) as db:
            assert dict(db.execute("SELECT operation_id, tries FROM board_wake_attempts")) == {
                "first": MAX_ATTEMPTS,
                "second": 1,
            }


def test_board_wake_pages_past_blocked_and_exhausted_reservations(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.enroll()
    exhausted_pages = 64
    high_count = (exhausted_pages + 1) * BOARD_WAKE_PAGE_SIZE
    with rig.daemon(board=True, run_wake=False) as client:
        rig.board_action(client, "create_project", name="work", zone="personal")
        prerequisite = rig.board_ticket()
        ticket = rig.board_ticket()
        rig.board_action(
            client, "reserve", project="work", id=ticket, agent="bob", operation_id="ready"
        )
        with closing(sqlite3.connect(rig.paths.state_dir / "ext" / "board.db")) as board, board:
            board.executemany(
                """INSERT INTO tasks(id, project, n, title, body, acceptance, state, priority,
                                     creator, designated_worker, created_at, updated_at)
                   VALUES (?, 'work', ?, 'Higher priority', '', '', 'open', 10, 'cli', 'bob', 0, 0)
                """,
                ((f"high-{i}", i + 3) for i in range(high_count)),
            )
            board.executemany(
                "INSERT INTO static_reservations(operation_id, ticket_id, worker) "
                "VALUES (?, ?, 'bob')",
                ((f"operation-{i}", f"high-{i}") for i in range(high_count)),
            )
            board.executemany(
                "INSERT INTO task_deps(task, depends_on) VALUES (?, ?)",
                ((f"high-{i}", prerequisite) for i in range(BOARD_WAKE_PAGE_SIZE)),
            )
        with closing(sqlite3.connect(rig.paths.db)) as relay, relay:
            relay.executemany(
                "INSERT INTO board_wake_attempts(operation_id, tries, changed_at) VALUES (?, ?, ?)",
                ((f"operation-{i}", MAX_ATTEMPTS, rig.clock.now()) for i in range(high_count)),
            )

        checked: list[str] = []
        probed: list[str] = []
        ready = board_data.ready
        claim = WakeRecords.claim_board

        def track_ready(db: sqlite3.Connection, ticket_id: str) -> bool:
            checked.append(ticket_id)
            return ready(db, ticket_id)

        def track_claim(
            records: WakeRecords, name: str, operation: str, now: float, boot_id: str | None
        ) -> bool:
            probed.append(operation)
            return claim(records, name, operation, now, boot_id)

        monkeypatch.setattr(board_data, "ready", track_ready)
        monkeypatch.setattr(WakeRecords, "claim_board", track_claim)
        for page in range(exhausted_pages + 1):
            checked.clear()
            probed.clear()
            rig.running.reconcile_wake()
            start = page * BOARD_WAKE_PAGE_SIZE
            numbers = range(start, start + BOARD_WAKE_PAGE_SIZE)
            assert checked == [f"high-{i}" for i in numbers]
            assert probed == ([f"operation-{i}" for i in numbers] if page else [])
            assert not rig.launcher.calls

        checked.clear()
        probed.clear()
        rig.running.reconcile_wake()
        assert checked == [ticket, ticket]
        assert probed == ["ready"]
        assert rig.launcher.calls == [("bob", ("/fake/resume", "session-7"))]


def test_board_failure_does_not_delay_message_retry(rig: Rig) -> None:
    rig.enroll()
    rig.launcher.error = OSError("launch failed")
    with rig.daemon(board=True) as client:
        rig.board_action(client, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        message = new_id()
        now = rig.clock.now()
        with closing(Store(rig.paths.db)) as store:
            store.insert_message(
                envelope(message, source="user", label="local", at=now),
                Status.QUEUED,
                now,
                next_attempt_at=None,
            )
        assert wait_until(lambda: rig.wake_state(client) == "failed", 3)
        assert rig.parked(message)
        rig.clock.advance(RETRY_S / 2)
        rig.board_action(
            client, "reserve", project="work", id=ticket, agent="bob", operation_id="reservation-1"
        )
        assert wait_until(lambda: len(rig.launcher.calls) == 2, 3)
        assert wait_until(lambda: rig.wake_state(client) == "failed", 3)
        rig.clock.advance(RETRY_S / 2)
        assert wait_until(lambda: len(rig.launcher.calls) == 3, 3)
        with closing(sqlite3.connect(rig.paths.db)) as db:
            assert db.execute("SELECT tries FROM board_wake_attempts").fetchone() == (1,)


def test_board_process_lifecycle_preserves_message_retry_clock(relay_paths: Paths) -> None:
    with closing(Store(relay_paths.db)) as store:
        now = FakeClock().now()
        key = new_id()
        store.insert_message(
            envelope(key, source="user", label="local", at=now),
            Status.QUEUED,
            now,
            next_attempt_at=None,
        )
        assert store.wakes.claim("bob", now, None)
        store.wakes.transition("bob", "dispatching", "failed", now)
        assert store.wakes.claim_board("bob", "reservation-1", now + 5, None)
        process = ProcessIdentity.capture(os.getpid())
        assert process is not None
        store.wakes.transition("bob", "dispatching", "started", now + 6, process=process)
        store.wakes.transition("bob", "started", "registered", now + 7, process=process)
        assert store.update(
            "user",
            key,
            StatusChange(Status.QUEUED, next_attempt_at=now + 7),
            now + 7,
            expected=Status.QUEUED,
        )
        assert not store.wakes.clear_drained("bob", now + 8)
        assert store.update(
            "user", key, StatusChange(Status.QUEUED), now + 8, expected=Status.QUEUED
        )
        store.wakes.transition("bob", "registered", "failed", now + 8)
        assert not store.wakes.claim("bob", now + RETRY_S - 1, None)
        assert store.wakes.claim("bob", now + RETRY_S, None)


@pytest.mark.parametrize("change", ["revoke", "dependency", "zone", "roster", "stop"])
def test_board_wake_rechecks_before_launch(
    rig: Rig, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.enroll(stopped=True)
    with rig.daemon(board=True, run_wake=False) as client:
        rig.board_action(client, "create_project", name="work", zone="personal")
        prerequisite = rig.board_ticket()
        rig.board_action(client, "move", id=prerequisite, state="done")
        ticket = rig.board_ticket(depends_on=[prerequisite])
        rig.board_action(
            client, "reserve", project="work", id=ticket, agent="bob", operation_id="reservation-1"
        )
        admit = rig.running._board_wake_admission

        @contextmanager
        def change_before_start(spec: AgentSpec, operation: str) -> Iterator[bool]:
            assert operation == "reservation-1"
            if change == "revoke":
                rig.board_action(client, "revoke_reservation", operation_id=operation)
            elif change == "dependency":
                rig.board_action(client, "move", id=prerequisite, state="open")
            elif change == "zone":
                rig.change_zone("bob", "company-a")
            elif change == "roster":
                path = rig.paths.roster
                roster = path.read_text()
                path.write_text(roster.replace("[agents.bob]", '[agents.bob]\ntools = "read_only"'))
            else:
                rig.enroll(stopped=True)
            with admit(spec, operation) as eligible:
                yield eligible

        monkeypatch.setattr(rig.running._message_wake, "_board_admission", change_before_start)
        rig.enroll()
        rig.running.reconcile_wake()
        record = rig.running._store.wakes.get("bob")
        assert record is not None
        assert record.state == "failed"
        rig.running.reconcile_wake()
        assert not rig.launcher.calls


@pytest.mark.parametrize("after_launch", [False, True])
def test_board_admission_error_preserves_retry_or_launch_receipt(
    rig: Rig, after_launch: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.enroll()
    with rig.daemon(board=True, run_wake=False) as client:
        rig.board_action(client, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        rig.board_action(
            client, "reserve", project="work", id=ticket, agent="bob", operation_id="reservation-1"
        )
        admit = rig.running._board_wake_admission

        @contextmanager
        def broken_admission(spec: AgentSpec, operation: str) -> Iterator[bool]:
            if not after_launch:
                raise sqlite3.OperationalError("could not open admission")
            with admit(spec, operation) as eligible:
                yield eligible
            raise sqlite3.OperationalError("could not close admission")

        with monkeypatch.context() as patch:
            patch.setattr(rig.running._message_wake, "_board_admission", broken_admission)
            rig.running.reconcile_wake()

        record = rig.running._store.wakes.get("bob")
        assert record is not None
        assert record.state == ("started" if after_launch else "failed")
        assert len(rig.launcher.calls) == int(after_launch)
        rig.running.reconcile_wake()
        assert len(rig.launcher.calls) == 1
        with closing(sqlite3.connect(rig.paths.db)) as db:
            assert db.execute("SELECT tries FROM board_wake_attempts").fetchone() == (1,)


def test_board_spawn_serializes_with_revocation_without_holding_store(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.enroll()
    with rig.daemon(board=True, run_wake=False) as client:
        rig.board_action(client, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        rig.board_action(
            client, "reserve", project="work", id=ticket, agent="bob", operation_id="reservation-1"
        )
        launch_entered = threading.Event()
        allow_launch = threading.Event()
        revoke_started = threading.Event()
        order: list[str] = []

        def launch(spec: AgentSpec, argv: tuple[str, ...]) -> ProcessIdentity:
            launch_entered.set()
            assert allow_launch.wait(5)
            receipt = rig.launcher(spec, argv)
            order.append("spawn")
            return receipt

        def revoke() -> None:
            with rig.client("cli") as operator:
                revoke_started.set()
                rig.board_action(operator, "revoke_reservation", operation_id="reservation-1")
                order.append("revoke")

        monkeypatch.setattr(rig.running._message_wake, "_launch", launch)
        wake = InThread(rig.running.reconcile_wake)
        try:
            assert launch_entered.wait(3)
            board_db = rig.paths.state_dir / "ext" / "board.db"
            with (
                closing(sqlite3.connect(board_db, timeout=0)) as db,
                pytest.raises(sqlite3.OperationalError, match="database is locked"),
            ):
                db.execute("BEGIN IMMEDIATE")
            revocation = InThread(revoke)
            assert revoke_started.wait(3)
            record = InThread(lambda: rig.running._store.wakes.get("bob")).result(2)
            assert record is not None
            assert record.state == "dispatching"
            assert not revocation.done()
        finally:
            allow_launch.set()
            wake.result()
        revocation.result()
        assert order == ["spawn", "revoke"]
        record = rig.running._store.wakes.get("bob")
        assert record is not None
        assert record.state == "started"
        with closing(sqlite3.connect(board_db)) as db:
            assert db.execute("SELECT active FROM static_reservations").fetchone() == (0,)
        rig.running.reconcile_wake()
        assert len(rig.launcher.calls) == 1


def test_planner_notice_wakes_after_restart_and_stays_private(rig: Rig) -> None:
    rig.enroll()
    with rig.daemon(board=True, planner="bob", run_wake=False) as operator:
        rig.board_action(operator, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        rig.board_action(operator, "reprioritize", id=ticket, priority=4)

    with rig.daemon(board=True, planner="bob", run_wake=False) as operator:
        proof = rig.paths.config_dir / "planner.key"
        proof.unlink()
        rig.running.reconcile_wake()
        assert not rig.launcher.calls
        proof.touch(mode=0o600)
        proof.write_text(PLANNER_PROOF + "\n")
        rig.change_zone("bob", "company-a")
        rig.running.reconcile_wake()
        assert not rig.launcher.calls
        rig.change_zone("bob", "personal")
        rig.running.reconcile_wake()
        assert rig.launcher.calls == [("bob", ("/fake/resume", "session-7"))]
        assert sum(rig.running._store.counts().values()) == 0

    with rig.daemon(board=True, planner="bob", run_wake=False), rig.client("mcp") as planner:
        rig.running.reconcile_wake()
        assert len(rig.launcher.calls) == 1
        token = rig.register(planner, orchestrator_credential=PLANNER_PROOF)
        result = planner.call(
            "ext_call",
            {
                "token": token,
                "tool": "board_planner_notices",
                "orchestrator_credential": PLANNER_PROOF,
            },
        )
        page = result["notices"]
        assert isinstance(page, list)
        [notice] = page
        assert notice["ticket_id"] == ticket
        assert notice["version"] == 2
        assert "Ticket text" not in str(result)


def test_planner_handoff_wakes_exact_offline_builder_after_restart(rig: Rig) -> None:
    rig.enroll()
    with rig.daemon(board=True, planner="carol", run_wake=False) as operator:
        rig.board_action(operator, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        with rig.client("mcp") as planner:
            token = rig.register(planner, "carol", orchestrator_credential=PLANNER_PROOF)
            result = planner.call(
                "ext_call",
                {
                    "token": token,
                    "tool": "board_planner_handoff",
                    "orchestrator_credential": PLANNER_PROOF,
                    "args": {
                        "id": ticket,
                        "expected_version": 1,
                        "ready_generation": 1,
                        "worker": "bob",
                    },
                },
            )
            assert result["replayed"] is False
        assert not rig.running._store.wakes.online("bob")

    with rig.daemon(board=True, planner="carol", run_wake=False), rig.client("mcp") as builder:
        rig.running.reconcile_wake()
        assert rig.launcher.calls == [("bob", ("/fake/resume", "session-7"))]
        token = rig.register(builder)
        reply = builder.call("ext_call", {"token": token, "tool": "board_reservation"})
        assert reply["reservation"] == result["reservation"]
        claim = builder.call(
            "ext_call", {"token": token, "tool": "board_claim", "args": {"id": ticket}}
        )
        assert claim["id"] == ticket


@pytest.mark.parametrize("action", ["allow", "hold"])
def test_planner_handoff_stays_in_the_project_zone(rig: Rig, action: str) -> None:
    with (
        rig.daemon(board=True, planner="carol", run_wake=False) as operator,
        rig.client("mcp") as planner,
    ):
        rig.board_action(operator, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        token = rig.register(planner, "carol", orchestrator_credential=PLANNER_PROOF)
        rig.change_zone("bob", "company-a")
        with rig.paths.roster.open("a") as file:
            file.write(f'\n[policy.zone_routes.personal]\ncompany-a = "{action}"\n')

        with pytest.raises(RelayError, match="project not found"):
            planner.call(
                "ext_call",
                {
                    "token": token,
                    "tool": "board_planner_handoff",
                    "orchestrator_credential": PLANNER_PROOF,
                    "args": {
                        "id": ticket,
                        "expected_version": 1,
                        "ready_generation": 1,
                        "worker": "bob",
                    },
                },
            )


def test_warm_planner_observation_uses_delivery_without_launch(rig: Rig) -> None:
    rig.enroll()
    with (
        rig.daemon(
            board=True, planner="bob", run_wake=False, run_delivery=False, outcome=Outcome.CONFIRMED
        ) as operator,
        rig.client("mcp") as planner,
    ):
        rig.board_action(operator, "create_project", name="work", zone="personal")
        rig.register(planner, orchestrator_credential=PLANNER_PROOF)
        ticket = rig.board_ticket()
        rig.running._reconcile_board_signals()
        rig.running._engine.run_once(rig.harness)
        adapter = rig.adapter
        [job] = adapter.delivered
        assert ticket in job.text
        assert "Ticket text" not in job.text
        assert job.message.envelope.source != "user"
        rig.running.reconcile_wake()
        rig.running._reconcile_board_signals()
        rig.running._engine.run_once(rig.harness)
        assert len(adapter.delivered) == 1
        assert rig.launcher.calls == []


def test_warm_board_signal_queue_is_bounded_per_recipient(rig: Rig) -> None:
    with (
        rig.daemon(
            board=True, planner="bob", run_wake=False, run_delivery=False, outcome=Outcome.CONFIRMED
        ) as operator,
        rig.client("mcp") as planner,
    ):
        rig.board_action(operator, "create_project", name="work", zone="personal")
        rig.register(planner, orchestrator_credential=PLANNER_PROOF)
        for _ in range(BOARD_SIGNAL_PAGE_SIZE + 1):
            rig.board_ticket()
        for _ in range(4):
            rig.running._reconcile_board_signals()
        store = rig.running._store
        assert len(store.sent_by("relay-board", limit=64)) == BOARD_SIGNAL_PAGE_SIZE
        assert store.open_count("bob") == 0
        rig.running._engine.run_once(rig.harness)
        for _ in range(4):
            rig.running._reconcile_board_signals()
        assert len(store.sent_by("relay-board", limit=64)) == BOARD_SIGNAL_PAGE_SIZE + 1


@pytest.mark.parametrize("late_receipt", [False, True], ids=["receipt", "expired"])
def test_ambiguous_board_signal_stays_confirmation_only_through_routes_and_restart(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, late_receipt: bool
) -> None:
    with (
        rig.daemon(
            board=True,
            planner="bob",
            run_wake=False,
            run_delivery=False,
            outcome=Outcome.HANDED_OFF,
        ) as operator,
        rig.client("mcp") as planner,
    ):
        rig.board_action(operator, "create_project", name="work", zone="personal")
        rig.register(
            planner, orchestrator_credential=PLANNER_PROOF, delivery={"socket": "first-route"}
        )
        rig.board_ticket()
        rig.running._reconcile_board_signals()
        rig.running._engine.run_once(rig.harness)
        [signal] = rig.running._store.sent_by("relay-board")
        assert signal.status is Status.HANDED_OFF

    with (
        rig.daemon(
            board=True, planner="bob", run_wake=False, run_delivery=False, outcome=Outcome.CONFIRMED
        ),
        rig.client("mcp") as planner,
    ):
        rig.clock.advance(2)
        rig.running._engine.run_once(rig.harness)
        assert rig.message_status(signal.envelope.id, "relay-board") is Status.HANDED_OFF
        token = rig.register(
            planner, orchestrator_credential=PLANNER_PROOF, delivery={"socket": "moved-route"}
        )
        with pytest.raises(RelayError, match="nothing to ack"):
            planner.call("ack", {"token": token, "id": signal.envelope.id})
        with monkeypatch.context() as patch:
            patch.setattr(rig.adapter, "validate_binding", lambda *_: None)
            rig.clock.advance(6)
            rig.running._engine.run_once(rig.harness)
            assert rig.message_status(signal.envelope.id, "relay-board") is Status.HANDED_OFF
        rig.adapter.confirms[:] = [
            result(Outcome.NOT_CONFIRMED),
            result(Outcome.FALLBACK),
            result(Outcome.PULL_ONLY),
            result(Outcome.UNREACHABLE),
            result(Outcome.CONFIRMED),
        ]
        for _ in range(4):
            rig.clock.advance(6)
            rig.running._engine.run_once(rig.harness)
            assert rig.message_status(signal.envelope.id, "relay-board") is Status.HANDED_OFF
            assert planner.call("inbox", {"token": token})["messages"] == []
        if late_receipt:
            confirm = rig.adapter.confirm

            def receipt_after_deadline(job: DeliveryJob) -> DeliveryResult:
                received = confirm(job)
                rig.clock.advance(signal.envelope.ttl_s)
                return received

            monkeypatch.setattr(rig.adapter, "confirm", receipt_after_deadline)
        rig.clock.advance(6)
        rig.running._engine.run_once(rig.harness)
        final = Status.EXPIRED if late_receipt else Status.DELIVERED
        assert rig.message_status(signal.envelope.id, "relay-board") is final
        assert rig.adapter.delivered == []
        assert [job.message.envelope for job in rig.adapter.confirmed] == [signal.envelope] * 5


@pytest.mark.parametrize("path", ["native", "inbox", "wait"])
@pytest.mark.parametrize("boundary", ["admission", "store"])
def test_board_signal_rechecks_deadline_after_final_lock_wait(
    rig: Rig,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    boundary: str,
) -> None:
    outcome = Outcome.FALLBACK if path == "wait" else Outcome.CONFIRMED
    with (
        rig.daemon(
            board=True, planner="bob", run_wake=False, run_delivery=False, outcome=outcome
        ) as operator,
        rig.client("hook" if path == "wait" else "mcp") as planner,
    ):
        rig.board_action(operator, "create_project", name="work", zone="personal")
        token = rig.register(
            planner, orchestrator_credential=PLANNER_PROOF, delivery={"socket": "warm-route"}
        )
        rig.board_ticket()
        rig.running._reconcile_board_signals()
        store = rig.running._store
        [signal] = store.sent_by("relay-board")
        if path == "wait":
            rig.running._engine.run_once(rig.harness)
            assert rig.message_status(signal.envelope.id, "relay-board") is Status.FALLBACK
        service = rig.running._service
        admitted = service.board_signal_admission
        transaction = store._transaction
        ready = threading.Event()
        release_to_writer = threading.Event()
        entering_writer = threading.Event()

        @contextmanager
        def delayed_admission(
            env: Envelope,
            registration: Registration | None = None,
        ) -> Iterator[bool]:
            if boundary == "admission":
                ready.set()
            with admitted(env, registration) as allowed:
                assert allowed
                if boundary == "store":

                    @contextmanager
                    def delayed_transaction() -> Iterator[sqlite3.Connection]:
                        entering_writer.set()
                        with transaction() as db:
                            yield db

                    ready.set()
                    assert release_to_writer.wait(3)
                    monkeypatch.setattr(store, "_transaction", delayed_transaction)
                yield allowed

        monkeypatch.setattr(service, "board_signal_admission", delayed_admission)
        engine = rig.running._engine
        monkeypatch.setattr(
            engine, "_deps", replace(engine._deps, board_signal_admission=delayed_admission)
        )

        def receive() -> object:
            if path == "native":
                return engine.run_once(rig.harness)
            if path == "inbox":
                return planner.call("inbox", {"token": token})["messages"]
            return planner.call("wait", {"token": token, "session_id": "s1", "timeout_s": 1})

        if boundary == "admission":
            with rig.running._extensions._loaded["board"].lock:
                receiver = InThread(receive)
                assert ready.wait(3)
                rig.clock.advance(signal.envelope.ttl_s + 1)
        else:
            receiver = InThread(receive)
            assert ready.wait(3)
            with closing(sqlite3.connect(rig.paths.db)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                release_to_writer.set()
                assert entering_writer.wait(3)
                rig.clock.advance(signal.envelope.ttl_s + 1)
                writer.commit()
        response = receiver.result(5)
        if path == "native":
            assert rig.adapter.delivered == []
        elif path == "inbox":
            assert response == []
        else:
            assert response == {"timeout": True}
        assert rig.message_status(signal.envelope.id, "relay-board") is Status.EXPIRED


@pytest.mark.parametrize(
    "revoke", ["none", "capability", "route", "version", "approval", "interrupted"]
)
def test_warm_builder_signal_survives_restart_without_refreshing_deadline(
    rig: Rig, revoke: str
) -> None:
    rig.enroll()
    with (
        rig.daemon(
            board=True,
            planner="carol",
            run_wake=False,
            run_delivery=False,
            outcome=Outcome.CONFIRMED,
        ) as operator,
        rig.client("mcp") as builder,
        rig.client("mcp") as planner,
    ):
        rig.board_action(operator, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        rig.register(builder)
        token = rig.register(planner, "carol", orchestrator_credential=PLANNER_PROOF)
        handoff = planner.call(
            "ext_call",
            {
                "token": token,
                "tool": "board_planner_handoff",
                "orchestrator_credential": PLANNER_PROOF,
                "args": {
                    "id": ticket,
                    "expected_version": 1,
                    "ready_generation": 1,
                    "worker": "bob",
                },
            },
        )
        rig.running._reconcile_board_signals()
        [queued] = rig.running._store.sent_by("relay-board")
        assert queued.status is Status.QUEUED
        if revoke == "interrupted":
            assert rig.running._store.update(
                "relay-board",
                queued.envelope.id,
                StatusChange(Status.DELIVERING, lease_until=rig.clock.now() + 120),
                rig.clock.now(),
                expected=Status.QUEUED,
            )

    with (
        rig.daemon(
            board=True,
            planner="carol",
            run_wake=False,
            run_delivery=False,
            outcome=Outcome.CONFIRMED,
        ) as operator,
        rig.client("mcp") as builder,
    ):
        rig.register(builder)
        if revoke == "capability":
            (rig.paths.config_dir / "planner.key").write_text("rotated-planner-proof\n")
        elif revoke == "route":
            roster = rig.paths.roster
            roster.write_text(
                roster.read_text().replace('may_send_to = ["bob"]', "may_send_to = []")
            )
        elif revoke == "version":
            rig.board_action(operator, "reprioritize", id=ticket, priority=4)
        elif revoke == "approval":
            config = rig.paths.config_dir / "managed.toml"
            config.write_text(config.read_text() + "dispatch_approval=true\n")
        rig.clock.advance(1)
        rig.running._engine.run_once(rig.harness)
        rig.running._reconcile_board_signals()
        rig.running._engine.run_once(rig.harness)
        [resumed] = rig.running._store.sent_by("relay-board")
        assert resumed.envelope == queued.envelope
        assert resumed.created_at == queued.created_at
        assert rig.launcher.calls == []
        if revoke == "none":
            [job] = rig.adapter.delivered
            assert job.message.envelope.id == queued.envelope.id
            reservation = handoff["reservation"]
            assert isinstance(reservation, dict)
            assert reservation["operation_id"] in job.text
            assert "Ticket text" not in job.text
            assert resumed.status is Status.DELIVERED
        elif revoke == "interrupted":
            assert not rig.adapter.delivered
            assert resumed.status is Status.HANDED_OFF
            assert [job.message.envelope for job in rig.adapter.confirmed] == [queued.envelope]
        else:
            assert not rig.adapter.delivered
            assert resumed.status is Status.QUEUED
            rig.clock.advance(queued.envelope.ttl_s + 1)
            rig.running._engine.run_once(rig.harness)
            assert rig.message_status(queued.envelope.id, "relay-board") is Status.EXPIRED


def test_revoked_planner_origin_blocks_exact_offline_builder(rig: Rig) -> None:
    rig.enroll()
    with rig.daemon(board=True, planner="carol", run_wake=False) as operator:
        rig.board_action(operator, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        with rig.client("mcp") as planner:
            token = rig.register(planner, "carol", orchestrator_credential=PLANNER_PROOF)
            planner.call(
                "ext_call",
                {
                    "token": token,
                    "tool": "board_planner_handoff",
                    "orchestrator_credential": PLANNER_PROOF,
                    "args": {
                        "id": ticket,
                        "expected_version": 1,
                        "ready_generation": 1,
                        "worker": "bob",
                    },
                },
            )

    with rig.daemon(board=True, planner="carol", run_wake=False):
        rig.change_zone("carol", "company-a")
        rig.running.reconcile_wake()
        assert rig.launcher.calls == []


@pytest.mark.parametrize("late_receipt", [False, True], ids=["receipt", "expired"])
def test_warm_board_signal_waiter_checks_current_planner_proof(
    rig: Rig, late_receipt: bool
) -> None:
    with (
        rig.daemon(
            board=True, planner="bob", run_wake=False, run_delivery=False, outcome=Outcome.FALLBACK
        ) as operator,
        rig.client("hook") as waiter,
        rig.client("mcp") as alias,
    ):
        rig.board_action(operator, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        token = rig.register(
            waiter, orchestrator_credential=PLANNER_PROOF, delivery={"rewake": True}
        )
        rig.running._reconcile_board_signals()
        rig.running._engine.run_once(rig.harness)
        [row] = rig.running._store.sent_by("relay-board")
        assert row.status is Status.FALLBACK
        alias_token = rig.register(alias)
        assert alias.call("inbox", {"token": alias_token})["messages"] == []
        assert alias.call("inbox", {"token": token})["messages"] == []
        message = waiter.call("wait", {"token": token, "session_id": "s1", "timeout_s": 1})
        assert ticket in str(message["message"])
        assert rig.message_status(row.envelope.id, "relay-board") is Status.LEASED
        if late_receipt:
            rig.clock.advance(row.envelope.ttl_s + 1)
        receipt = waiter.call("confirm", {"token": token, "id": row.envelope.id})
        assert receipt["status"] == (Status.EXPIRED if late_receipt else Status.DELIVERED)


def test_legacy_board_schema_stops_daemon_start_without_changing_tasks(rig: Rig) -> None:
    with rig.daemon(board=True, planner="carol", run_wake=False) as operator:
        rig.board_action(operator, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
    board_db = rig.paths.state_dir / "ext" / "board.db"
    with closing(sqlite3.connect(board_db)) as db, db:
        db.execute("PRAGMA user_version = 8")

    daemon = RelayDaemon(
        DaemonConfig(paths=rig.paths, clock=rig.clock), {rig.harness: FakeAdapter()}
    )
    assert daemon.serve_forever() == EXIT_CONFIG
    with closing(sqlite3.connect(board_db)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (8,)
        assert db.execute("SELECT id FROM tasks").fetchall() == [(ticket,)]


def test_superseded_planner_notice_is_rechecked_at_spawn(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.enroll()
    with rig.daemon(board=True, planner="bob", run_wake=False) as operator:
        rig.board_action(operator, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        admit = rig.running._board_wake_admission

        @contextmanager
        def supersede(worker: AgentSpec, operation: str) -> Iterator[bool]:
            rig.board_action(operator, "reprioritize", id=ticket, priority=7)
            with admit(worker, operation) as allowed:
                yield allowed

        with monkeypatch.context() as patch:
            patch.setattr(rig.running._message_wake, "_board_admission", supersede)
            rig.running.reconcile_wake()
        assert not rig.launcher.calls
        rig.running.reconcile_wake()
        assert rig.launcher.calls == [("bob", ("/fake/resume", "session-7"))]


def test_offline_wake_deduplicates_and_survives_relay_restart(rig: Rig) -> None:
    rig.enroll()
    with rig.daemon() as operator:
        first, second = InThread(rig.send), InThread(partial(rig.send, kind=Kind.INFORM))
        ids = {first.result(), second.result()}
        assert wait_until(lambda: rig.wake_state(operator) == "started", 3)
        assert rig.launcher.calls == [("bob", ("/fake/resume", "session-7"))]
    with rig.daemon(), rig.client("mcp") as worker:
        assert set(rig.inbox(worker, count=len(ids))) == ids
        assert len(rig.launcher.calls) == 1


@pytest.mark.parametrize("error", [FileNotFoundError(), RuntimeError("ambiguous")])
def test_failed_wake_preserves_queue_and_does_not_replay_on_restart(
    rig: Rig, error: Exception
) -> None:
    rig.enroll()
    rig.launcher.error = error
    expected = "failed" if isinstance(error, OSError) else "uncertain"
    with rig.daemon() as operator:
        msg_id = rig.send()
        assert wait_until(lambda: rig.wake_state(operator) == expected, 3)
    with rig.daemon() as operator, rig.client("mcp") as worker:
        assert rig.wake_state(operator) == expected
        assert rig.message_status(msg_id) is Status.QUEUED
        assert len(rig.launcher.calls) == 1
        assert rig.inbox(worker) == [msg_id]


def test_stopped_held_denied_and_expired_work_waits_for_approval(rig: Rig) -> None:
    rig.enroll(stopped=True)
    with rig.daemon() as operator, rig.client("mcp") as sender:
        expired = rig.send()
        assert wait_until(lambda: rig.parked(expired), 3)
        rig.running.reconcile_wake()
        assert not rig.launcher.calls
        rig.clock.advance(3601)
        token = rig.register(sender, "carol")
        held, denied = new_id(), new_id()
        for mid in (held, denied):
            sender.call(
                "send",
                {"token": token, "id": mid, "to": "bob", "kind": "request", "body": "held"},
            )
            assert rig.message_status(mid, "carol") is Status.HELD
        operator.call("decide", {"id": denied, "source": "carol", "decision": "deny"})
        rig.enroll()
        rig.running.reconcile_wake()
        assert rig.wake_state(operator) is None
        operator.call("decide", {"id": held, "source": "carol", "decision": "approve"})
        assert wait_until(lambda: rig.wake_state(operator) == "started", 3)
        with rig.client("mcp") as worker:
            assert rig.inbox(worker) == [held]


def test_native_confirmation_wins_over_launch(rig: Rig) -> None:
    rig.enroll()
    with rig.daemon(outcome=Outcome.CONFIRMED) as operator:
        mid = rig.send()
        assert wait_until(lambda: rig.message_status(mid) is Status.DELIVERED, 3)
        assert rig.wake_state(operator) is None
        assert not rig.launcher.calls


def test_known_launch_failure_retries_after_backoff(rig: Rig) -> None:
    rig.enroll()
    rig.launcher.error = FileNotFoundError()
    with rig.daemon() as operator:
        mid = rig.send()
        assert wait_until(lambda: rig.wake_state(operator) == "failed", 3)
        rig.launcher.error = None
        rig.clock.advance(RETRY_S)
        assert wait_until(lambda: rig.wake_state(operator) == "started", 3)
        assert len(rig.launcher.calls) == 2
        assert rig.message_status(mid) is Status.QUEUED


def exhaust_wake(rig: Rig, operator: Client, *, offset: int = 0) -> None:
    for tries in range(1, MAX_ATTEMPTS + 1):

        def failed(expected: int = offset + tries) -> bool:
            return len(rig.launcher.calls) == expected and rig.wake_state(operator) == "failed"

        assert wait_until(failed, 3)
        if tries < MAX_ATTEMPTS:
            rig.clock.advance(RETRY_S)


@pytest.mark.parametrize("retirement", [Status.EXPIRED, Status.ACKED, Status.DELIVERED])
def test_new_work_gets_budget_after_the_attempted_batch_retires(
    rig: Rig, retirement: Status
) -> None:
    rig.enroll(stopped=True)
    rig.launcher.error = FileNotFoundError()
    orig = rig.clock.now()
    with rig.daemon() as operator:
        first, second = rig.send(kind=Kind.INFORM), rig.send(kind=Kind.INFORM)
        assert wait_until(lambda: rig.parked(first) and rig.parked(second), 3)
        rig.enroll()
        assert wait_until(lambda: rig.wake_state(operator) == "failed", 3)
        if retirement is Status.EXPIRED:
            rig.clock.advance(1)
        # For the ACK and delivery paths the new message has the same timestamp as the
        # old batch. It was committed after the first attempt.
        newer = rig.send()
        assert wait_until(lambda: rig.parked(newer), 3)
        exhaust_wake(rig, operator)

    with closing(Store(rig.paths.db)) as store:
        assert store.update(
            "user",
            first,
            StatusChange(Status.ACKED),
            rig.clock.now(),
            expected=Status.QUEUED,
        )
    with rig.daemon():
        rig.running.reconcile_wake()
        assert rig.parked(second)
        assert rig.parked(newer)
        assert len(rig.launcher.calls) == MAX_ATTEMPTS

    if retirement is Status.EXPIRED:
        # Keep the clock at the exact last valid instant for the newer message.
        rig.clock.advance(orig + 3601 - rig.clock.now())
    else:
        with closing(Store(rig.paths.db)) as store:
            assert store.update(
                "user",
                second,
                StatusChange(retirement),
                rig.clock.now(),
                expected=Status.QUEUED,
            )
    rig.enroll(stopped=True)
    rig.launcher.error = None
    with rig.daemon() as operator:
        rig.running.reconcile_wake()
        assert len(rig.launcher.calls) == MAX_ATTEMPTS
        rig.enroll()
        assert wait_until(lambda: rig.wake_state(operator) == "started", 3)
        assert len(rig.launcher.calls) == MAX_ATTEMPTS + 1
        with rig.client("mcp") as worker:
            assert rig.inbox(worker) == [newer]


def test_only_newer_messages_open_a_new_bounded_budget(rig: Rig) -> None:
    rig.enroll()
    rig.launcher.error = FileNotFoundError()
    old_held = new_id()
    now = rig.clock.now()
    with closing(Store(rig.paths.db)) as store:
        store.insert_message(
            envelope(old_held, source="user", at=now, kind=Kind.INFORM),
            Status.HELD,
            now,
            next_attempt_at=None,
        )
    with rig.daemon() as operator:
        attempted = rig.send(kind=Kind.INFORM)
        exhaust_wake(rig, operator)

    with closing(Store(rig.paths.db)) as store:
        now = rig.clock.now()
        assert store.update(
            "user",
            attempted,
            StatusChange(Status.ACKED),
            now,
            expected=Status.QUEUED,
        )
        assert store.update(
            "user",
            old_held,
            StatusChange(Status.QUEUED),
            now,
            expected=Status.HELD,
        )
    with rig.daemon() as operator:
        rig.running.reconcile_wake()
        assert len(rig.launcher.calls) == MAX_ATTEMPTS
        new = rig.send()
        exhaust_wake(rig, operator, offset=MAX_ATTEMPTS)
        rig.clock.advance(RETRY_S)
        rig.running.reconcile_wake()
        assert len(rig.launcher.calls) == MAX_ATTEMPTS * 2
        with rig.client("mcp") as worker:
            # A native delivery lease can hide the older row from the first inbox pull.
            assert sorted(rig.inbox(worker, count=2)) == sorted((old_held, new))


@pytest.mark.parametrize(
    "old_status",
    [Status.QUEUED, Status.DELIVERING, Status.HANDED_OFF, Status.LEASED],
    ids=["rearmed", "delivering", "handed-off", "leased"],
)
def test_outstanding_batch_holds_its_budget_across_daemon_restart(
    rig: Rig, old_status: Status
) -> None:
    rig.enroll()
    rig.launcher.error = FileNotFoundError()
    with rig.daemon() as operator:
        old = rig.send(kind=Kind.INFORM)
        exhaust_wake(rig, operator)
    rig.enroll(stopped=True)
    rig.launcher.error = None
    rig.clock.advance(RETRY_S)
    now, newer = rig.clock.now(), new_id()
    with closing(Store(rig.paths.db)) as store:
        assert store.wake_recipient("bob", now) == 1
        store.insert_message(
            envelope(newer, source="user", at=now),
            Status.QUEUED,
            now,
            next_attempt_at=None,
        )
        # Keep native delivery paused so the wake sweep sees the exact transient state.
        with rig.daemon(run_delivery=False) as operator:
            row = store.get("user", old)
            assert row is not None
            assert row.next_attempt_at == now
            if old_status is not Status.QUEUED:
                assert store.update(
                    "user",
                    old,
                    StatusChange(old_status),
                    now,
                    expected=Status.QUEUED,
                )
            rig.enroll()
            rig.running.reconcile_wake()
            assert len(rig.launcher.calls) == MAX_ATTEMPTS
            assert rig.wake_state(operator) == "failed"
            assert rig.parked(newer)
            assert store.update(
                "user",
                old,
                StatusChange(Status.DELIVERED),
                now,
                expected=old_status,
            )
            assert wait_until(lambda: rig.wake_state(operator) == "started", 3)
            assert len(rig.launcher.calls) == MAX_ATTEMPTS + 1
            with rig.client("mcp") as worker:
                assert rig.inbox(worker) == [newer]


def test_pre_wake_store_gains_empty_wake_tables_and_preserves_queued_mail(
    relay_paths: Paths,
) -> None:
    now = 1_000_000.0
    message = envelope(new_id(), source="user", at=now)
    with closing(Store(relay_paths.db)) as store:
        store.insert_message(message, Status.QUEUED, now, next_attempt_at=None)

    with closing(sqlite3.connect(relay_paths.db, isolation_level=None)) as db:
        # The pre-wake v6 schema has neither of the additive wake tables.
        db.execute("DROP TABLE message_wake_batch")
        db.execute("DROP TABLE message_wakes")
        with closing(Store(relay_paths.db)) as reopened:
            assert db.execute("SELECT count(*) FROM message_wakes").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM message_wake_batch").fetchone() == (0,)
            row = reopened.get(message.source, message.id)
            assert row is not None
            assert row.envelope == message
            assert row.status is Status.QUEUED
            assert reopened.wakes.claim("bob", now, boot_id=None)
            assert db.execute("SELECT source,id FROM message_wake_batch").fetchall() == [
                (message.source, message.id)
            ]


@pytest.mark.parametrize("state", ["failed", "registered"])
@pytest.mark.parametrize("board_operation", [None, "reservation-1"], ids=["message", "board"])
def test_wake_record_without_exact_batch_keeps_its_fence(
    relay_paths: Paths, state: str, board_operation: str | None
) -> None:
    now = 1_000_000.0
    with (
        closing(Store(relay_paths.db)) as store,
        closing(sqlite3.connect(relay_paths.db, isolation_level=None)) as db,
    ):
        db.execute(
            "INSERT INTO message_wakes(agent,state,tries,changed_at,board_operation_id) "
            "VALUES('bob',?,1,?,?)",
            (state, now - RETRY_S, board_operation),
        )
        message = envelope(new_id(), source="user", at=now)
        store.insert_message(message, Status.QUEUED, now, next_attempt_at=None)
        assert not store.wakes.claim("bob", now, boot_id=None)
        assert store.wake_recipient("bob", now) == 1
        assert not store.wakes.pending("bob", now)
        assert not store.wakes.clear_drained("bob", now)
        record = store.wakes.get("bob")
        assert record is not None
        assert record.state == state
        assert db.execute("SELECT count(*) FROM message_wake_batch").fetchone() == (0,)


@pytest.mark.parametrize("state", ["failed", "registered"])
def test_board_only_wake_can_make_way_for_a_first_message_batch(
    relay_paths: Paths, state: str
) -> None:
    now = 1_000_000.0
    with (
        closing(Store(relay_paths.db)) as store,
        closing(sqlite3.connect(relay_paths.db, isolation_level=None)) as db,
    ):
        assert store.wakes.claim_board("bob", "reservation-1", now, boot_id=None)
        store.wakes.transition("bob", "dispatching", state, now)
        if state == "registered":
            assert store.wakes.clear_drained("bob", now)
        message = envelope(new_id(), source="user", at=now)
        store.insert_message(message, Status.QUEUED, now, next_attempt_at=None)
        assert store.wakes.claim("bob", now, boot_id=None)
        assert db.execute("SELECT source,id FROM message_wake_batch").fetchall() == [
            (message.source, message.id)
        ]


def test_registered_batch_is_not_drained_while_its_message_is_rearmed(
    relay_paths: Paths,
) -> None:
    now, msg_id = 1_000_000.0, new_id()
    with closing(Store(relay_paths.db)) as store:
        store.insert_message(
            envelope(msg_id, source="user", at=now),
            Status.QUEUED,
            now,
            next_attempt_at=None,
        )
        assert store.wakes.claim("bob", now, boot_id=None)
        store.wakes.transition("bob", "dispatching", "registered", now)
        assert store.wake_recipient("bob", now) == 1
        assert not store.wakes.pending("bob", now)
        assert not store.wakes.clear_drained("bob", now)
        assert store.update(
            "user",
            msg_id,
            StatusChange(Status.DELIVERED),
            now,
            expected=Status.QUEUED,
        )
        assert store.wakes.clear_drained("bob", now)


@pytest.mark.parametrize("uncertain", [False, True])
def test_batch_churn_cannot_drop_a_live_or_uncertain_launch_fence(
    rig: Rig, uncertain: bool
) -> None:
    rig.enroll()
    if uncertain:
        rig.launcher.error = RuntimeError("ambiguous")
    state = "uncertain" if uncertain else "started"
    with rig.daemon() as operator:
        original = rig.send()
        assert wait_until(lambda: rig.wake_state(operator) == state, 3)
    rig.clock.advance(3601)
    new = new_id()
    with closing(Store(rig.paths.db)) as store:
        msg = envelope(new, source="user", at=rig.clock.now())
        store.insert_message(msg, Status.QUEUED, rig.clock.now(), next_attempt_at=None)
    rig.launcher.error = None
    with rig.daemon(), rig.client("mcp") as worker:
        rig.running.reconcile_wake()
        assert len(rig.launcher.calls) == 1
        assert rig.inbox(worker) == [new]
        assert rig.message_status(original) is not Status.DELIVERED


def test_unconfigured_agent_keeps_original_message_pullable(rig: Rig) -> None:
    with rig.daemon(), rig.client("mcp") as worker:
        mid = rig.send()
        assert wait_until(lambda: rig.parked(mid), 3)
        assert rig.inbox(worker) == [mid]
        assert not rig.launcher.calls


def test_interrupted_dispatch_is_fenced_after_restart(rig: Rig) -> None:
    rig.enroll(stopped=True)
    with rig.daemon():
        mid = rig.send()
        assert wait_until(lambda: rig.parked(mid), 3)
    current = ProcessIdentity.capture(os.getpid())
    assert current is not None
    with closing(Store(rig.paths.db)) as store:
        assert store.wakes.claim("bob", rig.clock.now(), current.boot_id)
    rig.enroll()
    with rig.daemon() as operator, rig.client("mcp") as worker:
        assert rig.wake_state(operator) == "uncertain"
        assert rig.inbox(worker) == [mid]
        assert not rig.launcher.calls


def test_native_codex_enqueue_wakes_without_replaying_the_message(relay_paths: Paths) -> None:
    rig = Rig(relay_paths, Harness.CODEX)
    rig.enroll()
    with rig.daemon(outcome=Outcome.HANDED_OFF, detail=CODEX_QUEUE_RECEIPT) as operator:
        mid = rig.send()
        assert wait_until(lambda: rig.wake_state(operator) == "started", 3)
        with rig.client("mcp") as worker:
            assert rig.inbox(worker, count=0) == []
        assert rig.message_status(mid) is Status.HANDED_OFF


def test_operator_command_receives_only_enrolled_arguments(rig: Rig) -> None:
    marker = rig.paths.state_dir / "launched"
    script = """\
import os
import sys
import time
from pathlib import Path

marker = Path(sys.argv[1])
draft = marker.with_suffix(".draft")
draft.write_text("\\n".join([os.environ["MZ_RELAY_NAME"], os.getcwd(), *sys.argv[2:]]))
draft.rename(marker)
deadline = time.monotonic() + 4
while not marker.with_suffix(".release").exists() and time.monotonic() < deadline:
    time.sleep(0.02)
"""
    rig.enroll(command=(sys.executable, "-c", script, str(marker), "fixed-session"))
    try:
        with rig.daemon(production=True) as operator, rig.client("mcp") as worker:
            mid = rig.send()
            assert wait_until(lambda: marker.is_file() and rig.wake_state(operator) == "started", 3)
            assert marker.read_text().splitlines() == [
                "bob",
                str(rig.paths.config_dir),
                "fixed-session",
            ]
            assert rig.inbox(worker) == [mid]
    finally:
        marker.with_suffix(".release").touch()
