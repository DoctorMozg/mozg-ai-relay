"""Managed dispatch approvals through the workflow and operator APIs."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from os import getpid

import pytest
from mz_relay import __version__
from mz_relay.envelope import Status
from mz_relay.errors import RelayError
from mz_relay.ext.board import Board
from mz_relay.ext.board_data import transaction
from mz_relay.ext.notes import Notes
from mz_relay.managed.attempts import LaunchStage
from mz_relay.managed.compose import ManagedDeps, ManagedRuntime
from mz_relay.managed.contracts import AttemptRef, JobState, ProcessState
from mz_relay.managed.records import ManagedRecords
from mz_relay.managed.team_data import current_attempt
from mz_relay.roster import Harness
from mz_relay.service import ConnState, ProjectDispatch, RelayService, ServiceDeps
from mz_relay.store import StatusChange
from relay_rig import PROC_WAIT_S, ServiceRig, wait_until
from test_daemon_managed_ui import home_for, launch_ui
from test_daemon_managed_ui import operator_tty as operator_tty
from test_managed_control import (
    OPERATOR,
    ORCHESTRATOR,
    TICKET,
    ManagedFiles,
    call,
    catalog,
    create,
    post,
    team,
    worker_specs,
)
from test_managed_control import managed_files as managed_files
from test_managed_daemon import OfflineRuntime, boot_team, logical_dispatches
from test_managed_daemon import runtime as runtime

PROJECT = "team"
OPERATION = "dispatch-ticket"
ATTEMPT_PROOF = "fixture-attempt-proof"


@dataclass(frozen=True)
class DispatchService:
    rig: ServiceRig
    runtime: ManagedRuntime
    alice: ConnState
    token: str

    @property
    def records(self) -> ManagedRecords:
        return self.runtime.records

    @property
    def event_head(self) -> int:
        return self.rig.store.events_after(None, 1).last_seq

    def control(self, action: str, **args: object) -> dict[str, object]:
        return self.rig.call(
            self.alice,
            "managed_control",
            action=action,
            args=args,
            token=self.token,
            orchestrator_credential=ORCHESTRATOR,
        )

    def request(self, ticket: str, **changes: object) -> dict[str, object]:
        args = {
            "ticket": ticket,
            "operation_id": OPERATION,
            "kind": "approval",
            "question": "Dispatch this ticket?",
            "context": "The worker is ready.",
            **changes,
        }
        return self.rig.call(
            self.alice,
            "decision_request",
            token=self.token,
            orchestrator_credential=ORCHESTRATOR,
            **args,
        )

    def answer(self, decision_id: object, status: str) -> dict[str, object]:
        return self.rig.call(
            self.rig.hello(client="cli"),
            "managed_human",
            action="decision_answer",
            args={"id": decision_id, "status": status},
            operator_credential=OPERATOR,
        )

    def post(self) -> str:
        ticket = self.rig.call(
            self.alice,
            "ext_call",
            token=self.token,
            tool="board_post",
            args={"project": PROJECT, **TICKET},
        )["id"]
        assert isinstance(ticket, str)
        return ticket


@contextmanager
def dispatch_service(files: ManagedFiles) -> Iterator[DispatchService]:
    with ServiceRig(files.paths.config_dir, extensions=(Board(), Notes())) as rig:
        runtime = ManagedRuntime(
            ManagedDeps(rig.paths, rig.store, rig.roster, rig.extensions, rig.clock)
        )
        rig.service = RelayService(
            ServiceDeps(
                rig.store,
                rig.roster,
                rig.clock,
                {Harness.OPENCODE: rig.adapter},
                rig.paths,
                rig.changed,
                __version__,
                rig.extensions,
                managed=runtime.identity,
                managed_control=runtime.control,
                runtime=runtime,
            )
        )
        alice, token = rig.connect("alice")
        yield DispatchService(rig, runtime, alice, token)


def start_fixture_attempt(service: DispatchService, worker_id: str) -> AttemptRef:
    attempt = AttemptRef.fresh(worker_id)
    with service.records.connect() as db, transaction(db):
        db.execute(
            "UPDATE managed_attempts SET is_current=0, process_state='exited' WHERE worker_id=?",
            (worker_id,),
        )
        db.execute(
            "INSERT INTO managed_attempts(attempt_id, worker_id, revision, process_state)"
            " VALUES (?, ?, 1, 'running')",
            (attempt.attempt_id, worker_id),
        )
    service.runtime.identity.set_credential(attempt, ATTEMPT_PROOF, zone="personal")
    return attempt


@dataclass(frozen=True)
class DispatchScenario:
    service: DispatchService
    target: AttemptRef
    alternate: AttemptRef
    ticket: str
    alternate_ticket: str

    def arguments(self, **changes: object) -> dict[str, object]:
        return {
            "project": PROJECT,
            "ticket_id": self.ticket,
            "worker_id": self.target.worker_id,
            "operation_id": OPERATION,
            **changes,
        }

    def binding(self) -> dict[str, object]:
        return {"worker_id": self.target.worker_id, "attempt_id": self.target.attempt_id}


@pytest.fixture
def scenario(managed_files: ManagedFiles) -> Iterator[DispatchScenario]:
    files = managed_files
    files.edit_config("[orchestrators.alice]", "[orchestrators.alice]\nhuman_decisions = true")
    with dispatch_service(files) as service:
        service.control(
            "create",
            slug=PROJECT,
            title="Dispatch fixture",
            repo_alias="local",
            zone="personal",
            operation_id="create-dispatch-team",
        )
        service.control(
            "team_save",
            project=PROJECT,
            expected_revision=0,
            operation_id="save-dispatch-team",
            workers=worker_specs((Harness.OPENCODE, Harness.PI)),
        )
        workers = service.records.team(PROJECT)
        target, alternate = [start_fixture_attempt(service, row.worker_id) for row in workers]
        first, second = service.post(), service.post()
        files.edit_config(
            "human_decisions = true", "human_decisions = true\ndispatch_approval = true"
        )
        yield DispatchScenario(service, target, alternate, first, second)


@dataclass(frozen=True)
class DispatchEffects:
    tickets: tuple[tuple[str, int, str | None], ...]
    outbox_count: int
    mutation_count: int


def effects(records: ManagedRecords) -> DispatchEffects:
    with records.connect() as db:
        tickets = tuple(
            (str(row["id"]), int(row["version"]), row["designated_worker"])
            for row in db.execute("SELECT id, version, designated_worker FROM tasks ORDER BY id")
        )
        outbox_count = int(db.execute("SELECT count(*) FROM managed_dispatch_outbox").fetchone()[0])
        mutation_count = int(
            db.execute(
                "SELECT count(*) FROM managed_mutations WHERE action = 'dispatch'"
            ).fetchone()[0]
        )
    return DispatchEffects(tickets, outbox_count, mutation_count)


def set_dispatch_zone_rule(service: DispatchService, action: str) -> None:
    raw = service.rig.roster_path.read_text()
    section = "[policy.zone_routes.personal]"
    service.rig.write_roster(raw.replace(section, f'{section}\npersonal = "{action}"', 1))


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("action", ["deny", "hold"])
def test_dispatch_zone_gate_precedes_designation(
    scenario: DispatchScenario, managed_files: ManagedFiles, active: bool, action: str
) -> None:
    service = scenario.service
    managed_files.edit_config("dispatch_approval = true", "dispatch_approval = false")
    set_dispatch_zone_rule(service, action)
    binding = scenario.binding()
    if not active:
        binding.pop("attempt_id")
        worker = scenario.target.worker_id
        with service.records.connect() as db:
            db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (worker,))

    before, head = effects(service.records), service.event_head
    with pytest.raises(RelayError) as refused:
        service.control("dispatch", **scenario.arguments())
    assert refused.value.code == "not_allowed"
    assert effects(service.records) == before
    assert service.event_head == head

    decision = service.request(scenario.ticket, dispatch=binding)
    service.answer(decision["id"], "approved")
    args = scenario.arguments(decision_id=decision["id"])
    if action == "deny":
        with pytest.raises(RelayError) as forbidden:
            service.control("dispatch", **args)
        assert forbidden.value.code == "not_allowed"
        assert effects(service.records) == before
    else:
        submitted = service.control("dispatch", **args)
        assert submitted["state"] == "pending"
        assert (submitted["attempt_id"] is not None) == active
        assert effects(service.records).mutation_count == before.mutation_count + 1
        if active:
            with service.runtime.project_lock:
                assert service.runtime.control.drain(service.rig.service.dispatch_to_worker)
            message_id = submitted["message_id"]
            assert isinstance(message_id, str)
            message = service.rig.store.get("alice", message_id)
            assert message is not None
            assert message.zone_approved
            assert message.status is Status.QUEUED
        else:
            assert service.runtime.control.board_wakes.drain()
            assert service.control("dispatch", **args)["state"] == "admitted"


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("action", ["deny", "hold"])
def test_pending_dispatch_rechecks_zone_policy(
    scenario: DispatchScenario, managed_files: ManagedFiles, active: bool, action: str
) -> None:
    service = scenario.service
    managed_files.edit_config("dispatch_approval = true", "dispatch_approval = false")
    if not active:
        worker = scenario.target.worker_id
        with service.records.connect() as db:
            db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (worker,))
    service.control("dispatch", **scenario.arguments())
    set_dispatch_zone_rule(service, action)

    def unexpected_send(request: ProjectDispatch) -> dict[str, object]:
        pytest.fail(f"dispatch reached delivery after zone policy changed: {request.message_id}")

    with service.runtime.project_lock:
        if active:
            assert service.runtime.control.drain(unexpected_send)
        else:
            assert service.runtime.control.board_wakes.drain()
    with service.records.connect() as db:
        assert db.execute("SELECT count(*) FROM managed_launch_jobs").fetchone()[0] == 0
        task = db.execute("SELECT designated_worker FROM tasks WHERE id=?", (scenario.ticket,))
        assert task.fetchone()[0] is None


@pytest.mark.parametrize("delivered", [True, False])
def test_claim_admission_rechecks_zone_until_dispatch_is_delivered(
    scenario: DispatchScenario, managed_files: ManagedFiles, delivered: bool
) -> None:
    service = scenario.service
    managed_files.edit_config("dispatch_approval = true", "dispatch_approval = false")
    submitted = service.control("dispatch", **scenario.arguments())
    message_id = submitted["message_id"]
    assert isinstance(message_id, str)
    with service.runtime.project_lock:
        assert service.runtime.control.drain(service.rig.service.dispatch_to_worker)
    with service.records.connect() as db:
        row = db.execute("SELECT * FROM managed_dispatch_outbox").fetchone()
    assert service.runtime.control.dispatch_is_admitted(row)

    if delivered:
        assert service.rig.store.update(
            "alice",
            message_id,
            StatusChange(Status.DELIVERED, via="inbox"),
            service.rig.clock.now(),
            expected=Status.QUEUED,
        )
    set_dispatch_zone_rule(service, "deny")
    assert service.runtime.control.dispatch_is_admitted(row) == delivered


@pytest.mark.parametrize("decision_status", ["missing", "pending", "denied", "unbound"])
def test_dispatch_gate_leaves_no_effect_without_bound_approval(
    scenario: DispatchScenario, decision_status: str
) -> None:
    service = scenario.service
    if decision_status in {"pending", "denied"}:
        row = service.request(scenario.ticket, dispatch=scenario.binding())
        if decision_status == "denied":
            service.answer(row["id"], "denied")
    elif decision_status == "unbound":
        row = service.request(scenario.ticket)
        service.answer(row["id"], "approved")

    before, head = effects(service.records), service.event_head
    with pytest.raises(RelayError) as refused:
        service.control("dispatch", **scenario.arguments())
    assert refused.value.code == "not_allowed"
    assert effects(service.records) == before
    assert service.event_head == head


@pytest.mark.parametrize("mismatch", ["worker", "ticket", "attempt", "decision", "operation"])
def test_dispatch_gate_rejects_mismatched_approval(
    scenario: DispatchScenario, mismatch: str
) -> None:
    service = scenario.service
    row = service.request(scenario.ticket, dispatch=scenario.binding())
    service.answer(row["id"], "approved")
    args = scenario.arguments()
    if mismatch == "worker":
        args["worker_id"] = scenario.alternate.worker_id
    elif mismatch == "ticket":
        args["ticket_id"] = scenario.alternate_ticket
    elif mismatch == "attempt":
        start_fixture_attempt(service, scenario.target.worker_id)
    elif mismatch == "operation":
        args.update(operation_id="different-dispatch", decision_id=row["id"])
    else:
        other = service.request(
            scenario.ticket, operation_id="different-dispatch", dispatch=scenario.binding()
        )
        service.answer(other["id"], "approved")
        args["decision_id"] = other["id"]

    before, head = effects(service.records), service.event_head
    with pytest.raises(RelayError) as refused:
        service.control("dispatch", **args)
    assert refused.value.code == "not_allowed"
    assert effects(service.records) == before
    assert service.event_head == head


def test_offline_assignment_reserves_exact_ticket_then_admits_once(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = scenario.service
    service.rig.call(
        service.rig.hello(client="cli"),
        "ext_human",
        ext="board",
        action="reprioritize",
        args={"id": scenario.alternate_ticket, "priority": 50},
        operator_credential=OPERATOR,
    )
    fake = OfflineRuntime(managed_files)
    monkeypatch.setattr(
        service.runtime, "_deps", replace(service.runtime._deps, keeper_factory=fake.keeper)
    )
    worker = scenario.target.worker_id
    with service.records.connect() as db:
        db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (worker,))
    before = effects(service.records)
    with pytest.raises(RelayError, match="matching approved decision"):
        service.control("dispatch", **scenario.arguments())
    assert effects(service.records) == before
    decision = service.request(scenario.ticket, dispatch={"worker_id": worker})
    service.answer(decision["id"], "approved")

    reservation = service.control("dispatch", **scenario.arguments())
    assert reservation["state"] == "pending"
    assert reservation["attempt_id"] is None
    assert service.control("dispatch", **scenario.arguments()) == reservation
    service.runtime.reconcile(service.rig.service)
    service.runtime.reconcile(service.rig.service)
    admitted = service.control("dispatch", **scenario.arguments())
    assert admitted["state"] == "admitted"
    assert admitted["reservation_id"] == reservation["reservation_id"]
    with service.records.connect() as db:
        assert db.execute("SELECT count(*) FROM managed_launch_jobs").fetchone()[0] == 1
        task = db.execute(
            "SELECT state, designated_worker FROM tasks WHERE id=?", (scenario.ticket,)
        ).fetchone()
        assert tuple(task) == ("open", worker)
    assert effects(service.records).outbox_count == before.outbox_count
    ref, keeper = next(item for item in fake.keepers.items() if item[0].worker_id == worker)
    assert ref.worker_id == worker
    assert sum(item.starts for item in fake.keepers.values()) == 1
    launch = keeper.read_launch(keeper.directory)
    assert launch.initial_prompt == ""
    conn = service.rig.hello()
    token = service.rig.register(
        conn,
        worker,
        managed_attempt=ref.attempt_id,
        managed_credential=keeper.read_auth(keeper.directory).credential,
        cwd=str(launch.workspace.path),
    )["token"]
    listing = service.rig.call(
        conn, "ext_call", token=token, tool="board_list", args={"assignment": True}
    )
    assigned = listing["id"]
    assert assigned == scenario.ticket
    assert scenario.alternate_ticket not in str(listing["text"])
    with pytest.raises(RelayError, match="requires a managed attempt"):
        service.rig.call(
            service.alice,
            "ext_call",
            token=service.token,
            tool="board_list",
            args={"assignment": True},
        )
    alternate = scenario.alternate
    with service.records.connect() as db:
        db.execute(
            "UPDATE managed_attempts SET workspace_path=? WHERE attempt_id=?",
            (str(service.rig.home), alternate.attempt_id),
        )
    other_conn = service.rig.hello()
    other_token = service.rig.register(
        other_conn,
        alternate.worker_id,
        harness="pi",
        managed_attempt=alternate.attempt_id,
        managed_credential=ATTEMPT_PROOF,
    )["token"]
    assert (
        service.rig.call(
            other_conn, "ext_call", token=other_token, tool="board_list", args={"assignment": True}
        )["id"]
        is None
    )
    claimed = service.rig.call(
        conn, "ext_call", token=token, tool="board_claim", args={"project": PROJECT}
    )
    assert claimed["id"] == assigned
    with service.records.connect() as db:
        decoy = db.execute(
            "SELECT state, assignee FROM tasks WHERE id=?", (scenario.alternate_ticket,)
        ).fetchone()
        assert tuple(decoy) == ("open", None)
    assert (
        service.rig.call(
            conn, "ext_call", token=token, tool="board_list", args={"assignment": True}
        )["id"]
        is None
    )
    service.rig.call(
        conn,
        "ext_call",
        token=token,
        tool="board_update",
        args={"id": assigned, "state": "review", "note": "Work completed."},
    )
    service.rig.call(
        service.rig.hello(client="cli"),
        "ext_human",
        ext="board",
        action="approve",
        args={"id": assigned},
        operator_credential=OPERATOR,
    )
    with service.records.connect() as db:
        task = db.execute("SELECT state, attempt_id FROM tasks WHERE id=?", (assigned,)).fetchone()
        assert tuple(task) == ("done", None)
    assert service.control("dispatch", **scenario.arguments())["state"] == "claimed"
    service.runtime.reconcile(service.rig.service)
    assert service.control("dispatch", **scenario.arguments())["state"] == "claimed"
    assert keeper.starts == 1


@pytest.mark.parametrize(
    "mode",
    [
        "pending",
        "admitted",
        "legacy-pending",
        "legacy-failed",
        "legacy-operator",
        "legacy-archived",
    ],
)
def test_reprioritized_reservation_releases_its_own_designation(
    scenario: DispatchScenario,
    mode: str,
) -> None:
    service = scenario.service
    with service.records.connect() as db:
        db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (scenario.target.worker_id,))
    decision = service.request(scenario.ticket, dispatch={"worker_id": scenario.target.worker_id})
    service.answer(decision["id"], "approved")
    reservation = service.control("dispatch", **scenario.arguments())
    runtime = service.runtime
    if mode == "admitted":
        assert runtime.control.board_wakes.drain()
    service.rig.call(
        service.rig.hello(client="cli"),
        "ext_human",
        ext="board",
        action="reprioritize",
        args={"id": scenario.ticket, "priority": 50},
        operator_credential=OPERATOR,
    )
    failed = mode in {"legacy-failed", "legacy-operator", "legacy-archived"}
    if mode.startswith("legacy-"):
        with service.records.connect() as db, transaction(db):
            if failed:
                db.execute("DELETE FROM managed_board_wake_owners")
                db.execute(
                    "UPDATE managed_board_wakes SET state='failed', "
                    "reason='board_start_ticket_changed'"
                )
            else:
                db.execute("DROP TRIGGER managed_board_wake_replaced")
                db.execute("DROP TABLE managed_board_wake_owners")
        if mode in {"legacy-operator", "legacy-archived"}:
            if mode == "legacy-archived":
                service.rig.call(
                    service.rig.hello(client="cli"),
                    "ext_human",
                    ext="board",
                    action="archive_project",
                    args={"name": PROJECT},
                    operator_credential=OPERATOR,
                )
            result = service.rig.call(
                service.rig.hello(client="cli"),
                "ext_human",
                ext="board",
                action="repair_managed_reservation",
                operator_credential=OPERATOR,
                args={"id": scenario.ticket, "reservation_id": reservation["reservation_id"]},
            )
            assert result["cleared"] is (mode != "legacy-archived")
            assert result["retryable"] is (mode != "legacy-archived")
            if mode == "legacy-archived":
                assert "archived" in str(result["text"])
        else:
            runtime = ManagedRuntime(service.runtime._deps)
    assert runtime.control.board_wakes.drain() is not failed
    if mode != "legacy-archived":
        assert service.control("dispatch", **scenario.arguments())["state"] == "failed"
    with service.records.connect() as db:
        row = db.execute(
            "SELECT state, designated_worker, priority FROM tasks WHERE id=?", (scenario.ticket,)
        ).fetchone()
        assert tuple(row) == ("open", None, 50)


@pytest.mark.parametrize(
    ("same_worker", "audited"),
    [(False, True), (True, True), (True, False)],
    ids=["different-worker", "same-worker", "unexplained-version"],
)
def test_old_reservation_never_clears_replacement_designation(
    scenario: DispatchScenario,
    same_worker: bool,
    audited: bool,
) -> None:
    service = scenario.service
    target = scenario.target.worker_id
    with service.records.connect() as db:
        db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (target,))
    decision = service.request(scenario.ticket, dispatch={"worker_id": target})
    service.answer(decision["id"], "approved")
    reservation = service.control("dispatch", **scenario.arguments())
    assert service.runtime.control.board_wakes.drain()
    replacement = target if same_worker else scenario.alternate.worker_id
    if audited:
        service.rig.call(
            service.rig.hello(client="cli"),
            "ext_human",
            ext="board",
            action="reassign",
            args={"id": scenario.ticket, "agent": replacement},
            operator_credential=OPERATOR,
        )
    else:
        with service.records.connect() as db:
            db.execute(
                "UPDATE tasks SET designated_worker=?, version=version+1 WHERE id=?",
                (replacement, scenario.ticket),
            )
    with service.records.connect() as db:
        assert (
            db.execute(
                "SELECT 1 FROM managed_board_wake_owners WHERE ticket_id=?", (scenario.ticket,)
            ).fetchone()
            is None
        )
    reopened = ManagedRuntime(service.runtime._deps)
    assert reopened.control.board_wakes.drain()
    assert service.control("dispatch", **scenario.arguments())["state"] == "failed"
    operator = service.rig.hello(client="cli")
    repair = {
        "ext": "board",
        "action": "repair_managed_reservation",
        "args": {"id": scenario.ticket, "reservation_id": reservation["reservation_id"]},
    }
    with pytest.raises(RelayError) as denied:
        service.rig.call(operator, "ext_human", **repair)
    assert denied.value.code == "bad_token"
    with pytest.raises(RelayError, match="managed reservation"):
        service.rig.call(
            operator,
            "ext_human",
            ext="board",
            action="repair_managed_reservation",
            operator_credential=OPERATOR,
            args={"id": scenario.alternate_ticket, "reservation_id": reservation["reservation_id"]},
        )
    result = service.rig.call(operator, "ext_human", **repair, operator_credential=OPERATOR)
    assert result["cleared"] is False
    assert result["retryable"] is False
    assert result["designated_worker"] == replacement
    with service.records.connect() as db:
        row = db.execute(
            "SELECT state, designated_worker FROM tasks WHERE id=?", (scenario.ticket,)
        ).fetchone()
        assert tuple(row) == ("open", replacement)


@pytest.mark.parametrize("change", ["blocked", "revision", "claim", "approval", "authority"])
def test_pending_offline_assignment_rechecks_current_facts(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    change: str,
) -> None:
    service = scenario.service
    worker = scenario.target.worker_id
    with service.records.connect() as db:
        db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (worker,))
    managed_files.edit_config("dispatch_approval = true", "dispatch_approval = false")
    service.control("dispatch", **scenario.arguments())
    with service.records.connect() as db:
        if change == "blocked":
            db.execute(
                "INSERT INTO task_deps(task, depends_on) VALUES (?,?)",
                (scenario.ticket, scenario.alternate_ticket),
            )
        elif change == "revision":
            db.execute(
                "UPDATE managed_projects SET revision=revision+1 WHERE project=?", (PROJECT,)
            )
        elif change == "claim":
            db.execute(
                "UPDATE managed_workers SET limits=json_set(limits,'$.actions',json('[]')) "
                "WHERE project=? AND worker_id=?",
                (PROJECT, worker),
            )
    if change == "approval":
        managed_files.edit_config("dispatch_approval = false", "dispatch_approval = true")
    elif change == "authority":
        managed_files.edit_config('"start", ', "")
    assert service.runtime.control.board_wakes.drain()
    with service.records.connect() as db:
        assert db.execute("SELECT count(*) FROM managed_launch_jobs").fetchone()[0] == 0
        wake = db.execute("SELECT state, reason FROM managed_board_wakes").fetchone()
        assert wake["state"] == "failed"
        assert wake["reason"].startswith("board_start_")
        assert (
            db.execute(
                "SELECT designated_worker FROM tasks WHERE id=?", (scenario.ticket,)
            ).fetchone()[0]
            is None
        )


@pytest.mark.parametrize(
    ("job", "process"),
    [
        (JobState.RELEASED, ProcessState.EXITED),
        (JobState.STOPPED, ProcessState.EXITED),
        (JobState.FAILED, ProcessState.EXITED),
        (JobState.FAILED, ProcessState.LOST),
    ],
)
def test_offline_dispatch_requires_slot_approval_and_confirmed_idle_release(
    scenario: DispatchScenario,
    job: JobState,
    process: ProcessState,
) -> None:
    service = scenario.service
    ref = scenario.target
    with service.records.connect() as db:
        db.execute(
            "UPDATE managed_attempts SET process_state=? WHERE attempt_id=?",
            (process, ref.attempt_id),
        )
        db.execute(
            "INSERT INTO managed_launch_jobs(attempt_id, job_id, owner, stage, job) "
            "VALUES (?, 'previous-job', 'previous-daemon', 'handed_off', ?)",
            (ref.attempt_id, job),
        )
    old_approval = service.request(scenario.ticket, dispatch=scenario.binding())
    service.answer(old_approval["id"], "approved")
    before = effects(service.records)
    with pytest.raises(RelayError, match="matching approved decision"):
        service.control("dispatch", **scenario.arguments())
    assert effects(service.records) == before

    operation = "slot-approved"
    decision = service.request(
        scenario.ticket,
        operation_id=operation,
        dispatch={"worker_id": ref.worker_id},
    )
    service.answer(decision["id"], "approved")
    args = scenario.arguments(operation_id=operation)
    if job is JobState.RELEASED:
        assert service.control("dispatch", **args)["state"] == "pending"
        reopened = ManagedRuntime(service.runtime._deps)
        assert reopened.control.board_wakes.drain()
        assert not service.runtime.control.board_wakes.drain()
        assert service.control("dispatch", **args)["attempt_id"] != ref.attempt_id
    else:
        with pytest.raises(RelayError, match="not eligible for a Board start"):
            service.control("dispatch", **args)
        assert effects(service.records) == before
        assert not service.runtime.control.board_wakes.drain()


def test_admitted_board_start_rechecks_authority_at_keeper_handoff(
    scenario: DispatchScenario,
    managed_files: ManagedFiles,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = scenario.service
    fake = OfflineRuntime(managed_files)
    monkeypatch.setattr(
        service.runtime, "_deps", replace(service.runtime._deps, keeper_factory=fake.keeper)
    )
    worker = scenario.target.worker_id
    with service.records.connect() as db:
        db.execute("DELETE FROM managed_attempts WHERE worker_id=?", (worker,))
    managed_files.edit_config("dispatch_approval = true", "dispatch_approval = false")
    service.control("dispatch", **scenario.arguments())
    assert service.runtime.control.board_wakes.drain()
    queued = next(row for row in service.runtime.attempts.status(PROJECT) if row.job_id)
    managed_files.edit_config('"start", ', "")
    service.runtime.reconcile(service.rig.service)
    attempted = service.runtime.attempts.exact(PROJECT, queued.attempt.revision, queued.attempt.ref)
    assert attempted.job is JobState.FAILED
    assert attempted.stage is LaunchStage.PREPARING
    assert fake.keepers[queued.attempt.ref].starts == 0
    service.runtime.reconcile(service.rig.service)
    assert service.control("dispatch", **scenario.arguments())["state"] == "failed"
    with service.records.connect() as db:
        task = db.execute(
            "SELECT state, designated_worker FROM tasks WHERE id=?", (scenario.ticket,)
        ).fetchone()
        assert tuple(task) == ("open", None)


def test_board_assignment_starts_and_claims_over_the_daemon_socket(
    runtime: OfflineRuntime,
    relay_env: dict[str, str],
) -> None:
    files = runtime.files
    records = ManagedRecords(files.paths.state_dir / "ext" / "board.db")
    with runtime.daemon():
        with files.mcp(files.orchestrator(relay_env)) as planner:
            catalog(planner)
            create(planner)
            team(planner)
        (worker,) = records.team(PROJECT)
        ticket = post(files)
        decoy = post(files)
        with files.client() as operator:
            operator.call(
                "ext_human",
                {
                    "ext": "board",
                    "action": "reprioritize",
                    "operator_credential": OPERATOR,
                    "args": {"id": decoy, "priority": 50},
                },
            )
        with files.mcp(files.orchestrator(relay_env)) as planner:
            assert "project_dispatch" in catalog(planner)
            args = dict(
                project=PROJECT,
                ticket_id=ticket,
                worker_id=worker.worker_id,
                operation_id=OPERATION,
            )
            reservation = call(planner, "project_dispatch", **args)
            assert reservation["state"] == "pending"

            def running() -> bool:
                with records.connect() as db:
                    active = current_attempt(db, worker.worker_id)
                    return active is not None and active.process_state is ProcessState.RUNNING

            assert wait_until(running, PROC_WAIT_S)
            ((ref, keeper),) = runtime.keepers.items()
            retry = call(planner, "project_dispatch", **args)
            assert retry["reservation_id"] == reservation["reservation_id"]
            assert retry["attempt_id"] == ref.attempt_id
        launch = keeper.read_launch(keeper.directory)
        assert launch.initial_prompt == ""
        with files.client("mcp") as client:
            register = client.call(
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
            listing = client.call(
                "ext_call",
                {
                    "token": register["token"],
                    "tool": "board_list",
                    "args": {"assignment": True},
                },
            )
            assert listing["id"] == ticket
            assert decoy not in str(listing["text"])
            client.call(
                "ext_call",
                {
                    "token": register["token"],
                    "tool": "board_claim",
                    "args": {"id": listing["id"]},
                },
            )
        with records.connect() as db:
            row = db.execute("SELECT state, assignee FROM tasks WHERE id=?", (decoy,)).fetchone()
            assert tuple(row) == ("open", None)
        assert keeper.starts == 1
        assert logical_dispatches(files) == []


def test_approval_cannot_be_used_by_another_authorized_requester(
    scenario: DispatchScenario, managed_files: ManagedFiles
) -> None:
    service = scenario.service
    row = service.request(scenario.ticket, dispatch=scenario.binding())
    service.answer(row["id"], "approved")
    proof = "fixture-bob-orchestrator-proof"
    proof_file = managed_files.paths.config_dir / "bob.key"
    proof_file.write_text(proof)
    proof_file.chmod(0o600)
    with managed_files.config.open("a") as config:
        config.write(
            """
