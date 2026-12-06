"""Zone enforcement where messages enter or leave Relay's queue."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from mz_relay.delivery import DeliveryEngine, DeliveryJob, EngineDeps
from mz_relay.envelope import Status
from mz_relay.errors import RelayError
from mz_relay.roster import Harness
from mz_relay.store import StatusChange
from relay_rig import BOB_SOCKET, ServiceRig

ROUTES = """
[policy.zone_routes.company-a]
personal = "hold"

[policy.zone_routes.personal]
company-a = "hold"
"""


def agent(name: str, zone: str, *, local: bool = False) -> str:
    return f"""
[agents.{name}]
harness = "opencode"
label = "corporate"
zone = "{zone}"
local = {str(local).lower()}
role = "reviewer"
description = "Reviews changes."
"""


@pytest.fixture
def zones(relay_home: Path) -> Iterator[ServiceRig]:
    with ServiceRig(relay_home) as rig:
        rig.write_roster(
            "version = 1\n"
            + ROUTES
            + agent("alice", "company-a")
            + agent("bob", "company-b")
            + agent("personal", "personal")
            + agent("personal-helper", "personal")
            + agent("local-a", "company-a", local=True)
            + agent("local-b", "company-b", local=True)
        )
        yield rig


@pytest.mark.parametrize(("company", "local"), [("alice", "local-a"), ("bob", "local-b")])
def test_local_session_can_reply_within_its_zone_only(
    zones: ServiceRig, company: str, local: str
) -> None:
    cloud_conn, cloud_token = zones.connect(company)
    local_conn, local_token = zones.connect(local)
    request = zones.send(cloud_conn, cloud_token, local)
    assert request["status"] == "queued"
    assert len(zones.call(local_conn, "inbox", token=local_token)["messages"]) == 1
    reply = zones.send(local_conn, local_token, company, kind="reply", in_reply_to=request["id"])
    assert reply["status"] == "queued"
    other = "bob" if company == "alice" else "alice"
    with pytest.raises(RelayError, match="zone"):
        zones.send(local_conn, local_token, other, kind="reply", in_reply_to=request["id"])
    with pytest.raises(RelayError, match="zone"):
        zones.send(cloud_conn, cloud_token, other)


@pytest.mark.parametrize(("source", "target"), [("alice", "personal"), ("personal", "alice")])
def test_approval_releases_a_cross_zone_hold(zones: ServiceRig, source: str, target: str) -> None:
    conn, token = zones.connect(source)
    target_conn, target_token = zones.connect(target)
    held = zones.send(conn, token, target)
    assert held["status"] == "held"
    assert zones.call(target_conn, "inbox", token=target_token)["messages"] == []
    cli = zones.hello(client="cli")
    zones.call(cli, "decide", id=held["id"], source=source, decision="approve")
    assert len(zones.call(target_conn, "inbox", token=target_token)["messages"]) == 1


def test_deny_rule_blocks_approval_of_an_existing_hold(zones: ServiceRig) -> None:
    conn, token = zones.connect("alice")
    held = zones.send(conn, token, "personal")
    roster = zones.roster_path.read_text()
    zones.write_roster(roster.replace('personal = "hold"', 'personal = "deny"'))
    cli = zones.hello(client="cli")
    with pytest.raises(RelayError, match="zone"):
        zones.call(cli, "decide", id=held["id"], source="alice", decision="approve")


@pytest.mark.parametrize("transport", ["push", "inbox", "rewake"])
@pytest.mark.parametrize("updated_rule", ["deny", "hold"])
def test_tightened_rule_blocks_already_queued_delivery(
    zones: ServiceRig, transport: str, updated_rule: str
) -> None:
    roster = zones.roster_path.read_text()
    zones.write_roster(roster.replace('personal = "hold"', 'personal = "allow"'))
    conn, token = zones.connect("alice")
    target, target_token = zones.connect("personal", delivery=BOB_SOCKET)
    request = zones.send(conn, token, "personal")
    assert request["status"] == "queued"
    zones.write_roster(roster.replace('personal = "hold"', f'personal = "{updated_rule}"'))

    if transport == "push":
        engine = DeliveryEngine(
            EngineDeps(
                store=zones.store,
                roster=zones.service.effective_roster,
                adapters={Harness.OPENCODE: zones.adapter},
                clock=zones.clock,
            )
        )
        engine.run_once(Harness.OPENCODE)
        assert zones.adapter.delivered == []
    elif transport == "inbox":
        assert zones.call(target, "inbox", token=target_token)["messages"] == []
    else:
        helper, helper_token = zones.connect("personal-helper")
        backup = zones.send(helper, helper_token, "personal")
        for source, sent in (("alice", request), ("personal-helper", backup)):
            assert zones.store.update(
                source,
                sent["id"],
                StatusChange(Status.FALLBACK),
                zones.clock.now(),
                expected=Status.QUEUED,
            )
        response = zones.call(target, "wait", token=target_token, session_id="s-1", timeout_s=1)
        assert response["message"]["envelope"]["id"] == backup["id"]
    row = zones.store.get("alice", request["id"])
    assert row is not None
    assert row.status is Status.DENIED


def test_queued_message_cannot_follow_both_peers_to_a_new_zone(zones: ServiceRig) -> None:
    alice, alice_token = zones.connect("alice")
    local, local_token = zones.connect("local-a")
    request = zones.send(alice, alice_token, "local-a")
    roster = zones.roster_path.read_text()
    zones.write_roster(roster.replace('zone = "company-a"', 'zone = "company-b"'))

    with pytest.raises(RelayError, match="different zone"):
        zones.call(local, "inbox", token=local_token)
    fresh, fresh_token = zones.connect("local-a")
    assert zones.call(fresh, "inbox", token=fresh_token)["messages"] == []
    row = zones.store.get("alice", request["id"])
    assert row is not None
    assert row.status is Status.DENIED


def test_push_reloads_policy_between_queued_messages(zones: ServiceRig) -> None:
    roster = zones.roster_path.read_text()
    zones.write_roster(roster.replace('personal = "hold"', 'personal = "allow"'))
    conn, token = zones.connect("alice")
    zones.connect("personal", delivery=BOB_SOCKET)
    first = zones.send(conn, token, "personal")
    second = zones.send(conn, token, "personal")

    def revoke(job: DeliveryJob) -> None:
        zones.write_roster(roster.replace('personal = "hold"', 'personal = "deny"'))

    zones.adapter.on_deliver = revoke
    engine = DeliveryEngine(
        EngineDeps(
            store=zones.store,
            roster=zones.service.effective_roster,
            adapters={Harness.OPENCODE: zones.adapter},
            clock=zones.clock,
        )
    )
    engine.run_once(Harness.OPENCODE)
    assert [job.message.envelope.id for job in zones.adapter.delivered] == [first["id"]]
    row = zones.store.get("alice", second["id"])
    assert row is not None
    assert row.status is Status.DENIED
