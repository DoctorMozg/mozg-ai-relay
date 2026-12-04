"""Durable launch intents and operator restart receipts."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from mz_relay.errors import RelayError
from mz_relay.ext.board_data import transaction
from mz_relay.identity import ManagedIdentity
from mz_relay.managed.attempts import AttemptRecords, StartResult
from mz_relay.managed.contracts import ControlAction, JobState, ProcessState
from mz_relay.managed.records import MutationScope
from relay_rig import ServiceRig
from test_managed_identity import SCOPE, WORKER, add_worker, launch
from test_managed_identity import managed_rig as managed_rig


def test_concurrent_start_replays_persisted_jobs(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    _, identity = managed_rig
    add_worker(identity, "first")
    attempts = AttemptRecords(identity.records)
    gate = Barrier(2)

    def start() -> tuple[str, ...]:
        gate.wait(timeout=5)
        return attempts.start(
            "first", 0, operation_id="start-first", scope=SCOPE, owner="relay"
        ).jobs

    with ThreadPoolExecutor(2) as pool:
        left, right = pool.submit(start), pool.submit(start)
        jobs = left.result(timeout=5)
        assert right.result(timeout=5) == jobs
    current = AttemptRecords(identity.records).status("first")
    assert tuple(item.job_id for item in current) == jobs
    assert current[0].job is JobState.PENDING
    assert current[0].attempt.process_state is ProcessState.STARTING
    for revision, operation in ((0, "start-other"), (1, "start-first")):
        with pytest.raises(RelayError, match=r"conflict|different|already"):
            attempts.start("first", revision, operation_id=operation, scope=SCOPE, owner="relay")
    with pytest.raises(RelayError, match="not authorized"):
        attempts.start(
            "first",
            0,
            operation_id="start-first",
            scope=MutationScope("alice", lambda _: False),
            owner="relay",
        )


def test_restart_requires_exact_unconsumed_approval(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    from mz_relay.managed.attempts import RestartApproval

    _, identity = managed_rig
    worker = add_worker(identity, "first")
    ref = launch(identity, worker, identity.records.board_db.parent)
    records = AttemptRecords(identity.records)
    approval = RestartApproval("approved-1", "first", ref, 0)
    with pytest.raises(RelayError, match="confirmed"):
        records.restart(approval, owner="new-relay", now=100)
    with identity.records.connect() as db, transaction(db):
        db.execute(
            "UPDATE managed_attempts SET process_state='lost' WHERE attempt_id=?", (ref.attempt_id,)
        )
    with pytest.raises(RelayError, match="revision"):
        records.restart(RestartApproval("approved-1", "first", ref, 1), owner="new-relay", now=100)
    fresh = records.restart(approval, owner="new-relay", now=100)
    current = records.status("first")[0]
    assert current.job_id == fresh
    assert current.attempt.ref != ref
    with pytest.raises(RelayError, match="consumed"):
        records.restart(approval, owner="new-relay", now=100)


def test_exact_start_checks_revision_project_and_only_the_selected_profile(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    _, identity = managed_rig
    worker = add_worker(identity, "first")
    foreign = add_worker(identity, "other")
    identity.records.save_team(
        "first",
        (WORKER, replace(WORKER, slot_key="second", profile_id="other-profile")),
        expected_revision=0,
        scope=SCOPE,
        operation_id="add-second",
    )
    sibling = next(
        row.worker_id for row in identity.records.team("first") if row.worker_id != worker
    )
    attempts = AttemptRecords(identity.records)
    scope = MutationScope(
        SCOPE.principal,
        lambda selection: (
            selection.action is ControlAction.START
            and selection.project == "first"
            and selection.repo_alias == "repo"
            and selection.profile_ids == frozenset({WORKER.profile_id})
        ),
    )

    def start(target: str, revision: int) -> StartResult:
        return attempts.start_worker(
            "first",
            revision,
            worker_id=target,
            operation_id="start-exact",
            scope=scope,
            owner="relay",
        )

    with pytest.raises(RelayError, match="revision"):
        start(worker, 0)
    with pytest.raises(RelayError, match="worker"):
        start(foreign, 1)
    with pytest.raises(RelayError, match="not authorized"):
        start(sibling, 1)
    assert attempts.status("first") == ()
    result = start(worker, 1)
    assert result.created
    (row,) = attempts.status("first")
    assert (row.attempt.ref.worker_id, row.job_id, row.owner) == (worker, result.jobs[0], "relay")
    assert attempts.status("other") == ()
    with pytest.raises(RelayError, match="different input"):
        start(sibling, 1)
    with pytest.raises(RelayError, match="different input"):
        attempts.start("first", 1, operation_id="start-exact", scope=scope, owner="relay")
    denied = MutationScope(scope.principal, lambda _: False)
    with pytest.raises(RelayError, match="not authorized"):
        attempts.start_worker(
            "first", 1, worker_id=worker, operation_id="start-exact", scope=denied, owner="relay"
        )
    assert attempts.status("first") == (row,)


@pytest.mark.parametrize("same_operation", [True, False])
def test_concurrent_exact_starts_create_one_intent(
    managed_rig: tuple[ServiceRig, ManagedIdentity], same_operation: bool
) -> None:
    _, identity = managed_rig
    worker = add_worker(identity, "first")
    attempts = AttemptRecords(identity.records)
    gate = Barrier(2)

    def start(operation_id: str) -> StartResult | RelayError:
        gate.wait(timeout=5)
        try:
            return attempts.start_worker(
                "first", 0, worker_id=worker, operation_id=operation_id, scope=SCOPE, owner="relay"
            )
        except RelayError as exc:
            return exc

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(start, "start-exact")
        second = pool.submit(start, "start-exact" if same_operation else "start-other")
        results = (first.result(timeout=5), second.result(timeout=5))
    (created,) = tuple(
        result for result in results if isinstance(result, StartResult) and result.created
    )
    (current,) = attempts.status("first")
    assert (current.job_id,) == created.jobs
    if same_operation:
        assert StartResult(created.jobs, False) in results
    else:
        (denied,) = tuple(result for result in results if isinstance(result, RelayError))
        assert denied.code == "conflict"
    with identity.records.connect() as db:
        assert db.execute("SELECT count(*) FROM managed_launch_jobs").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("process", "job"),
    [
        (ProcessState.STARTING, JobState.PENDING),
        (ProcessState.RUNNING, JobState.SUCCEEDED),
        (ProcessState.RUNNING, JobState.RELEASED),
        (ProcessState.EXITED, JobState.FAILED),
        (ProcessState.EXITED, JobState.STOPPED),
        (ProcessState.LOST, JobState.FAILED),
    ],
)
def test_exact_start_refuses_ineligible_current_attempts(
    managed_rig: tuple[ServiceRig, ManagedIdentity], process: ProcessState, job: JobState
) -> None:
    _, identity = managed_rig
    worker = add_worker(identity, "first")
    attempts = AttemptRecords(identity.records)
    attempts.start("first", 0, operation_id="start-team", scope=SCOPE, owner="relay")
    (pending,) = attempts.status("first")
    if process is not ProcessState.STARTING:
        assert attempts.transition(
            pending,
            replace(pending, attempt=replace(pending.attempt, process_state=process), job=job),
            now=0,
        )
    before = attempts.status("first")
    with pytest.raises(RelayError, match="not eligible"):
        attempts.start_worker(
            "first", 0, worker_id=worker, operation_id="start-exact", scope=SCOPE, owner="relay"
        )
    assert attempts.status("first") == before


def test_exact_start_refuses_archived_project(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    _, identity = managed_rig
    worker = add_worker(identity, "first")
    attempts = AttemptRecords(identity.records)
    with identity.records.connect() as db:
        db.execute("UPDATE projects SET archived=1 WHERE name='first'")
    with pytest.raises(RelayError, match="archived"):
        attempts.start_worker(
            "first", 0, worker_id=worker, operation_id="start-exact", scope=SCOPE, owner="relay"
        )
    assert attempts.status("first") == ()


@pytest.mark.parametrize("retained_claim", [True, False], ids=["still-holds-work", "only-history"])
def test_exact_start_requires_idle_release_or_no_attempt_history(
    managed_rig: tuple[ServiceRig, ManagedIdentity], retained_claim: bool
) -> None:
    _, identity = managed_rig
    worker = add_worker(identity, "first")
    attempts = AttemptRecords(identity.records)
    attempts.start("first", 0, operation_id="start-team", scope=SCOPE, owner="relay")
    (pending,) = attempts.status("first")
    assert attempts.transition(
        pending,
        replace(
            pending,
            attempt=replace(pending.attempt, process_state=ProcessState.EXITED),
            job=JobState.RELEASED,
        ),
        now=0,
    )
    ref = pending.attempt.ref
    with identity.records.connect() as db:
        if retained_claim:
            db.execute(
                "INSERT INTO tasks(id,project,n,title,body,acceptance,state,creator,assignee,"
                "attempt_id,lease_until,created_at,updated_at) "
                "VALUES ('first-1','first',1,'Held work','','','in_progress','alice',?,?,60,0,0)",
                (worker, ref.attempt_id),
            )
        else:
            db.execute("UPDATE managed_attempts SET is_current=0 WHERE worker_id=?", (worker,))
    before = attempts.status("first")
    with pytest.raises(RelayError, match="not eligible"):
        attempts.start_worker(
            "first", 0, worker_id=worker, operation_id="start-exact", scope=SCOPE, owner="relay"
        )
    assert attempts.status("first") == before
    with identity.records.connect() as db:
        assert db.execute("SELECT count(*) FROM managed_launch_jobs").fetchone()[0] == 1
        if retained_claim:
            task = db.execute("SELECT assignee, attempt_id, state FROM tasks").fetchone()
            assert tuple(task) == (worker, ref.attempt_id, "in_progress")


def test_attempt_status_pages_by_worker(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    _, identity = managed_rig
    add_worker(identity, "first")
    team = tuple(replace(WORKER, slot_key=f"worker-{n}") for n in range(3))
    identity.records.save_team(
        "first", team, expected_revision=0, scope=SCOPE, operation_id="save-team"
    )
    records = AttemptRecords(identity.records)
    records.start("first", 1, operation_id="start-first", scope=SCOPE, owner="relay")

    page = records.status("first", limit=2)
    assert len(page) == 2
    rest = records.status("first", after=page[-1].attempt.ref.worker_id, limit=2)
    workers = [row.attempt.ref.worker_id for row in (*page, *rest)]
    assert workers == sorted(worker.worker_id for worker in identity.records.team("first"))
    with pytest.raises(RelayError, match="limit"):
        records.status("first", limit=0)