[orchestrators.bob]
capability = "bob.key"
projects = ["team"]
repositories = ["local"]
profiles = ["opencode", "pi"]
actions = ["dispatch"]
dispatch_approval = true
human_decisions = true
"""
        )
    bob, bob_token = service.rig.connect("bob")
    credentials = {"token": bob_token, "orchestrator_credential": proof}
    tools = service.rig.call(bob, "managed_discover", **credentials)
    assert "project_dispatch" in {tool["name"] for tool in tools["tools"]}
    before, head = effects(service.records), service.event_head
    for args in (scenario.arguments(), scenario.arguments(decision_id=row["id"])):
        with pytest.raises(RelayError) as refused:
            service.rig.call(bob, "managed_control", action="dispatch", args=args, **credentials)
        assert refused.value.code == "not_allowed"
        assert effects(service.records) == before
        assert service.event_head == head

    own = service.rig.call(
        bob,
        "decision_request",
        ticket=scenario.ticket,
        operation_id=OPERATION,
        kind="approval",
        question="Dispatch this ticket?",
        context="The worker is ready.",
        dispatch=scenario.binding(),
        **credentials,
    )
    service.answer(own["id"], "approved")
    sent = service.rig.call(
        bob, "managed_control", action="dispatch", args=scenario.arguments(), **credentials
    )
    assert sent["worker_id"] == scenario.target.worker_id


def test_approved_dispatch_replays_after_restart_and_current_authority_is_required(
    scenario: DispatchScenario, managed_files: ManagedFiles
) -> None:
    service = scenario.service
    row = service.request(scenario.ticket, dispatch=scenario.binding())
    approved = service.answer(row["id"], "approved")
    assert approved["operator"] == "user"
    args = scenario.arguments(decision_id=row["id"])
    submitted = service.control("dispatch", **args)
    assert submitted["worker_id"] == scenario.target.worker_id
    assert submitted["attempt_id"] == scenario.target.attempt_id
    assert submitted["ticket_id"] == scenario.ticket
    committed = effects(service.records)
    assert committed.outbox_count == committed.mutation_count == 1

    with dispatch_service(managed_files) as restarted:
        assert restarted.control("dispatch", **scenario.arguments()) == submitted
        assert restarted.control("dispatch", **args) == submitted
        start_fixture_attempt(restarted, scenario.target.worker_id)
        assert restarted.control("dispatch", **args) == submitted
        assert effects(restarted.records) == committed
        managed_files.edit_config(', "dispatch"', "")
        head = restarted.event_head
        with pytest.raises(RelayError) as revoked:
            restarted.control("dispatch", **args)
        assert revoked.value.code == "not_allowed"
        assert effects(restarted.records) == committed
        assert restarted.event_head == head


def test_slot_approval_without_attempt_allows_new_current_attempt(
    scenario: DispatchScenario,
) -> None:
    service = scenario.service
    row = service.request(scenario.ticket, dispatch={"worker_id": scenario.target.worker_id})
    service.answer(row["id"], "approved")
    newer = start_fixture_attempt(service, scenario.target.worker_id)
    submitted = service.control("dispatch", **scenario.arguments())
    assert submitted["attempt_id"] == newer.attempt_id
    assert effects(service.records).outbox_count == 1
    with service.runtime.project_lock:
        assert service.runtime.control.drain(service.rig.service.dispatch_to_worker)
        assert not service.runtime.control.drain(service.rig.service.dispatch_to_worker)
    message_id = submitted["message_id"]
    assert isinstance(message_id, str)
    message = service.rig.store.get("alice", message_id)
    assert message is not None
    assert message.envelope.to == scenario.target.worker_id
    assert message.envelope.body == f"Ticket: {scenario.ticket}"
    assert service.control("dispatch", **scenario.arguments())["message_id"] == message_id


def test_drain_rechecks_gate_before_sending_an_ungated_dispatch(
    scenario: DispatchScenario, managed_files: ManagedFiles
) -> None:
    service = scenario.service
    managed_files.edit_config("\ndispatch_approval = true", "")
    submitted = service.control("dispatch", **scenario.arguments())
    assert submitted["state"] == "pending"
    managed_files.edit_config(
        "human_decisions = true", "human_decisions = true\ndispatch_approval = true"
    )

    def unexpected_send(request: ProjectDispatch) -> dict[str, object]:
        pytest.fail(f"ungated dispatch reached delivery: {request.message_id}")

    with service.runtime.project_lock:
        assert service.runtime.control.drain(unexpected_send)
    with service.records.connect() as db:
        row = db.execute(
            "SELECT state, reason FROM managed_dispatch_outbox WHERE message_id=?",
            (submitted["message_id"],),
        ).fetchone()
        assert row["state"] == "terminal"
        assert row["reason"] == "dispatch_approval_required"
        assert (
            db.execute(
                "SELECT designated_worker FROM tasks WHERE id=?", (scenario.ticket,)
            ).fetchone()[0]
            is None
        )


def test_signed_in_browser_approval_allows_exactly_one_dispatch(
    runtime: OfflineRuntime, operator_tty: int, relay_env: dict[str, str]
) -> None:
    files = runtime.files
    home = home_for(files, relay_env)
    files.edit_config(
        "[orchestrators.alice]",
        "[orchestrators.alice]\nhuman_decisions = true\ndispatch_approval = true",
    )
    records = ManagedRecords(files.paths.state_dir / "ext" / "board.db")
    with runtime.daemon():
        boot_team(runtime, relay_env, (Harness.OPENCODE,))
        (attempt,) = runtime.keepers
        ticket = post(files)
        args = {
            "project": PROJECT,
            "ticket_id": ticket,
            "worker_id": attempt.worker_id,
            "operation_id": OPERATION,
        }
        with (
            launch_ui(home, operator_tty, standalone=True, shared_daemon=True) as ui,
            files.mcp(files.orchestrator(relay_env)) as mcp,
        ):
            assert {"decision_request", "project_dispatch"} <= catalog(mcp)
            pending = call(
                mcp,
                "decision_request",
                kind="approval",
                ticket=ticket,
                operation_id=OPERATION,
                question="Dispatch this ticket?",
                context="The offline keeper is ready.",
                dispatch={"worker_id": attempt.worker_id, "attempt_id": attempt.attempt_id},
            )
            assert mcp.tool_result("project_dispatch", **args)["isError"]
            assert effects(records).outbox_count == 0
            approve = {"id": pending["id"], "status": "approved"}
            action = "/api/managed/decision_answer"
            ui.browser.expect(401, action, approve)
            ui.sign_in()
            assert ui.browser.ok("/api/managed/decision_list", {})["decisions"] == [pending]
            ui.browser.expect(403, action, approve, headers={"Origin": "http://other.example"})
            answer = ui.browser.ok(action, approve)
            assert (answer["status"], answer["operator"]) == ("approved", "user")
            sent = call(mcp, "project_dispatch", **args, decision_id=pending["id"])
            message_id = sent["message_id"]
            assert isinstance(message_id, str)
            expected = [(message_id, attempt.worker_id, "request", f"Ticket: {ticket}")]
            assert wait_until(lambda: logical_dispatches(files) == expected, PROC_WAIT_S)
            assert call(mcp, "project_dispatch", **args)["message_id"] == message_id
            snapshot = effects(records)
            assert snapshot.outbox_count == snapshot.mutation_count == 1
            assert logical_dispatches(files) == expected
        assert ui.process.poll() is not None
        with files.client() as relay:
            assert relay.call("status", {})["pid"] == getpid()
