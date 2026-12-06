"""Offline message admission for exact managed worker attempts."""

from __future__ import annotations

import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from os import getpid
from threading import Event
from unittest.mock import patch

import pytest
from mz_relay.clock import iso_utc
from mz_relay.delivery import DeliveryEngine, EngineDeps
from mz_relay.envelope import Envelope, Kind, Status
from mz_relay.errors import RelayError
from mz_relay.ids import new_id
from mz_relay.managed import inbox_wake
from mz_relay.managed.attempts import LaunchStage
from mz_relay.managed.compose import ManagedRuntime
from mz_relay.managed.contracts import AttemptRef, JobState, ProcessState
from mz_relay.managed.driver import LaunchRequest
from mz_relay.managed.keeper_client import KeeperPhase
from mz_relay.managed.records import ManagedRecords
from mz_relay.managed.team_data import current_attempt
from mz_relay.managed.workspace import (
    PreparedWorkspace,
    WorkspaceRequest,
    verify_prepared_workspace,
)
from mz_relay.presence import AttemptAuth
from mz_relay.relayd import DaemonConfig, RelayDaemon
from mz_relay.roster import BOARD_SIGNAL_SOURCE, Harness
from mz_relay.service import RelayService
from mz_relay.store import StatusChange
from relay_rig import PROC_WAIT_S, wait_until
from test_dispatch_decisions import ATTEMPT_PROOF, PROJECT, DispatchScenario, set_dispatch_zone_rule
from test_dispatch_decisions import scenario as scenario
from test_managed_control import OPERATOR, ManagedFiles, catalog, create, rows, team, worker_specs
from test_managed_control import managed_files as managed_files
from test_managed_daemon import OfflineKeeper, OfflineRuntime
from test_managed_daemon import runtime as runtime


def enroll(files: ManagedFiles, worker: str) -> None:
    files.config.write_text(f'inbox_wake_workers = ["{worker}"]\n' + files.config.read_text())


def send(scenario: DispatchScenario, *, as_user: bool = True) -> str:
    service = scenario.service
    message = new_id()
    args = {
        "id": message,
        "to": scenario.target.worker_id,
        "kind": "request",
        "body": "Fixture task",
    }
    if as_user:
        service.rig.call(service.rig.hello(client="cli"), "send_as_user", **args)
    else:
        alice, token = service.rig.connect("alice")
        service.rig.call(alice, "send", token=token, **args)
    return message


@pytest.fixture
def fake_keepers(
    scenario: DispatchScenario, managed_files: ManagedFiles, monkeypatch: pytest.MonkeyPatch
) -> OfflineRuntime:
    service = scenario.service
    fake = OfflineRuntime(managed_files)
    monkeypatch.setattr(
        service.runtime, "_deps", replace(service.runtime._deps, keeper_factory=fake.keeper)
    )
    return fake


def started(fake: OfflineRuntime) -> dict[AttemptRef, OfflineKeeper]:
    return {ref: keeper for ref, keeper in fake.keepers.items() if keeper.starts}


def test_inbox_rejects_executable_replaced_during_git_verification(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    cold_worker: str,
    fake_keepers: OfflineRuntime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enroll(managed_files, cold_worker)
    send(scenario)
    executable = managed_files.config.with_name("runner")
    replacement = executable.with_name("replacement-runner")
    replacement.touch(mode=0o700)

    def replace_during_verify(request: WorkspaceRequest, workspace: PreparedWorkspace) -> None:
        replacement.replace(executable)
        verify_prepared_workspace(request, workspace)

    monkeypatch.setattr(inbox_wake, "verify_prepared_workspace", replace_during_verify)
    service = scenario.service
    service.runtime.reconcile(service.rig.service)
    assert not replacement.exists()
    assert started(fake_keepers) == {}


@pytest.fixture
def cold_worker(scenario: DispatchScenario) -> str:
    worker = scenario.target.worker_id
    with scenario.service.records.connect() as db:
        db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (worker,))
    return worker


@pytest.fixture
def revision(scenario: DispatchScenario) -> int:
    project = scenario.service.records.project(PROJECT)
    assert project is not None
    return project.revision


