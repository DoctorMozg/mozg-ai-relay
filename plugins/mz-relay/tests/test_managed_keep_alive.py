"""Managed keeper inactivity, admission and stop boundaries."""

from __future__ import annotations

import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from functools import partial
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from mz_relay.envelope import Status
from mz_relay.errors import AuthError, RelayError
from mz_relay.ext.board import Board
from mz_relay.ext.notes import Notes
from mz_relay.ids import new_id
from mz_relay.managed.claude_driver import ClaudeDriver, _Stream
from mz_relay.managed.codex_driver import Wire, _AppServer
from mz_relay.managed.compose import ManagedDeps, ManagedRuntime
from mz_relay.managed.config import HarnessProfile, ProfileScope
from mz_relay.managed.contracts import AttemptRef, GrantSet, ProjectSpec, WorkerAction
from mz_relay.managed.driver import (
    DeliveryAcceptance,
    DeliveryRequest,
    DriverCapabilities,
    DriverInspection,
    LaunchRequest,
    NativeSession,
    ProbeRequest,
    ProbeState,
    TurnActivity,
)
from mz_relay.managed.keeper import _Keeper
from mz_relay.managed.keeper_client import (
    KeeperClient,
    KeeperError,
    KeeperIdentity,
    KeeperPhase,
    KeeperStatus,
    ProcessIdentity,
)
from mz_relay.managed.pool_records import PoolKey, PoolSpec
from mz_relay.managed.resources import ResolvedResources
from mz_relay.managed.workspace import PreparedWorkspace
from mz_relay.presence import AttemptAuth
from mz_relay.roster import Harness, Label, ToolMode
from mz_relay.service import RelayService
from mz_relay.store import RouteZones, StatusChange, Store
from relay_rig import FakeClock, ServiceRig, envelope, mid
from test_managed_identity import SCOPE, WORKER, add_worker, launch, register
from test_managed_recovery import FakeKeeper
from test_managed_routing import configure_dispatch


class Driver:
    def __init__(self) -> None:
        self.activity = TurnActivity(0, False)
        self.probe_state = ProbeState.SUCCEEDED
        self.stops = 0

    def inspect(self, reference: NativeSession) -> DriverInspection:
        return DriverInspection(True, activity=self.activity)

    def attach(self, reference: NativeSession) -> bool:
        return True

    def stop(self, reference: NativeSession) -> None:
        self.stops += 1

    def validate(self, profile: HarnessProfile) -> DriverCapabilities:
        raise AssertionError

    def start(self, request: LaunchRequest) -> NativeSession:
        raise AssertionError

    def deliver(self, request: DeliveryRequest) -> DeliveryAcceptance:
        raise AssertionError

    def probe(self, request: ProbeRequest) -> bool:
        if self.probe_state is ProbeState.TIMED_OUT:
            raise TimeoutError
        return self.probe_state is ProbeState.SUCCEEDED


def make_keeper(path: Path, clock: FakeClock, seconds: float = 300) -> _Keeper:
    attempt = AttemptRef.fresh("mzr-timer-test")
    request = LaunchRequest(
        attempt=attempt,
        profile=HarnessProfile(
            "test",
            Harness.CODEX,
            Path(sys.executable),
            "test",
            "test",
            Label.LOCAL,
            frozenset(),
            ToolMode.READ_ONLY,
            ProfileScope.READ_ONLY,
            keep_alive_s=seconds,
            zone="personal",
        ),
        workspace=PreparedWorkspace(path, path / ".git", "a" * 40, None),
        resources=ResolvedResources(),
    )
    state = KeeperStatus(
        attempt,
        KeeperPhase.RUNNING,
        native=NativeSession("session"),
        capabilities=DriverCapabilities(inspection=True, turn_activity=True),
    )
    return _Keeper(path, state, request, AttemptAuth(attempt, "test-proof"), now=clock.now)


@pytest.mark.parametrize("outcome", [ProbeState.FAILED, ProbeState.TIMED_OUT])
def test_failed_bootstrap_never_arms_idle_release(tmp_path: Path, outcome: ProbeState) -> None:
    clock = FakeClock()
    keeper, driver = make_keeper(tmp_path, clock), Driver()
    keeper.update(
        replace(
            keeper.status,
            capabilities=DriverCapabilities(
                inspection=True, readiness_probe=True, turn_activity=True
            ),
        )
    )

    def bootstrap(expected: ProbeState) -> None:
        driver.probe_state = expected
        assert keeper.schedule_probe(driver, keeper.native(), refresh=False) is ProbeState.PENDING
        assert keeper.probe is not None
        keeper.probe.result.result(timeout=2)
        keeper.settle_probe()
        assert keeper.status.probe is expected

    assert keeper.inspect(driver).idle_generation is None
    bootstrap(outcome)
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(300)
    assert keeper.inspect(driver).idle_generation is None
    keeper.release(driver, 0)
    assert keeper.status.phase is KeeperPhase.RUNNING
    assert driver.stops == 0

    bootstrap(ProbeState.SUCCEEDED)
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(299)
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(1)
    keeper.release(driver, 0)
    assert keeper.inspect(driver).phase is KeeperPhase.RELEASED


