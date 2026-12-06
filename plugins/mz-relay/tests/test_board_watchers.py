"""Ticket subscriptions use current Board access and persist committed changes."""

import sqlite3
from contextlib import closing

import pytest
from mz_relay.envelope import Status
from mz_relay.ext.board import Board
from mz_relay.ext.board_data import LINKS_COLUMN, SCHEMA, add_event, transaction
from mz_relay.paths import Paths
from mz_relay.roster import Harness
from test_board import BoardRig
from test_board import b as b
from test_message_wake import Rig


def test_each_watcher_sees_every_update_and_acks_independently(b: BoardRig) -> None:
    ticket = b.post()
    assert b.tool("alice", "watch", id=ticket, watcher="bob", watching=True)["changed"]
    assert not b.tool("alice", "watch", id=ticket, watcher="bob", watching=True)["changed"]
    b.human("watch", id=ticket, watcher="frank", watching=True)
    b.human("move", id=ticket, state="review")
    b.tool("alice", "comment", id=ticket, comment="private comment text")
    bob = b.tool("bob", "watcher_notices")["notices"]
    frank = b.tool("frank", "watcher_notices")["notices"]
    assert isinstance(bob, list)
    assert isinstance(frank, list)
    assert [notice["ticket_id"] for notice in bob] == [ticket, ticket]
    assert [notice["ticket_id"] for notice in frank] == [ticket, ticket]
    assert "private comment text" not in str(frank)
    assert not b.tool("bob", "watcher_ack", notice_id=frank[0]["id"])["acknowledged"]
    assert b.tool("bob", "watcher_ack", notice_id=bob[0]["id"])["acknowledged"]
    assert b.tool("bob", "watcher_notices")["notices"] == bob[1:]
    assert b.tool("frank", "watcher_notices")["notices"] == frank


def test_watch_membership_respects_ownership_and_current_zone(b: BoardRig) -> None:
    ticket = b.post()
    refused = b.refused("frank", "watch", id=ticket, watcher="bob", watching=True)
    assert refused.code == "not_allowed"
    b.tool("alice", "watch", id=ticket, watcher="bob", watching=True)
    b.tool("alice", "comment", id=ticket, comment="reference one")
    b.rezone("bob", "company-a")
    assert b.tool("bob", "watcher_notices")["notices"] == []
    assert b.refused("alice", "watch", id=ticket, watcher="bob", watching=True).code == "not_found"
    assert b.tool("alice", "watch", id=ticket, watcher="bob", watching=False)["changed"]
    b.rezone("bob", "personal")
    b.human("watch", id=ticket, watcher="bob", watching=True)
    assert b.tool("bob", "watcher_notices")["notices"] == []


def test_watcher_signal_uses_existing_wake_and_revalidates_removal(relay_paths: Paths) -> None:
    rig = Rig(relay_paths, Harness.CLAUDE)
    rig.enroll()
    with rig.daemon(board=True, run_wake=False, run_delivery=False) as operator:
        rig.board_action(operator, "create_project", name="work", zone="personal")
        ticket = rig.board_ticket()
        rig.board_action(operator, "watch", id=ticket, watcher="bob", watching=True)
        rig.board_action(operator, "move", id=ticket, state="review")
        rig.running.reconcile_wake()
        assert rig.launcher.calls == [("bob", ("/fake/resume", "session-7"))]
        with rig.client("mcp") as watcher:
            token = rig.register(watcher, delivery={"socket": "first-route"})
            for _ in range(2):
                rig.running._reconcile_board_signals()
            [signal] = rig.running._store.sent_by("relay-board")
            assert signal.envelope.to == "bob"
            assert signal.envelope.body.startswith(f"watcher-notice:{ticket}:")
            rig.board_action(operator, "watch", id=ticket, watcher="bob", watching=False)
            assert watcher.call("inbox", {"token": token})["messages"] == []
            assert rig.message_status(signal.envelope.id, "relay-board") is Status.EXPIRED


def test_rolled_back_update_does_not_notify(b: BoardRig) -> None:
    ticket = b.post()
    b.human("watch", id=ticket, watcher="frank", watching=True)
    path = b.rig.paths.state_dir / "ext" / "board.db"

    def abort_update() -> None:
        with closing(sqlite3.connect(path, isolation_level=None)) as db, transaction(db):
            db.execute("UPDATE tasks SET state='review', version=version+1 WHERE id=?", (ticket,))
            add_event(db, ticket, 12, "alice", "comment", "not committed")
            assert b.tool("frank", "watcher_notices")["notices"] == []
            raise RuntimeError("abort pending change")

    with pytest.raises(RuntimeError, match="abort pending change"):
        abort_update()
    assert b.tool("frank", "watcher_notices")["notices"] == []
    assert b.state(ticket) == "open"


@pytest.mark.parametrize("version", [12, 13])
def test_board_upgrade_preserves_tickets(version: int) -> None:
    with closing(sqlite3.connect(":memory:")) as db, db:
        for statement in SCHEMA:
            db.execute(statement.replace(f"{LINKS_COLUMN},", "") if version == 12 else statement)
        db.execute("CREATE TABLE board_observation_dirty(ticket_id TEXT PRIMARY KEY)")
        db.execute("""CREATE TABLE board_observations(
            ticket_id TEXT PRIMARY KEY, version INTEGER NOT NULL, ready INTEGER NOT NULL,
            ready_generation INTEGER NOT NULL, received_by TEXT)""")
        db.execute("INSERT INTO projects VALUES ('web','Web','personal',0,1)")
        db.execute("""INSERT INTO tasks(id,project,n,title,body,acceptance,state,creator,
            created_at,updated_at)
            VALUES ('web-1','web',1,'Task','Do','Pass','open','alice',1,1)""")
        db.execute("INSERT INTO board_observations VALUES ('web-1',1,1,1,NULL)")
        Board().migrate(db, version)
        assert db.execute("SELECT id FROM tasks").fetchone() == ("web-1",)
        assert db.execute("SELECT count(*) FROM board_watchers").fetchone() == (0,)
