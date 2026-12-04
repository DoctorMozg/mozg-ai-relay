"""Committed Board observations for an operator-selected planner."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import cast

import pytest
from mz_relay.errors import RelayError, RosterError
from mz_relay.ext import board_observation
from mz_relay.ext.board import Board
from mz_relay.ext.board_data import transaction
from mz_relay.ext.board_observation import Observation, PlannerNotice, pending
from relay_rig import ServiceRig
from test_board import BoardRig

PLANNER = '\n[planner]\nprincipal = "bob"\nproject = "web"\n'


@contextmanager
def board(home: Path, planner: str = PLANNER) -> Iterator[BoardRig]:
    rig = ServiceRig(home, extra_agents=planner, extensions=[Board()])
    try:
        yield BoardRig(rig)
    finally:
        rig.close()


def db_path(board: BoardRig) -> Path:
    return board.rig.paths.state_dir / "ext" / "board.db"


def observations(
    board: BoardRig, principal: str = "bob", project: str = "web"
) -> tuple[Observation, ...]:
    with closing(sqlite3.connect(db_path(board))) as db:
        return pending(db, board.rig.roster.current(), principal, project)


def test_committed_revisions_coalesce_and_survive_restart(relay_home: Path) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        ticket = active.post()
        assert observations(active) == (Observation(ticket, 1, True, 1),)
        active.human("reprioritize", id=ticket, priority=1)
        active.human("reprioritize", id=ticket, priority=2)
        expected = (Observation(ticket, 3, True, 1),)
        assert observations(active) == observations(active) == expected

        def fail_update() -> None:
            with (
                closing(sqlite3.connect(db_path(active), isolation_level=None)) as db,
                transaction(db),
            ):
                db.execute("UPDATE tasks SET version=4, state='done' WHERE id=?", (ticket,))
                assert observations(active) == expected
                raise RuntimeError("rollback")

        with pytest.raises(RuntimeError, match="rollback"):
            fail_update()
        assert observations(active) == expected

    with board(relay_home) as restarted:
        assert observations(restarted) == expected


def test_readiness_generation_changes_without_a_ticket_revision(relay_home: Path) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        active.human("create_project", name="deps", default_access="write")
        dependency = active.post(project="deps")
        ticket = active.post(depends_on=[dependency])
        assert observations(active) == (Observation(ticket, 1, False, 0),)

        active.human("move", id=dependency, state="done")
        assert observations(active) == (Observation(ticket, 1, True, 1),)
        active.human("move", id=dependency, state="done")
        assert observations(active) == (Observation(ticket, 1, True, 1),)

        # Neither intermediate readiness nor its inverse was ever committed.
        with closing(sqlite3.connect(db_path(active), isolation_level=None)) as db, transaction(db):
            db.execute("UPDATE tasks SET state='open' WHERE id=?", (dependency,))
            db.execute("UPDATE tasks SET state='done' WHERE id=?", (dependency,))
        assert observations(active) == (Observation(ticket, 1, True, 1),)

        # The dependent must remember both edges even without an intervening observation.
        active.human("move", id=dependency, state="open")
        active.human("move", id=dependency, state="done")
        assert observations(active) == (Observation(ticket, 1, True, 2),)
        active.human("move", id=ticket, state="done")
        active.human("move", id=ticket, state="open")
        assert observations(active) == (Observation(ticket, 3, True, 3),)


def test_observation_obeys_scope_and_current_acl_without_touching_claims(relay_home: Path) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        active.human("create_project", name="other", default_access="write")
        ticket = active.post()
        active.post(project="other")
        active.tool("alice", "claim", id=ticket)
        path = db_path(active)

        def claim() -> tuple[object, ...]:
            with closing(sqlite3.connect(path)) as db:
                row = db.execute(
                    "SELECT assignee, lease_until, version, designated_worker "
                    "FROM tasks WHERE id=?",
                    (ticket,),
                ).fetchone()
                return tuple(row)

        before = claim()
        assert observations(active) == (Observation(ticket, 2, False, 1),)
        assert observations(active, principal="alice") == ()
        assert observations(active, project="other") == ()
        active.human("set_access", project="web", agent="bob", access="none")
        assert observations(active) == ()
        active.human("set_access", project="web", agent="bob", access="read")
        assert observations(active) == (Observation(ticket, 2, False, 1),)
        assert claim() == before
        active.human("archive_project", name="web")
        assert observations(active) == ()

    with board(relay_home, planner="") as no_planner:
        assert observations(no_planner) == ()


def test_pending_observations_page_without_storing_revision_history(
    relay_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(board_observation, "PAGE_SIZE", 2)
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        first, second, third = (active.post() for _ in range(3))
        for priority in range(3):
            active.human("reprioritize", id=first, priority=priority)
        with closing(sqlite3.connect(db_path(active))) as db:
            roster = active.rig.roster.current()
            page = pending(db, roster, "bob", "web")
            assert page == (Observation(first, 4, True, 1), Observation(second, 1, True, 1))
            assert pending(db, roster, "bob", "web", after=page[-1].ticket_id) == (
                Observation(third, 1, True, 1),
            )
            assert db.execute("SELECT count(*) FROM board_observations").fetchone() == (3,)
            assert db.execute("SELECT count(*) FROM board_observation_dirty").fetchone() == (0,)


@pytest.mark.parametrize("principal", ["missing", "user", "mzr-worker"])
def test_config_requires_an_existing_static_principal(relay_home: Path, principal: str) -> None:
    with (
        pytest.raises(RosterError, match="existing roster agent"),
        board(relay_home, PLANNER.replace('"bob"', f'"{principal}"')),
    ):
        pytest.fail("invalid principal was accepted")


def notice_page(reply: dict[str, object]) -> list[PlannerNotice]:
    return cast(list[PlannerNotice], json.loads(str(reply["text"]))["notices"])


def test_offline_notice_replays_and_exact_receipts_survive_restart(relay_home: Path) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        active.human("create_project", name="other", default_access="write")
        active.post(project="other")
        ticket = active.post(title="Untrusted title", body="Untrusted body")
        active.human("reprioritize", id=ticket, priority=2)
        assert "bob" not in active.rig.store.online_names()

    with board(relay_home) as active:
        page = active.tool("bob", "planner_notices")
        [notice] = notice_page(page)
        original = notice["id"]
        assert notice == {
            "id": original,
            "project": "web",
            "ticket_id": ticket,
            "version": 2,
            "ready": True,
            "ready_generation": 1,
        }
        assert page == active.tool("bob", "planner_notices")

    with board(relay_home) as active:
        assert active.tool("bob", "planner_notices") == page
        active.human("reprioritize", id=ticket, priority=3)
        assert not active.tool("bob", "planner_ack", ticket_id=ticket, id=original)["acknowledged"]
        [current] = notice_page(active.tool("bob", "planner_notices"))
        latest = current["id"]
        assert latest != original
        assert current["version"] == 3
        assert active.tool("bob", "planner_ack", ticket_id=ticket, id=latest)["acknowledged"]
        assert active.tool("bob", "planner_ack", ticket_id=ticket, id=latest)["acknowledged"]

    with board(relay_home) as active:
        assert active.tool("bob", "planner_notices")["notices"] == []
        active.human("reprioritize", id=ticket, priority=4)
        assert active.tool("bob", "planner_notices")["notices"]


def test_notice_access_is_rechecked_and_receipts_leave_claims_untouched(relay_home: Path) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        active.human("set_access", project="web", agent="bob", access="read")
        ticket = active.post()
        active.tool("alice", "claim", id=ticket)
        with closing(sqlite3.connect(db_path(active))) as db:
            before = db.execute("SELECT * FROM tasks WHERE id=?", (ticket,)).fetchone()
            planner_tools = {"board_planner_notices", "board_planner_ack"}
            conn = active.rig.hello()
            reg = active.rig.register(conn, "bob")
            assert planner_tools <= {tool["name"] for tool in reg["ext_tools"]}
            active.rig.service.connection_closed(conn)
            with pytest.raises(RelayError, match="planner notice"):
                active.rig.call(
                    active.rig.hello(), "ext_call", token=reg["token"], tool="board_planner_notices"
                )
            with pytest.raises(RelayError, match="planner notice"):
                active.tool("alice", "planner_notices")
            reply = active.tool("bob", "planner_notices")
            [notice] = notice_page(reply)
            receipt = {"ticket_id": ticket, "id": notice["id"]}
            assert notice["ready"] is False
            active.human("set_access", project="web", agent="bob", access="none")
            denied = active.rig.register(active.rig.hello(), "bob")
            assert planner_tools.isdisjoint(tool["name"] for tool in denied["ext_tools"])
            for tool, args in (("planner_notices", {}), ("planner_ack", receipt)):
                with pytest.raises(RelayError, match="planner notice"):
                    active.tool("bob", tool, **args)
            active.human("set_access", project="web", agent="bob", access="read")
            assert active.tool("bob", "planner_notices") == reply
            assert active.tool("bob", "planner_ack", **receipt)["acknowledged"]
            assert db.execute("SELECT * FROM tasks WHERE id=?", (ticket,)).fetchone() == before

            path = active.rig.roster_path
            path.write_text(path.read_text().replace('principal = "bob"', 'principal = "alice"'))
            with pytest.raises(RelayError, match="planner notice"):
                active.tool("bob", "planner_ack", **receipt)


def test_bounded_feed_requeues_readiness_edges_at_same_revision(
    relay_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(board_observation, "PAGE_SIZE", 1)
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        active.human("create_project", name="deps", default_access="write")
        dependency = active.post(project="deps")
        ticket = active.post(depends_on=[dependency])
        next_ticket = active.post()
        [blocked] = notice_page(active.tool("bob", "planner_notices"))
        assert blocked["ticket_id"] == ticket
        assert not blocked["ready"]
        assert active.tool("bob", "planner_ack", ticket_id=ticket, id=blocked["id"])["acknowledged"]
        [next_notice] = notice_page(active.tool("bob", "planner_notices"))
        assert next_notice["ticket_id"] == next_ticket

        active.human("move", id=dependency, state="done")
        [ready] = notice_page(active.tool("bob", "planner_notices"))
        assert ready["ticket_id"] == ticket
        assert ready["version"] == blocked["version"]
        assert ready["ready_generation"] == blocked["ready_generation"] + 1
        assert ready["ready"]
        assert ready["id"] != blocked["id"]
        assert not active.tool("bob", "planner_ack", ticket_id=ticket, id=blocked["id"])[
            "acknowledged"
        ]
        assert not active.tool("bob", "planner_ack", ticket_id=dependency, id=ready["id"])[
            "acknowledged"
        ]
        assert notice_page(active.tool("bob", "planner_notices")) == [ready]