def test_driver_without_turn_activity_cannot_offer_idle_release(tmp_path: Path) -> None:
    clock = FakeClock()
    keeper, driver = make_keeper(tmp_path, clock), Driver()
    keeper.update(replace(keeper.status, capabilities=DriverCapabilities(inspection=True)))
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(300)
    assert keeper.inspect(driver).idle_generation is None
    keeper.release(driver, 0)
    assert driver.stops == 0


def test_idle_release_rechecks_generation_and_keeps_full_interval(tmp_path: Path) -> None:
    clock = FakeClock()
    keeper, driver = make_keeper(tmp_path, clock), Driver()
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(299)
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(1)
    assert keeper.inspect(driver).idle_generation == 0
    driver.activity = TurnActivity(1, True)
    keeper.release(driver, 0)
    assert driver.stops == 0
    clock.advance(900)
    assert keeper.inspect(driver).idle_generation is None
    driver.activity = TurnActivity(2, False)
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(300)
    keeper.release(driver, 2)
    assert keeper.status.phase is KeeperPhase.RELEASED
    assert driver.stops == 1


def test_operator_stop_skips_expiry_even_during_a_turn(tmp_path: Path) -> None:
    keeper, driver = make_keeper(tmp_path, FakeClock()), Driver()
    driver.activity = TurnActivity(1, True)
    keeper.dispatch(
        driver,
        {"operation": "stop", "proof": "test-proof", "attempt": asdict(keeper.auth.attempt)},
    )
    assert keeper.status.phase is KeeperPhase.STOPPED
    assert driver.stops == 1


@pytest.mark.parametrize("operation", ["release", "stop"])
def test_close_refuses_changed_identity_before_control_and_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    keeper, driver = make_keeper(tmp_path, FakeClock()), Driver()
    status = keeper.status
    process = ProcessIdentity(321, 1, "00000000-0000-4000-8000-000000000000")
    changed = replace(status, native_process=process)
    keeper.update(changed)
    client = KeeperClient(tmp_path, keeper.auth.attempt)
    monkeypatch.setattr(client, "snapshot", lambda: changed)

    close = partial(client.release, 0) if operation == "release" else client.stop
    with pytest.raises(KeeperError, match="identity changed"):
        close(expected=status.identity)

    with pytest.raises(KeeperError, match="identity changed"):
        keeper.dispatch(
            driver,
            {
                "operation": operation,
                "generation": 0,
                "proof": "test-proof",
                "attempt": asdict(keeper.auth.attempt),
                "expected_identity": asdict(status.identity),
            },
        )
    assert keeper.status.phase is KeeperPhase.RUNNING
    assert driver.stops == 0


def test_close_refuses_a_response_with_changed_native_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keeper = make_keeper(tmp_path, FakeClock())
    state = keeper.status
    client = KeeperClient(tmp_path, state.attempt)
    changed = replace(state, phase=KeeperPhase.RUNNING, native=NativeSession("foreign-session"))
    response = {"status": {**asdict(changed), "events": []}}
    monkeypatch.setattr(client, "_call", lambda *_args, **_kwargs: response)

    with pytest.raises(KeeperError, match="identity changed in response"):
        client.release(0, expected=state.identity)


def test_stale_idle_offer_cannot_relabel_an_unexpected_exit(tmp_path: Path) -> None:
    clock = FakeClock()
    keeper, driver = make_keeper(tmp_path, clock), Driver()
    keeper.inspect(driver)
    clock.advance(300)
    offer = keeper.inspect(driver)
    assert offer.idle_generation == 0
    keeper.update(replace(offer, phase=KeeperPhase.EXITED))
    keeper.release(driver, 0)
    assert keeper.status.phase is KeeperPhase.EXITED
    assert driver.stops == 0


def test_committed_work_wins_idle_admission_fence(tmp_path: Path) -> None:
    now = 1_000_000.0
    worker = "mzr-timer-test"
    ref = AttemptRef.fresh(worker)
    with closing(Store(tmp_path / "relay.db")) as store:
        env = envelope(mid(1), at=now, to=worker)
        store.insert_message(env, Status.QUEUED, now, next_attempt_at=now)
        assert not store.reserve_managed_close(ref, now, generation=7)
        assert not store.managed_closing(ref)
        assert store.reserve_managed_close(ref, now, generation=None)
        assert store.managed_closing(ref)
        assert store.get(env.source, env.id) is not None


