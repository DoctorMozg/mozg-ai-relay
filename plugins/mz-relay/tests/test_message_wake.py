"""Static message wake through daemon startup, workers, and request dispatch."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field

import pytest
from mz_relay.delivery import Outcome
from mz_relay.envelope import Status
from mz_relay.ids import new_id
from mz_relay.managed.keeper_client import ProcessIdentity
from mz_relay.message_wake import CODEX_QUEUE_RECEIPT, MAX_ATTEMPTS, RETRY_S
from mz_relay.paths import Paths
from mz_relay.protocol import PROTOCOL_VERSION, Request
from mz_relay.relayd import DaemonConfig, RelayDaemon
from mz_relay.roster import AgentSpec, Harness
from mz_relay.service import ConnState
from mz_relay.store import StatusChange, Store
from relay_rig import FakeAdapter, FakeClock, InThread, envelope, result, wait_until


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

    def _serve_listeners(self) -> int:
        harness = next(iter(self._adapters))
        delivery = InThread(lambda: self._work(harness)) if self.run_delivery else None
        wake = InThread(self._wake_messages)
        self.listening.set()
        self._stop.wait()
        if delivery is not None:
            delivery.result()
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
        run_delivery: bool = True,
    ) -> Iterator[Client]:
        self.paths.roster.write_text(
            f'''version = 1
[agents.bob]
harness = "{self.harness}"
label = "personal"
role = "builder"
description = "Builds planned changes."
cwd = "{self.paths.config_dir}"
'''
            + (
                f'claude_config_dir = "{self.paths.config_dir}"\n'
                if self.harness is Harness.CLAUDE
                else 'codex_thread = "worker"\n'
            )
            + """
[agents.carol]
harness = "opencode"
label = "corporate"
role = "auditor"
description = "Audits changes."
may_send_to = ["bob"]
""",
            encoding="utf-8",
        )
        adapter = FakeAdapter(
            roster_binding=self.harness is Harness.CODEX or outcome is Outcome.CONFIRMED,
            outcomes=[result(outcome, detail)] * 10,
            confirms=[result(Outcome.HANDED_OFF)] * 10,
        )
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

    def register(self, client: Client, name: str = "bob") -> object:
        args: dict[str, object] = {
            "name": name,
            "harness": self.harness if name == "bob" else "opencode",
            "cwd": str(self.paths.config_dir),
            "pid": os.getpid(),
        }
        if name == "bob" and self.harness is Harness.CLAUDE:
            args["config_dir"] = str(self.paths.config_dir)
        return client.call("register", args)["token"]

    def send(self) -> str:
        msg_id = new_id()
        with self.client("cli") as client:
            client.call(
                "send_as_user",
                {"to": "bob", "id": msg_id, "kind": "request", "body": "work from inbox"},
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


@pytest.fixture(params=[Harness.CODEX, Harness.CLAUDE])
def rig(request: pytest.FixtureRequest, relay_paths: Paths) -> Rig:
    return Rig(relay_paths, Harness(request.param))


def test_offline_wake_deduplicates_and_survives_relay_restart(rig: Rig) -> None:
    rig.enroll()
    with rig.daemon() as operator:
        first, second = InThread(rig.send), InThread(rig.send)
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
        first, second = rig.send(), rig.send()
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
            envelope(old_held, source="user", at=now),
            Status.HELD,
            now,
            next_attempt_at=None,
        )
    with rig.daemon() as operator:
        attempted = rig.send()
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
            assert rig.inbox(worker, count=2) == [old_held, new]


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
        old = rig.send()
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


def test_preupgrade_exhaustion_keeps_its_cap_until_newer_work(rig: Rig) -> None:
    rig.enroll()
    now = rig.clock.now()
    old = new_id()
    with closing(Store(rig.paths.db)) as store:
        store.insert_message(
            envelope(old, source="user", at=now),
            Status.QUEUED,
            now,
            next_attempt_at=None,
        )
    with closing(sqlite3.connect(rig.paths.db, isolation_level=None)) as db:
        db.execute("DROP TABLE message_wake_batch")
        db.execute(
            "INSERT INTO message_wakes(agent,state,tries,changed_at) VALUES('bob','failed',?,?)",
            (MAX_ATTEMPTS, now),
        )
    with rig.daemon() as operator:
        rig.running.reconcile_wake()
        assert rig.wake_state(operator) == "failed"
        assert not rig.launcher.calls
    rig.clock.advance(3601)
    with rig.daemon() as operator, rig.client("mcp") as worker:
        assert rig.wake_state(operator) is None
        new = rig.send()
        assert wait_until(lambda: rig.wake_state(operator) == "started", 3)
        assert len(rig.launcher.calls) == 1
        assert rig.inbox(worker) == [new]


@pytest.mark.parametrize("old_status", [Status.QUEUED, Status.DELIVERING])
@pytest.mark.parametrize("tries", [MAX_ATTEMPTS, MAX_ATTEMPTS - 1], ids=["exhausted", "last-retry"])
def test_preupgrade_batch_keeps_outstanding_messages_through_restart(
    rig: Rig,
    old_status: Status,
    tries: int,
) -> None:
    rig.enroll(stopped=True)
    cutoff, old, newer = rig.clock.now(), new_id(), new_id()
    rig.clock.advance(RETRY_S)
    now = rig.clock.now()
    with (
        closing(Store(rig.paths.db)) as store,
        closing(sqlite3.connect(rig.paths.db, isolation_level=None)) as db,
    ):
        store.insert_message(
            envelope(old, source="user", at=cutoff),
            Status.QUEUED,
            cutoff,
            next_attempt_at=None,
        )
        db.execute(
            "INSERT INTO message_wakes(agent,state,tries,changed_at) VALUES('bob','failed',?,?)",
            (tries, cutoff),
        )
        assert store.wake_recipient("bob", now) == 1
        store.insert_message(
            envelope(newer, source="user", at=now),
            Status.QUEUED,
            now,
            next_attempt_at=None,
        )
        with rig.daemon(run_delivery=False) as operator:
            if old_status is Status.DELIVERING:
                assert store.update(
                    "user",
                    old,
                    StatusChange(old_status),
                    now,
                    expected=Status.QUEUED,
                )
            rig.launcher.error = FileNotFoundError() if tries < MAX_ATTEMPTS else None
            rig.enroll()
            rig.running.reconcile_wake()
            attempts_used = MAX_ATTEMPTS - tries
            if attempts_used:
                assert wait_until(
                    lambda: (
                        len(rig.launcher.calls) == attempts_used
                        and rig.wake_state(operator) == "failed"
                    ),
                    3,
                )
                assert db.execute("SELECT source,id FROM message_wake_batch").fetchall() == [
                    ("user", old)
                ]
                rig.clock.advance(RETRY_S)
                rig.running.reconcile_wake()
            assert len(rig.launcher.calls) == attempts_used
            assert rig.wake_state(operator) == "failed"
            assert rig.parked(newer)
            rig.launcher.error = None
            assert store.update(
                "user",
                old,
                StatusChange(Status.DELIVERED),
                rig.clock.now(),
                expected=old_status,
            )
            assert wait_until(lambda: rig.wake_state(operator) == "started", 3)
            assert len(rig.launcher.calls) == attempts_used + 1
            with rig.client("mcp") as worker:
                assert rig.inbox(worker) == [newer]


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
