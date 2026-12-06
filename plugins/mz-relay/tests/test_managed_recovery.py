"""Supervisor crashes, keeper observations, and readiness through fake runners."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from mz_relay.delivery import DeliveryEngine, DeliveryJob, DeliveryResult, EngineDeps
from mz_relay.envelope import Status
from mz_relay.errors import RelayError
from mz_relay.identity import ManagedIdentity
from mz_relay.ids import new_id
from mz_relay.managed.attempts import RestartApproval
from mz_relay.managed.config import ManagedConfig, load_managed_config
from mz_relay.managed.contracts import AttemptRef, JobState, PresenceState, ProcessState
from mz_relay.managed.driver import LaunchRequest, NativeSession, ProbeState, UsageSnapshot
from mz_relay.managed.keeper_client import (
    KeeperClient,
    KeeperError,
    KeeperPhase,
    KeeperStatus,
    ProcessIdentity,
    encode,
    write_record,
)
from mz_relay.managed.pool_records import PoolKey, PoolRecords, PoolSpec
from mz_relay.managed.workspace import PreparedWorkspace, WorkspaceRequest
from mz_relay.presence import AttemptAuth
from mz_relay.roster import Harness
from relay_rig import ServiceRig
from test_managed_identity import SCOPE, WORKER, add_worker
from test_managed_identity import managed_rig as managed_rig
from test_managed_routing import configure_dispatch

if TYPE_CHECKING:
    from mz_relay.managed.attempts import AttemptStatus, PreparedLaunch
    from mz_relay.managed.supervisor import ManagedSupervisor


class FakeKeeper(KeeperClient):
    def __init__(self, root: Path, ref: AttemptRef) -> None:
        super().__init__(root, ref)
        self.state = KeeperStatus(ref, KeeperPhase.INTENT)
        self.starts = 0
        self.refreshes = 0
        self.busy = False

    def start(self) -> bool:
        self.starts += 1
        self.state = KeeperStatus(
            self.attempt,
            KeeperPhase.RUNNING,
            ProcessIdentity.capture(os.getpid()),
            NativeSession("same-session"),
            probe=ProbeState.PENDING,
        )
        return True

    def snapshot(self) -> KeeperStatus:
        return self.state

    def attach(self) -> KeeperStatus:
        if self.state.keeper is None or not self.state.keeper.is_current():
            raise KeeperError("wrong process birth")
        return self.state

    def inspect(self) -> KeeperStatus:
        return self.attach()

    def probe(self) -> ProbeState:
        self.refreshes += 1
        if self.busy:
            return ProbeState.BUSY
        self.state = replace(self.state, probe=ProbeState.PENDING)
        return ProbeState.PENDING


type Runtime = tuple[
    Callable[[], ManagedSupervisor],
    ServiceRig,
    dict[AttemptRef, FakeKeeper],
    dict[AttemptRef, str],
    list[JobState],
]


@pytest.fixture
def runtime(managed_rig: tuple[ServiceRig, ManagedIdentity]) -> Runtime:
    from mz_relay.managed.attempts import AttemptRecords
    from mz_relay.managed.supervisor import ManagedSupervisor, SupervisorDeps

    rig, identity = managed_rig
    configure_dispatch(rig)
    add_worker(identity, "first")
    attempts = AttemptRecords(identity.records)
    keepers: dict[AttemptRef, FakeKeeper] = {}
    epochs: dict[AttemptRef, str] = {}
    notified: list[JobState] = []

    def config() -> ManagedConfig:
        result = load_managed_config(rig.paths)
        assert result is not None
        return result

    def keeper(ref: AttemptRef) -> FakeKeeper:
        return keepers.setdefault(ref, FakeKeeper(rig.home / "keepers", ref))

    def workspace(request: WorkspaceRequest) -> PreparedWorkspace:
        return PreparedWorkspace(request.repository, request.repository, "base", None)

    def set_credential(ref: AttemptRef, proof: str) -> None:
        client = keeper(ref)
        request = client.read_launch(client.directory)
        identity.set_credential(ref, proof, zone=request.profile.zone)

    deps = SupervisorDeps(
        config=config,
        worktree_root=rig.home / "worktrees",
        keeper=keeper,
        set_credential=set_credential,
        mcp_epoch=epochs.get,
        authorize_restart=lambda approval: approval.receipt_id == "approved-1",
        notify=lambda project: notified.append(attempts.status(project)[0].job),
        prepare=workspace,
        now=rig.clock.now,
        monotonic=rig.clock.now,
        online=lambda ref: ref.worker_id in rig.store.online_names({ref.worker_id: ref.attempt_id}),
    )
    return (
        lambda: ManagedSupervisor(identity.records, attempts, deps),
        rig,
        keepers,
        epochs,
        notified,
    )


def test_keeper_status_decodes_usage_fields_independently(tmp_path: Path) -> None:
    state = KeeperStatus(AttemptRef.fresh("mzr-worker"), KeeperPhase.INTENT)
    raw = asdict(state)
    path = tmp_path / "status.json"
    raw.pop("usage")
    raw.pop("model")
    write_record(path, encode(raw))
    assert KeeperClient.read_status(path) == state

    raw["model"] = "model-v1"
    raw["usage"] = {
        "input_tokens": 0,
        "output_tokens": True,
        "context_tokens": 2**63,
        "context_capacity": 100,
        "input_incomplete": True,
        "output_incomplete": 1,
        "unknown": "ignored",
    }
    write_record(path, encode(raw))
    observed = KeeperClient.read_status(path)
    assert observed == replace(
        state,
        model="model-v1",
        usage=UsageSnapshot(input_tokens=0, context_capacity=100, input_incomplete=True),
    )


@pytest.mark.parametrize("phase", [KeeperPhase.EXITED, KeeperPhase.STOPPED])
@pytest.mark.parametrize("foreign", [None, "keeper", "session", "process", "snapshot-keeper"])
@pytest.mark.parametrize(
    "sample",
    [
        UsageSnapshot(input_tokens=31, output_tokens=7),
        UsageSnapshot(input_incomplete=True, output_incomplete=True),
    ],
)
def test_recovery_records_final_usage_only_from_same_keeper_and_native(
    runtime: Runtime,
    monkeypatch: pytest.MonkeyPatch,
    phase: KeeperPhase,
    foreign: str | None,
    sample: UsageSnapshot,
) -> None:
    make, _, keepers, _, _ = runtime
    supervisor = make()
    supervisor.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    supervisor.reconcile("first")
    supervisor.reconcile("first")
    ref, keeper = next(iter(keepers.items()))
    current = ProcessIdentity.capture(os.getpid())
    assert current is not None
    dead = replace(current, birth_ticks=current.birth_ticks + 1)
    keeper.state = replace(keeper.state, native_process=dead)
    if foreign == "snapshot-keeper":
        keeper.state = replace(
            keeper.state, phase=phase, keeper=replace(current, pid=current.pid + 1), usage=sample
        )

    def inspect(self: FakeKeeper) -> KeeperStatus:
        assert self is keeper
        assert foreign != "snapshot-keeper"
        observed = replace(self.state, phase=phase, usage=sample)
        if foreign == "keeper":
            return replace(observed, keeper=dead)
        if foreign == "session":
            return replace(observed, native=NativeSession("foreign-session"))
        if foreign == "process":
            return replace(observed, native_process=current)
        self.state = observed
        return observed

    monkeypatch.setattr(FakeKeeper, "inspect", inspect)
    recovered = make()
    # Simulate the usage commit surviving an interrupted terminal attempt transition.
    with monkeypatch.context() as interrupted:
        interrupted.setattr(
            recovered.attempts, "transition", lambda old, new, now, *, prepared=None: False
        )
        recovered.reconcile("first")
    assert recovered.records.lifetime_usage(ref.worker_id) == (
        sample if foreign is None else UsageSnapshot()
    )
    recovered = make()
    recovered.reconcile("first")
    assert recovered.records.lifetime_usage(ref.worker_id) == (
        sample if foreign is None else UsageSnapshot()
    )
    assert recovered.status("first")[0].attempt.process_state is (
        ProcessState.EXITED if foreign is None else ProcessState.RUNNING
    )


@pytest.mark.parametrize("phase", [KeeperPhase.EXITED, KeeperPhase.STOPPED])
@pytest.mark.parametrize("case", ["clean", "incomplete", "foreign", "unverified", "wrong-pid"])
def test_terminal_before_running_reconciliation(
    runtime: Runtime, phase: KeeperPhase, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    make, _, keepers, _, _ = runtime
    supervisor = make()
    supervisor.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    supervisor.reconcile("first")
    ref, keeper = next(iter(keepers.items()))
    before = supervisor.status("first")[0].attempt
    assert before.process_state is ProcessState.STARTING
    assert before.native_session_id is None
    owner = keeper.state.keeper
    assert owner is not None
    dead = replace(owner, birth_ticks=owner.birth_ticks + 1)
    native = NativeSession("same-session", dead.pid + (case == "wrong-pid"))
    usage = (
        UsageSnapshot(input_incomplete=True, output_incomplete=True)
        if case == "incomplete"
        else UsageSnapshot(31, 7)
    )
    keeper.state = replace(
        keeper.state,
        attempt=AttemptRef.fresh(ref.worker_id) if case == "foreign" else ref,
        phase=phase,
        native=native,
        native_process=dead,
        keeper=None if case == "unverified" else owner,
        usage=usage,
    )

    verified = case in {"clean", "incomplete"}
    if verified:
        transition = supervisor.attempts.transition

        def interrupted(
            old: AttemptStatus,
            new: AttemptStatus,
            now: float,
            *,
            prepared: PreparedLaunch | None = None,
        ) -> bool:
            if new.attempt.process_state is ProcessState.EXITED:
                return False
            return transition(old, new, now, prepared=prepared)

        with monkeypatch.context() as patch:
            patch.setattr(supervisor.attempts, "transition", interrupted)
            supervisor.reconcile("first")
        assert supervisor.status("first")[0].attempt.process_state is ProcessState.STARTING
        assert supervisor.records.lifetime_usage(ref.worker_id) == usage

    for _ in range(2):
        recovered = make()
        recovered.reconcile("first")
        after = recovered.status("first")[0].attempt
        if not verified:
            assert after.native_session_id is None
            assert recovered.records.lifetime_usage(ref.worker_id) == UsageSnapshot()
        else:
            assert after.native_session_id == native.reference
            assert after.process_state is ProcessState.EXITED
            assert recovered.records.lifetime_usage(ref.worker_id) == usage
        assert keeper.starts == 1


@pytest.mark.parametrize("phase", [KeeperPhase.EXITED, KeeperPhase.STOPPED])
@pytest.mark.parametrize("harness", [Harness.CLAUDE, Harness.CODEX, Harness.OPENCODE])
@pytest.mark.parametrize("has_evidence", [False, True])
def test_initial_terminal_adoption_requires_process_evidence_for_supervised_harnesses(
    runtime: Runtime,
    phase: KeeperPhase,
    harness: Harness,
    has_evidence: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    make, _, keepers, _, _ = runtime
    supervisor = make()
    prepare = FakeKeeper.prepare

    def prepare_as_harness(keeper: FakeKeeper, request: LaunchRequest) -> AttemptAuth:
        profile = replace(request.profile, harness=harness)
        return prepare(keeper, replace(request, profile=profile))

    monkeypatch.setattr(FakeKeeper, "prepare", prepare_as_harness)
    supervisor.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    supervisor.reconcile("first")
    ref, keeper = next(iter(keepers.items()))
    usage = UsageSnapshot(31, 7)
    owner = keeper.state.keeper
    assert owner is not None
    dead = replace(owner, birth_ticks=owner.birth_ticks + 1) if has_evidence else None
    native = NativeSession("same-session", dead.pid if dead is not None else None)
    keeper.state = replace(
        keeper.state, phase=phase, native=native, native_process=dead, usage=usage
    )

    recovered = make()
    recovered.reconcile("first")
    after = recovered.status("first")[0].attempt
    admissible = has_evidence or harness is Harness.OPENCODE
    assert after.native_session_id == (native.reference if admissible else None)
    expected = usage if admissible else UsageSnapshot()
    assert recovered.records.lifetime_usage(ref.worker_id) == expected
    assert keeper.starts == 1


def test_reconcile_records_usage_from_the_bound_keeper_session(runtime: Runtime) -> None:
    make, _, keepers, _, _ = runtime
    supervisor = make()
    supervisor.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    supervisor.reconcile("first")
    ref, keeper = next(iter(keepers.items()))
    snapshot = UsageSnapshot(input_tokens=12, output_tokens=4, context_tokens=6)
    keeper.state = replace(keeper.state, usage=snapshot)

    supervisor.reconcile("first")
    recovered = make()
    recovered.reconcile("first")
    assert recovered.records.lifetime_usage(ref.worker_id) == UsageSnapshot(
        input_tokens=12, output_tokens=4
    )

    keeper.state = replace(
        keeper.state,
        native=NativeSession("different-session"),
        usage=UsageSnapshot(input_tokens=100),
    )
    recovered.reconcile("first")
    assert recovered.records.lifetime_usage(ref.worker_id) == UsageSnapshot(
        input_tokens=12, output_tokens=4
    )


def test_restart_does_not_replay_queued_launch(runtime: Runtime) -> None:
    make, _, keepers, _, notified = runtime
    first = make()
    (job,) = first.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    assert notified == [JobState.PENDING]
    second = make()
    second.reconcile("first")
    stopped = second.status("first")[0]
    assert stopped.job_id == job
    assert stopped.attempt.process_state is ProcessState.LOST
    count = len(notified)
    assert second.start_team("first", 0, operation_id="start-first", scope=SCOPE) == (job,)
    assert len(notified) == count
    with pytest.raises(RelayError, match="approval"):
        second.restart_attempt(RestartApproval("forged-01", "first", stopped.attempt.ref, 0))
    fresh = second.restart_attempt(RestartApproval("approved-1", "first", stopped.attempt.ref, 0))
    assert fresh != job
    second.reconcile("first")
    assert sum(keeper.starts for keeper in keepers.values()) == 1


@pytest.mark.parametrize(
    "phase", [KeeperPhase.RELEASED, KeeperPhase.STOPPED, KeeperPhase.RELEASING]
)
def test_recovery_distinguishes_clean_release_stop_and_unresolved_close(
    runtime: Runtime,
    phase: KeeperPhase,
) -> None:
    make, _, keepers, _, _ = runtime
    original = make()
    (job,) = original.start_team("first", 0, operation_id="idle-first", scope=SCOPE)
    original.reconcile("first")
    keeper = next(iter(keepers.values()))
    keeper.state = replace(keeper.state, phase=phase)
    recovered = make()
    recovered.reconcile("first")
    row = recovered.status("first")[0]
    assert keeper.starts == 1
    if phase is KeeperPhase.RELEASED:
        assert row.job is JobState.RELEASED
        (next_job,) = recovered.start_team("first", 0, operation_id="idle-next", scope=SCOPE)
        assert next_job != job
    else:
        assert row.job is (JobState.STOPPED if phase is KeeperPhase.STOPPED else JobState.FAILED)
        with pytest.raises(RelayError, match="operator restart"):
            recovered.start_team("first", 0, operation_id="idle-next", scope=SCOPE)


def test_reconcile_rotates_bounded_batches(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mz_relay.managed import supervisor as module

    monkeypatch.setattr(module, "_RECONCILE_BATCH", 1, raising=False)
    make, _, keepers, _, _ = runtime
    supervisor = make()
    team = (WORKER, replace(WORKER, slot_key="other"))
    supervisor.records.save_team(
        "first",
        team,
        expected_revision=0,
        scope=SCOPE,
        operation_id="save-team",
    )
    supervisor.start_team("first", 1, operation_id="start-first", scope=SCOPE)
    supervisor.reconcile("first")
    assert sum(keeper.starts for keeper in keepers.values()) == 1
    supervisor.reconcile("first")
    assert sum(keeper.starts for keeper in keepers.values()) == 2


def test_exact_start_reuses_supervisor_queue_after_confirmed_release(runtime: Runtime) -> None:
    make, _, keepers, _, notified = runtime
    original = make()
    (first_job,) = original.start_team("first", 0, operation_id="start-team", scope=SCOPE)
    original.reconcile("first")
    ref, keeper = next(iter(keepers.items()))
    keeper.state = replace(keeper.state, phase=KeeperPhase.RELEASED)
    original.reconcile("first")
    (released,) = original.status("first")
    assert released.job is JobState.RELEASED
    assert released.attempt.process_state is ProcessState.EXITED
    notified.clear()

    new_job = original.start_worker(
        "first", 0, worker_id=ref.worker_id, operation_id="start-released", scope=SCOPE
    )
    assert new_job != first_job
    (successor,) = original.status("first")
    assert successor.attempt.ref.worker_id == ref.worker_id
    assert successor.attempt.ref != ref
    assert successor.job_id == new_job
    assert successor.job is JobState.PENDING
    assert notified == [JobState.PENDING]
    assert keeper.starts == 1
    reopened = make()
    assert (
        reopened.start_worker(
            "first", 0, worker_id=ref.worker_id, operation_id="start-released", scope=SCOPE
        )
        == new_job
    )
    assert notified == [JobState.PENDING]


@pytest.mark.parametrize("cancel", [False, True], ids=["disable-reenable", "cancel"])
def test_pool_spawn_rechecks_admission_after_keeper_preparation(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    make, _, keepers, _, _ = runtime
    supervisor = make()
    pools, key = PoolRecords(supervisor.records), PoolKey("first", "build")
    spec = PoolSpec(WORKER.slot_key, 0, 1)
    pools.configure(key, spec, scope=SCOPE)
    operation_id = "pool-launch"
    supervisor.scale_pool(key, operation_id=operation_id, scope=SCOPE, count=1)
    (queued,) = supervisor.status(key.project)

    def invalidate(ref: AttemptRef, credential: str) -> None:
        installed(ref, credential)
        if cancel:
            pools.cancel(key, ref.worker_id, operation_id=operation_id, scope=SCOPE)
        else:
            pools.configure(key, replace(spec, enabled=False), scope=SCOPE)
            pools.configure(key, spec, scope=SCOPE)

    installed = supervisor.deps.set_credential
    monkeypatch.setattr(supervisor, "deps", replace(supervisor.deps, set_credential=invalidate))
    supervisor.reconcile(key.project)
    (cancelled,) = supervisor.status(key.project)
    assert cancelled.attempt.ref == queued.attempt.ref
    assert cancelled.job is JobState.RELEASED
    assert keepers[queued.attempt.ref].starts == 0
    assert not pools.slots(key)[0].reserved


@pytest.mark.parametrize(
    "phase", [KeeperPhase.RELEASED, KeeperPhase.STOPPED, KeeperPhase.EXITED, KeeperPhase.RELEASING]
)
def test_pool_recovers_queued_intent_and_only_reuses_released_slot(
    runtime: Runtime, phase: KeeperPhase
) -> None:
    make, _, keepers, _, _ = runtime
    first = make()
    key = PoolKey("first", "build")
    pools = PoolRecords(first.records)
    pools.configure(key, PoolSpec(WORKER.slot_key, 1, 1), scope=SCOPE)
    (job,) = first.scale_pool(key, operation_id="pool-first", scope=SCOPE, count=1)
    recovered = make()
    recovered.reconcile(key.project)
    (started,) = recovered.status(key.project)
    keeper = keepers[started.attempt.ref]
    assert started.job_id == job
    assert keeper.starts == 1
    keeper.state = replace(keeper.state, phase=phase)
    recovered.reconcile(key.project)
    jobs = recovered.scale_pool(key, operation_id="pool-floor", scope=SCOPE)
    (current,) = recovered.status(key.project)
    assert current.attempt.ref.worker_id == started.attempt.ref.worker_id
    if phase is KeeperPhase.RELEASED:
        assert jobs == (current.job_id,)
        assert current.attempt.ref != started.attempt.ref
    else:
        assert jobs == ()
        assert current.attempt.ref == started.attempt.ref
    assert keeper.starts == 1


def test_approved_pool_restart_cannot_overbook_or_ignore_disable(runtime: Runtime) -> None:
    make, _, keepers, _, _ = runtime
    supervisor = make()
    key = PoolKey("first", "build")
    pools = PoolRecords(supervisor.records)
    spec = PoolSpec(WORKER.slot_key, 0, 2)
    pools.configure(key, spec, scope=SCOPE)
    supervisor.scale_pool(key, operation_id="run-two-pool", scope=SCOPE, count=2)
    supervisor.reconcile(key.project)
    first, second = pools.slots(key)
    old = next(ref for ref in keepers if ref.worker_id == first.worker_id)
    keepers[old].state = replace(keepers[old].state, phase=KeeperPhase.STOPPED)
    supervisor.reconcile(key.project)
    approval = RestartApproval("approved-1", key.project, old, 0)
    pools.configure(key, replace(spec, maximum=1), scope=SCOPE)
    assert pools.slots(key)[1].worker_id == second.worker_id
    assert pools.slots(key)[1].occupies_capacity
    with pytest.raises(RelayError, match="cannot admit"):
        supervisor.restart_attempt(approval)
    pools.configure(key, replace(spec, enabled=False), scope=SCOPE)
    with pytest.raises(RelayError, match="cannot admit"):
        supervisor.restart_attempt(approval)
    pools.configure(key, spec, scope=SCOPE)
    job = supervisor.restart_attempt(approval)
    ref = next(row.attempt.ref for row in supervisor.status(key.project) if row.job_id == job)
    assert ref.worker_id == old.worker_id
    assert ref != old
    supervisor.reconcile(key.project)
    assert keepers[ref].starts == 1
    assert keepers[old].starts == 1


def test_pool_floor_provisions_spare_after_failed_probe_and_surfaces_full_shortfall(
    runtime: Runtime,
) -> None:
    make, _, keepers, epochs, _ = runtime
    supervisor = make()
    key = PoolKey("first", "build")
    pools = PoolRecords(supervisor.records)
    pools.configure(key, PoolSpec(WORKER.slot_key, 1, 2), scope=SCOPE)
    supervisor.scale_pool(key, operation_id="initial-floor", scope=SCOPE)
    supervisor.reconcile(key.project)
    (first,) = supervisor.status(key.project)
    assert supervisor.scale_pool(key, operation_id="pending-floor", scope=SCOPE) == ()
    keepers[first.attempt.ref].state = replace(
        keepers[first.attempt.ref].state, probe=ProbeState.FAILED
    )
    supervisor.reconcile(key.project)
    (spare_job,) = supervisor.scale_pool(key, operation_id="recovery-floor", scope=SCOPE)
    supervisor.reconcile(key.project)
    spare = next(
        row.attempt.ref for row in supervisor.status(key.project) if row.job_id == spare_job
    )
    keepers[spare].state = replace(keepers[spare].state, probe=ProbeState.SUCCEEDED)
    supervisor.reconcile(key.project)
    availability = supervisor.pool_status(key).availability
    assert availability.occupied == 2
    assert availability.ready == 0
    assert availability.shortfall == 1
    assert supervisor.scale_pool(key, operation_id="full-floor", scope=SCOPE) == ()
    epochs[spare] = "attested-spare"
    supervisor.reconcile(key.project)
    assert supervisor.pool_status(key).availability.ready == 1
    assert sum(keeper.starts for keeper in keepers.values()) == 2
    keepers[first.attempt.ref].state = replace(
        keepers[first.attempt.ref].state, phase=KeeperPhase.RELEASED
    )
    after_restart = make()
    after_restart.reconcile(key.project)
    failed = next(
        row for row in after_restart.status(key.project) if row.attempt.ref == first.attempt.ref
    )
    assert failed.attempt.process_state is ProcessState.EXITED
    assert failed.job is JobState.FAILED
    assert after_restart.scale_pool(key, operation_id="closed-failure", scope=SCOPE) == ()
    assert sum(keeper.starts for keeper in keepers.values()) == 2


def test_reattach_retries_busy_and_requires_current_epoch(runtime: Runtime) -> None:
    make, rig, keepers, epochs, _ = runtime
    first = make()
    first.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    first.reconcile("first")
    ref, keeper = next(iter(keepers.items()))
    keeper.state = replace(keeper.state, probe=ProbeState.SUCCEEDED)
    first.reconcile("first")
    epochs[ref] = "epoch-1"
    first.reconcile("first")
    assert first.status("first")[0].ready
    epochs[ref] = "epoch-2"
    second = make()
    keeper.busy = True
    second.reconcile("first")
    assert not second.status("first")[0].ready
    assert keeper.refreshes == 1
    keeper.busy = False
    second.reconcile("first")
    assert keeper.refreshes == 1
    rig.clock.advance(1)
    second.reconcile("first")
    assert keeper.refreshes == 2
    keeper.state = replace(keeper.state, probe=ProbeState.SUCCEEDED)
    second.reconcile("first")
    assert not second.status("first")[0].ready
    epochs[ref] = "epoch-3"
    second.reconcile("first")
    final = second.status("first")[0]
    assert final.ready
    assert final.attempt.native_session_id == "same-session"
    assert keeper.starts == 1


@pytest.mark.parametrize(
    ("phase", "expected"),
    [
        (KeeperPhase.START_FAILED, ProcessState.EXITED),
        (KeeperPhase.START_UNKNOWN, ProcessState.STARTING),
    ],
)
def test_failed_launch_retains_unknown_native_work(
    runtime: Runtime, phase: KeeperPhase, expected: ProcessState
) -> None:
    make, rig, keepers, _, _ = runtime
    first = make()
    first.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    first.reconcile("first")
    _, keeper = next(iter(keepers.items()))
    keeper.state = replace(keeper.state, phase=phase, native=None)
    rig.clock.advance(60)
    recovered = make()
    recovered.reconcile("first")
    observation = recovered.status("first")[0]
    assert observation.attempt.process_state is expected
    assert observation.attempt.workspace_path == str(rig.paths.config_dir)
    assert observation.job is JobState.FAILED


def test_provider_session_exit_does_not_confirm_live_transport_dead(runtime: Runtime) -> None:
    from mz_relay.managed.attempts import RestartApproval

    make, _, keepers, _, _ = runtime
    first = make()
    first.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    first.reconcile("first")
    ref, keeper = next(iter(keepers.items()))
    first.reconcile("first")
    keeper.state = replace(
        keeper.state,
        phase=KeeperPhase.EXITED,
        native_process=ProcessIdentity.capture(os.getpid()),
    )
    assert keeper.state.native_process is not None
    first.reconcile("first")
    status = first.status("first")[0]
    assert status.attempt.process_state is ProcessState.RUNNING
    assert not status.ready
    assert status.reason == "native_transport_unresolved"
    with pytest.raises(RelayError, match="confirmed dead"):
        first.restart_attempt(RestartApproval("approved-1", "first", ref, 0))
    assert keeper.starts == 1


def test_exited_unreaped_transport_allows_replacement(runtime: Runtime) -> None:
    from mz_relay.managed.attempts import RestartApproval

    make, _, keepers, _, _ = runtime
    supervisor = make()
    supervisor.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    supervisor.reconcile("first")
    ref, keeper = next(iter(keepers.items()))

    with subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as child:
        identity = ProcessIdentity.capture(child.pid)
        assert identity is not None
        assert child.stdin is not None
        child.stdin.close()
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        keeper.state = replace(keeper.state, phase=KeeperPhase.EXITED, native_process=identity)
        supervisor.reconcile("first")
        assert supervisor.status("first")[0].attempt.process_state is ProcessState.EXITED
        supervisor.restart_attempt(RestartApproval("approved-1", "first", ref, 0))


def test_invalid_keeper_snapshot_is_unverified(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    make, rig, keepers, _, _ = runtime
    supervisor = make()
    supervisor.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    supervisor.reconcile("first")
    keeper = next(iter(keepers.values()))
    keeper.status_file.write_text("[]")
    keeper.status_file.chmod(0o600)
    monkeypatch.setattr(FakeKeeper, "snapshot", KeeperClient.snapshot)

    rig.clock.advance(60)
    supervisor.reconcile("first")
    status = supervisor.status("first")[0]
    assert status.reason == "keeper_unverified"
    assert status.attempt.process_state is ProcessState.STARTING
    assert not status.ready


def test_pid_reuse_does_not_bind_native_session(runtime: Runtime) -> None:
    make, rig, keepers, epochs, _ = runtime
    first = make()
    first.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    first.reconcile("first")
    ref, keeper = next(iter(keepers.items()))
    process = keeper.state.keeper
    assert process is not None
    keeper.state = replace(
        keeper.state, keeper=replace(process, birth_ticks=process.birth_ticks + 1)
    )
    rig.clock.advance(60)
    epochs[ref] = "stale"
    recovered = make()
    recovered.reconcile("first")
    assert not recovered.status("first")[0].ready
    assert recovered.status("first")[0].attempt.native_session_id is None


@pytest.mark.parametrize("after_spawn", [False, True])
def test_handoff_crash_never_replays_native_start(
    runtime: Runtime,
    monkeypatch: pytest.MonkeyPatch,
    after_spawn: bool,
) -> None:
    make, rig, keepers, _, _ = runtime
    original_prepare, original_start = FakeKeeper.prepare, FakeKeeper.start

    def prepare(keeper: FakeKeeper, request: LaunchRequest) -> AttemptAuth:
        original_prepare(keeper, request)
        raise KeyboardInterrupt

    def start(keeper: FakeKeeper) -> bool:
        original_start(keeper)
        raise KeyboardInterrupt

    if after_spawn:
        monkeypatch.setattr(FakeKeeper, "start", start)
    else:
        monkeypatch.setattr(FakeKeeper, "prepare", prepare)
    supervisor = make()
    supervisor.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    with pytest.raises(KeyboardInterrupt):
        supervisor.reconcile("first")
    recovered = make()
    recovered.reconcile("first")
    status = recovered.status("first")[0]
    assert status.attempt.workspace_path == str(rig.paths.config_dir)
    assert status.attempt.process_state is (
        ProcessState.RUNNING if after_spawn else ProcessState.LOST
    )
    assert next(iter(keepers.values())).starts == int(after_spawn)


def test_late_provider_success_cannot_pass_expired_registration(runtime: Runtime) -> None:
    make, rig, keepers, epochs, _ = runtime
    supervisor = make()
    supervisor.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    supervisor.reconcile("first")
    ref, keeper = next(iter(keepers.items()))
    keeper.state = replace(keeper.state, probe=ProbeState.SUCCEEDED)
    supervisor.reconcile("first")
    rig.clock.advance(60)
    supervisor.reconcile("first")
    expired = supervisor.status("first")[0]
    assert expired.job is JobState.FAILED
    assert expired.reason == "registration_timeout"
    assert expired.attempt.process_state is ProcessState.RUNNING
    epochs[ref] = "late-epoch"
    supervisor.reconcile("first")
    assert not supervisor.status("first")[0].ready


def test_timed_out_refresh_retries_with_same_epoch_after_backoff(runtime: Runtime) -> None:
    make, rig, keepers, epochs, _ = runtime
    first = make()
    first.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    first.reconcile("first")
    ref, keeper = next(iter(keepers.items()))
    keeper.state = replace(keeper.state, probe=ProbeState.SUCCEEDED)
    epochs[ref] = "before-restart"
    first.reconcile("first")
    assert first.status("first")[0].ready

    del epochs[ref]
    recovered = make()
    recovered.reconcile("first")
    assert keeper.refreshes == 1
    rig.clock.advance(30)
    recovered.reconcile("first")
    assert recovered.status("first")[0].reason == "probe_timed_out"
    keeper.state = replace(keeper.state, probe=ProbeState.SUCCEEDED)
    recovered.reconcile("first")
    assert keeper.refreshes == 1
    assert not recovered.status("first")[0].ready

    rig.clock.advance(30)
    recovered.reconcile("first")
    assert keeper.refreshes == 2
    assert not recovered.status("first")[0].ready
    keeper.state = replace(keeper.state, probe=ProbeState.SUCCEEDED)
    epochs[ref] = "after-restart"
    recovered.reconcile("first")
    assert recovered.status("first")[0].ready
    assert keeper.starts == 1


def test_replacement_during_delivery_fences_late_result(
    runtime: Runtime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mz_relay.managed.attempts import RestartApproval

    make, rig, keepers, _, _ = runtime
    supervisor = make()
    supervisor.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    supervisor.reconcile("first")
    supervisor.reconcile("first")
    ref, keeper = next(iter(keepers.items()))
    auth = keeper.read_auth(keeper.directory)
    rig.register(
        rig.hello(client="opencode"),
        ref.worker_id,
        cwd=str(rig.paths.config_dir),
        managed_attempt=ref.attempt_id,
        managed_credential=auth.credential,
        delivery={"socket": "old"},
    )
    status = supervisor.status("first")[0]
    assert status.presence is PresenceState.ONLINE
    assert status.job is JobState.RUNNING
    assert not status.ready
    msg_id = new_id()
    rig.call(
        rig.hello(client="cli"),
        "send_as_user",
        id=msg_id,
        to=ref.worker_id,
        kind="request",
        body="work",
    )
    engine = DeliveryEngine(
        EngineDeps(
            rig.store, rig.service.effective_roster, {Harness.OPENCODE: rig.adapter}, rig.clock
        )
    )
    deliver = rig.adapter.deliver

    def replacing(job: DeliveryJob) -> DeliveryResult:
        keeper.state = replace(keeper.state, phase=KeeperPhase.EXITED)
        supervisor.reconcile("first")
        supervisor.restart_attempt(RestartApproval("approved-1", "first", ref, 0))
        return deliver(job)

    monkeypatch.setattr(rig.adapter, "deliver", replacing)
    engine.run_once(Harness.OPENCODE)
    assert len(rig.adapter.delivered) == 1
    assert supervisor.status("first")[0].attempt.ref != ref
    message = rig.store.get("user", msg_id)
    assert message is not None
    assert message.status is Status.QUEUED


def test_missing_spawn_receipt_can_be_restarted_with_approval(
    runtime: Runtime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mz_relay.managed.attempts import RestartApproval

    make, _, keepers, _, _ = runtime

    def before_spawn(keeper: FakeKeeper) -> bool:
        raise KeyboardInterrupt

    def missing(keeper: FakeKeeper) -> KeeperStatus:
        raise KeeperError("keeper has no launch intent")

    with monkeypatch.context() as scoped:
        scoped.setattr(FakeKeeper, "start", before_spawn)
        supervisor = make()
        supervisor.start_team("first", 0, operation_id="start-first", scope=SCOPE)
        with pytest.raises(KeyboardInterrupt):
            supervisor.reconcile("first")
    monkeypatch.setattr(FakeKeeper, "snapshot", missing)
    recovered = make()
    recovered.reconcile("first")
    stopped = recovered.status("first")[0]
    assert stopped.attempt.process_state is ProcessState.LOST
    assert keepers[stopped.attempt.ref].starts == 0
    recovered.restart_attempt(RestartApproval("approved-1", "first", stopped.attempt.ref, 0))


def test_uncertain_start_preserves_claim_until_expiry(runtime: Runtime) -> None:
    make, rig, keepers, _, _ = runtime
    supervisor = make()
    supervisor.start_team("first", 0, operation_id="start-first", scope=SCOPE)
    supervisor.reconcile("first")
    ref, keeper = next(iter(keepers.items()))
    with supervisor.records.connect() as db:
        for n, state in enumerate(("in_progress", "review"), 1):
            db.execute(
                "INSERT INTO tasks (id, project, n, title, body, acceptance, state, creator, "
                "assignee, lease_until, created_at, updated_at, attempt_id) "
                "VALUES (?, 'first', ?, 'Task', '', '', ?, 'alice', ?, ?, 0, 0, ?)",
                (f"first-{n}", n, state, ref.worker_id, rig.clock.now() + 120, ref.attempt_id),
            )
            db.execute(
                "INSERT INTO task_events (task, at, actor, kind, note) VALUES "
                "(?, 0, ?, 'note', 'report')",
                (f"first-{n}", ref.worker_id),
            )
    keeper.state = replace(keeper.state, phase=KeeperPhase.START_UNKNOWN, native=None)
    recovered = make()
    recovered.reconcile("first")
    with supervisor.records.connect() as db:
        assert db.execute("SELECT state FROM tasks WHERE n=1").fetchone()[0] == "in_progress"
    rig.clock.advance(120)
    recovered.reconcile("first")
    with supervisor.records.connect() as db:
        assert [row[0] for row in db.execute("SELECT state FROM tasks ORDER BY n")] == [
            "open",
            "review",
        ]
        assert db.execute("SELECT count(*) FROM task_events WHERE note='report'").fetchone()[0] == 2