def test_override_and_undrained_work_reset_the_idle_interval(tmp_path: Path) -> None:
    clock = FakeClock()
    keeper, driver = make_keeper(tmp_path, clock, seconds=20), Driver()
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(19)
    assert keeper.inspect(driver, drained=False).idle_generation is None
    clock.advance(20)
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(20)
    assert keeper.inspect(driver).idle_generation == 0


def test_concurrent_arrival_and_release_share_one_admission_boundary(tmp_path: Path) -> None:
    now = 1_000_000.0
    ref = AttemptRef.fresh("mzr-timer-test")
    path = tmp_path / "relay.db"
    gate = Barrier(2, timeout=3)
    env = envelope(mid(2), at=now, to=ref.worker_id)

    def arrival() -> None:
        with closing(Store(path)) as store:
            gate.wait()
            store.insert_message(env, Status.QUEUED, now, next_attempt_at=now)

    with closing(Store(path)) as store, ThreadPoolExecutor(max_workers=1) as pool:
        sent = pool.submit(arrival)
        gate.wait()
        reserved = store.reserve_managed_close(ref, now, generation=1)
        sent.result(timeout=3)
        pulled = store.pull_for(ref.worker_id, 10, now, attempt_id=ref.attempt_id)
        if reserved:
            queued = store.get(env.source, env.id)
            assert queued is not None
            assert queued.status is Status.QUEUED
            assert pulled == []
        else:
            assert [row.envelope.id for row in pulled] == [env.id]


class CloseClient(KeeperClient):
    releases: list[int]
    deferred: int

    def __init__(self, root: Path, ref: AttemptRef) -> None:
        super().__init__(root, ref)
        self.releases = []
        self.deferred = 0
        self.stops = 0

    def defer_idle(self, *, expected: KeeperIdentity | None = None) -> KeeperStatus:
        self.deferred += 1
        return KeeperStatus(self.attempt, KeeperPhase.RUNNING)

    def release(self, generation: int, *, expected: KeeperIdentity | None = None) -> KeeperStatus:
        self.releases.append(generation)
        return KeeperStatus(self.attempt, KeeperPhase.RELEASED)

    def stop(self, *, expected: KeeperIdentity | None = None) -> KeeperStatus:
        self.stops += 1
        return KeeperStatus(self.attempt, KeeperPhase.STOPPED)


def test_live_claim_defers_release_and_broker_restart_reads_admission_receipt(
    relay_home: Path,
) -> None:
    with ServiceRig(relay_home, extensions=(Board(), Notes())) as rig:
        deps = ManagedDeps(rig.paths, rig.store, rig.roster, rig.extensions, rig.clock)
        runtime = ManagedRuntime(deps)
        identity = runtime.identity
        ref = launch(identity, add_worker(identity, "first"), rig.home)
        now = rig.clock.now()
        with identity.records.connect() as db:
            db.execute(
                "INSERT INTO tasks(id, project, n, title, body, acceptance, state, creator, "
                "created_at, updated_at, assignee, attempt_id, lease_until) "
                "VALUES ('first-1', 'first', 1, 'title', 'body', 'test', 'in_progress', 'alice', "
                "?, ?, ?, ?, ?)",
                (now, now, ref.worker_id, ref.attempt_id, now + 30),
            )
        keeper = CloseClient(runtime.keeper_root, ref)
        due = KeeperStatus(ref, KeeperPhase.RUNNING, idle_generation=8)
        runtime._reconcile_close(keeper, due)
        assert keeper.deferred == 1
        assert keeper.releases == []
        assert not rig.store.managed_closing(ref)

        rig.clock.advance(300)
        assert rig.store.reserve_managed_close(ref, rig.clock.now(), generation=8)
        with closing(Store(rig.paths.db)) as reopened:
            recovered = ManagedRuntime(
                ManagedDeps(
                    rig.paths,
                    reopened,
                    rig.roster,
                    rig.extensions,
                    rig.clock,
                )
            )
            recovered._reconcile_close(keeper, due)
            assert keeper.releases == [8]