def test_admitted_messages_wake_once_and_remain_queued_until_inbox(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    cold_worker: str,
    fake_keepers: OfflineRuntime,
    revision: int,
) -> None:
    service = scenario.service
    rig = service.rig
    worker = cold_worker
    first, second = send(scenario), send(scenario)
    service.runtime.reconcile(rig.service)
    assert started(fake_keepers) == {}

    enroll(managed_files, worker)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(service.runtime.reconcile, rig.service) for _ in range(4)]
        for job in jobs:
            job.result()
    ((ref, keeper),) = started(fake_keepers).items()
    assert ref.worker_id == worker
    assert keeper.starts == 1
    assert keeper.read_launch(keeper.directory).initial_prompt == ""
    for message in (first, second):
        row = rig.store.get("user", message)
        assert row is not None
        assert row.status is Status.QUEUED

    conn = rig.hello()
    token = rig.register(
        conn,
        worker,
        cwd=str(keeper.read_launch(keeper.directory).workspace.path),
        managed_attempt=ref.attempt_id,
        managed_credential=keeper.read_auth(keeper.directory).credential,
    )["token"]
    inbox = rig.call(conn, "inbox", token=token)
    assert [item["envelope"]["id"] for item in inbox["messages"]] == [first]
    assert rig.call(conn, "ack", token=token, id=first)["status"] == Status.ACKED
    waiting = rig.call(conn, "inbox", token=token)
    assert waiting["messages"] == []
    assert waiting["active_request"]["envelope"]["id"] == first
    assert rig.call(conn, "ack", token=token, id=first, finished=True)["status"] == Status.FINISHED
    inbox = rig.call(conn, "inbox", token=token)
    assert [item["envelope"]["id"] for item in inbox["messages"]] == [second]
    assert rig.call(conn, "ack", token=token, id=second)["status"] == Status.ACKED
    assert rig.call(conn, "ack", token=token, id=second, finished=True)["status"] == Status.FINISHED

    keeper.state = replace(keeper.state, phase=KeeperPhase.RELEASED)
    service.runtime.reconcile(rig.service)
    released = service.runtime.attempts.exact(PROJECT, revision, ref)
    assert released.job is JobState.RELEASED
    fresh_mail = send(scenario)
    service.runtime.reconcile(rig.service)
    service.runtime.reconcile(rig.service)
    assert len(started(fake_keepers)) == 2
    assert keeper.starts == 1
    current = next(other for other in started(fake_keepers) if other != ref)
    assert current.worker_id == worker
    assert service.runtime.attempts.exact(PROJECT, revision, current).attempt.ref == current
    row = rig.store.get("user", fresh_mail)
    assert row is not None
    assert row.status is Status.QUEUED
    with pytest.raises(RelayError, match="no longer active"):
        rig.call(conn, "inbox", token=token)


def test_existing_warm_attempt_is_never_replaced(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    fake_keepers: OfflineRuntime,
) -> None:
    service = scenario.service
    rig = service.rig
    ref = scenario.target
    enroll(managed_files, ref.worker_id)
    with service.records.connect() as db:
        db.execute(
            "UPDATE managed_attempts SET workspace_path=? WHERE attempt_id=?",
            (str(rig.home), ref.attempt_id),
        )
    conn = rig.hello()
    token = rig.register(
        conn, ref.worker_id, managed_attempt=ref.attempt_id, managed_credential=ATTEMPT_PROOF
    )["token"]
    msg = send(scenario)
    service.runtime.reconcile(rig.service)
    assert started(fake_keepers) == {}
    (received,) = rig.call(conn, "inbox", token=token)["messages"]
    assert received["envelope"]["id"] == msg


