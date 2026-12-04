"""Operator schedules delivered through the normal managed Board workflow."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from functools import partial
from io import BytesIO
from os import getpid, getuid
from unittest.mock import Mock

import pytest
from mz_relay.client import RelayClient
from mz_relay.errors import RelayError
from mz_relay.managed.compose import ManagedRuntime
from mz_relay.managed.contracts import AttemptRef, ProcessState
from mz_relay.managed.driver import DeliveryAcceptance, ProbeState
from mz_relay.managed.keeper_client import KeeperClient, KeeperError, KeeperUnavailable
from mz_relay.managed.schedules import RunState
from mz_relay.relayd import DaemonConfig, RelayDaemon, _managed_ui
from mz_relay.service import ConnState, RelayService
from mz_relay.ui_server import UiConfig, UiServer, _Handler, bundled_static, new_token
from test_dispatch_decisions import DispatchScenario
from test_dispatch_decisions import scenario as scenario
from test_managed_control import OPERATOR, ManagedFiles
from test_managed_control import managed_files as managed_files
from test_managed_daemon import OfflineKeeper, OfflineRuntime

SCHEDULE = "nightly-check"


def operator(scenario: DispatchScenario, action: str, **args: object) -> dict[str, object]:
    rig = scenario.service.rig
    return rig.call(
        rig.hello(client="cli"),
        "managed_human",
        action=action,
        args=args,
        operator_credential=OPERATOR,
    )


def configure(scenario: DispatchScenario) -> None:
    operator(
        scenario,
        "schedule_create",
        schedule_id=SCHEDULE,
        project="team",
        worker_id=scenario.target.worker_id,
        interval_s=60,
        intent="Verify the nightly build.",
    )


def test_schedule_requires_worker_permission_to_claim_and_report(
    scenario: DispatchScenario,
) -> None:
    with scenario.service.records.connect() as db:
        db.execute(
            "UPDATE managed_workers SET limits=json_set(limits, '$.actions', json(?)) "
            "WHERE worker_id=?",
            ('["claim"]', scenario.target.worker_id),
        )
    with pytest.raises(RelayError, match="cannot claim and report"):
        configure(scenario)


@pytest.mark.parametrize("approval", [True, False], ids=["reviewed", "generic-move"])
def test_schedule_starts_once_and_records_exact_reviewed_result(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    monkeypatch: pytest.MonkeyPatch,
    approval: bool,
) -> None:
    service = scenario.service
    rig = service.rig
    worker = scenario.target.worker_id
    fake = OfflineRuntime(managed_files)
    monkeypatch.setattr(
        service.runtime, "_deps", replace(service.runtime._deps, keeper_factory=fake.keeper)
    )
    with service.records.connect() as db:
        db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (worker,))
    configure(scenario)
    assert operator(scenario, "schedule_runs", schedule_id=SCHEDULE)["runs"] == []
    rig.clock.advance(60)
    service.runtime.reconcile(rig.service)
    service.runtime.reconcile(rig.service)
    with service.records.connect() as db:
        link = db.execute("SELECT * FROM managed_schedule_tickets").fetchone()
        ticket, run_id = link["ticket_id"], link["run_id"]
        assert link["generation"] == 1
    ref, keeper = next(item for item in fake.keepers.items() if item[0].worker_id == worker)
    assert ref.attempt_id == link["attempt_id"]
    assert keeper.starts == 1
    assert keeper.deliveries == []
    launch = keeper.read_launch(keeper.directory)
    assert launch.initial_prompt == ""
    conn = rig.hello()
    token = rig.register(
        conn,
        worker,
        cwd=str(launch.workspace.path),
        managed_attempt=ref.attempt_id,
        managed_credential=keeper.read_auth(keeper.directory).credential,
    )["token"]
    rig.call(conn, "peers", token=token)
    rig.call(conn, "mcp_ready", token=token)
    service.runtime.reconcile(rig.service)
    service.runtime.reconcile(rig.service)
    ((source, message_id, body),) = keeper.deliveries
    assert (source, message_id) == ("user", f"{run_id}-1")
    assert f"Claim Board ticket {ticket}" in body
    assert f"Scheduled run {run_id}, generation 1." in body
    runs = operator(scenario, "schedule_runs", schedule_id=SCHEDULE)["runs"]
    assert isinstance(runs, list)
    (card,) = runs
    assert card["delivery"] == "accepted"
    assignment = rig.call(
        conn,
        "ext_call",
        token=token,
        tool="board_list",
        args={"assignment": True},
    )
    assert (assignment["id"], assignment["run_id"], assignment["generation"]) == (
        ticket,
        run_id,
        1,
    )
    rig.call(
        rig.hello(client="cli"),
        "ext_human",
        ext="board",
        action="reprioritize",
        args={"id": ticket, "priority": 50},
        operator_credential=OPERATOR,
    )
    rig.call(conn, "ext_call", token=token, tool="board_claim", args={"id": assignment["id"]})
    rig.call(
        conn,
        "ext_call",
        token=token,
        tool="board_update",
        args={"id": ticket, "state": "review", "note": "Verified all checks."},
    )
    rig.clock.advance(180)
    service.runtime.reconcile(rig.service)
    awaiting_review = service.runtime.schedules.records.get_run(run_id)
    assert awaiting_review is not None
    assert awaiting_review.state is RunState.RUNNING
    assert len(service.runtime.schedules.records.list_runs(SCHEDULE)) == 1
    rig.call(
        rig.hello(client="cli"),
        "ext_human",
        ext="board",
        action="approve" if approval else "move",
        args={"id": ticket} if approval else {"id": ticket, "state": "done"},
        operator_credential=OPERATOR,
    )
    if not approval:
        service.runtime.reconcile(rig.service)
    completed = service.runtime.schedules.records.get_run(run_id)
    assert completed is not None
    assert completed.state is (RunState.SUCCEEDED if approval else RunState.FAILED)
    if approval:
        assert completed.detail == "Verified all checks."
        with service.records.connect() as db:
            receipt = db.execute(
                "SELECT actor, note FROM task_events WHERE task=? AND kind='schedule_approved'",
                (ticket,),
            ).fetchone()
            assert tuple(receipt) == ("user", f"{run_id} generation 1")
    else:
        operator(scenario, "schedule_retry", run_id=run_id, generation=1)
        service.runtime.reconcile(rig.service)
        service.runtime.reconcile(rig.service)
        assert [delivery[1] for delivery in keeper.deliveries] == [f"{run_id}-1", f"{run_id}-2"]
        warm = rig.call(
            conn,
            "ext_call",
            token=token,
            tool="board_list",
            args={"assignment": True},
        )
        assert (warm["run_id"], warm["generation"]) == (run_id, 2)
        assert warm["id"] != ticket
        assert f"Claim Board ticket {warm['id']}" in keeper.deliveries[-1][2]
        reopened = ManagedRuntime(service.runtime._deps)
        reopened.reconcile(rig.service)
        reopened.attest(ref, token, conn.conn_id)
        keeper.state = replace(keeper.state, probe=ProbeState.SUCCEEDED)
        reopened.reconcile(rig.service)
        revision = service.records.project("team")
        assert revision is not None
        assert reopened.supervisor.ready_for_handoff("team", revision.revision, ref)
        reopened.reconcile(rig.service)
        assert len(keeper.deliveries) == 2
    assert keeper.starts == 1


@pytest.mark.parametrize("process", [ProcessState.EXITED, ProcessState.LOST])
def test_terminal_schedule_target_never_restarts(
    scenario: DispatchScenario,
    process: ProcessState,
) -> None:
    service = scenario.service
    ref = scenario.target
    with service.records.connect() as db:
        db.execute(
            "UPDATE managed_attempts SET process_state=? WHERE attempt_id=?",
            (process, ref.attempt_id),
        )
    configure(scenario)
    service.rig.clock.advance(60)
    service.runtime.reconcile(service.rig.service)
    (failed,) = service.runtime.schedules.records.list_runs(SCHEDULE)
    assert failed.state is RunState.START_FAILED
    with service.records.connect() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM managed_attempts WHERE worker_id=?", (ref.worker_id,)
            ).fetchone()[0]
            == 1
        )
    with pytest.raises(RelayError, match="managed operator capability required"):
        service.rig.call(
            service.rig.hello(client="cli"),
            "managed_human",
            action="schedule_runs",
            args={"schedule_id": SCHEDULE},
        )


def test_schedule_pause_cancels_unadmitted_run_and_future_slot_keeps_daemon_alive(
    scenario: DispatchScenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = scenario.service
    rig = service.rig
    daemon = RelayDaemon(DaemonConfig(rig.paths, rig.clock, idle_exit_s=1), {})
    monkeypatch.setattr(daemon, "_managed", service.runtime, raising=False)
    configure(scenario)
    rig.clock.advance(60)
    assert daemon._idle_for() == 0
    (pending,) = service.runtime.schedules.records.scan_due()
    operator(scenario, "schedule_pause", schedule_id=SCHEDULE)
    service.runtime.reconcile(rig.service)
    cancelled = service.runtime.schedules.records.get_run(pending.ref.run_id)
    assert cancelled is not None
    assert cancelled.state is RunState.CANCELLED
    with service.records.connect() as db:
        assert db.execute("SELECT count(*) FROM managed_schedule_tickets").fetchone()[0] == 0
    assert daemon._idle_for() >= 60
    rig.clock.advance(600)
    operator(scenario, "schedule_resume", schedule_id=SCHEDULE)
    service.runtime.reconcile(rig.service)
    assert service.runtime.schedules.records.list_runs(SCHEDULE) == (cancelled,)
    assert daemon._idle_for() == 0


@pytest.mark.parametrize("archived", [False, True], ids=["board-override", "archive"])
def test_schedule_does_not_treat_board_override_or_archive_as_worker_result(
    scenario: DispatchScenario,
    archived: bool,
) -> None:
    service = scenario.service
    rig = service.rig
    configure(scenario)
    if archived:
        rig.call(
            rig.hello(client="cli"),
            "ext_human",
            ext="board",
            action="archive_project",
            args={"name": "team"},
            operator_credential=OPERATOR,
        )
    rig.clock.advance(60)
    service.runtime.reconcile(rig.service)
    with service.records.connect() as db:
        links = db.execute("SELECT ticket_id FROM managed_schedule_tickets").fetchall()
    if archived:
        assert links == []
    else:
        (link,) = links
        rig.call(
            rig.hello(client="cli"),
            "ext_human",
            ext="board",
            action="move",
            args={"id": link["ticket_id"], "state": "done"},
            operator_credential=OPERATOR,
        )
        service.runtime.reconcile(rig.service)
    (run,) = service.runtime.schedules.records.list_runs(SCHEDULE)
    assert run.state is RunState.START_FAILED


@pytest.mark.parametrize("resume", [False, True], ids=["paused", "resumed-before-spawn"])
def test_schedule_pause_fences_already_queued_spawn(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    monkeypatch: pytest.MonkeyPatch,
    resume: bool,
) -> None:
    service = scenario.service
    fake = OfflineRuntime(managed_files)
    monkeypatch.setattr(
        service.runtime, "_deps", replace(service.runtime._deps, keeper_factory=fake.keeper)
    )
    with service.records.connect() as db:
        db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (scenario.target.worker_id,))
    configure(scenario)
    service.rig.clock.advance(60)
    assert service.runtime.schedules.reconcile()
    (queued,) = service.runtime.schedules.records.list_runs(SCHEDULE)
    assert queued.state is RunState.STARTING
    operator(scenario, "schedule_pause", schedule_id=SCHEDULE)
    if resume:
        operator(scenario, "schedule_resume", schedule_id=SCHEDULE)
    service.runtime.reconcile(service.rig.service)
    service.runtime.reconcile(service.rig.service)
    (failed,) = service.runtime.schedules.records.list_runs(SCHEDULE)
    assert failed.state is RunState.START_FAILED
    assert failed.detail == "The schedule was paused before launch."
    assert sum(keeper.starts for keeper in fake.keepers.values()) == 0
    if not resume:
        with pytest.raises(RelayError, match="paused"):
            operator(
                scenario,
                "schedule_retry",
                run_id=failed.ref.run_id,
                generation=failed.ref.generation,
            )


@pytest.mark.parametrize(
    "board_edit", ["none", "reprioritize", "reprioritize-twice", "reassign", "move-open"]
)
def test_worker_failure_retries_same_run_with_a_new_ticket_and_fences_old_report(
    scenario: DispatchScenario,
    board_edit: str,
) -> None:
    service = scenario.service
    rig = service.rig
    ref = scenario.target
    with service.records.connect() as db:
        db.execute(
            "UPDATE managed_attempts SET workspace_path=? WHERE attempt_id=?",
            (str(rig.home), ref.attempt_id),
        )
    service.runtime.identity.set_credential(ref, "fixture-scheduled-worker")
    conn = rig.hello()
    token = rig.register(
        conn,
        ref.worker_id,
        managed_attempt=ref.attempt_id,
        managed_credential="fixture-scheduled-worker",
    )["token"]
    configure(scenario)
    rig.clock.advance(60)
    service.runtime.reconcile(rig.service)
    assignment = rig.call(
        conn,
        "ext_call",
        token=token,
        tool="board_list",
        args={"assignment": True},
    )
    ticket = assignment["id"]
    assert ticket not in {None, scenario.ticket, scenario.alternate_ticket}
    claimed = rig.call(conn, "ext_call", token=token, tool="board_claim", args={"project": "team"})
    assert claimed["id"] == ticket
    cli = rig.hello(client="cli")

    def change_ticket(action: str, **fields: object) -> None:
        rig.call(
            cli,
            "ext_human",
            ext="board",
            action=action,
            args={"id": ticket, **fields},
            operator_credential=OPERATOR,
        )

    if board_edit == "reprioritize-twice":
        change_ticket("reprioritize", priority=20)
    rig.call(
        conn,
        "ext_call",
        token=token,
        tool="board_update",
        args={"id": ticket, "state": "open", "note": "Build failed."},
    )
    if board_edit == "reassign":
        change_ticket("reassign", agent=ref.worker_id)
    elif board_edit == "move-open":
        change_ticket("move", state="open")
    if board_edit != "none":
        change_ticket("reprioritize", priority=40)
    if board_edit == "reprioritize-twice":
        rig.call(
            conn,
            "ext_call",
            token=token,
            tool="board_comment",
            args={"id": ticket, "comment": "Follow-up after release."},
        )
    with service.records.connect() as db:
        before = db.execute(
            "SELECT state, designated_worker, version FROM tasks WHERE id=?", (ticket,)
        ).fetchone()
    service.runtime.reconcile(rig.service)
    (failed,) = service.runtime.schedules.records.list_runs(SCHEDULE)
    assert failed.state is RunState.FAILED
    assert failed.detail == "Build failed."
    retry = {"run_id": failed.ref.run_id, "generation": failed.ref.generation}
    assert operator(scenario, "schedule_retry", **retry) == operator(
        scenario, "schedule_retry", **retry
    )
    reopened = ManagedRuntime(service.runtime._deps)
    assert reopened.schedules.reconcile()
    assert not reopened.schedules.reconcile()
    (run,) = reopened.schedules.records.list_runs(SCHEDULE)
    assert run.ref.run_id == failed.ref.run_id
    assert run.ref.generation == 2
    with service.records.connect() as db:
        rows = db.execute(
            "SELECT l.ticket_id,t.state,t.designated_worker,t.version "
            "FROM managed_schedule_tickets l "
            "JOIN tasks t ON t.id=l.ticket_id "
            "ORDER BY generation"
        ).fetchall()
        assert rows[0]["ticket_id"] == ticket
        if board_edit in {"reassign", "move-open"}:
            assert tuple(rows[0])[1:] == tuple(before)
        else:
            assert rows[0]["state"] == "cancelled"
        assert rows[1]["ticket_id"] != ticket
        assert rows[1]["state"] == "open"
    with pytest.raises(RelayError, match="not in progress"):
        rig.call(
            conn,
            "ext_call",
            token=token,
            tool="board_update",
            args={"id": ticket, "state": "review", "note": "Late result."},
        )

    if board_edit == "reassign":
        replacement = rig.call(
            conn, "ext_call", token=token, tool="board_claim", args={"id": ticket}
        )
        assert replacement["id"] == ticket


def test_schedule_http_handler_reaches_authenticated_operator_service(
    scenario: DispatchScenario,
) -> None:
    rig = scenario.service.rig
    client = Mock(spec=RelayClient)

    def call(op: str, arguments: Mapping[str, object]) -> dict[str, object]:
        return rig.call(rig.hello(client="cli"), op, **arguments)

    client.call.side_effect = call
    cfg = UiConfig(
        connect=lambda: client,
        token=new_token(),
        static=bundled_static(),
        managed=partial(_managed_ui, rig.paths, lambda: client),
    )
    host = "127.0.0.1:8080"
    server = UiServer.__new__(UiServer)
    server.cfg = cfg
    server.allowed_hosts = frozenset({host})
    server.cookie = "session"

    def post(
        action: str,
        args: Mapping[str, object],
        *,
        signed_in: bool = True,
        origin: str = f"http://{host}",
    ) -> tuple[int, dict[str, object]]:
        body = json.dumps(args).encode()
        cookie = f"Cookie: session={cfg.token}\r\n" if signed_in else ""
        wire = (
            f"POST /api/managed/{action} HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\n"
            f"{cookie}Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode() + body
        transport = Mock()
        transport.makefile.return_value = BytesIO(wire)
        _Handler(transport, ("127.0.0.1", 50000), server)
        response = b"".join(entry.args[0] for entry in transport.sendall.call_args_list)
        headers, payload = response.split(b"\r\n\r\n", 1)
        result = json.loads(payload)
        assert isinstance(result, dict)
        return int(headers.split()[1]), result

    selector = {"schedule_id": SCHEDULE}
    assert post("schedule_runs", selector, signed_in=False)[0] == 401
    assert post("schedule_runs", selector, origin="http://foreign.test")[0] == 403
    assert post("schedule_runs", {**selector, "operator_credential": "browser-proof"})[0] == 400
    client.call.assert_not_called()
    configure(scenario)
    assert post("schedule_runs", selector)[1]["runs"] == []
    assert post("schedule_pause", selector)[1]["enabled"] is False
    assert post("schedule_resume", selector)[1]["enabled"] is True
    assert post("schedule_retry", {"run_id": "0" * 26, "generation": 1})[0] == 404


@pytest.fixture
def ready_target(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[AttemptRef, OfflineKeeper, ConnState, str]:
    service = scenario.service
    rig = service.rig
    worker = scenario.target.worker_id
    fake = OfflineRuntime(managed_files)
    monkeypatch.setattr(
        service.runtime, "_deps", replace(service.runtime._deps, keeper_factory=fake.keeper)
    )
    with service.records.connect() as db:
        db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (worker,))
    configure(scenario)
    rig.clock.advance(60)
    service.runtime.reconcile(rig.service)
    service.runtime.reconcile(rig.service)
    ref, keeper = next(item for item in fake.keepers.items() if item[0].worker_id == worker)
    launch = keeper.read_launch(keeper.directory)
    conn = rig.hello()
    token = rig.register(
        conn,
        worker,
        cwd=str(launch.workspace.path),
        managed_attempt=ref.attempt_id,
        managed_credential=keeper.read_auth(keeper.directory).credential,
    )["token"]
    rig.call(conn, "peers", token=token)
    rig.call(conn, "mcp_ready", token=token)
    service.runtime.reconcile(rig.service)
    assert keeper.deliveries == []
    return ref, keeper, conn, token


@pytest.mark.parametrize(
    "acceptance",
    [DeliveryAcceptance.UNSUPPORTED, DeliveryAcceptance.REJECTED, "unreachable"],
)
def test_definitive_schedule_delivery_failure_is_retryable(
    scenario: DispatchScenario,
    ready_target: tuple[AttemptRef, OfflineKeeper, ConnState, str],
    acceptance: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = scenario.service
    runtime = service.runtime
    rig = service.rig
    _, keeper, conn, token = ready_target
    delivery = Mock(return_value=acceptance)
    if acceptance == "unreachable":
        delivery.side_effect = KeeperUnavailable("fixture cannot connect")
    monkeypatch.setattr(keeper, "deliver", delivery)
    for _ in range(4):
        runtime.reconcile(rig.service)
        rig.clock.advance(5)
    (failed,) = runtime.schedules.records.list_runs(SCHEDULE)
    assert failed.state is RunState.START_FAILED
    assert failed.detail is not None
    assert delivery.call_count == (1 if acceptance is DeliveryAcceptance.UNSUPPORTED else 3)
    assignment = rig.call(
        conn, "ext_call", token=token, tool="board_list", args={"assignment": True}
    )
    assert assignment["id"] is None
    with service.records.connect() as db:
        old_ticket = db.execute(
            "SELECT t.id, t.state FROM tasks t JOIN managed_schedule_tickets l ON l.ticket_id=t.id"
        ).fetchone()
        assert old_ticket["state"] == "cancelled"
    retry = operator(scenario, "schedule_retry", run_id=failed.ref.run_id, generation=1)
    assert retry["ref"] == {"run_id": failed.ref.run_id, "generation": 2}
    delivery.side_effect = None
    delivery.return_value = DeliveryAcceptance.ACCEPTED
    runtime.reconcile(rig.service)
    assert delivery.call_args.args[0] == f"{failed.ref.run_id}-2"
    assert keeper.starts == 1


@pytest.mark.parametrize("lose_reply", [False, True], ids=["native-unknown", "lost-reply"])
def test_uncertain_delivery_keeps_exact_claim_and_blocks_retry(
    scenario: DispatchScenario,
    ready_target: tuple[AttemptRef, OfflineKeeper, ConnState, str],
    lose_reply: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = scenario.service
    runtime = service.runtime
    rig = service.rig
    ref, keeper, conn, token = ready_target
    delivery = Mock(return_value=DeliveryAcceptance.UNKNOWN)
    if lose_reply:
        delivery.side_effect = [
            KeeperError("fixture lost reply"),
            KeeperUnavailable("fixture cannot connect"),
            KeeperUnavailable("fixture cannot connect"),
        ]
    monkeypatch.setattr(keeper, "deliver", delivery)
    runtime.reconcile(rig.service)
    reopened = ManagedRuntime(runtime._deps)
    reopened.reconcile(rig.service)
    reopened.attest(ref, token, conn.conn_id)
    keeper.state = replace(keeper.state, probe=ProbeState.SUCCEEDED)
    reopened.reconcile(rig.service)
    for _ in range(4):
        rig.clock.advance(5)
        reopened.reconcile(rig.service)
    rig.clock.advance(120)
    reopened.reconcile(rig.service)

    (run,) = reopened.schedules.records.list_runs(SCHEDULE)
    assert run.state is RunState.STARTING
    assert delivery.call_count == (3 if lose_reply else 1)
    assert {call.args[0] for call in delivery.call_args_list} == {f"{run.ref.run_id}-1"}
    runs = operator(scenario, "schedule_runs", schedule_id=SCHEDULE)["runs"]
    assert isinstance(runs, list)
    (card,) = runs
    assert card["delivery"] == "unknown"
    with pytest.raises(RelayError, match="requires a recorded start or task failure"):
        operator(scenario, "schedule_retry", run_id=run.ref.run_id, generation=1)
    assignment = rig.call(
        conn, "ext_call", token=token, tool="board_list", args={"assignment": True}
    )
    assert assignment["id"] == card["ticket_id"]
    if lose_reply:
        rig.call(
            rig.hello(client="cli"),
            "ext_human",
            ext="board",
            action="reassign",
            args={"id": assignment["id"], "agent": scenario.alternate.worker_id},
            operator_credential=OPERATOR,
        )
        reopened.reconcile(rig.service)
        assert reopened.schedules.records.list_runs(SCHEDULE) == (run,)
        # The operator can resolve the uncertain run by closing its exact ticket.
        rig.call(
            rig.hello(client="cli"),
            "ext_human",
            ext="board",
            action="cancel",
            args={"id": assignment["id"]},
            operator_credential=OPERATOR,
        )
        reopened.reconcile(rig.service)
        failed = reopened.schedules.records.get_run(run.ref.run_id)
        assert failed is not None
        assert failed.state is RunState.START_FAILED
    else:
        rig.call(conn, "ext_call", token=token, tool="board_claim", args={"id": assignment["id"]})
        claimed = reopened.schedules.records.get_run(run.ref.run_id)
        assert claimed is not None
        assert claimed.state is RunState.RUNNING
    assert keeper.starts == 1


def test_legacy_terminal_delivery_receipt_survives_migration_and_settles(
    scenario: DispatchScenario,
    ready_target: tuple[AttemptRef, OfflineKeeper, ConnState, str],
) -> None:
    service = scenario.service
    _, keeper, _, _ = ready_target
    with service.records.connect() as db:
        db.execute("ALTER TABLE managed_schedule_deliveries DROP COLUMN tries")
        db.execute(
            """INSERT INTO managed_schedule_deliveries
               SELECT run_id,generation,'unsupported',NULL FROM managed_schedule_tickets"""
        )
    reopened = ManagedRuntime(service.runtime._deps)
    reopened.reconcile(service.rig.service)
    (failed,) = reopened.schedules.records.list_runs(SCHEDULE)
    assert failed.state is RunState.START_FAILED
    assert keeper.deliveries == []


def test_delivery_reservation_survives_a_crash_on_the_last_try(
    scenario: DispatchScenario,
    ready_target: tuple[AttemptRef, OfflineKeeper, ConnState, str],
) -> None:
    service = scenario.service
    _, keeper, _, _ = ready_target
    with service.records.connect() as db:
        db.execute(
            """INSERT INTO managed_schedule_deliveries
               SELECT run_id,generation,NULL,?,3 FROM managed_schedule_tickets""",
            (service.rig.clock.now(),),
        )
    reopened = ManagedRuntime(service.runtime._deps)
    reopened.reconcile(service.rig.service)
    (run,) = reopened.schedules.records.list_runs(SCHEDULE)
    assert run.state is RunState.STARTING
    assert keeper.deliveries == []
    runs = operator(scenario, "schedule_runs", schedule_id=SCHEDULE)["runs"]
    assert isinstance(runs, list)
    (card,) = runs
    assert card["delivery"] == "unknown"


@pytest.mark.parametrize("before_send", [True, False], ids=["connect", "sendall"])
def test_only_pre_wire_keeper_failure_proves_no_send(
    ready_target: tuple[AttemptRef, OfflineKeeper, ConnState, str],
    before_send: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, keeper, _, _ = ready_target
    socket = Mock()
    socket_context = Mock()
    socket_context.__enter__ = Mock(return_value=socket)
    socket_context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("mz_relay.managed.keeper_client.socket.socket", lambda *_: socket_context)
    monkeypatch.setattr("mz_relay.managed.keeper_client.socket_address", lambda _: "fixture")
    monkeypatch.setattr(
        "mz_relay.managed.keeper_client.peer_identity", lambda _: (getpid(), getuid())
    )
    if before_send:
        socket.connect.side_effect = OSError("fixture cannot connect")
    else:
        socket.sendall.side_effect = OSError("fixture interrupted the send")
    with pytest.raises(KeeperError) as error:
        KeeperClient.deliver(keeper, "fixture-id", "Fixture message", source="user")
    assert isinstance(error.value, KeeperUnavailable) is before_send


def test_delivery_budget_ends_when_previously_ready_keeper_stays_unreachable(
    scenario: DispatchScenario,
    ready_target: tuple[AttemptRef, OfflineKeeper, ConnState, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = scenario.service
    rig = service.rig
    _, keeper, _, _ = ready_target
    delivery = Mock(side_effect=KeeperUnavailable("fixture cannot connect"))
    monkeypatch.setattr(keeper, "deliver", delivery)
    service.runtime.reconcile(rig.service)
    monkeypatch.setattr(keeper, "snapshot", Mock(side_effect=OSError("fixture Keeper disappeared")))
    service.runtime.supervisor.reconcile("team")
    for _ in range(3):
        rig.clock.advance(5)
        service.runtime.reconcile(rig.service)
    (failed,) = service.runtime.schedules.records.list_runs(SCHEDULE)
    assert failed.state is RunState.START_FAILED
    assert failed.detail == "The assigned Keeper could not be reached for scheduled delivery."
    delivery.assert_called_once()


def test_paused_schedule_does_not_backfill_after_definitive_delivery_failure(
    scenario: DispatchScenario,
    ready_target: tuple[AttemptRef, OfflineKeeper, ConnState, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = scenario.service
    runtime = service.runtime
    rig = service.rig
    _, keeper, _, _ = ready_target
    delivery = Mock(return_value=DeliveryAcceptance.UNSUPPORTED)
    monkeypatch.setattr(keeper, "deliver", delivery)
    runtime.reconcile(rig.service)
    (failed,) = runtime.schedules.records.list_runs(SCHEDULE)
    assert failed.state is RunState.START_FAILED

    operator(scenario, "schedule_pause", schedule_id=SCHEDULE)
    rig.clock.advance(180)
    runtime.reconcile(rig.service)
    operator(scenario, "schedule_resume", schedule_id=SCHEDULE)
    delivery.return_value = DeliveryAcceptance.ACCEPTED
    runtime.reconcile(rig.service)
    assert runtime.schedules.records.list_runs(SCHEDULE) == (failed,)
    rig.clock.advance(60)
    runtime.reconcile(rig.service)
    later, previous = runtime.schedules.records.list_runs(SCHEDULE)
    assert previous == failed
    assert later.ref.run_id != failed.ref.run_id
    assert later.ref.generation == 1
    assert later.due_slot == rig.clock.now()
    assert delivery.call_args.args[0] == f"{later.ref.run_id}-1"


@pytest.mark.parametrize(
    ("probe", "elapsed", "receipt", "terminal_reason"),
    [
        (ProbeState.SUCCEEDED, 31, False, "registration_timeout"),
        (ProbeState.FAILED, 0, False, "probe_failed"),
        (ProbeState.UNSUPPORTED, 0, False, "probe_unsupported"),
        (ProbeState.SUCCEEDED, 0, False, None),
        (ProbeState.TIMED_OUT, 31, False, None),
        (ProbeState.SUCCEEDED, 31, True, None),
    ],
    ids=[
        "registration",
        "failed-probe",
        "unsupported-probe",
        "awaiting-registration",
        "retrying-probe",
        "unknown-delivery",
    ],
)
def test_first_delivery_settles_only_definitive_readiness_failures(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    monkeypatch: pytest.MonkeyPatch,
    probe: ProbeState,
    elapsed: int,
    receipt: bool,
    terminal_reason: str | None,
) -> None:
    runtime, rig = scenario.service.runtime, scenario.service.rig
    worker = scenario.target.worker_id
    fake = OfflineRuntime(managed_files)
    monkeypatch.setattr(runtime, "_deps", replace(runtime._deps, keeper_factory=fake.keeper))
    monkeypatch.setattr(
        runtime.supervisor, "deps", replace(runtime.supervisor.deps, monotonic=rig.clock.now)
    )
    with scenario.service.records.connect() as db:
        db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (worker,))
    configure(scenario)
    rig.clock.advance(60)
    runtime.reconcile(rig.service)
    runtime.reconcile(rig.service)
    ref, keeper = next(item for item in fake.keepers.items() if item[0].worker_id == worker)
    (initial,) = runtime.schedules.records.list_runs(SCHEDULE)
    if receipt:
        with scenario.service.records.connect() as db:
            db.execute(
                "INSERT INTO managed_schedule_deliveries(run_id,generation,acceptance,tries) "
                "VALUES (?,1,'unknown',1)",
                (initial.ref.run_id,),
            )
    keeper.state = replace(keeper.state, probe=probe)
    if elapsed:
        rig.clock.advance(elapsed)
    runtime.supervisor.reconcile("team")
    team = scenario.service.records.project("team")
    assert team is not None
    attempt = runtime.attempts.exact("team", team.revision, ref)
    assert attempt.attempt.process_state is ProcessState.RUNNING
    if terminal_reason is not None:
        assert attempt.reason == terminal_reason
    runtime.reconcile(rig.service)
    (run,) = runtime.schedules.records.list_runs(SCHEDULE)
    assert run.ref == initial.ref
    assert run.state is (RunState.STARTING if terminal_reason is None else RunState.START_FAILED)
    with scenario.service.records.connect() as db:
        assert db.execute("SELECT count(*) FROM managed_schedule_deliveries").fetchone()[0] == int(
            receipt
        )
        ticket_state = db.execute(
            "SELECT t.state FROM tasks t JOIN managed_schedule_tickets l ON t.id=l.ticket_id "
            "WHERE l.run_id=? AND l.generation=1",
            (run.ref.run_id,),
        ).fetchone()[0]
    assert ticket_state == ("open" if terminal_reason is None else "cancelled")
    assert keeper.deliveries == []
    assert keeper.starts == 1
    assert (
        runtime.attempts.exact("team", team.revision, ref).attempt.process_state
        is ProcessState.RUNNING
    )
    if terminal_reason is not None:
        assert run.detail is not None
        assert terminal_reason in run.detail
        if terminal_reason == "registration_timeout":
            rig.clock.advance(60)
            runtime.reconcile(rig.service)
            later, previous = runtime.schedules.records.list_runs(SCHEDULE)
            assert previous == run
            assert later.ref.run_id != run.ref.run_id
        else:
            retry = operator(scenario, "schedule_retry", run_id=run.ref.run_id, generation=1)
            assert retry["ref"] == {"run_id": run.ref.run_id, "generation": 2}


@pytest.fixture
def terminal_before_first_delivery(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[AttemptRef, OfflineKeeper]:
    runtime, rig = scenario.service.runtime, scenario.service.rig
    fake = OfflineRuntime(managed_files)
    monkeypatch.setattr(runtime, "_deps", replace(runtime._deps, keeper_factory=fake.keeper))
    monkeypatch.setattr(
        runtime.supervisor, "deps", replace(runtime.supervisor.deps, monotonic=rig.clock.now)
    )
    worker = scenario.target.worker_id
    with scenario.service.records.connect() as db:
        db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (worker,))
    configure(scenario)
    rig.clock.advance(60)
    runtime.reconcile(rig.service)
    runtime.reconcile(rig.service)
    ref, keeper = next(item for item in fake.keepers.items() if item[0].worker_id == worker)
    rig.clock.advance(31)
    runtime.supervisor.reconcile("team")
    project = scenario.service.records.project("team")
    assert project is not None
    attempt = runtime.attempts.exact("team", project.revision, ref)
    assert attempt.reason == "registration_timeout"
    assert attempt.attempt.process_state is ProcessState.RUNNING
    assert keeper.deliveries == []
    return ref, keeper


@pytest.mark.parametrize("mode", ["fresh-epoch", "reopened", "reopened-fresh-epoch"])
def test_stale_readiness_cannot_settle_before_current_probe(
    scenario: DispatchScenario,
    terminal_before_first_delivery: tuple[AttemptRef, OfflineKeeper],
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, rig = scenario.service.runtime, scenario.service.rig
    ref, keeper = terminal_before_first_delivery
    (initial,) = runtime.schedules.records.list_runs(SCHEDULE)
    if mode != "fresh-epoch":
        runtime = ManagedRuntime(runtime._deps)
        rig.service = RelayService(
            replace(
                rig.service._deps,
                runtime=runtime,
                managed=runtime.identity,
                managed_control=runtime.control,
            )
        )
        monkeypatch.setattr(
            runtime.supervisor, "deps", replace(runtime.supervisor.deps, monotonic=rig.clock.now)
        )

    def register_ready() -> None:
        conn = rig.hello()
        launch = keeper.read_launch(keeper.directory)
        token = rig.register(
            conn,
            ref.worker_id,
            cwd=str(launch.workspace.path),
            managed_attempt=ref.attempt_id,
            managed_credential=keeper.read_auth(keeper.directory).credential,
        )["token"]
        rig.call(conn, "peers", token=token)
        rig.call(conn, "mcp_ready", token=token)

    if mode != "reopened":
        register_ready()
    runtime.reconcile(rig.service)
    (waiting,) = runtime.schedules.records.list_runs(SCHEDULE)
    assert waiting.ref == initial.ref
    assert waiting.state is RunState.STARTING
    assert keeper.deliveries == []

    keeper.state = replace(keeper.state, probe=ProbeState.SUCCEEDED)
    register_ready()
    runtime.reconcile(rig.service)
    runtime.reconcile(rig.service)
    ((_, delivery_id, _),) = keeper.deliveries
    assert delivery_id == f"{initial.ref.run_id}-1"
    assert keeper.starts == 1


@pytest.mark.parametrize("claimed", [False, True], ids=["before-pickup", "after-pickup"])
def test_same_worker_reassignment_retires_run_without_changing_replacement(
    scenario: DispatchScenario,
    terminal_before_first_delivery: tuple[AttemptRef, OfflineKeeper],
    claimed: bool,
) -> None:
    runtime, rig = scenario.service.runtime, scenario.service.rig
    ref, keeper = terminal_before_first_delivery
    (initial,) = runtime.schedules.records.list_runs(SCHEDULE)
    with scenario.service.records.connect() as db:
        ticket = db.execute("SELECT ticket_id FROM managed_schedule_tickets").fetchone()[0]
    conn = rig.hello()
    launch = keeper.read_launch(keeper.directory)
    token = rig.register(
        conn,
        ref.worker_id,
        cwd=str(launch.workspace.path),
        managed_attempt=ref.attempt_id,
        managed_credential=keeper.read_auth(keeper.directory).credential,
    )["token"]
    if claimed:
        rig.call(conn, "ext_call", token=token, tool="board_claim", args={"id": ticket})
    operator_conn = rig.hello(client="cli")
    rig.call(
        operator_conn,
        "ext_human",
        ext="board",
        action="reassign",
        args={"id": ticket, "agent": ref.worker_id},
        operator_credential=OPERATOR,
    )
    if claimed:
        rig.call(conn, "ext_call", token=token, tool="board_claim", args={"id": ticket})
        rig.call(
            conn,
            "ext_call",
            token=token,
            tool="board_update",
            args={"id": ticket, "state": "review", "note": "Replacement work."},
        )
    with scenario.service.records.connect() as db:
        before = db.execute(
            "SELECT state, designated_worker, version FROM tasks WHERE id=?", (ticket,)
        ).fetchone()
    assert before["state"] == ("review" if claimed else "open")
    assert before["designated_worker"] == ref.worker_id

    runtime.reconcile(rig.service)
    assert keeper.deliveries == []
    failed = runtime.schedules.records.get_run(initial.ref.run_id)
    assert failed is not None
    assert failed.state is (RunState.FAILED if claimed else RunState.START_FAILED)
    with scenario.service.records.connect() as db:
        after = db.execute(
            "SELECT state, designated_worker, version FROM tasks WHERE id=?", (ticket,)
        ).fetchone()
    assert tuple(after) == tuple(before)
    if claimed:
        rig.call(
            operator_conn,
            "ext_human",
            ext="board",
            action="approve",
            args={"id": ticket},
            operator_credential=OPERATOR,
        )
    else:
        claim = rig.call(conn, "ext_call", token=token, tool="board_claim", args={"id": ticket})
        assert claim["id"] == ticket
    assert runtime.schedules.records.get_run(initial.ref.run_id) == failed
