"""Operator schedules delivered through the normal managed Board workflow."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from functools import partial
from io import BytesIO
from unittest.mock import Mock

import pytest
from mz_relay.client import RelayClient
from mz_relay.errors import RelayError
from mz_relay.managed.compose import ManagedRuntime
from mz_relay.managed.contracts import ProcessState
from mz_relay.managed.driver import ProbeState
from mz_relay.managed.schedules import RunState
from mz_relay.relayd import DaemonConfig, RelayDaemon, _managed_ui
from mz_relay.ui_server import UiConfig, UiServer, _Handler, bundled_static, new_token
from test_dispatch_decisions import DispatchScenario
from test_dispatch_decisions import scenario as scenario
from test_managed_control import OPERATOR, ManagedFiles
from test_managed_control import managed_files as managed_files
from test_managed_daemon import OfflineRuntime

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


def test_worker_failure_retries_same_run_with_a_new_ticket_and_fences_old_report(
    scenario: DispatchScenario,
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
    rig.call(
        conn,
        "ext_call",
        token=token,
        tool="board_update",
        args={"id": ticket, "state": "open", "note": "Build failed."},
    )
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
            "SELECT l.ticket_id,t.state FROM managed_schedule_tickets l "
            "JOIN tasks t ON t.id=l.ticket_id "
            "ORDER BY generation"
        ).fetchall()
        assert tuple(rows[0]) == (ticket, "cancelled")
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