def test_wake_reconciliation_queues_signals_for_current_online_watchers(
    scenario: DispatchScenario,
) -> None:
    service = scenario.service
    rig = service.rig
    daemon = RelayDaemon(
        DaemonConfig(paths=rig.paths, clock=rig.clock), dict.fromkeys(Harness, rig.adapter)
    )
    daemon._service = rig.service
    daemon._store = rig.store
    daemon._extensions = rig.extensions
    daemon._wake_roster = rig.roster
    daemon._managed = service.runtime
    operator = rig.hello(client="cli")
    for ref in (scenario.target, scenario.alternate):
        with service.records.connect() as db:
            db.execute(
                "UPDATE managed_attempts SET workspace_path=? WHERE attempt_id=?",
                (str(rig.home), ref.attempt_id),
            )
        rig.register(
            rig.hello(),
            ref.worker_id,
            harness=rig.service.effective_roster().get(ref.worker_id).harness,
            managed_attempt=ref.attempt_id,
            managed_credential=ATTEMPT_PROOF,
        )
        rig.call(
            operator,
            "ext_human",
            ext="board",
            action="watch",
            args={"id": scenario.ticket, "watcher": ref.worker_id, "watching": True},
            operator_credential=OPERATOR,
        )

    rig.call(
        service.alice,
        "ext_call",
        token=service.token,
        tool="board_comment",
        args={"id": scenario.ticket, "comment": "Notify both current watchers"},
    )
    for _ in range(6):
        daemon._reconcile_board_signals()
    signals = rig.store.sent_by(BOARD_SIGNAL_SOURCE)
    assert len(signals) == 2
    assert {signal.envelope.to for signal in signals} == {
        scenario.target.worker_id,
        scenario.alternate.worker_id,
    }
    assert all(signal.status is Status.QUEUED for signal in signals)


@pytest.mark.parametrize("keep_watching", [True, False])
def test_watcher_inbox_wake_rechecks_subscription(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    cold_worker: str,
    fake_keepers: OfflineRuntime,
    keep_watching: bool,
) -> None:
    service = scenario.service
    rig = service.rig
    worker, ticket = cold_worker, scenario.ticket
    operator = rig.hello(client="cli")

    def watch(watching: bool) -> None:
        rig.call(
            operator,
            "ext_human",
            ext="board",
            action="watch",
            args={"id": ticket, "watcher": worker, "watching": watching},
            operator_credential=OPERATOR,
        )

    watch(True)
    rig.call(
        service.alice,
        "ext_call",
        token=service.token,
        tool="board_comment",
        args={"id": ticket, "comment": "Please review this context"},
    )
    spec = rig.service.effective_roster().get(worker)
    (operation,) = rig.extensions.board_wake_page(spec, None).operations
    assert operation.startswith(f"watcher-notice:{ticket}:")
    message = new_id()
    now = rig.clock.now()
    envelope = Envelope(
        message,
        BOARD_SIGNAL_SOURCE,
        worker,
        Kind.INFORM,
        message,
        None,
        0,
        iso_utc(now),
        600,
        spec.label,
        False,
        operation,
    )
    rig.store.insert_message(envelope, Status.QUEUED, now, next_attempt_at=now)
    service.runtime.reconcile(rig.service)
    assert started(fake_keepers) == {}

    if not keep_watching:
        watch(False)
    enroll(managed_files, worker)
    service.runtime.reconcile(rig.service)
    if not keep_watching:
        assert started(fake_keepers) == {}
        return

    ((ref, keeper),) = started(fake_keepers).items()
    assert ref.worker_id == worker
    conn = rig.hello()
    token = rig.register(
        conn,
        worker,
        cwd=str(keeper.read_launch(keeper.directory).workspace.path),
        managed_attempt=ref.attempt_id,
        managed_credential=keeper.read_auth(keeper.directory).credential,
    )["token"]
    inbox = rig.call(conn, "inbox", token=token)["messages"]
    assert isinstance(inbox, list)
    [received] = inbox
    assert received["envelope"]["id"] == message


@pytest.mark.parametrize("state", [Status.HELD, Status.DENIED, Status.HANDED_OFF, Status.EXPIRED])
def test_non_deliverable_message_cannot_admit_a_wake(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    cold_worker: str,
    fake_keepers: OfflineRuntime,
    state: Status,
) -> None:
    service = scenario.service
    rig = service.rig
    enroll(managed_files, cold_worker)
    if state is Status.HELD:
        set_dispatch_zone_rule(service, "hold")
        msg = send(scenario, as_user=False)
        held = rig.store.get("alice", msg)
        assert held is not None
        assert held.status is Status.HELD
    else:
        msg = send(scenario)
        assert rig.store.update(
            "user",
            msg,
            StatusChange(state),
            rig.clock.now(),
            expected=Status.QUEUED,
        )
    service.runtime.reconcile(rig.service)
    assert started(fake_keepers) == {}
    with service.records.connect() as db:
        assert current_attempt(db, cold_worker) is None
    if state is Status.HELD:
        rig.call(rig.hello(client="cli"), "decide", source="alice", id=msg, decision="approve")
        service.runtime.reconcile(rig.service)
        assert len(started(fake_keepers)) == 1