def test_pool_cannot_admit_a_profile_reassigned_to_another_zone(relay_home: Path) -> None:
    with ServiceRig(relay_home, extensions=(Board(), Notes())) as rig:
        configure_dispatch(rig)
        config_path = rig.paths.config_dir / "managed.toml"
        config = config_path.read_text().replace(
            'actions = ["dispatch"]', 'actions = ["dispatch", "pool_scale"]'
        )
        config_path.write_text(config)
        runtime = ManagedRuntime(
            ManagedDeps(rig.paths, rig.store, rig.roster, rig.extensions, rig.clock)
        )
        rig.service = RelayService(
            replace(
                rig.service._deps,
                managed=runtime.identity,
                managed_control=runtime.control,
                runtime=runtime,
            )
        )
        add_worker(runtime.identity, "first")
        pool = PoolKey("first", "build")
        runtime.control.pools.configure(pool, PoolSpec("build", 1, 2), scope=SCOPE)

        config_path.write_text(config.replace('zone = "personal"', 'zone = "company-b"'))
        conn, token = rig.connect("alice")
        with pytest.raises(RelayError, match="pool profile must match the project zone"):
            rig.call(
                conn,
                "managed_control",
                token=token,
                orchestrator_credential="alice-fixture-proof",
                action="pool_scale",
                args={
                    "project": pool.project,
                    "pool": pool.name,
                    "operation_id": new_id(),
                    "count": 1,
                },
            )
        runtime.reconcile(rig.service)
        assert runtime.supervisor.status(pool.project) == ()


