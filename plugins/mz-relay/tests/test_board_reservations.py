"""The operator's durable static Board reservations."""

from __future__ import annotations

from contextlib import closing

import pytest
from mz_relay.errors import RelayError
from mz_relay.ext.board import Board
from mz_relay.extensions import Extensions
from test_board import BoardRig
from test_board import b as b


def test_reservation_survives_board_reopen_and_preserves_exact_claim(b: BoardRig) -> None:
    ticket = b.post()
    other = b.post(priority=10)
    args = {"project": "web", "id": ticket, "agent": "bob", "operation_id": "reserve-1"}

    assert b.human("reserve", **args) == b.human("reserve", **args)
    assert b.state(ticket) == "open"
    assert not b.rig.store.log(None, 10)
    assert b.tool("alice", "reservation")["reservation"] is None
    assert b.refused("alice", "claim", id=ticket).code == "conflict"
    with pytest.raises(RelayError, match="already designated"):
        b.human("reserve", **{**args, "agent": "dave", "operation_id": "reserve-2"})
    with pytest.raises(RelayError, match="already used"):
        b.human("reserve", **{**args, "id": other})

    with closing(Extensions((Board(),), b.rig.paths.state_dir / "ext")) as reopened:
        worker = b.rig.roster.current().agents["bob"]
        result = reopened.call(worker, "board_reservation", {}, b.rig.clock.now())
    assert result["reservation"] == {
        "project": "web",
        "ticket_id": ticket,
        "worker": "bob",
        "operation_id": "reserve-1",
    }
    assert b.tool("bob", "claim", id=ticket)["id"] == ticket
    assert b.state(other) == "open"
    assert b.tool("bob", "reservation")["reservation"] is None
    with pytest.raises(RelayError, match="no longer eligible"):
        b.human("reserve", **args)


def test_reservation_rejects_ineligible_ticket_or_worker(b: BoardRig) -> None:
    ticket = b.post()
    blocked = b.post(depends_on=[ticket])
    args = {"project": "web", "id": ticket, "agent": "bob", "operation_id": "reserve-1"}
    conn, _ = b.tokens["alice"]
    with pytest.raises(RelayError) as denied:
        b.rig.call(conn, "ext_human", ext="board", action="reserve", args=args)
    assert denied.value.code == "not_allowed"
    for changes, code in (
        ({"project": "other"}, "not_found"),
        ({"agent": "missing"}, "not_allowed"),
        ({"agent": "frank"}, "not_allowed"),
        ({"id": blocked}, "conflict"),
    ):
        with pytest.raises(RelayError) as caught:
            b.human("reserve", **{**args, **changes})
        assert caught.value.code == code
    b.tool("alice", "claim", id=ticket)
    with pytest.raises(RelayError, match="must be open and unheld"):
        b.human("reserve", **args)
    b.human("move", id=ticket, state="open")
    b.human("archive_project", name="web")
    with pytest.raises(RelayError, match="eligible to claim"):
        b.human("reserve", **args)


def test_revocation_and_reassign_invalidate_only_the_old_reservation(b: BoardRig) -> None:
    ticket = b.post()
    args = {"project": "web", "id": ticket, "agent": "bob", "operation_id": "reserve-1"}
    b.human("reserve", **args)
    b.human("revoke_reservation", operation_id="reserve-1")
    replacement = {**args, "agent": "dave", "operation_id": "reserve-2"}
    b.human("reserve", **replacement)
    b.human("revoke_reservation", operation_id="reserve-1")
    assert b.tool("bob", "reservation")["reservation"] is None
    assert isinstance(b.tool("dave", "reservation")["reservation"], dict)

    b.human("set_access", project="web", agent="dave", access="read")
    b.human("set_access", project="web", agent="dave", access="write")
    assert b.tool("dave", "reservation")["reservation"] is None
    b.human("reserve", **{**replacement, "operation_id": "reserve-3"})
    b.human("reassign", id=ticket, agent="bob")
    assert b.tool("dave", "reservation")["reservation"] is None
    assert b.state(ticket) == "in_progress"
    assert "held by bob" in b.text("bob", "get", id=ticket)


def test_ready_read_rechecks_dependencies_and_operator_state(b: BoardRig) -> None:
    prerequisite = b.post()
    ticket = b.post(depends_on=[prerequisite])
    b.human("move", id=prerequisite, state="done")
    b.human("reserve", project="web", id=ticket, agent="bob", operation_id="reserve-1")
    assert isinstance(b.tool("bob", "reservation")["reservation"], dict)

    b.human("move", id=prerequisite, state="open")
    assert b.tool("bob", "reservation")["reservation"] is None
    assert b.refused("bob", "claim", id=ticket).code == "conflict"
    b.human("move", id=ticket, state="cancelled")
    b.human("move", id=ticket, state="open")
    b.human("move", id=prerequisite, state="done")
    assert b.tool("bob", "reservation")["reservation"] is None