@pytest.mark.parametrize("revocation", ["sender", "opt-in", "ttl"])
def test_pre_spawn_rechecks_the_exact_admitted_batch(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    cold_worker: str,
    fake_keepers: OfflineRuntime,
    revocation: str,
    revision: int,
) -> None:
    service = scenario.service
    rig = service.rig
    enroll(managed_files, cold_worker)
    msg = send(scenario, as_user=revocation != "sender")
    with service.runtime.project_lock:
        assert service.runtime.inbox_wake.reconcile()
    with service.records.connect() as db:
        prior = current_attempt(db, cold_worker)
    assert prior is not None
    source = "alice" if revocation == "sender" else "user"
    old = rig.store.get(source, msg)
    assert old is not None
    enrollment = f'inbox_wake_workers = ["{cold_worker}"]'
    if revocation == "sender":
        managed_files.edit_config(
            'actions = ["create", "team_save", "start", "status", "dispatch"]',
            'actions = ["create", "team_save", "start", "status"]',
        )
    elif revocation == "opt-in":
        managed_files.edit_config(enrollment, "inbox_wake_workers = []")
    else:
        rig.clock.advance(old.envelope.ttl_s + 1)
    if revocation != "opt-in":
        fresh = send(scenario)
    service.runtime.reconcile(rig.service)
    assert started(fake_keepers) == {}
    assert (
        service.runtime.attempts.exact(PROJECT, revision, prior.ref).reason
        == "launch_preparation_failed"
    )
    assert rig.store.get(source, msg) == old
    if revocation == "opt-in":
        managed_files.edit_config("inbox_wake_workers = []", enrollment)
        fresh = send(scenario)
    rig.clock.advance(10)
    service.runtime.reconcile(rig.service)
    assert prior.ref not in started(fake_keepers)
    assert len(started(fake_keepers)) == 1
    new_work = rig.store.get("user", fresh)
    assert new_work is not None
    assert new_work.status is Status.QUEUED


def test_daemon_restart_adopts_only_the_exact_queued_inbox_intent(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    cold_worker: str,
    fake_keepers: OfflineRuntime,
) -> None:
    service = scenario.service
    enroll(managed_files, cold_worker)
    send(scenario)
    with service.runtime.project_lock:
        assert service.runtime.inbox_wake.reconcile()
    with service.records.connect() as db:
        queued = current_attempt(db, cold_worker)
    assert queued is not None

    reopened = ManagedRuntime(service.runtime._deps)
    reopened.reconcile(service.rig.service)
    reopened.reconcile(service.rig.service)
    assert set(started(fake_keepers)) == {queued.ref}
    assert started(fake_keepers)[queued.ref].starts == 1

    again = ManagedRuntime(service.runtime._deps)
    again.reconcile(service.rig.service)
    assert started(fake_keepers)[queued.ref].starts == 1
    with service.records.connect() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM managed_attempts WHERE worker_id=?",
                (cold_worker,),
            ).fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("terminal", [JobState.STOPPED, JobState.FAILED])
def test_terminal_attempt_needs_operator_replacement(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    cold_worker: str,
    fake_keepers: OfflineRuntime,
    terminal: JobState,
    revision: int,
) -> None:
    service = scenario.service
    rig = service.rig
    enroll(managed_files, cold_worker)
    send(scenario)
    service.runtime.reconcile(rig.service)
    ((ref, keeper),) = started(fake_keepers).items()
    if terminal is JobState.STOPPED:
        service.runtime.reconcile(rig.service)
        rig.call(
            rig.hello(client="cli"),
            "managed_human",
            operator_credential=OPERATOR,
            action="stop",
            args={
                "project": PROJECT,
                "expected_revision": revision,
                "worker_id": cold_worker,
                "attempt_id": ref.attempt_id,
            },
        )
        keeper.state = replace(keeper.state, phase=KeeperPhase.STOPPED)
    else:
        keeper.state = replace(keeper.state, phase=KeeperPhase.START_UNKNOWN)
    service.runtime.reconcile(rig.service)
    send(scenario)
    rig.clock.advance(60)
    service.runtime.reconcile(rig.service)
    assert started(fake_keepers)[ref].starts == 1
    assert set(started(fake_keepers)) == {ref}
    attempt = service.runtime.attempts.exact(PROJECT, revision, ref)
    assert attempt.job is terminal
    if terminal is JobState.FAILED:
        assert attempt.reason == "native_start_unknown"
        assert attempt.attempt.process_state in {ProcessState.STARTING, ProcessState.RUNNING}