@pytest.mark.parametrize("dispatch_gate", ["queued", "held", "approved"])
def test_pool_floor_notifies_exact_peers_and_drain_preserves_active_claim(
    relay_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    dispatch_gate: str,
) -> None:
    with ServiceRig(relay_home, extensions=(Board(), Notes())) as rig:
        configure_dispatch(rig)
        config_path = rig.paths.config_dir / "managed.toml"
        operator_key = rig.paths.config_dir / "operator.key"
        operator_key.touch(mode=0o600)
        operator_key.write_text("pool-operator-fixture\n")
        config_path.write_text(
            'operator_capability = "operator.key"\n'
            + config_path.read_text().replace(
                'actions = ["dispatch"]', 'actions = ["dispatch", "pool_scale"]'
            )
        )
        keepers: dict[AttemptRef, FakeKeeper] = {}

        def keeper(root: Path, ref: AttemptRef) -> FakeKeeper:
            return keepers.setdefault(ref, FakeKeeper(root, ref))

        runtime = ManagedRuntime(
            ManagedDeps(rig.paths, rig.store, rig.roster, rig.extensions, rig.clock, keeper)
        )
        monkeypatch.setattr(
            runtime.supervisor,
            "deps",
            replace(
                runtime.supervisor.deps,
                prepare=lambda request: PreparedWorkspace(
                    request.repository, request.repository, "base", None
                ),
            ),
        )
        rig.service = RelayService(
            replace(
                rig.service._deps,
                managed=runtime.identity,
                managed_control=runtime.control,
                runtime=runtime,
            )
        )
        worker = replace(
            WORKER,
            grants=GrantSet(
                actions=frozenset({WorkerAction.CLAIM, WorkerAction.UPDATE}),
            ),
        )
        key = PoolKey("first", "build")
        runtime.records.create_project(
            ProjectSpec(key.project, "Project", "repo", "personal"),
            workers=(worker,),
            scope=SCOPE,
            operation_id=new_id(),
        )
        spec = PoolSpec(worker.slot_key, 1, 2)
        settings = {
            "project": key.project,
            "pool": key.name,
            "template_slot": spec.template_slot,
            "minimum": spec.minimum,
            "maximum": spec.maximum,
            "enabled": spec.enabled,
            "expected_revision": 0,
            "operation_id": new_id(),
        }
        cli = rig.hello(client="cli")
        with pytest.raises(AuthError):
            rig.call(
                cli,
                "managed_human",
                action="pool_configure",
                args=settings,
                operator_credential="wrong-proof",
            )
        assert (
            rig.call(
                cli,
                "managed_human",
                action="pool_configure",
                args=settings,
                operator_credential="pool-operator-fixture",
            )["pool"]
            == key.name
        )
        other = PoolKey("other", key.name)
        runtime.records.create_project(
            ProjectSpec(other.project, "Other", "repo", "personal"),
            workers=(worker,),
            scope=SCOPE,
            operation_id=new_id(),
        )
        runtime.control.pools.configure(other, replace(spec, minimum=0), scope=SCOPE)

        # Reconciliation starts the floor without a scale or ordinary team start request.
        runtime.reconcile(rig.service)
        (warm,) = runtime.supervisor.status(key.project)
        ref = warm.attempt.ref
        assert warm.reason is None
        assert keepers[ref].starts == 1
        assert ref.worker_id in rig.service.effective_roster().agents
        alice, token = rig.connect("alice")
        for project, proof in (
            (key.project, "wrong-proof"),
            (other.project, "alice-fixture-proof"),
        ):
            with pytest.raises(RelayError, match="not authorized"):
                rig.call(
                    alice,
                    "managed_control",
                    token=token,
                    orchestrator_credential=proof,
                    action="pool_scale",
                    args={
                        "project": project,
                        "pool": key.name,
                        "count": 1,
                        "operation_id": new_id(),
                    },
                )
        scaled = rig.call(
            alice,
            "managed_control",
            token=token,
            orchestrator_credential="alice-fixture-proof",
            action="pool_scale",
            args={"project": key.project, "pool": key.name, "count": 1, "operation_id": new_id()},
        )
        assert len(scaled["jobs"]) == 1
        assert len(runtime.supervisor.status(key.project)) == 2
        runtime.reconcile(rig.service)
        assert sum(member.starts for member in keepers.values()) == 2
        assert runtime.control.pools.slots(other) == ()

        pooled = keepers[ref]
        with pooled.open_directory() as directory:
            credential = pooled.read_auth(directory).credential
        conn = rig.hello()
        pooled_token = register(
            rig, conn, ref, cwd=str(rig.paths.config_dir), managed_credential=credential
        )
        rig.call(conn, "peers", token=pooled_token)
        rig.call(conn, "mcp_ready", token=pooled_token)
        pooled.state = replace(pooled.state, probe=ProbeState.SUCCEEDED)
        runtime.reconcile(rig.service)
        assert runtime.supervisor.pool_status(key).availability.ready == 1

        close = CloseClient(runtime.keeper_root, ref)
        offered = KeeperStatus(ref, KeeperPhase.RUNNING, idle_generation=3)
        runtime._reconcile_close(close, offered)
        assert close.deferred == 1
        assert close.releases == []
        now = rig.clock.now()
        with runtime.records.connect() as db:
            db.executemany(
                "INSERT INTO tasks(id,project,n,title,body,acceptance,state,creator,created_at,"
                "updated_at) VALUES (?, 'first', ?, 'title', 'body', 'test', 'open', "
                "'alice', ?, ?)",
                [(f"first-{number}", number, now, now) for number in (1, 2, 3)],
            )
            db.execute(
                "UPDATE tasks SET assignee=?, attempt_id=?, lease_until=?, state='in_progress' "
                "WHERE id='first-1'",
                (ref.worker_id, ref.attempt_id, now + 900),
            )
        held = envelope(new_id(), to=ref.worker_id, at=now)
        zones = RouteZones("personal", "personal")
        rig.store.insert_message(held, Status.HELD, now, next_attempt_at=None, route_zones=zones)
        admitted = rig.call(
            alice,
            "managed_control",
            token=token,
            orchestrator_credential="alice-fixture-proof",
            action="dispatch",
            args={
                "project": key.project,
                "ticket_id": "first-3",
                "worker_id": ref.worker_id,
                "operation_id": new_id(),
            },
        )
        dispatch_id = str(admitted["message_id"])
        if dispatch_gate != "queued":
            with runtime.project_lock:
                assert runtime.control.drain(rig.service.dispatch_to_worker)
            with runtime.records.connect() as db:
                row = db.execute(
                    "SELECT state FROM managed_dispatch_outbox WHERE message_id=?", (dispatch_id,)
                ).fetchone()
                assert row["state"] == "processed"
            delivery = rig.store.get("alice", dispatch_id)
            assert delivery is not None
            assert delivery.status is Status.QUEUED
            # Exercise pool drain from each delivery state after Board dispatch admission.
            assert rig.store.update(
                "alice",
                dispatch_id,
                StatusChange(Status.HELD),
                now,
                expected=Status.QUEUED,
            )
            if dispatch_gate == "approved":
                approval = rig.call(
                    cli, "decide", id=dispatch_id, source="alice", decision="approve"
                )
                assert approval["status"] == Status.QUEUED
        disabled = {**settings, "enabled": False, "expected_revision": 1, "operation_id": new_id()}
        rig.call(
            cli,
            "managed_human",
            action="pool_configure",
            args=disabled,
            operator_credential="pool-operator-fixture",
        )
        with pytest.raises(RelayError, match="draining"):
            rig.call(cli, "decide", id=held.id, source=held.source, decision="approve")
        blocked = rig.store.get(held.source, held.id)
        assert blocked is not None
        assert blocked.status is Status.HELD
        assert (
            rig.call(cli, "decide", id=held.id, source=held.source, decision="deny")["status"]
            == Status.DENIED
        )
        ordinary = (
            envelope(new_id(), to=ref.worker_id, kind="inform", at=now),
            replace(envelope(new_id(), to=ref.worker_id, at=now), in_reply_to=new_id()),
        )
        for message in ordinary:
            rig.store.insert_message(
                message, Status.HELD, now, next_attempt_at=None, route_zones=zones
            )
            approved = rig.call(
                cli, "decide", id=message.id, source=message.source, decision="approve"
            )
            assert approved["status"] == Status.QUEUED
            assert rig.store.update(
                message.source, message.id, StatusChange(Status.ACKED), now, expected=Status.QUEUED
            )
            if message.ack_required:
                assert rig.store.finish_request(message.source, message.id, now)
        with pytest.raises(RelayError, match="draining"):
            rig.call(
                alice,
                "managed_control",
                token=token,
                orchestrator_credential="alice-fixture-proof",
                action="dispatch",
                args={
                    "project": key.project,
                    "ticket_id": "first-2",
                    "worker_id": ref.worker_id,
                    "operation_id": new_id(),
                },
            )
        with pytest.raises(RelayError, match="draining"):
            rig.call(
                cli,
                "send_as_user",
                id=new_id(),
                to=ref.worker_id,
                kind="request",
                body="New work after disable",
            )
        with pytest.raises(RelayError, match="draining"):
            rig.call(
                conn, "ext_call", token=pooled_token, tool="board_claim", args={"id": "first-2"}
            )
        if dispatch_gate == "queued":
            with runtime.project_lock:
                assert runtime.control.drain(rig.service.dispatch_to_worker)
        if dispatch_gate == "held":
            with pytest.raises(RelayError, match="draining"):
                rig.call(cli, "decide", id=dispatch_id, source="alice", decision="approve")
            with pytest.raises(RelayError, match="draining"):
                rig.call(
                    conn, "ext_call", token=pooled_token, tool="board_claim", args={"id": "first-3"}
                )
            with runtime.records.connect() as db:
                task = db.execute("SELECT state,assignee FROM tasks WHERE id='first-3'").fetchone()
                assert tuple(task) == ("open", None)
            assert (
                rig.call(cli, "decide", id=dispatch_id, source="alice", decision="deny")["status"]
                == Status.DENIED
            )
        else:
            assert (
                rig.call(
                    conn, "ext_call", token=pooled_token, tool="board_claim", args={"id": "first-3"}
                )["id"]
                == "first-3"
            )
            assert rig.store.update(
                "alice", dispatch_id, StatusChange(Status.ACKED), now, expected=Status.QUEUED
            )
        rig.call(
            conn,
            "ext_call",
            token=pooled_token,
            tool="board_update",
            args={"id": "first-1", "note": "Existing work report"},
        )
        runtime._reconcile_close(close, offered)
        assert close.deferred == 2
        with runtime.records.connect() as db:
            retained = db.execute(
                "SELECT assignee,lease_until FROM tasks WHERE id='first-1'"
            ).fetchone()
            assert retained["assignee"] == ref.worker_id
            assert retained["lease_until"] >= now + 900
            report = db.execute(
                "SELECT actor,note FROM task_events WHERE task='first-1' AND kind='note'"
            ).fetchone()
            assert tuple(report) == (ref.worker_id, "Existing work report")
            assert (
                db.execute("SELECT designated_worker FROM tasks WHERE id='first-2'").fetchone()[0]
                is None
            )
            db.execute(
                "UPDATE tasks SET state='done', lease_until=NULL WHERE id IN ('first-1','first-3')"
            )
        if dispatch_gate != "held":
            runtime._reconcile_close(close, offered)
            assert close.releases == []
            assert (
                rig.call(conn, "ack", token=pooled_token, id=dispatch_id, finished=True)["status"]
                == Status.FINISHED
            )
        runtime._reconcile_close(close, offered)
        assert close.releases == [3]


