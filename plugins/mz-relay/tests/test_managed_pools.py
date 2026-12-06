"""Durable worker-pool reservations and their separate managed identities."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from mz_relay.agent_directory import save_agent_permissions
from mz_relay.errors import RelayError
from mz_relay.managed.archive_data import _archive_worker, _worker_wire
from mz_relay.managed.attempts import AttemptRecords
from mz_relay.managed.contracts import (
    AttemptRef,
    ControlAction,
    GrantSet,
    ProcessState,
    WorkerAction,
)
from mz_relay.managed.pool_records import PoolDesired, PoolKey, PoolRecords, PoolSpec
from mz_relay.managed.records import ManagedRecords, MutationScope, migrate_managed
from test_managed_records import PROJECT, WORKER, Authority
from test_managed_records import authority as authority
from test_managed_records import board_db as board_db
from test_managed_records import records as records
from test_managed_records import scope as scope

REVIEWER = replace(WORKER, slot_key="reviewer", role="review", profile_id="secondary")
BUILD = PoolKey(PROJECT.slug, "build")
REVIEW = PoolKey(PROJECT.slug, "review")


@pytest.fixture
def pools(records: ManagedRecords, scope: MutationScope, authority: Authority) -> PoolRecords:
    authority.profiles = frozenset({WORKER.profile_id, REVIEWER.profile_id})
    records.create_project(
        PROJECT, workers=(WORKER, REVIEWER), scope=scope, operation_id="create-pool-team"
    )
    return PoolRecords(records)


@pytest.mark.parametrize(
    ("minimum", "maximum"), [(-1, 2), (1, -1), (3, 2), (True, 2), (0, 65), (0, 2**62), (0, 2**63)]
)
def test_pool_rejects_invalid_capacity_bounds(minimum: int, maximum: int) -> None:
    with pytest.raises(RelayError) as invalid:
        PoolSpec(WORKER.slot_key, minimum, maximum)
    assert invalid.value.code == "invalid_args"


def test_pool_bounds_explicit_allocations(pools: PoolRecords, scope: MutationScope) -> None:
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 0, 64), scope=scope)
    for count in (65, 2**62):
        with pytest.raises(RelayError) as invalid:
            pools.reserve(BUILD, operation_id="reserve-too-many", count=count, scope=scope)
        assert invalid.value.code == "invalid_args"
    assert pools.slots(BUILD) == ()
    reserved = pools.reserve(BUILD, operation_id="reserve-too-many", count=64, scope=scope)
    assert len(set(reserved)) == 64


def test_pool_configuration_compares_revision_and_replays_without_undoing_disable(
    pools: PoolRecords, scope: MutationScope
) -> None:
    enabled = PoolSpec(WORKER.slot_key, 1, 2)
    assert (
        pools.configure(
            BUILD, enabled, scope=scope, expected_revision=0, operation_id="create-settings"
        )
        == 1
    )
    assert (
        pools.configure(
            BUILD,
            replace(enabled, enabled=False),
            scope=scope,
            expected_revision=1,
            operation_id="disable-settings",
        )
        == 2
    )
    with pytest.raises(RelayError, match="settings revision"):
        pools.configure(
            BUILD,
            replace(enabled, maximum=3),
            scope=scope,
            expected_revision=1,
            operation_id="stale-settings",
        )
    assert (
        pools.configure(
            BUILD, enabled, scope=scope, expected_revision=0, operation_id="create-settings"
        )
        == 1
    )
    (current,) = pools.overview(PROJECT.slug, "", 3)
    assert not current.enabled
    assert current.settings_revision == 2
    assert current.maximum == 2


def test_pool_settings_revision_migrates_existing_disabled_pool(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    spec = PoolSpec(WORKER.slot_key, 1, 3, enabled=False)
    pools.configure(BUILD, spec, scope=scope)
    with records.connect() as db:
        db.execute("ALTER TABLE managed_worker_pools DROP COLUMN settings_revision")
        migrate_managed(db)
        migrate_managed(db)
    (pool,) = pools.overview(PROJECT.slug, "", 2)
    assert not pool.enabled
    assert pool.settings_revision == 1
    assert (pool.minimum, pool.maximum) == (1, 3)
    with pytest.raises(RelayError, match="settings revision"):
        pools.configure(BUILD, replace(spec, enabled=True), scope=scope, expected_revision=0)


def test_pool_reservations_use_separate_identities_and_leave_templates_intact(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    original_team = records.team(PROJECT.slug)
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 0, 1), scope=scope)
    pools.configure(REVIEW, PoolSpec(REVIEWER.slot_key, 0, 1), scope=scope)
    (build,) = pools.reserve(BUILD, operation_id="reserve-build", count=1, scope=scope)
    (review,) = pools.reserve(REVIEW, operation_id="reserve-review", count=1, scope=scope)

    assert build != review
    assert {build, review}.isdisjoint({item.worker_id for item in original_team})
    assert records.team(PROJECT.slug) == original_team
    with records.connect() as db:
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT name, role, profile_id FROM managed_worker_pools ORDER BY name"
            )
        ] == [
            (BUILD.name, WORKER.role, WORKER.profile_id),
            (REVIEW.name, REVIEWER.role, REVIEWER.profile_id),
        ]
    for key, worker_id in ((BUILD, build), (REVIEW, review)):
        (slot,) = pools.slots(key)
        assert slot.worker_id == worker_id
        assert slot.ordinal == 1
        assert slot.desired is PoolDesired.ACTIVE
        assert slot.reserved
        worker = records.worker(worker_id)
        assert worker is not None
        assert worker.project == PROJECT.slug
        assert worker.spec is None
        decoded = _archive_worker(_worker_wire(worker))
        assert decoded.worker_id == worker_id
        assert decoded.slot_key == worker.slot_key
        assert decoded.spec is None

    with pytest.raises(RelayError) as collision:
        records.save_team(
            PROJECT.slug,
            (WORKER, REVIEWER, replace(WORKER, slot_key=build)),
            expected_revision=0,
            scope=scope,
            operation_id="repurpose-pool",
        )
    assert collision.value.code == "conflict"
    assert records.team(PROJECT.slug) == original_team


def process_attempt(records: ManagedRecords, worker_id: str, state: ProcessState) -> AttemptRef:
    attempt = AttemptRef.fresh(worker_id)
    with records.connect() as db:
        db.execute(
            "INSERT INTO managed_attempts(attempt_id, worker_id, revision, process_state) "
            "VALUES (?, ?, 0, ?)",
            (attempt.attempt_id, worker_id, state),
        )
    return attempt


def test_concurrent_exact_reservations_never_partially_fill_past_cap(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 0, 3), scope=scope)
    barrier = Barrier(2)

    def reserve(operation: str) -> tuple[str, ...]:
        separate = PoolRecords(ManagedRecords(records.board_db))
        barrier.wait(timeout=5)
        return separate.reserve(BUILD, operation_id=operation, count=2, scope=scope)

    allocations: list[tuple[str, ...]] = []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=2) as threads:
        first = threads.submit(reserve, "reserve-first")
        second = threads.submit(reserve, "reserve-second")
        for result in (first, second):
            try:
                allocations.append(result.result(timeout=10))
            except RelayError as refused:
                errors.append(refused.code)
    assert errors == ["conflict"]
    (allocated,) = allocations
    assert len(set(allocated)) == 2
    assert {slot.worker_id for slot in pools.slots(BUILD) if slot.reserved} == set(allocated)
    (remaining,) = pools.reserve(BUILD, operation_id="reserve-last", count=1, scope=scope)
    assert remaining not in allocated
    assert [slot.ordinal for slot in pools.slots(BUILD) if slot.reserved] == [1, 2, 3]


def test_floor_counts_a_running_reservation_once(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 1, 2), scope=scope)
    (first,) = pools.reserve(BUILD, operation_id="reserve-floor", scope=scope)
    process_attempt(records, first, ProcessState.RUNNING)
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 2, 2), scope=scope)
    (second,) = pools.reserve(BUILD, operation_id="reserve-new-floor", scope=scope)
    assert second != first
    view = {slot.worker_id: slot for slot in pools.slots(BUILD)}
    assert view[first].process_state is ProcessState.RUNNING
    assert view[second].reserved
    assert pools.reserve(BUILD, operation_id="floor-filled", scope=scope) == ()


def test_floor_counts_occupied_ordinals_above_minimum(
    pools: PoolRecords, scope: MutationScope
) -> None:
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 1, 2), scope=scope)
    first, second = pools.reserve(BUILD, operation_id="reserve-both", count=2, scope=scope)
    pools.cancel(BUILD, first, operation_id="reserve-both", scope=scope)
    assert pools.reserve(BUILD, operation_id="floor-satisfied", scope=scope) == ()
    assert {slot.worker_id for slot in pools.slots(BUILD) if slot.reserved} == {second}


def test_downscale_and_disable_preserve_live_attempts_and_board_holders(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 0, 4), scope=scope)
    first, second, running, holder = pools.reserve(
        BUILD, operation_id="reserve-four", count=4, scope=scope
    )
    process_attempt(records, running, ProcessState.RUNNING)
    attempt = process_attempt(records, holder, ProcessState.EXITED)
    with records.connect() as db:
        db.execute(
            "INSERT INTO tasks(id, project, n, title, body, acceptance, state, creator, assignee, "
            "attempt_id, designated_worker, lease_until, created_at, updated_at) "
            "VALUES (?, ?, 1, 'Fixture', 'Body', 'Acceptance', 'in_progress', 'planner', "
            "?, ?, ?, 60, 2, 2)",
            (f"{PROJECT.slug}-1", PROJECT.slug, holder, attempt.attempt_id, holder),
        )

    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 0, 2), scope=scope)
    downscaled = {slot.worker_id: slot for slot in pools.slots(BUILD)}
    assert downscaled[first].desired is PoolDesired.ACTIVE
    assert downscaled[second].desired is PoolDesired.ACTIVE
    assert downscaled[running].desired is PoolDesired.DRAINING
    assert downscaled[holder].desired is PoolDesired.DRAINING

    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 1, 2, enabled=False), scope=scope)
    disabled = {slot.worker_id: slot for slot in pools.slots(BUILD)}
    for worker_id in (first, second):
        assert disabled[worker_id].desired is PoolDesired.STOPPED
        assert not disabled[worker_id].reserved
    assert disabled[running].desired is PoolDesired.DRAINING
    assert disabled[running].process_state is ProcessState.RUNNING
    assert disabled[holder].desired is PoolDesired.DRAINING
    assert disabled[holder].holding
    assert pools.reserve(BUILD, operation_id="paused-floor", scope=scope) == ()
    with pytest.raises(RelayError) as refused:
        pools.reserve(BUILD, operation_id="paused-exact", count=1, scope=scope)
    assert refused.value.code == "conflict"
    with records.connect() as db:
        claim = db.execute(
            "SELECT state, assignee, attempt_id, designated_worker, lease_until FROM tasks"
        ).fetchone()
        assert tuple(claim) == ("in_progress", holder, attempt.attempt_id, holder, 60)


def test_downscale_cancels_unstarted_reservations_when_draining_slots_fill_new_cap(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 0, 4), scope=scope)
    all_workers = pools.reserve(BUILD, operation_id="reserve-four", count=4, scope=scope)
    first, second, third, fourth = all_workers
    process_attempt(records, third, ProcessState.RUNNING)
    process_attempt(records, fourth, ProcessState.STARTING)

    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 2, 2), scope=scope)
    view = {slot.worker_id: slot for slot in pools.slots(BUILD)}
    assert not view[first].reserved
    assert not view[second].reserved
    assert view[third].desired is PoolDesired.DRAINING
    assert view[fourth].desired is PoolDesired.DRAINING
    assert pools.reserve(BUILD, operation_id="reserve-four", count=4, scope=scope) == all_workers
    assert pools.reserve(BUILD, operation_id="floor-filled", scope=scope) == ()
    with pytest.raises(RelayError) as blocked:
        pools.reserve(BUILD, operation_id="draining-cap", count=1, scope=scope)
    assert blocked.value.code == "conflict"


def test_restart_replays_original_reservation_after_cancel_and_reuse(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 0, 1), scope=scope)
    (initial,) = pools.reserve(BUILD, operation_id="reserve-first", count=1, scope=scope)
    restarted = PoolRecords(ManagedRecords(records.board_db))
    assert restarted.reserve(BUILD, operation_id="reserve-first", count=1, scope=scope) == (
        initial,
    )
    with pytest.raises(RelayError) as changed:
        restarted.reserve(BUILD, operation_id="reserve-first", count=2, scope=scope)
    assert changed.value.code == "conflict"

    restarted.cancel(
        BUILD, initial, operation_id="reserve-first", scope=replace(scope, principal="stranger")
    )
    (still_reserved,) = restarted.slots(BUILD)
    assert still_reserved.reserved
    restarted.cancel(BUILD, initial, operation_id="reserve-first", scope=scope)
    (cancelled,) = restarted.slots(BUILD)
    assert not cancelled.reserved
    assert restarted.reserve(BUILD, operation_id="reserve-first", count=1, scope=scope) == (
        initial,
    )
    (reused,) = restarted.reserve(BUILD, operation_id="reserve-fresh", count=1, scope=scope)
    assert reused == initial
    restarted.cancel(BUILD, initial, operation_id="reserve-first", scope=scope)
    (reserved,) = restarted.slots(BUILD)
    assert reserved.reserved


@pytest.mark.parametrize("state", [ProcessState.LOST, ProcessState.EXITED])
def test_floor_uses_a_fresh_slot_without_restarting_terminal_workers(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope, state: ProcessState
) -> None:
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 1, 2), scope=scope)
    (previous,) = pools.reserve(BUILD, operation_id="reserve-original", scope=scope)
    attempt = process_attempt(records, previous, state)
    pools.cancel(BUILD, previous, operation_id="reserve-original", scope=scope)
    (slot,) = pools.slots(BUILD)
    assert slot.process_state is state
    assert not slot.reserved
    (spare,) = pools.reserve(BUILD, operation_id="floor-after-failure", scope=scope)
    assert spare != previous
    original, fresh = pools.slots(BUILD)
    assert original == slot
    assert (fresh.worker_id, fresh.ordinal) == (spare, 2)
    assert pools.reserve(BUILD, operation_id="floor-already-met", scope=scope) == ()
    with records.connect() as db:
        assert (
            db.execute("SELECT attempt_id FROM managed_attempts").fetchone()[0]
            == attempt.attempt_id
        )


def test_floor_skips_a_retained_claim_and_reuses_the_next_eligible_slot(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 1, 3), scope=scope)
    holder, spare = pools.reserve(BUILD, operation_id="reserve-pair", count=2, scope=scope)
    for worker_id in (holder, spare):
        pools.cancel(BUILD, worker_id, operation_id="reserve-pair", scope=scope)
    with records.connect() as db:
        db.execute(
            "INSERT INTO tasks(id, project, n, title, body, acceptance, state, creator, assignee, "
            "designated_worker, lease_until, created_at, updated_at) "
            "VALUES (?, ?, 1, 'Fixture', 'Body', 'Acceptance', 'in_progress', 'planner', "
            "?, ?, 60, 2, 2)",
            (f"{PROJECT.slug}-1", PROJECT.slug, holder, holder),
        )

    assert pools.reserve(BUILD, operation_id="floor-retained-claim", scope=scope) == (spare,)
    held, next_slot = pools.slots(BUILD)
    assert held.holding
    assert not held.reserved
    assert next_slot.reserved
    with records.connect() as db:
        task = db.execute(
            "SELECT state, assignee, designated_worker, lease_until FROM tasks"
        ).fetchone()
        assert tuple(task) == ("in_progress", holder, holder, 60)


def test_floor_bounds_capacity_persisted_before_validation(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 1, 2), scope=scope)
    with records.connect() as db:
        db.execute("UPDATE managed_worker_pools SET minimum=65, maximum=65")
    reservations = pools.reserve(BUILD, operation_id="floor-legacy-bounds", scope=scope)
    assert len(reservations) == 64
    assert pools.reserve(BUILD, operation_id="floor-legacy-met", scope=scope) == ()


@pytest.mark.parametrize("enabled", [True, False], ids=["downscale", "disable"])
def test_template_drift_blocks_new_reservations_but_allows_reducing_capacity(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope, enabled: bool
) -> None:
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 1, 2), scope=scope)
    reserved = pools.reserve(BUILD, operation_id="original-pool", count=2, scope=scope)
    pending, running = reserved
    process_attempt(records, running, ProcessState.RUNNING)
    changed = replace(WORKER, role="different-role")
    records.save_team(
        PROJECT.slug,
        (changed, REVIEWER),
        expected_revision=0,
        scope=scope,
        operation_id="change-template",
    )
    assert pools.reserve(BUILD, operation_id="original-pool", count=2, scope=scope) == reserved
    with pytest.raises(RelayError) as drift:
        pools.reserve(BUILD, operation_id="drifted-floor", scope=scope)
    assert drift.value.code == "conflict"
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 0, 1, enabled=enabled), scope=scope)
    view = {slot.worker_id: slot for slot in pools.slots(BUILD)}
    assert not view[pending].reserved
    assert view[running].desired is PoolDesired.DRAINING
    assert view[running].process_state is ProcessState.RUNNING


def test_pool_mutations_authorize_exact_actions_and_replay_scope(pools: PoolRecords) -> None:
    editor = MutationScope("planner", lambda selection: selection.action is ControlAction.TEAM_SAVE)
    starter = MutationScope(
        "planner",
        lambda selection: (
            selection.action is ControlAction.START
            and selection.project == PROJECT.slug
            and selection.repo_alias == PROJECT.repo_alias
            and selection.profile_ids == frozenset({WORKER.profile_id})
        ),
    )
    spec = PoolSpec(WORKER.slot_key, 1, 1)
    with pytest.raises(RelayError) as no_edit:
        pools.configure(BUILD, spec, scope=starter)
    assert no_edit.value.code == "not_allowed"
    pools.configure(BUILD, spec, scope=editor)
    with pytest.raises(RelayError) as no_start:
        pools.reserve(BUILD, operation_id="guarded-start", count=1, scope=editor)
    assert no_start.value.code == "not_allowed"
    (reserved,) = pools.reserve(BUILD, operation_id="guarded-start", count=1, scope=starter)
    with pytest.raises(RelayError) as no_replay:
        pools.reserve(BUILD, operation_id="guarded-start", count=1, scope=editor)
    assert no_replay.value.code == "not_allowed"
    assert pools.reserve(BUILD, operation_id="guarded-start", count=1, scope=starter) == (reserved,)


def test_pool_scale_materializes_exact_jobs_without_team_start_bypass(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    attempts = AttemptRecords(records)
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 1, 2), scope=scope)
    jobs = pools.queue(BUILD, count=2, operation_id="queue-pair", scope=scope, owner="relay")
    restarted = PoolRecords(ManagedRecords(records.board_db))
    assert (
        restarted.queue(BUILD, count=2, operation_id="queue-pair", scope=scope, owner="other").jobs
        == jobs.jobs
    )
    assert len(jobs.jobs) == 2
    members = attempts.status(PROJECT.slug)
    assert {member.job_id for member in members} == set(jobs.jobs)
    assert len({member.attempt.ref.worker_id for member in members}) == 2
    assert {member.attempt.process_state for member in members} == {ProcessState.STARTING}
    for member in members:
        worker_id = member.attempt.ref.worker_id
        worker = records.worker(worker_id)
        assert worker is not None
        assert worker.spec == replace(WORKER, slot_key=worker_id)
        with pytest.raises(RelayError):
            attempts.start_worker(
                PROJECT.slug,
                0,
                worker_id=worker_id,
                operation_id="bypass-start",
                scope=scope,
                owner="relay",
            )
    assert len(records.team(PROJECT.slug)) == 2
    with pytest.raises(RelayError, match="insufficient"):
        pools.queue(BUILD, count=1, operation_id="queue-extra", scope=scope, owner="relay")
    assert len(attempts.status(PROJECT.slug)) == 2


def test_pool_permissions_are_local_to_the_exact_reusable_worker(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    attempts = AttemptRecords(records)
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 0, 2), scope=scope)
    pools.queue(BUILD, count=2, operation_id="start-for-permissions", scope=scope, owner="relay")
    assert len(attempts.status(PROJECT.slug)) == 2
    first, second = pools.slots(BUILD)
    revised = GrantSet(frozenset({WorkerAction.NOTE}), frozenset({"reviewer"}))
    receipt = save_agent_permissions(
        records, first.worker_id, revised, expected_revision=0, operation_id="pool-agent-grants"
    )
    assert receipt["revision"] == 1
    template = records.team(PROJECT.slug)[0]
    with records.connect() as db:
        PoolRecords._materialize(db, template.worker_id, first.worker_id)
    one, two = (records.worker(slot.worker_id) for slot in (first, second))
    assert one is not None
    assert one.spec is not None
    assert one.spec.grants == revised
    assert two is not None
    assert two.spec is not None
    assert two.spec.grants == WORKER.grants


def test_pool_scale_checks_selected_scope_before_allocation(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    attempts = AttemptRecords(records)
    pools.configure(REVIEW, PoolSpec(REVIEWER.slot_key, 0, 1), scope=scope)
    limited = MutationScope(
        "planner",
        lambda selected: (
            selected.project == PROJECT.slug
            and selected.profile_ids == frozenset({WORKER.profile_id})
        ),
    )
    with pytest.raises(RelayError, match="not authorized"):
        pools.queue(REVIEW, count=1, operation_id="queue-review", scope=limited, owner="relay")
    assert pools.slots(REVIEW) == ()
    assert attempts.status(PROJECT.slug) == ()
    assert pools.queue(
        REVIEW, count=1, operation_id="queue-review", scope=scope, owner="relay"
    ).created


def test_pool_scale_concurrent_jobs_include_starting_and_draining_in_cap(
    pools: PoolRecords, records: ManagedRecords, scope: MutationScope
) -> None:
    attempts = AttemptRecords(records)
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 0, 4), scope=scope)
    barrier = Barrier(2)

    def scale(operation: str) -> tuple[str, ...]:
        separate = PoolRecords(ManagedRecords(records.board_db))
        barrier.wait(timeout=5)
        return separate.queue(
            BUILD, count=3, operation_id=operation, scope=scope, owner="relay"
        ).jobs

    successes = []
    errors = []
    with ThreadPoolExecutor(max_workers=2) as executor:
        requests = [executor.submit(scale, f"parallel-{number}") for number in (1, 2)]
        for request in requests:
            try:
                successes.append(request.result(timeout=10))
            except RelayError as refused:
                errors.append(refused.code)
    (jobs,) = successes
    assert errors == ["conflict"]
    assert len(jobs) == 3
    assert {row.job_id for row in attempts.status(PROJECT.slug)} == set(jobs)
    pools.configure(BUILD, PoolSpec(WORKER.slot_key, 1, 2), scope=scope)
    assert sum(slot.occupies_capacity for slot in pools.slots(BUILD)) == 3
    with pytest.raises(RelayError, match="insufficient"):
        pools.queue(BUILD, count=1, operation_id="must-wait", scope=scope, owner="relay")
