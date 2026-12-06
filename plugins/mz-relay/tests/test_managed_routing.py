"""Scoped routing and delivery outcomes across managed attempt replacement."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace

import pytest
from mz_relay.delivery import (
    CONFIRM_EVERY_S,
    DeliveryEngine,
    DeliveryJob,
    DeliveryResult,
    EngineDeps,
    Outcome,
)
from mz_relay.envelope import Status
from mz_relay.errors import PolicyViolation, RelayError
from mz_relay.identity import ManagedIdentity
from mz_relay.ids import new_id
from mz_relay.managed.config import ControlSelection, load_managed_config
from mz_relay.managed.contracts import ControlAction
from mz_relay.roster import Harness
from mz_relay.service import ManagedControlCall, ProjectDispatch
from mz_relay.store import StatusChange
from relay_rig import ServiceRig
from test_managed_identity import SCOPE, WORKER, add_worker, compose_service, launch, register
from test_managed_identity import managed_rig as managed_rig


def configure_dispatch(
    rig: ServiceRig, *, principal: str = "alice", zone: str = "personal"
) -> None:
    root = rig.paths.config_dir
    runner = root / "runner"
    runner.touch(mode=0o700)
    proof = root / f"{principal}.key"
    proof.write_text(f"{principal}-fixture-proof\n")
    proof.chmod(0o600)
    config = root / "managed.toml"
    config.write_text(f"""