def test_operator_stop_overrides_pending_idle_and_survives_store_restart(relay_home: Path) -> None:
    with ServiceRig(relay_home, extensions=(Board(), Notes())) as rig:
        configure_dispatch(rig)
        config = rig.paths.config_dir / "managed.toml"
        key = rig.paths.config_dir / "operator.key"
        key.touch(mode=0o600)
        key.write_text("keeper-stop-test-proof\n")
        config.write_text('operator_capability = "operator.key"\n' + config.read_text())
        deps = ManagedDeps(rig.paths, rig.store, rig.roster, rig.extensions, rig.clock)
        runtime = ManagedRuntime(deps)
        identity = runtime.identity
        ref = launch(identity, add_worker(identity, "first"), rig.home)
        now = rig.clock.now()
        assert rig.store.reserve_managed_close(ref, now, generation=7)
        args = {
            "project": "first",
            "expected_revision": 0,
            "worker_id": ref.worker_id,
            "attempt_id": ref.attempt_id,
        }
        with pytest.raises(AuthError, match="operator capability"):
            runtime.operator("stop", args, "wrong-proof")
        assert runtime.operator("stop", args, "keeper-stop-test-proof")["status"] == "stopping"
        rig.store.cancel_idle_close(ref, 7)
        with closing(Store(rig.paths.db)) as reopened:
            recovered = ManagedRuntime(
                ManagedDeps(
                    rig.paths,
                    reopened,
                    rig.roster,
                    rig.extensions,
                    rig.clock,
                )
            )
            state = KeeperStatus(ref, KeeperPhase.RUNNING, idle_generation=7)
            keeper = CloseClient(recovered.keeper_root, ref)
            recovered._reconcile_close(keeper, state)
            assert keeper.stops == 1
            assert keeper.releases == []