def test_known_pre_spawn_failures_are_bounded_and_a_new_batch_can_wake(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    cold_worker: str,
    fake_keepers: OfflineRuntime,
) -> None:
    service = scenario.service
    rig = service.rig
    enroll(managed_files, cold_worker)
    old_id = send(scenario)
    with patch.object(OfflineKeeper, "prepare", side_effect=OSError("fixture")) as prepare:
        for _ in range(8):
            service.runtime.reconcile(rig.service)
            rig.clock.advance(10)
        assert prepare.call_count == 3
    assert started(fake_keepers) == {}
    old = rig.store.get("user", old_id)
    assert old is not None
    assert old.status is Status.QUEUED
    card = next(
        card
        for card in rig.call(rig.hello(client="cli"), "status")["agents"]
        if card["name"] == cold_worker
    )
    assert card["wake"] == "launch_preparation_failed"

    assert rig.store.update(
        "user",
        old_id,
        StatusChange(Status.HANDED_OFF),
        rig.clock.now(),
        expected=Status.QUEUED,
    )
    rig.clock.advance(old.created_at + old.envelope.ttl_s - rig.clock.now() - 5)
    fresh_id = send(scenario)
    service.runtime.reconcile(rig.service)
    assert started(fake_keepers) == {}
    rig.clock.advance(6)
    delivery = DeliveryEngine(
        EngineDeps(
            rig.store, rig.service.effective_roster, {Harness.OPENCODE: rig.adapter}, rig.clock
        )
    )
    assert delivery.sweep() == 1
    service.runtime.reconcile(rig.service)
    service.runtime.reconcile(rig.service)
    assert len(started(fake_keepers)) == 1
    fresh = rig.store.get("user", fresh_id)
    assert fresh is not None
    assert fresh.status is Status.QUEUED


def test_native_receipt_settles_parked_mail_on_exact_registration(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    cold_worker: str,
    fake_keepers: OfflineRuntime,
) -> None:
    service = scenario.service
    rig = service.rig
    adapters = service.runtime.adapters({})
    rig.service = RelayService(replace(rig.service._deps, adapters=adapters))
    engine = DeliveryEngine(
        EngineDeps(rig.store, rig.service.effective_roster, adapters, rig.clock)
    )
    enroll(managed_files, cold_worker)
    msg = send(scenario)
    engine.run_once(Harness.OPENCODE)
    parked = rig.store.get("user", msg)
    assert parked is not None
    assert parked.status is Status.QUEUED
    assert parked.next_attempt_at is None

    service.runtime.reconcile(rig.service)
    ((ref, keeper),) = started(fake_keepers).items()
    assert keeper.deliveries == []
    conn = rig.hello()
    rig.register(
        conn,
        cold_worker,
        cwd=str(keeper.read_launch(keeper.directory).workspace.path),
        managed_attempt=ref.attempt_id,
        managed_credential=keeper.read_auth(keeper.directory).credential,
    )
    engine.run_once(Harness.OPENCODE)
    engine.run_once(Harness.OPENCODE)
    ((source, delivered_id, _),) = keeper.deliveries
    assert (source, delivered_id) == ("user", msg)
    delivered = rig.store.get("user", msg)
    assert delivered is not None
    assert delivered.status is Status.DELIVERED
    assert delivered.delivery_attempt_id == ref.attempt_id