executable_roots = ["{root}"]
[repositories]
repo = "{root}"
[profiles.test]
harness = "opencode"
executable = "{runner}"
account = "fixture"
model = "fixture"
label = "personal"
zone = "{zone}"
tools = "full"
scope = "workspace"
[orchestrators.{principal}]
capability = "{principal}.key"
projects = ["first"]
profiles = ["test"]
repositories = ["repo"]
actions = ["dispatch"]
""")
    config.chmod(0o600)


def test_directional_edges_and_dedupe_follow_current_scope(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    configure_dispatch(rig)
    identity.config = lambda: load_managed_config(rig.paths)
    first = add_worker(identity, "first")
    second = add_worker(identity, "second")
    caller, alice = rig.connect("alice")
    bob_conn, bob = rig.connect("bob")
    msg_id = new_id()

    roster = rig.service.effective_roster()
    assert roster.get("alice").may_send_to == {"bob", "carol", first}
    assert roster.get(first).may_send_to == set()
    peers = rig.call(caller, "peers", token=alice)["agents"]
    assert {p["name"] for p in peers if p["may_receive_from_me"]} == {"bob", "carol", first}
    assert rig.send(caller, alice, first, id=msg_id)["status"] == "queued"
    assert rig.send(caller, alice, first, id=msg_id)["id"] == msg_id
    with pytest.raises(RelayError, match="different message"):
        rig.send(caller, alice, first, id=msg_id, context_id=msg_id)
    with pytest.raises(PolicyViolation, match="may not send"):
        rig.send(caller, alice, second)
    with pytest.raises(PolicyViolation, match="may not send"):
        rig.send(bob_conn, bob, first)

    dispatch = ProjectDispatch("alice", "first", first, new_id(), "named work")
    assert rig.service.dispatch_to_worker(dispatch)["status"] == "queued"
    assert rig.service.dispatch_to_worker(dispatch)["id"] == dispatch.message_id
    with pytest.raises(PolicyViolation, match="project"):
        rig.service.dispatch_to_worker(replace(dispatch, project="second"))

    (rig.paths.config_dir / "alice.key").unlink()
    with pytest.raises(PolicyViolation, match="may not send"):
        rig.service.dispatch_to_worker(dispatch)
    with pytest.raises(PolicyViolation, match="may not send"):
        rig.send(caller, alice, first, id=msg_id)
    assert rig.send(caller, alice, "bob")["status"] == "queued"


def test_worker_peer_grants_cannot_cross_projects(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    configure_dispatch(rig)
    identity.config = lambda: load_managed_config(rig.paths)
    first = add_worker(identity, "first")
    second = add_worker(identity, "second")
    reviewer = replace(WORKER, slot_key="review")
    identity.records.save_team(
        "first", (WORKER, reviewer), expected_revision=0, scope=SCOPE, operation_id="reviewer"
    )
    peer = next(w.worker_id for w in identity.records.team("first") if w.slot_key == "review")
    granted = replace(WORKER, grants=replace(WORKER.grants, send_peers=frozenset({peer, second})))
    identity.records.save_team(
        "first", (granted, reviewer), expected_revision=1, scope=SCOPE, operation_id="grant-peer"
    )
    conn = rig.hello()
    token = register(rig, conn, launch(identity, first, rig.home))
    assert rig.send(conn, token, peer)["status"] == "queued"
    with pytest.raises(PolicyViolation, match="may not send"):
        rig.send(conn, token, second)

    identity.records.save_team(
        "first", (WORKER, reviewer), expected_revision=2, scope=SCOPE, operation_id="revoke-peer"
    )
    with pytest.raises(PolicyViolation, match="may not send"):
        rig.send(conn, token, peer)


@pytest.mark.parametrize("missing", [True, False])
def test_invalid_profile_disables_peer_routes(
    managed_rig: tuple[ServiceRig, ManagedIdentity], missing: bool
) -> None:
    rig, identity = managed_rig
    configure_dispatch(rig)
    config = load_managed_config(rig.paths)
    assert config is not None
    profile = config.profiles["test"]
    reviewer = replace(WORKER, slot_key="review", profile_id="review")
    first = add_worker(identity, "first")
    identity.records.save_team(
        "first", (WORKER, reviewer), expected_revision=0, scope=SCOPE, operation_id="reviewer"
    )
    peer = next(w.worker_id for w in identity.records.team("first") if w.slot_key == "review")
    builder = replace(WORKER, grants=replace(WORKER.grants, send_peers=frozenset({"bob", peer})))
    reviewer = replace(reviewer, grants=replace(reviewer.grants, send_peers=frozenset({first})))
    identity.records.save_team(
        "first", (builder, reviewer), expected_revision=1, scope=SCOPE, operation_id="grant-peer"
    )
    profiles = {"test": profile, "review": replace(profile, id="review")}
    identity.config = lambda: replace(config, profiles=profiles)
    roster = rig.service.effective_roster()
    assert roster.get(first).may_send_to == {"bob", peer}
    assert roster.get(peer).may_send_to == {first}

    if missing:
        del profiles["test"]
    else:
        profiles["test"] = replace(profile, harness=Harness.PI)
    roster = rig.service.effective_roster()
    assert first not in roster.agents
    assert roster.get(peer).may_send_to == set()
    assert first not in roster.get("alice").may_send_to


def test_live_attempt_cannot_inherit_a_changed_profile_zone(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    configure_dispatch(rig)
    config = load_managed_config(rig.paths)
    assert config is not None
    profiles = dict(config.profiles)
    identity.config = lambda: replace(config, profiles=profiles)
    worker = add_worker(identity, "first")
    attempt = launch(identity, worker, rig.home)
    conn = rig.hello()
    token = register(rig, conn, attempt)
    assert rig.service.effective_roster().get(worker).zone == "personal"

    profiles["test"] = replace(profiles["test"], zone="company-b")
    assert worker not in rig.service.effective_roster().agents
    with pytest.raises(RelayError, match="attempt"):
        rig.call(conn, "inbox", token=token)
    with pytest.raises(RelayError, match="attempt"):
        register(rig, rig.hello(), attempt)

    with pytest.raises(RelayError, match="zone does not match project"):
        launch(identity, worker, rig.home, zone="company-b")
    profiles["test"] = replace(profiles["test"], zone="personal")
    replacement = launch(identity, worker, rig.home)
    assert register(rig, rig.hello(), replacement)
    assert rig.service.effective_roster().get(worker).zone == "personal"


def test_foreign_profile_never_inherits_project_access_from_a_peer_grant(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    configure_dispatch(rig, principal="carol", zone="company-a")
    path = rig.paths.config_dir / "managed.toml"
    raw = path.read_text().replace('profiles = ["test"]', 'profiles = ["test", "review"]')
    profile = raw[raw.index("[profiles.test]") : raw.index("[orchestrators.carol]")]
    path.write_text(
        raw
        + profile.replace("profiles.test", "profiles.review").replace(
            'zone = "company-a"', 'zone = "company-b"'
        )
    )
    first = add_worker(identity, "first", zone="company-a")
    reviewer = replace(WORKER, slot_key="review", profile_id="review")
    identity.records.save_team(
        "first", (WORKER, reviewer), expected_revision=0, scope=SCOPE, operation_id="reviewer"
    )
    peer = next(w.worker_id for w in identity.records.team("first") if w.slot_key == "review")
    grants = replace(WORKER.grants, send_peers=frozenset({"carol", peer}))
    identity.records.save_team(
        "first",
        (replace(WORKER, grants=grants), reviewer),
        expected_revision=1,
        scope=SCOPE,
        operation_id="grant-peer",
    )
    attempt_a = launch(identity, first, rig.home, zone="company-a")
    assert peer not in rig.service.effective_roster().agents
    with pytest.raises(RelayError, match="zone does not match project"):
        launch(identity, peer, rig.home, zone="company-b")
    conn = rig.hello()
    token = register(rig, conn, attempt_a)
    assert rig.send(conn, token, "carol")["status"] == "queued"
    with pytest.raises(PolicyViolation, match="not in the roster"):
        rig.send(conn, token, peer)

    dispatch = ProjectDispatch("carol", "first", first, new_id(), "work", attempt_a.attempt_id)
    assert rig.service.dispatch_to_worker(dispatch)["status"] == "queued"
    forbidden = replace(dispatch, worker=peer, message_id=new_id(), attempt_id=None)
    with pytest.raises(PolicyViolation, match="project"):
        rig.service.dispatch_to_worker(forbidden)


@pytest.mark.parametrize("phase", ["deliver", "confirm"])
def test_replacement_in_flight_cannot_finish_delivery(
    managed_rig: tuple[ServiceRig, ManagedIdentity], monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    rig, identity = managed_rig
    worker = add_worker(identity, "first")
    first = launch(identity, worker, rig.home)
    register(rig, rig.hello(client="opencode"), first, delivery={"socket": "old"})
    msg_id = rig.call(
        rig.hello(client="cli"),
        "send_as_user",
        id=new_id(),
        to=worker,
        kind="request",
        body="work",
    )["id"]
    engine = DeliveryEngine(
        EngineDeps(
            rig.store, rig.service.effective_roster, {Harness.OPENCODE: rig.adapter}, rig.clock
        )
    )
    outcome = rig.adapter.deliver if phase == "deliver" else rig.adapter.confirm
    fresh = None

    def replacing(job: DeliveryJob) -> DeliveryResult:
        nonlocal fresh
        fresh = launch(identity, worker, rig.home)
        register(rig, rig.hello(client="opencode"), fresh, delivery={"socket": "new"})
        return outcome(job)

    monkeypatch.setattr(rig.adapter, phase, replacing)
    if phase == "confirm":
        rig.adapter.outcomes.append(DeliveryResult(Outcome.HANDED_OFF))
        engine.run_once(Harness.OPENCODE)
        handed_off = rig.store.get("user", msg_id)
        assert handed_off is not None
        assert handed_off.status is Status.HANDED_OFF
        rig.clock.advance(CONFIRM_EVERY_S)
    engine.run_once(Harness.OPENCODE)
    row = rig.store.get("user", msg_id)
    assert row is not None
    assert row.status is Status.QUEUED

    monkeypatch.undo()
    engine.run_once(Harness.OPENCODE)
    assert [job.binding.data["socket"] for job in rig.adapter.delivered] == ["old", "new"]
    row = rig.store.get("user", msg_id)
    assert row is not None
    assert row.status is Status.DELIVERED
    assert fresh is not None
    conn = rig.hello()
    token = register(rig, conn, fresh)
    assert rig.call(conn, "ack", token=token, id=msg_id)["status"] == "acked"


def test_managed_ack_notifies_after_releasing_attempt_fence(
    managed_rig: tuple[ServiceRig, ManagedIdentity], monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, identity = managed_rig
    worker = add_worker(identity, "first")
    attempt = launch(identity, worker, rig.home)
    conn = rig.hello()
    token = register(rig, conn, attempt)
    msg_id = new_id()
    rig.call(
        rig.hello(client="cli"), "send_as_user", id=msg_id, to=worker, kind="request", body="work"
    )
    assert rig.store.update(
        "user", msg_id, StatusChange(Status.DELIVERED), rig.clock.now(), expected=Status.QUEUED
    )

    original_fence = identity.fence
    held = False

    @contextmanager
    def fence(name: str) -> Iterator[str | None]:
        nonlocal held
        with original_fence(name) as current:
            held = True
            try:
                yield current
            finally:
                held = False

    observed: list[bool] = []
    monkeypatch.setattr(identity, "fence", fence)
    monkeypatch.setattr(rig.service, "_notify", lambda: observed.append(held))
    assert rig.call(conn, "ack", token=token, id=msg_id)["status"] == "acked"
    assert observed == [False]


def test_binding_rechecks_liveness_of_roster_snapshot(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    worker = add_worker(identity, "first")
    attempt = launch(identity, worker, rig.home)
    register(rig, rig.hello(client="opencode"), attempt, delivery={"socket": "stale"})
    rig.call(
        rig.hello(client="cli"),
        "send_as_user",
        id=new_id(),
        to=worker,
        kind="request",
        body="work",
    )
    snapshot = rig.service.effective_roster()
    rig.adapter.roster_binding = True
    launch(identity, worker, rig.home)
    engine = DeliveryEngine(
        EngineDeps(rig.store, lambda: snapshot, {Harness.OPENCODE: rig.adapter}, rig.clock)
    )
    engine.run_once(Harness.OPENCODE)
    assert not rig.adapter.delivered


def test_control_hook_reauthorizes_canonical_scope(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    configure_dispatch(rig)
    identity.config = lambda: load_managed_config(rig.paths)
    add_worker(identity, "first")
    principal_calls: list[str] = []

    class Control:
        def select(
            self, action: ControlAction, arguments: Mapping[str, object]
        ) -> ControlSelection:
            return ControlSelection(
                action, str(arguments["project"]), "repo", frozenset({"test"}), zone="personal"
            )

        def dispatch(self, call: ManagedControlCall) -> dict[str, object]:
            call.scope.require(call.selection)
            principal_calls.append(call.scope.principal)
            return {"queued": True}

    rig.service = compose_service(rig, identity, Control())
    caller, token = rig.connect("alice")
    since = rig.call(caller, "watch")["last_seq"]
    args = {"action": "dispatch", "args": {"project": "first"}, "token": token}
    with pytest.raises(RelayError, match="not authorized"):
        rig.call(caller, "managed_control", **args, orchestrator_credential="invalid-proof")
    proof = "alice-fixture-proof"
    assert rig.call(caller, "managed_control", **args, orchestrator_credential=proof) == {
        "queued": True
    }
    assert principal_calls == ["alice"]
    events = rig.call(caller, "watch", since=since)["events"]
    assert [(event["kind"], event["ext"], event["agent"]) for event in events] == [
        ("ext", "managed", "alice")
    ]
    (rig.paths.config_dir / "alice.key").unlink()
    with pytest.raises(RelayError, match="not authorized"):
        rig.call(caller, "managed_control", **args, orchestrator_credential=proof)
    assert principal_calls == ["alice"]


def test_stale_outcome_cannot_requeue_a_claim_owned_by_the_replacement(
    managed_rig: tuple[ServiceRig, ManagedIdentity], monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, identity = managed_rig
    worker = add_worker(identity, "first")
    first = launch(identity, worker, rig.home)
    register(rig, rig.hello(client="opencode"), first, delivery={"socket": "old"})
    msg_id = new_id()
    rig.call(
        rig.hello(client="cli"),
        "send_as_user",
        id=msg_id,
        to=worker,
        kind="request",
        body="work",
    )
    engine = DeliveryEngine(
        EngineDeps(
            rig.store, rig.service.effective_roster, {Harness.OPENCODE: rig.adapter}, rig.clock
        )
    )

    def replaced(job: DeliveryJob) -> DeliveryResult:
        assert job.attempt_id == first.attempt_id
        claim = rig.store.get("user", msg_id)
        assert claim is not None
        assert claim.delivery_attempt_id == first.attempt_id
        next_attempt = launch(identity, worker, rig.home)
        # Model recovery and a new claimant winning before this old adapter returns.
        now = rig.clock.now()
        # Legacy managed claims recorded the attempt ID without a route marker.
        assert rig.store.update(
            "user",
            msg_id,
            StatusChange(
                Status.DELIVERING,
                reason=None,
                lease_until=claim.lease_until,
                delivery_attempt_id=claim.delivery_attempt_id,
            ),
            now,
            expected=Status.DELIVERING,
            expected_attempt=first.attempt_id,
        )
        assert engine.recover() == 1
        assert rig.store.update(
            "user",
            msg_id,
            StatusChange(Status.DELIVERING, delivery_attempt_id=next_attempt.attempt_id),
            now,
            expected=Status.QUEUED,
        )
        return DeliveryResult(Outcome.CONFIRMED)

    monkeypatch.setattr(rig.adapter, "deliver", replaced)
    engine.run_once(Harness.OPENCODE)
    row = rig.store.get("user", msg_id)
    assert row is not None
    assert row.status is Status.DELIVERING
    assert row.delivery_attempt_id != first.attempt_id