def test_codex_activity_correlates_early_and_out_of_order_completions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = make_keeper(tmp_path, FakeClock()).request
    fake = tmp_path / "codex-stdio"
    fake.write_text(f"#!{sys.executable}\nimport sys\nsys.stdin.buffer.read()\n")
    fake.chmod(0o700)
    app = _AppServer(replace(request, profile=replace(request.profile, executable=fake)), {})
    app.thread_id = "same"

    def completed(turn_id: str, thread_id: str = "same") -> None:
        app._dispatch(
            {
                "method": "turn/completed",
                "params": {"threadId": thread_id, "turn": {"id": turn_id, "status": "completed"}},
            }
        )

    def early(_method: str, _params: Wire | None, _deadline: float) -> Wire:
        completed("early")
        return {"turn": {"id": "early"}}

    try:
        monkeypatch.setattr(app, "call", early)
        app.start_turn({}, time.monotonic() + 2)
        assert app.inspect().activity == TurnActivity(2, False)
        monkeypatch.setattr(app, "call", lambda *_: {"turn": {"id": "later"}})
        app.start_turn({}, time.monotonic() + 2)
        completed("early")
        completed("later", "different")
        assert app.inspect().activity == TurnActivity(4, True)
        completed("later")
        assert app.inspect().activity == TurnActivity(5, False)
    finally:
        app.close()


@pytest.mark.parametrize("generation", [7, None], ids=["idle-release", "explicit-stop"])
def test_closing_attempt_refuses_new_dispatch_and_preserves_committed_replay(
    relay_home: Path,
    generation: int | None,
) -> None:
    with ServiceRig(relay_home, extensions=(Board(), Notes())) as rig:
        configure_dispatch(rig)
        runtime = ManagedRuntime(
            ManagedDeps(
                rig.paths,
                rig.store,
                rig.roster,
                rig.extensions,
                rig.clock,
            )
        )
        rig.service = RelayService(
            replace(
                rig.service._deps,
                managed=runtime.identity,
                managed_control=runtime.control,
                runtime=runtime,
            )
        )
        spec = replace(
            WORKER,
            grants=GrantSet(
                actions=frozenset({WorkerAction.CLAIM}),
            ),
        )
        runtime.records.create_project(
            ProjectSpec("first", "first", "repo", "personal"),
            scope=SCOPE,
            operation_id=new_id(),
            workers=(spec,),
        )
        worker = runtime.records.team("first")[0].worker_id
        ref = launch(runtime.identity, worker, rig.home)
        now = rig.clock.now()
        with runtime.records.connect() as db:
            db.executemany(
                "INSERT INTO tasks(id,project,n,title,body,acceptance,state,creator,created_at,"
                "updated_at) VALUES "
                "(?, 'first', ?, 'title', 'body', 'test', 'open', 'alice', ?, ?)",
                [(f"first-{number}", number, now, now) for number in (1, 2)],
            )
        alice, token = rig.connect("alice")

        def dispatch(
            ticket: str, operation: str, *, proof: str = "alice-fixture-proof"
        ) -> dict[str, object]:
            return rig.call(
                alice,
                "managed_control",
                token=token,
                orchestrator_credential=proof,
                action="dispatch",
                args={
                    "project": "first",
                    "ticket_id": ticket,
                    "worker_id": worker,
                    "operation_id": operation,
                },
            )

        original_op, rejected_op = new_id(), new_id()
        original = dispatch("first-1", original_op)
        original_id = str(original["message_id"])
        delivery_status = Status.ACKED
        with runtime.project_lock:
            assert runtime.control.drain(rig.service.dispatch_to_worker)
            assert rig.store.update(
                "alice",
                original_id,
                StatusChange(Status.ACKED),
                now,
                expected=Status.QUEUED,
            )
            if generation is not None:
                assert not rig.store.reserve_managed_close(ref, now, generation=generation)
                assert rig.store.finish_request("alice", original_id, now)
                delivery_status = Status.FINISHED
            assert rig.store.reserve_managed_close(ref, now, generation=generation)

        def board_effects() -> list[tuple[object, ...]]:
            with runtime.records.connect() as db:
                return [
                    tuple(row)
                    for statement in (
                        "SELECT * FROM tasks ORDER BY id",
                        "SELECT * FROM task_events ORDER BY id",
                        "SELECT * FROM managed_mutations ORDER BY operation_id",
                        "SELECT * FROM managed_dispatch_outbox ORDER BY operation_id",
                    )
                    for row in db.execute(statement)
                ]

        snapshot, counts = board_effects(), rig.store.counts()
        last_event = rig.store.events_after(None, 1).last_seq
        with pytest.raises(RelayError, match="session is closing"):
            dispatch("first-2", rejected_op)
        assert board_effects() == snapshot
        assert rig.store.counts() == counts
        assert rig.store.events_after(None, 1).last_seq == last_event
        with pytest.raises(RelayError, match="not authorized"):
            dispatch("first-1", original_op, proof="wrong-proof")
        replay = dispatch("first-1", original_op)
        assert replay["message_id"] == original_id
        assert replay["delivery_status"] == delivery_status
        assert board_effects() == snapshot
        replacement = launch(runtime.identity, worker, rig.home)
        assert dispatch("first-2", rejected_op)["attempt_id"] == replacement.attempt_id