def test_interrupted_preparation_is_lost_and_does_not_replay(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    cold_worker: str,
    fake_keepers: OfflineRuntime,
    revision: int,
) -> None:
    service = scenario.service
    rig = service.rig
    enroll(managed_files, cold_worker)
    send(scenario)
    with service.runtime.project_lock:
        assert service.runtime.inbox_wake.reconcile()
    with service.records.connect() as db:
        queued = current_attempt(db, cold_worker)
        assert queued is not None
        db.execute(
            "UPDATE managed_launch_jobs SET stage='preparing', job='running' WHERE attempt_id=?",
            (queued.ref.attempt_id,),
        )
    reopened = ManagedRuntime(service.runtime._deps)
    reopened.reconcile(rig.service)
    send(scenario)
    rig.clock.advance(60)
    reopened.reconcile(rig.service)
    assert started(fake_keepers) == {}
    assert (
        reopened.attempts.exact(PROJECT, revision, queued.ref).attempt.process_state
        is ProcessState.LOST
    )


def test_managed_inbox_wake_over_daemon_socket(
    runtime: OfflineRuntime, relay_env: dict[str, str]
) -> None:
    files = runtime.files
    records = ManagedRecords(files.paths.state_dir / "ext" / "board.db")
    with runtime.daemon():
        with files.mcp(files.orchestrator(relay_env)) as planner:
            assert "project_team_save" in catalog(planner)
            create(planner)
            team(planner)
        (worker,) = records.team(PROJECT)
        enroll(files, worker.worker_id)
        msg = new_id()
        with files.client() as operator:
            result = operator.call(
                "send_as_user",
                {
                    "id": msg,
                    "to": worker.worker_id,
                    "kind": "request",
                    "body": "Fixture work",
                },
            )
            assert result["status"] == "queued"

        def running() -> bool:
            with records.connect() as db:
                attempt = current_attempt(db, worker.worker_id)
                return attempt is not None and attempt.process_state is ProcessState.RUNNING

        assert wait_until(running, PROC_WAIT_S)
        ((ref, keeper),) = started(runtime).items()
        launch = keeper.read_launch(keeper.directory)
        with files.client("mcp") as client:
            reg = client.call(
                "register",
                {
                    "name": ref.worker_id,
                    "harness": "opencode",
                    "pid": getpid(),
                    "cwd": str(launch.workspace.path),
                    "managed_attempt": ref.attempt_id,
                    "managed_credential": keeper.read_auth(keeper.directory).credential,
                },
            )
            # The engine can deliver as soon as the route registers, so accept native or MCP
            # custody. An ACK still requires this exact authenticated attempt.
            assert wait_until(
                lambda: bool(keeper.deliveries),
                PROC_WAIT_S,
            )
            ((source, message_id, _),) = keeper.deliveries
            assert (source, message_id) == ("user", msg)
            assert wait_until(
                lambda: bool(
                    rows(
                        client.call("inbox", {"token": reg["token"]}),
                        "awaiting_ack",
                    )
                ),
                PROC_WAIT_S,
            )
            receipt = {"token": reg["token"], "id": msg}
            assert client.call("ack", receipt)["status"] == Status.ACKED
            assert client.call("ack", {**receipt, "finished": True})["status"] == Status.FINISHED
        assert keeper.starts == 1


def test_inbox_retries_proven_failure_before_preparing_after_daemon_restart(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    cold_worker: str,
    fake_keepers: OfflineRuntime,
    revision: int,
) -> None:
    service = scenario.service
    runtime = service.runtime
    rig = service.rig
    enroll(managed_files, cold_worker)
    msg = send(scenario)
    with runtime.project_lock:
        assert runtime.inbox_wake.reconcile()
    with service.records.connect() as db:
        queued = current_attempt(db, cold_worker)
    assert queued is not None
    runner = managed_files.config.with_name("runner")
    runner.chmod(0o600)
    runtime.supervisor.reconcile(PROJECT)
    failed = runtime.attempts.exact(PROJECT, revision, queued.ref)
    assert failed.stage is LaunchStage.QUEUED
    assert failed.job is JobState.FAILED
    assert failed.attempt.process_state is ProcessState.EXITED
    assert failed.reason == "launch_preparation_failed"
    assert queued.ref not in fake_keepers.keepers

    runner.chmod(0o700)
    reopened = ManagedRuntime(runtime._deps)
    reopened.reconcile(rig.service)
    assert started(fake_keepers) == {}
    rig.clock.advance(10)
    reopened.reconcile(rig.service)
    reopened.reconcile(rig.service)

    ((ref, keeper),) = started(fake_keepers).items()
    assert ref != queued.ref
    assert ref.worker_id == cold_worker
    assert keeper.starts == 1
    with service.records.connect() as db:
        row = db.execute(
            "SELECT attempt_id, tries FROM managed_inbox_wakes WHERE worker_id=?",
            (cold_worker,),
        ).fetchone()
        assert tuple(row) == (ref.attempt_id, 2)
    stored = rig.store.get("user", msg)
    assert stored is not None
    assert stored.status is Status.QUEUED


