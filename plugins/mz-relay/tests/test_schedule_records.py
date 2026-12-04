"""Durable schedule and run transitions through independent Board connections."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from threading import Barrier

import pytest
from mz_relay.errors import RelayError
from mz_relay.managed.records import ManagedRecords, MutationScope
from mz_relay.managed.schedules import RunState, ScheduleRecords, ScheduleRun, ScheduleSpec
from relay_rig import FakeClock
from test_managed_records import PROJECT, WORKER
from test_managed_records import authority as authority
from test_managed_records import board_db as board_db
from test_managed_records import records as records
from test_managed_records import scope as scope

INTERVAL = 60


@dataclass(frozen=True)
class ScheduleFixture:
    database: ManagedRecords
    clock: FakeClock
    schedules: ScheduleRecords
    spec: ScheduleSpec


@pytest.fixture
def schedule(records: ManagedRecords, scope: MutationScope) -> ScheduleFixture:
    records.create_project(PROJECT, workers=(WORKER,), scope=scope, operation_id="create-1")
    (worker,) = records.team(PROJECT.slug)
    clock = FakeClock()
    schedules = ScheduleRecords(records, clock)
    spec = ScheduleSpec(
        "periodic-build", PROJECT.slug, worker.worker_id, INTERVAL, "Refresh the build."
    )
    schedules.create(spec)
    return ScheduleFixture(records, clock, schedules, spec)


@pytest.mark.parametrize("state", [RunState.PENDING, RunState.STARTING, RunState.RUNNING])
def test_first_due_slot_and_restart_recovers_active_run(
    schedule: ScheduleFixture, state: RunState
) -> None:
    started = schedule.clock.now()
    schedule.clock.advance(INTERVAL - 1)
    assert schedule.schedules.scan_due() == ()

    restarted = ScheduleRecords(
        ManagedRecords(schedule.database.board_db), FakeClock(started + INTERVAL)
    )
    (run,) = restarted.scan_due()
    assert run.due_slot == int(started + INTERVAL)
    assert run.state is RunState.PENDING
    assert run.schedule_id == schedule.spec.schedule_id
    assert (run.project, run.worker_id, run.intent) == (
        schedule.spec.project,
        schedule.spec.worker_id,
        schedule.spec.intent,
    )
    assert restarted.get_run(run.ref.run_id) == run
    assert restarted.list_runs(schedule.spec.schedule_id) == (run,)
    assert restarted.scan_due() == ()
    if state is not RunState.PENDING:
        assert restarted.advance(run.ref, RunState.STARTING) is not None
    if state is RunState.RUNNING:
        assert restarted.advance(run.ref, state) is not None
    active = restarted.get_run(run.ref.run_id)
    assert active is not None
    assert active.state is state
    recovered = ScheduleRecords(
        ManagedRecords(schedule.database.board_db), FakeClock(started + 4 * INTERVAL)
    )
    assert recovered.active_runs(limit=1) == (active,)
    assert recovered.scan_due() == ()
    assert recovered.list_runs(schedule.spec.schedule_id) == (active,)


def test_concurrent_scans_reserve_one_run_for_the_due_slot(schedule: ScheduleFixture) -> None:
    schedule.clock.advance(INTERVAL)
    barrier = Barrier(2)

    def scan() -> tuple[ScheduleRun, ...]:
        independent = ScheduleRecords(ManagedRecords(schedule.database.board_db), schedule.clock)
        barrier.wait(timeout=5)
        return independent.scan_due()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = (pool.submit(scan) for _ in range(2))
        (run,) = first.result(timeout=10) + second.result(timeout=10)
    assert schedule.schedules.list_runs(schedule.spec.schedule_id) == (run,)
    assert schedule.schedules.scan_due() == ()


def test_scan_limit_applies_across_independent_schedules(schedule: ScheduleFixture) -> None:
    second = replace(schedule.spec, schedule_id="periodic-check")
    schedule.schedules.create(second)
    schedule.clock.advance(INTERVAL)
    (first_due,) = schedule.schedules.scan_due(limit=1)
    (second_due,) = schedule.schedules.scan_due(limit=1)
    assert {first_due.schedule_id, second_due.schedule_id} == {
        schedule.spec.schedule_id,
        second.schedule_id,
    }
    assert first_due.due_slot == second_due.due_slot
    assert schedule.schedules.scan_due() == ()


def test_active_run_pages_reach_every_reserved_schedule(schedule: ScheduleFixture) -> None:
    schedules = schedule.schedules
    for schedule_id in ("periodic-check", "periodic-review"):
        schedules.create(replace(schedule.spec, schedule_id=schedule_id))
    schedule.clock.advance(INTERVAL)
    expected = sorted(schedules.scan_due(), key=lambda run: run.ref.run_id)
    (first,) = schedules.active_runs(limit=1)
    (second,) = schedules.active_runs(after=first.ref.run_id, limit=1)
    (third,) = schedules.active_runs(after=second.ref.run_id, limit=1)
    assert [first, second, third] == expected
    assert schedules.active_runs(after=third.ref.run_id, limit=1) == ()


def test_downtime_and_overlap_coalesce_to_latest_slot(schedule: ScheduleFixture) -> None:
    start = schedule.clock.now()
    schedule.clock.advance(3 * INTERVAL + 5)
    schedules = ScheduleRecords(ManagedRecords(schedule.database.board_db), schedule.clock)
    (first,) = schedules.scan_due()
    assert first.due_slot == int(start + 3 * INTERVAL)
    assert schedules.advance(first.ref, RunState.STARTING) is not None
    assert schedules.advance(first.ref, RunState.RUNNING) is not None

    schedule.clock.advance(4 * INTERVAL)
    active = schedules.get_run(first.ref.run_id)
    assert active is not None
    assert active.state is RunState.RUNNING
    assert schedules.scan_due() == ()
    assert schedules.list_runs(schedule.spec.schedule_id) == (active,)
    finished = schedules.advance(first.ref, RunState.SUCCEEDED, detail="Build refreshed.")
    assert finished is not None

    (last,) = schedules.scan_due()
    assert last.due_slot == int(start + 7 * INTERVAL)
    assert last.ref.run_id != first.ref.run_id
    assert schedules.scan_due() == ()
    assert schedules.list_runs(schedule.spec.schedule_id, limit=1) == (last,)
    assert schedules.list_runs(schedule.spec.schedule_id) == (last, finished)
    assert schedules.advance(last.ref, RunState.STARTING) is not None
    assert schedules.advance(last.ref, RunState.START_FAILED, detail="No executor.")
    assert schedules.scan_due() == ()


def test_pause_cancels_unstarted_run_and_resume_waits_a_full_interval(
    schedule: ScheduleFixture,
) -> None:
    schedules = schedule.schedules
    schedule_id = schedule.spec.schedule_id
    schedule.clock.advance(INTERVAL)
    (pending,) = schedules.scan_due()
    schedules.set_enabled(schedule_id, False)
    cancelled = schedules.get_run(pending.ref.run_id)
    assert cancelled is not None
    assert cancelled.state is RunState.CANCELLED
    assert schedules.advance(pending.ref, RunState.STARTING) is None

    schedule.clock.advance(4 * INTERVAL + 7)
    restarted = ScheduleRecords(ManagedRecords(schedule.database.board_db), schedule.clock)
    assert restarted.scan_due() == ()
    resumed = schedule.clock.now()
    restarted.set_enabled(schedule_id, True)
    schedule.clock.advance(INTERVAL - 1)
    assert restarted.scan_due() == ()
    schedule.clock.advance(1)
    (new,) = restarted.scan_due()
    assert new.due_slot == int(resumed + INTERVAL)
    assert new.ref.run_id != pending.ref.run_id
    assert restarted.list_runs(schedule_id) == (new, cancelled)


@pytest.mark.parametrize("state", [RunState.STARTING, RunState.RUNNING])
def test_pause_does_not_interrupt_an_admitted_run(
    schedule: ScheduleFixture, state: RunState
) -> None:
    schedules = schedule.schedules
    schedule.clock.advance(INTERVAL)
    (pending,) = schedules.scan_due()
    assert schedules.advance(pending.ref, RunState.STARTING) is not None
    if state is RunState.RUNNING:
        assert schedules.advance(pending.ref, state) is not None
    running = schedules.get_run(pending.ref.run_id)
    assert running is not None
    assert running.state is state
    schedules.set_enabled(schedule.spec.schedule_id, False)
    assert schedules.get_run(pending.ref.run_id) == running
    assert schedules.active_runs() == (running,)
    schedule.clock.advance(INTERVAL)
    assert schedules.scan_due() == ()
    if state is RunState.STARTING:
        assert schedules.advance(pending.ref, RunState.RUNNING) is not None
    assert schedules.advance(pending.ref, RunState.SUCCEEDED, detail="Finished while paused.")
    assert schedules.active_runs() == ()
    assert schedules.scan_due() == ()


@pytest.mark.parametrize("initial_failure", [RunState.START_FAILED, RunState.FAILED])
def test_retry_run_is_idempotent_and_rejects_late_completion(
    schedule: ScheduleFixture, initial_failure: RunState
) -> None:
    schedules = schedule.schedules
    schedule.clock.advance(INTERVAL)
    (pending,) = schedules.scan_due()
    assert schedules.advance(pending.ref, RunState.SUCCEEDED, detail="Too early.") is None
    assert schedules.advance(pending.ref, RunState.STARTING) is not None
    if initial_failure is RunState.FAILED:
        assert schedules.advance(pending.ref, RunState.RUNNING) is not None
    with pytest.raises(RelayError) as incomplete:
        schedules.advance(pending.ref, initial_failure)
    assert incomplete.value.code == "invalid_args"
    explanation = "Keeper start failed." if initial_failure is RunState.START_FAILED else "Exit 2."
    last_start_failure = explanation if initial_failure is RunState.START_FAILED else None
    failed = schedules.advance(pending.ref, initial_failure, detail=explanation)
    assert failed is not None
    assert failed.detail == explanation
    assert schedules.list_runs(schedule.spec.schedule_id) == (failed,)
    assert schedules.scan_due() == ()

    barrier = Barrier(2)

    def retry() -> ScheduleRun:
        independent = ScheduleRecords(ManagedRecords(schedule.database.board_db), schedule.clock)
        barrier.wait(timeout=5)
        return independent.retry_run(pending.ref)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = (pool.submit(retry) for _ in range(2))
        retried = first.result(timeout=10)
        assert second.result(timeout=10) == retried
    assert retried.ref.run_id == pending.ref.run_id
    assert retried.ref.generation == pending.ref.generation + 1
    assert retried.due_slot == pending.due_slot
    assert retried.state is RunState.PENDING
    assert retried.last_start_failure == last_start_failure
    assert schedules.advance(retried.ref, RunState.STARTING) is not None
    assert schedules.advance(pending.ref, RunState.RUNNING) is None
    assert schedules.advance(retried.ref, RunState.RUNNING) is not None
    assert schedules.advance(pending.ref, RunState.SUCCEEDED, detail="Late success.") is None
    final = schedules.advance(retried.ref, RunState.FAILED, detail="Build exited with code 2.")
    assert final is not None
    assert final.detail == "Build exited with code 2."
    assert final.last_start_failure == last_start_failure
    assert schedules.get_run(pending.ref.run_id) == final
    assert schedules.retry_run(pending.ref) == final
    assert schedules.advance(retried.ref, RunState.SUCCEEDED, detail="Duplicate result.") is None


@pytest.mark.parametrize("failure", [RunState.START_FAILED, RunState.FAILED])
@pytest.mark.parametrize("condition", ["paused", "competing"])
def test_retry_run_refuses_paused_or_competing_schedule(
    schedule: ScheduleFixture, condition: str, failure: RunState
) -> None:
    schedules = schedule.schedules
    schedule_id = schedule.spec.schedule_id
    schedule.clock.advance(INTERVAL)
    (run,) = schedules.scan_due()
    assert schedules.advance(run.ref, RunState.STARTING) is not None
    if failure is RunState.FAILED:
        assert schedules.advance(run.ref, RunState.RUNNING) is not None
    assert schedules.advance(run.ref, failure, detail="Known failure.")
    if condition == "paused":
        schedules.set_enabled(schedule_id, False)
        reason = "schedule is paused"
    else:
        schedule.clock.advance(INTERVAL)
        (competing,) = schedules.scan_due()
        assert competing.ref.run_id != run.ref.run_id
        reason = "already has an active run"

    before = schedules.list_runs(schedule_id)
    with pytest.raises(RelayError, match=reason) as refused:
        schedules.retry_run(run.ref)
    assert refused.value.code == "conflict"
    assert schedules.list_runs(schedule_id) == before


@pytest.mark.parametrize(
    "state", [RunState.PENDING, RunState.STARTING, RunState.RUNNING, RunState.SUCCEEDED]
)
def test_retry_run_refuses_active_and_successful_runs(
    schedule: ScheduleFixture, state: RunState
) -> None:
    schedules = schedule.schedules
    schedule_id = schedule.spec.schedule_id
    schedule.clock.advance(INTERVAL)
    (run,) = schedules.scan_due()
    if state is not RunState.PENDING:
        assert schedules.advance(run.ref, RunState.STARTING) is not None
    if state in {RunState.RUNNING, RunState.SUCCEEDED}:
        assert schedules.advance(run.ref, RunState.RUNNING) is not None
    if state is RunState.SUCCEEDED:
        assert schedules.advance(run.ref, state, detail="Build refreshed.")

    before = schedules.list_runs(schedule_id)
    with pytest.raises(RelayError) as refused:
        schedules.retry_run(run.ref)
    assert refused.value.code == "conflict"
    assert schedules.list_runs(schedule_id) == before


def test_schedule_requires_configured_worker_and_retains_original_binding(
    schedule: ScheduleFixture, scope: MutationScope
) -> None:
    database = schedule.database
    other = replace(PROJECT, slug="other")
    database.create_project(other, workers=(WORKER,), scope=scope, operation_id="create-other")
    (foreign,) = database.team(other.slug)
    wrong_project = replace(schedule.spec, schedule_id="foreign-build", worker_id=foreign.worker_id)
    with pytest.raises(RelayError) as outside:
        schedule.schedules.create(wrong_project)
    assert outside.value.code == "not_found"

    database.save_team(
        PROJECT.slug,
        (),
        expected_revision=0,
        scope=scope,
        operation_id="remove-build",
    )
    retired = database.worker(schedule.spec.worker_id)
    assert retired is not None
    assert retired.spec is None
    with pytest.raises(RelayError) as unavailable:
        schedule.schedules.create(replace(schedule.spec, schedule_id="retired-build"))
    assert unavailable.value.code == "not_found"
    schedule.clock.advance(INTERVAL)
    (stale_target,) = schedule.schedules.scan_due()
    assert stale_target.worker_id == schedule.spec.worker_id
    assert stale_target.intent == schedule.spec.intent


def test_schedule_creation_replay_preserves_pause_and_conflicts_on_changed_intent(
    schedule: ScheduleFixture,
) -> None:
    schedules = schedule.schedules
    paused = schedules.set_enabled(schedule.spec.schedule_id, False)
    schedule.clock.advance(INTERVAL)
    assert schedules.create(schedule.spec) == paused
    with pytest.raises(RelayError) as changed:
        schedules.create(replace(schedule.spec, intent="Replace the approved work."))
    assert changed.value.code == "conflict"
    assert schedules.scan_due() == ()


@pytest.mark.parametrize("interval_s", [0, -1, True])
def test_schedule_rejects_invalid_intervals(schedule: ScheduleFixture, interval_s: int) -> None:
    with pytest.raises(ValueError, match="positive"):
        replace(schedule.spec, interval_s=interval_s)