@pytest.mark.parametrize(
    "subtype",
    [
        "success",
        "error_during_execution",
        "error_max_turns",
        "error_max_budget_usd",
        "error_max_structured_output_retries",
    ],
)
def test_claude_activity_requires_replay_and_a_fresh_attributed_result(
    tmp_path: Path, subtype: str
) -> None:
    is_error = subtype != "success"
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as process:
        native = NativeSession("same", process.pid)
        stream = _Stream(process, native)
        driver = ClaudeDriver()
        driver._stream = stream

        def result(token: str, **fields: object) -> dict[str, object]:
            return {
                "type": "result",
                "session_id": "same",
                "uuid": str(uuid4()),
                "user_message_uuid": token,
                "is_error": is_error,
                "subtype": subtype,
                **fields,
            }

        def observe(frame: dict[str, object]) -> None:
            with stream.state:
                stream._observe(frame)

        def replay(token: str) -> None:
            observe(
                {
                    "type": "user",
                    "session_id": "same",
                    "isReplay": True,
                    "uuid": token,
                    "message": {"role": "user", "content": "fixture"},
                }
            )

        try:
            assert driver.inspect(native).activity is None
            with stream.state:
                stream.model = "claude-test"
            init: dict[str, object] = {
                "type": "system",
                "subtype": "init",
                "session_id": native.reference,
                "model": "claude-test",
                "apiKeySource": "ANTHROPIC_API_KEY",
                "permissionMode": "dontAsk",
            }
            observe({**init, "session_id": "different"})
            observe({**init, "model": "other-model"})
            assert driver.inspect(native).activity is None
            observe(init)

            accepted: list[str] = []
            first = stream.submit(
                "fixture work", time.monotonic() + 2, on_accept=lambda: accepted.append("first")
            )
            early = result(first.token)
            replay(str(uuid4()))
            observe(early)
            assert driver.inspect(native).activity == TurnActivity(1, True)
            assert accepted == []
            replay(first.token)
            replay(first.token)
            observe(early)
            observe(result(first.token, session_id="different"))
            observe(result(first.token, parent_tool_use_id="nested"))
            assert driver.inspect(native).activity == TurnActivity(1, True)
            assert accepted == ["first"]
            first_result = result(first.token)
            observe(first_result)
            assert driver.inspect(native).activity == TurnActivity(2, False)
            assert first.success is not is_error

            second = stream.submit("another turn", time.monotonic() + 2)
            replay(second.token)
            observe(first_result)
            observe({**first_result, "user_message_uuid": second.token})
            observe(result(first.token))
            observe(result(second.token, is_error=None))
            observe(result(second.token, uuid="invalid-uuid"))
            unattributed = result(second.token)
            del unattributed["user_message_uuid"]
            observe(unattributed)
            observe(result(second.token, subtype="unknown_terminal", result_index=1))
            observe(
                result(
                    second.token,
                    subtype="error_unknown_terminal",
                    user_message_uuids=[second.token],
                    result_index=2,
                )
            )
            assert driver.inspect(native).activity == TurnActivity(3, True)
            done = result(second.token, user_message_uuids=[second.token])
            del done["user_message_uuid"]
            observe(done)
            observe(done)
            assert driver.inspect(native).activity == TurnActivity(4, False)
            assert second.success is not is_error

            clock = FakeClock()
            keeper = make_keeper(tmp_path, clock)
            keeper.update(
                replace(
                    keeper.status,
                    native=native,
                    probe=ProbeState.SUCCEEDED,
                    capabilities=DriverCapabilities(
                        inspection=True, readiness_probe=True, turn_activity=True
                    ),
                )
            )
            assert keeper.inspect(driver).idle_generation is None
            clock.advance(299)
            assert keeper.inspect(driver).idle_generation is None
            clock.advance(1)
            keeper.release(driver, 4)
            assert keeper.status.phase is KeeperPhase.RELEASED
        finally:
            process.terminate()