@pytest.mark.parametrize(
    "change",
    ["profile", "repository", "worktree-repository", "replace-executable", "replace-workspace"],
)
def test_inbox_refuses_prepared_launch_after_concurrent_identity_change(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    cold_worker: str,
    fake_keepers: OfflineRuntime,
    revision: int,
    change: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = scenario.service
    runtime = service.runtime
    rig = service.rig
    worktree = change == "worktree-repository"
    worktrees = rig.paths.state_dir / "worktrees"
    if worktree:
        slot = next(
            member.slot_key
            for member in service.records.team(PROJECT)
            if member.worker_id == cold_worker
        )
        definitions = worker_specs((Harness.OPENCODE, Harness.PI))
        for definition in definitions:
            if definition["slot_key"] == slot:
                definition["workspace"] = {"mode": "worktree", "base_ref": "HEAD"}
        saved = service.control(
            "team_save",
            project=PROJECT,
            expected_revision=revision,
            operation_id="enable-dedicated-checkout",
            workers=definitions,
        )
        revision = int(str(saved["revision"]))
        worktrees.mkdir(mode=0o700)
    enroll(managed_files, cold_worker)
    msg = send(scenario)
    prepared = Event()
    proceed = Event()
    prepare = OfflineKeeper.prepare

    def hold_after_prepare(keeper: OfflineKeeper, request: LaunchRequest) -> AttemptAuth:
        auth = prepare(keeper, request)
        prepared.set()
        assert proceed.wait(PROC_WAIT_S)
        return auth

    monkeypatch.setattr(OfflineKeeper, "prepare", hold_after_prepare)
    runner = managed_files.config.with_name("runner")
    repo = managed_files.repo
    expected_runner, expected_workspace = runner, repo
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(runtime.reconcile, rig.service)
        try:
            assert prepared.wait(PROC_WAIT_S)
            with service.records.connect() as db:
                prior = current_attempt(db, cold_worker)
            assert prior is not None
            if change in {"profile", "replace-executable"}:
                executable = runner.with_name("replacement-runner")
                executable.touch(mode=0o700)
                if change == "profile":
                    managed_files.config.write_text(
                        managed_files.config.read_text().replace(
                            f'executable = "{runner}"',
                            f'executable = "{executable}"',
                        )
                    )
                    expected_runner = executable
                else:
                    executable.replace(runner)
            elif change in {"repository", "worktree-repository"}:
                replacement = repo.with_name("replacement-checkout")
                subprocess.run(
                    ["git", "clone", "-q", "--local", str(repo), str(replacement)], check=True
                )
                managed_files.edit_config(f'local = "{repo}"', f'local = "{replacement}"')
                expected_workspace = replacement
            else:
                original = repo.with_name("original-checkout")
                repo.rename(original)
                subprocess.run(
                    ["git", "clone", "-q", "--local", str(original), str(repo)], check=True
                )
        finally:
            proceed.set()
        work.result(timeout=PROC_WAIT_S)

    assert started(fake_keepers) == {}
    failed = runtime.attempts.exact(PROJECT, revision, prior.ref)
    assert failed.stage is LaunchStage.PREPARING
    assert failed.job is JobState.FAILED
    assert failed.reason == "launch_preparation_failed"
    rig.clock.advance(10)
    runtime.reconcile(rig.service)
    ((ref, keeper),) = started(fake_keepers).items()
    assert ref != prior.ref
    launch = keeper.read_launch(keeper.directory)
    assert launch.profile.executable == expected_runner
    assert launch.workspace.common_dir == expected_workspace / ".git"
    assert launch.workspace.path == (
        worktrees / f"{ref.worker_id}.{ref.attempt_id}" if worktree else expected_workspace
    )
    stored = rig.store.get("user", msg)
    assert stored is not None
    assert stored.status is Status.QUEUED
