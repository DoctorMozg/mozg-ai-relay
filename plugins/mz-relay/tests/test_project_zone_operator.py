"""Operator authentication for cross-zone project views."""

from __future__ import annotations

from pathlib import Path

import pytest
from mz_relay.envelope import Status
from mz_relay.errors import AuthError, RelayError
from mz_relay.ext.board import Board
from mz_relay.ext.notes import Notes
from mz_relay.identity import ManagedIdentity
from mz_relay.roster import BOARD_SIGNAL_SOURCE
from relay_rig import ServiceRig, envelope, mid
from test_managed_identity import add_worker
from test_managed_identity import managed_rig as managed_rig


@pytest.mark.parametrize(("extension", "action"), [("board", "overview"), ("notes", "list")])
def test_project_operator_reads_require_the_capability(
    relay_home: Path, extension: str, action: str
) -> None:
    with ServiceRig(relay_home, extensions=(Board(), Notes())) as rig:
        conn = rig.hello(client="cli")
        with pytest.raises(AuthError):
            rig.call(conn, "ext_human", ext=extension, action=action, args={})

        result = rig.call(
            conn,
            "ext_human",
            ext=extension,
            action=action,
            args={},
            operator_credential=rig.project_operator(),
        )
        assert result["projects"] == []


def test_operator_views_both_zones_and_message_approval_grants_no_project_access(
    relay_home: Path,
) -> None:
    with ServiceRig(relay_home, extensions=(Board(), Notes())) as rig:
        operator = rig.hello(client="cli")
        proof = rig.project_operator()
        for name, zone in (("studio", "personal"), ("client", "company-a")):
            rig.call(
                operator,
                "ext_human",
                ext="board",
                action="create_project",
                args={"name": name, "zone": zone},
                operator_credential=proof,
            )
        alice, personal = rig.connect("alice")
        carol, company = rig.connect("carol")
        ticket = rig.call(
            alice,
            "ext_call",
            token=personal,
            tool="board_post",
            args={"project": "studio", "title": "Prototype", "body": "Draft", "acceptance": "Read"},
        )["id"]
        note = {"project": "studio", "title": "Sketch", "body": "Use the blue draft"}
        rig.call(alice, "ext_call", token=personal, tool="notes_add", args=note)
        message = rig.send(carol, company, "alice")
        assert message["status"] == "held"
        rig.call(operator, "decide", source="carol", id=message["id"], decision="approve")

        view = rig.call(carol, "ext_call", token=company, tool="board_list", args={})
        assert "studio" not in view["text"]
        assert "client" in view["text"]
        for tool, arguments in (
            ("board_get", {"id": ticket}),
            ("notes_search", {"project": "studio"}),
            ("notes_add", note),
        ):
            with pytest.raises(RelayError) as refused:
                rig.call(carol, "ext_call", token=company, tool=tool, args=arguments)
            assert refused.value.code == "not_found"

        overview = rig.call(
            operator,
            "ext_human",
            ext="board",
            action="overview",
            args={},
            operator_credential=proof,
        )
        assert {p["name"] for p in overview["projects"]} == {"studio", "client"}


@pytest.mark.parametrize(
    ("source", "recipient", "body"),
    [
        (BOARD_SIGNAL_SOURCE, "bob", "planner-notice:studio-1:123"),
        ("alice", "mzr-test", "Ticket: studio-1"),
    ],
)
def test_project_message_details_require_operator_proof(
    rig: ServiceRig, source: str, recipient: str, body: str
) -> None:
    now = rig.clock.now()
    message = envelope(mid(1), source=source, to=recipient, body=body, at=now)
    rig.store.insert_message(message, Status.QUEUED, now, next_attempt_at=now)
    operator = rig.hello(client="cli")
    assert rig.call(operator, "log")["messages"][0]["preview"] == ""
    with pytest.raises(AuthError):
        rig.call(operator, "message", source=source, id=message.id)
    proof = rig.project_operator()
    assert rig.call(operator, "log", operator_credential=proof)["messages"][0]["preview"] == body
    details = rig.call(operator, "message", source=source, id=message.id, operator_credential=proof)
    assert details["envelope"]["body"] == body


def test_foreign_and_unsigned_peer_cards_hide_managed_project_details(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    worker = add_worker(identity, "studio")
    alice, personal = rig.connect("alice")
    carol, company = rig.connect("carol")
    own = rig.call(alice, "peers", token=personal)["agents"]
    assert next(p for p in own if p["name"] == worker)["description"].startswith("studio/")
    for view in (rig.call(carol, "peers", token=company), rig.call(rig.hello(), "peers")):
        card = next(p for p in view["agents"] if p["name"] == worker)
        assert card["description"] == ""
        assert card["role"] == "managed worker"
