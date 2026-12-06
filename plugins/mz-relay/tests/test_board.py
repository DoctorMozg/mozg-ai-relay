"""The board extension: projects and access, the ready queue, claims and leases, review."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from functools import partial
from pathlib import Path

import pytest
from mz_relay.cli import Terminal, main
from mz_relay.client import RelayClient
from mz_relay.clock import Clock, SystemClock, iso_utc
from mz_relay.errors import RelayError
from mz_relay.ext import board, board_data
from mz_relay.ext.board import Board
from mz_relay.ext.board_data import LEASE_S
from mz_relay.human_decisions import DecisionAnswer, DecisionRequest
from mz_relay.ids import new_id
from mz_relay.managed.driver import wire_object
from mz_relay.paths import Paths
from mz_relay.service import ConnState
from relay_rig import (
    WAIT_S,
    FakeClock,
    InThread,
    McpProc,
    ServiceRig,
    project_operator,
    pull_roster,
    running_daemon,
    wait_until,
)
from test_managed_control import rows

REVIEWER = """
[agents.dave]
harness = "opencode"
label = "personal"
zone = "personal"
role = "reviewer"
description = "Reviews finished board tasks."

[agents.frank]
harness = "opencode"
label = "personal"
zone = "personal"
role = "auditor"
description = "Reads the board, changes nothing."
tools = "read_only"
"""
TASK = {"title": "Fix login", "body": "The form loses its state.", "acceptance": "test passes"}


class BoardRig:
    """A service rig with the board enabled; agents call tools, the user runs human actions."""

    def __init__(self, rig: ServiceRig) -> None:
        self.rig = rig
        self.tokens: dict[str, tuple[ConnState, str]] = {}

    def tool(self, agent: str, tool: str, **args: object) -> dict[str, object]:
        if agent not in self.tokens:
            self.tokens[agent] = self.rig.connect(agent)
        conn, token = self.tokens[agent]
        return self.rig.call(conn, "ext_call", token=token, tool=f"board_{tool}", args=args)

    def text(self, agent: str, tool: str, **args: object) -> str:
        return str(self.tool(agent, tool, **args)["text"])

    def refused(self, agent: str, tool: str, **args: object) -> RelayError:
        with pytest.raises(RelayError) as caught:
            self.tool(agent, tool, **args)
        return caught.value

    def human(self, action: str, **args: object) -> str:
        cli = self.rig.hello(client="cli")
        result = self.rig.call(
            cli,
            "ext_human",
            ext="board",
            action=action,
            args=args,
            operator_credential=self.rig.project_operator(),
        )
        return str(result["text"])

    def rezone(self, agent: str, zone: str) -> None:
        old = self.rig.roster.current().get(agent).zone
        prefix, separator, rest = self.rig.roster_path.read_text().partition(f"[agents.{agent}]\n")
        assert separator
        self.rig.write_roster(
            prefix + separator + rest.replace(f'zone = "{old}"', f'zone = "{zone}"', 1)
        )
        self.tokens.pop(agent, None)

    def state(self, task: str) -> str:
        """The stored state, read past the board so no sweep runs first."""
        with closing(sqlite3.connect(self.rig.paths.state_dir / "ext" / "board.db")) as db:
            return str(db.execute("SELECT state FROM tasks WHERE id = ?", (task,)).fetchone()[0])

    def post(self, agent: str = "alice", project: str = "web", **extra: object) -> str:
        return str(self.tool(agent, "post", project=project, **{**TASK, **extra})["id"])


@pytest.fixture
def b(relay_home: Path) -> Iterator[BoardRig]:
    rig = ServiceRig(relay_home, extra_agents=REVIEWER, extensions=[Board()])
    live = BoardRig(rig)
    live.human("create_project", name="web", title="Website", zone="personal")
    try:
        yield live
    finally:
        rig.close()


class TestBrief:
    def test_the_brief_names_the_board_steps_each_agent_may_take(self, b: BoardRig) -> None:
        def brief(agent: str) -> str:
            return str(b.rig.register(b.rig.hello(), agent)["brief"])

        worker, reviewer, reader = brief("bob"), brief("dave"), brief("frank")

        assert "board_claim" in worker
        assert "30 minutes" in worker
        assert "board_review" not in worker
        assert "board_review" in reviewer
        assert "board_list" in reader
        assert "board_claim" not in reader


class TestLinks:
    def test_holder_appends_links_and_the_operator_can_read_them(self, b: BoardRig) -> None:
        prerequisite = b.post()
        ticket_link = {"kind": "ticket", "id": prerequisite}
        file_link = {"kind": "file", "path": "src/login.py", "line": 23}
        url_link = {"kind": "url", "url": "https://example.org/login"}
        ticket = b.post(links=[ticket_link, file_link])

        assert b.refused("bob", "update", id=ticket, links=[url_link]).code == "conflict"
        b.tool("bob", "claim", id=ticket)
        b.tool("bob", "update", id=ticket, links=[file_link, url_link])
        assert b.state(ticket) == "in_progress"

        detail = b.tool("alice", "get", id=ticket)
        assert detail["links"] == [ticket_link, file_link, url_link]
        assert '"path":"src/login.py"' in str(detail["text"])
        cli = b.rig.hello(client="cli")
        result = b.rig.call(
            cli,
            "ext_human",
            ext="board",
            action="task",
            args={"id": ticket},
            operator_credential=b.rig.project_operator(),
        )
        assert wire_object(result["task"])["links"] == detail["links"]

    def test_operator_adds_links_but_operational_zone_access_does_not_cross_projects(
        self, b: BoardRig
    ) -> None:
        b.human("create_project", name="other", zone="personal")
        other = b.post(project="other")
        foreign = [{"kind": "ticket", "id": other}]
        assert b.refused("alice", "post", project="web", links=foreign, **TASK).code == "not_found"
        ticket = b.post()
        b.tool("bob", "claim", id=ticket)
        refused = b.refused("bob", "update", id=ticket, state="review", links=foreign)
        assert refused.code == "not_found"
        assert b.state(ticket) == "in_progress"
        with pytest.raises(RelayError, match="linked ticket not found"):
            b.human("add_links", id=ticket, links=foreign)
        b.human("add_links", id=ticket, links=[{"kind": "file", "path": "README.md"}])
        assert b.tool("bob", "get", id=ticket)["links"] == [{"kind": "file", "path": "README.md"}]

    def test_migrating_the_zoned_board_schema_preserves_existing_tickets(self) -> None:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY)")
            db.execute("CREATE TABLE task_events(id INTEGER PRIMARY KEY, task TEXT, kind TEXT)")
            db.execute("CREATE TABLE board_observations(ticket_id TEXT PRIMARY KEY)")
            db.execute("INSERT INTO tasks VALUES ('web-1')")
            Board().migrate(db, 12)
            assert db.execute("SELECT id, links FROM tasks").fetchone() == ("web-1", "[]")


class TestAccess:
    def test_an_agent_with_no_access_gets_not_found_for_the_project_and_its_tasks(
        self, b: BoardRig
    ) -> None:
        task = b.post()

        for tool, args in (("list", {"project": "web"}), ("get", {"id": task}), ("post", TASK)):
            extra = {"project": "web"} if tool == "post" else {}
            assert b.refused("carol", tool, **args, **extra).code == "not_found"
        assert "web" not in b.text("carol", "list")

    def test_read_only_harness_lists_but_cannot_change(self, b: BoardRig) -> None:
        task = b.post()

        assert task in b.text("frank", "list", project="web")
        assert b.refused("frank", "claim", id=task).code == "not_allowed"

    def test_separate_zones_each_read_and_write_their_own_projects(self, b: BoardRig) -> None:
        b.human("create_project", name="corp", zone="company-a")

        assert b.post("carol", "corp") == "corp-1"
        assert b.refused("alice", "list", project="corp").code == "not_found"
        assert b.refused("alice", "post", project="web", depends_on=["corp-1"], **TASK).code == (
            "not_found"
        )
        assert b.refused("carol", "list", project="web").code == "not_found"

    def test_an_archived_project_is_read_only(self, b: BoardRig) -> None:
        b.post()
        b.human("archive_project", name="web")

        assert "web-1" in b.text("bob", "list", project="web")
        assert b.refused("bob", "claim", project="web").code == "not_allowed"

    def test_only_the_user_creates_projects(self, b: BoardRig) -> None:
        assert b.refused("alice", "post", project="new", **TASK).code == "not_found"
        with pytest.raises(RelayError, match="exists"):
            b.human("create_project", name="web", zone="personal")


class TestPosting:
    def test_acceptance_criteria_are_required(self, b: BoardRig) -> None:
        error = b.refused("alice", "post", project="web", title="x", body="y")

        assert (error.code, "acceptance" in error.message) == ("invalid_args", True)

    def test_ids_count_per_project(self, b: BoardRig) -> None:
        b.human("create_project", name="api", zone="personal")

        assert [b.post(), b.post(project="api"), b.post()] == ["web-1", "api-1", "web-2"]

    def test_the_open_task_cap_holds_per_creator(
        self, b: BoardRig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(board, "OPEN_CAP", 2)
        b.post()
        b.post()

        assert b.refused("alice", "post", project="web", **TASK).code == "cap_reached"
        assert b.post("bob") == "web-3"


class TestTaskArchive:
    def test_bulk_archive_only_moves_done_tickets_in_one_project(self, b: BoardRig) -> None:
        finished = [b.post(), b.post()]
        active = b.post(depends_on=finished)
        cancelled = b.post()
        b.human("create_project", name="other", zone="personal")
        unrelated = b.post(project="other")
        for ticket in [*finished, unrelated]:
            b.human("move", id=ticket, state="done")
        b.human("cancel", id=cancelled)
        assert b.human("archive_done", project="web") == "Archived 2 done tickets."
        assert b.human("archive_done", project="web") == "Archived 0 done tickets."
        assert b.state(cancelled) == "cancelled"
        assert f"{active} [open, ready]" in b.text("bob", "list", project="web")
        assert unrelated in b.text("bob", "list", project="other", state="done")
        for ticket in finished:
            assert "Archived" in b.text("bob", "get", id=ticket)
        b.human("restore_task", id=finished[0])
        assert finished[0] in b.text("bob", "list", project="web", state="done")

    def test_archive_preserves_history_and_completed_dependencies(self, b: BoardRig) -> None:
        finished = b.post()
        dependent = b.post(depends_on=[finished])
        cancelled = b.post()
        b.human("move", id=finished, state="done")
        b.human("cancel", id=cancelled, reason="No longer needed")
        cli = b.rig.hello(client="cli")

        def action(name: str, **args: object) -> dict[str, object]:
            return b.rig.call(
                cli,
                "ext_human",
                ext="board",
                action=name,
                args=args,
                operator_credential=b.rig.project_operator(),
            )

        for ticket in (finished, cancelled):
            action("archive_task", id=ticket)
            action("archive_task", id=ticket)
        assert [task["id"] for task in rows(action("overview"), "tasks")] == [dependent]
        hidden = action("overview", project="web", archived=True)
        assert [(task["id"], task["state"]) for task in rows(hidden, "tasks")] == [
            (finished, "done"),
            (cancelled, "cancelled"),
        ]
        assert finished not in b.text("bob", "list", project="web", state="done")
        assert f"{dependent} [open, ready]" in b.text("bob", "list", project="web")
        assert "Archived" in b.text("bob", "get", id=finished)
        detail = action("task", id=cancelled)
        assert wire_object(detail["task"])["archived"] is True
        assert [(event["kind"], event["note"]) for event in rows(detail, "events")][-2:] == [
            ("cancelled", "No longer needed"),
            ("archived", None),
        ]

        with pytest.raises(RelayError, match="restore") as blocked:
            action("move", id=finished, state="open")
        assert blocked.value.code == "conflict"
        action("restore_task", id=cancelled)
        action("restore_task", id=cancelled)
        restored = action("task", id=cancelled)
        restored_task = wire_object(restored["task"])
        assert restored_task["archived"] is False
        assert restored_task["state"] == "cancelled"
        assert [event["kind"] for event in rows(restored, "events")].count("restored") == 1

    @pytest.mark.parametrize("state", ["open", "in_progress", "review"])
    def test_archive_refuses_active_tasks(self, b: BoardRig, state: str) -> None:
        ticket = b.post()
        b.human("move", id=ticket, state=state)

        with pytest.raises(RelayError, match="done or cancelled") as refused:
            b.human("archive_task", id=ticket)

        assert refused.value.code == "conflict"
        assert b.state(ticket) == state

    def test_archive_page_can_continue_after_its_cursor_is_restored(self, b: BoardRig) -> None:
        for _ in range(101):
            ticket = b.post()
            b.human("move", id=ticket, state="done")
            b.human("archive_task", id=ticket)

        cli = b.rig.hello(client="cli")

        def page(**args: object) -> dict[str, object]:
            return b.rig.call(
                cli,
                "ext_human",
                ext="board",
                action="overview",
                args={"project": "web", "archived": True, **args},
                operator_credential=b.rig.project_operator(),
            )

        first = page()
        assert [task["id"] for task in rows(first, "tasks")] == [
            f"web-{number}" for number in range(1, 101)
        ]
        cursor = first["next_cursor"]
        assert cursor == "web-100"
        b.human("restore_task", id=cursor)
        second = page(after=cursor)
        assert [task["id"] for task in rows(second, "tasks")] == ["web-101"]
        assert second["next_cursor"] is None


class TestReadyQueue:
    def test_claim_by_project_takes_the_top_ready_task_and_skips_blocked_ones(
        self, b: BoardRig
    ) -> None:
        first = b.post(priority=1)
        blocked = b.post(priority=5, depends_on=[first])

        claimed = b.tool("bob", "claim", project="web")

        assert claimed["id"] == first
        assert b.refused("bob", "claim", id=blocked).message.endswith("unfinished dependencies")
        assert f"{blocked} [open] p5" in b.text("bob", "list", project="web")

    def test_a_dependency_done_makes_its_dependent_ready(self, b: BoardRig) -> None:
        first = b.post()
        second = b.post(depends_on=[first])
        b.tool("bob", "claim", id=first)
        b.tool("bob", "update", id=first, state="review")

        b.tool("dave", "review", id=first, decision="approve")

        assert f"{second} [open, ready]" in b.text("bob", "list", project="web")

    def test_two_claims_at_once_have_one_winner(self, b: BoardRig) -> None:
        task = b.post()
        b.text("bob", "list")
        b.text("dave", "list")

        def claim(agent: str) -> str:
            try:
                return str(b.tool(agent, "claim", id=task)["id"])
            except RelayError as exc:
                return exc.code

        racers = [InThread(partial(claim, agent)) for agent in ("bob", "dave")]

        assert sorted(r.result(5.0) for r in racers) == ["conflict", task]


class TestLeases:
    def test_an_expired_claim_goes_back_to_open_and_the_creator_hears_of_it(
        self, b: BoardRig
    ) -> None:
        task = b.post()
        b.tool("bob", "claim", id=task)
        b.rig.clock.advance(LEASE_S + 1)

        listing = b.text("dave", "list", project="web")
        creator = b.text("alice", "list", project="web")

        assert f"{task} [open, ready]" in listing
        assert f"{task} went back to open: bob's claim expired" in creator
        assert "claim expired" not in b.text("alice", "list", project="web")

    def test_any_call_of_the_holder_renews_its_claim(self, b: BoardRig) -> None:
        task = b.post()
        b.tool("bob", "claim", id=task)
        b.rig.clock.advance(LEASE_S - 10)
        b.text("bob", "list")
        b.rig.clock.advance(LEASE_S - 10)

        assert "in_progress" in b.text("alice", "get", id=task)

    def test_a_claim_is_not_renewed_after_the_holder_changes_zone(self, b: BoardRig) -> None:
        task = b.post()
        b.tool("bob", "claim", id=task)
        b.rig.clock.advance(10)
        b.tool("bob", "list")
        renewed = b.rig.clock.now() + LEASE_S
        path = b.rig.paths.state_dir / "ext" / "board.db"
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            assert db.execute("SELECT lease_until FROM tasks WHERE id=?", (task,)).fetchone() == (
                renewed,
            )
            b.rezone("bob", "company-a")
            b.rig.clock.advance(10)
            b.tool("bob", "list")
            assert db.execute("SELECT lease_until FROM tasks WHERE id=?", (task,)).fetchone() == (
                renewed,
            )
        b.rig.clock.advance(LEASE_S)
        b.tool("alice", "list")
        assert b.state(task) == "open"

    def test_relay_activity_alone_sweeps_expired_claims(self, b: BoardRig) -> None:
        task = b.post()
        b.tool("bob", "claim", id=task)
        b.rig.extensions.pump(b.rig.store, b.rig.clock.now())
        b.rig.clock.advance(LEASE_S + 1)
        conn, alice = b.tokens["alice"]
        assert b.state(task) == "in_progress"
        b.rig.send(conn, alice, "bob")

        b.rig.extensions.pump(b.rig.store, b.rig.clock.now())

        assert b.state(task) == "open"

    @pytest.mark.parametrize("action", ["request", "answer"])
    def test_decision_events_do_not_reclaim_expired_claims(self, b: BoardRig, action: str) -> None:
        task = b.post()
        b.tool("bob", "claim", id=task)
        request = DecisionRequest.parse(
            {
                "operation_id": "fixture-approval",
                "ticket": task,
                "kind": "approval",
                "question": "Release the build?",
                "context": "The build passed local checks.",
            }
        )
        rig = b.rig
        pending = (
            rig.store.decisions.submit("alice", request, rig.clock.now())
            if action == "answer"
            else None
        )
        rig.extensions.pump(rig.store, rig.clock.now())
        rig.clock.advance(LEASE_S + 1)

        with closing(sqlite3.connect(rig.paths.state_dir / "ext" / "board.db")) as db:
            claim = "SELECT version, state, assignee, lease_until FROM tasks WHERE id=?"
            counts = (
                "SELECT (SELECT count(*) FROM tasks), (SELECT count(*) FROM task_events), "
                "(SELECT count(*) FROM notices)"
            )
            before = db.execute(claim, (task,)).fetchone()
            before_counts = db.execute(counts).fetchone()
            assert before[1:] == ("in_progress", "bob", rig.clock.now() - 1)

            if pending is None:
                rig.store.decisions.submit("alice", request, rig.clock.now())
            else:
                decision_id = pending["id"]
                assert isinstance(decision_id, int)
                answer = DecisionAnswer.parse("approved", None, None)
                rig.store.decisions.answer(decision_id, answer, rig.clock.now(), operator="user")
            assert rig.extensions.pump(rig.store, rig.clock.now()) == 1

            assert db.execute(claim, (task,)).fetchone() == before
            assert db.execute(counts).fetchone() == before_counts

            conn, alice = b.tokens["alice"]
            rig.send(conn, alice, "bob")
            rig.extensions.pump(rig.store, rig.clock.now())

            assert db.execute(claim, (task,)).fetchone() == (before[0] + 1, "open", None, None)


class TestReview:
    def test_the_builder_cannot_reach_done_and_a_reviewer_can(self, b: BoardRig) -> None:
        task = b.post()
        b.tool("bob", "claim", id=task)
        b.tool("bob", "update", id=task, note="fixed in abc123", state="review")

        assert b.refused("bob", "review", id=task, decision="approve").code == "not_allowed"
        b.tool("dave", "review", id=task, decision="approve")

        detail = b.text("alice", "get", id=task)
        assert detail.startswith(f"{task} [done]")
        assert "bob note: fixed in abc123" in detail

    def test_a_reviewer_cannot_approve_its_own_work(self, b: BoardRig) -> None:
        task = b.post()
        b.tool("dave", "claim", id=task)
        b.tool("dave", "update", id=task, state="review")

        assert b.refused("dave", "review", id=task, decision="approve").code == "not_allowed"

    def test_a_rejection_needs_a_note_and_returns_the_task_to_its_holder(self, b: BoardRig) -> None:
        task = b.post()
        b.tool("bob", "claim", id=task)
        b.tool("bob", "update", id=task, state="review")

        assert b.refused("dave", "review", id=task, decision="reject").code == "invalid_args"
        b.tool("dave", "review", id=task, decision="reject", note="no test for the empty form")

        assert f"{task} came back from review: no test for the empty form" in b.text("bob", "list")
        assert "in_progress" in b.text("alice", "get", id=task)

    def test_rejection_does_not_restore_a_revoked_static_claim(self, b: BoardRig) -> None:
        task = b.post()
        b.tool("bob", "claim", id=task)
        b.tool("bob", "update", id=task, state="review")
        b.rezone("bob", "company-a")

        b.tool("dave", "review", id=task, decision="reject", note="Needs a test")
        assert b.state(task) == "open"

    def test_only_the_holder_updates_a_task(self, b: BoardRig) -> None:
        task = b.post()
        b.tool("bob", "claim", id=task)

        assert b.refused("alice", "update", id=task, state="review").code == "conflict"


class TestComments:
    def test_comments_append_ordered_history_without_changing_claims(self, b: BoardRig) -> None:
        ticket = b.post()
        b.tool("bob", "claim", id=ticket)
        other = b.post()
        b.tool("alice", "claim", id=other)
        cli = b.rig.hello(client="cli")
        head = b.rig.call(cli, "watch")["last_seq"]

        with closing(sqlite3.connect(b.rig.paths.state_dir / "ext" / "board.db")) as db:
            query = "SELECT * FROM tasks ORDER BY id"
            before = db.execute(query).fetchall()
            b.rig.clock.advance(2)
            at = b.rig.clock.now()
            b.tool("alice", "comment", id=ticket, comment="  How is the fix going?  ")
            b.tool("bob", "comment", id=ticket, comment="The tests pass.")
            assert db.execute(query).fetchall() == before

        view = b.rig.call(
            cli,
            "ext_human",
            ext="board",
            action="task",
            args={"id": ticket},
            operator_credential=b.rig.project_operator(),
        )
        assert [e["kind"] for e in view["events"]] == ["posted", "claimed", "comment", "comment"]
        assert view["events"][-2:] == [
            {"at": at, "actor": "alice", "kind": "comment", "note": "How is the fix going?"},
            {"at": at, "actor": "bob", "kind": "comment", "note": "The tests pass."},
        ]
        detail = b.text("frank", "get", id=ticket)
        assert detail.splitlines()[-2:] == [
            f"{iso_utc(at)} alice comment: How is the fix going?",
            f"{iso_utc(at)} bob comment: The tests pass.",
        ]
        events = b.rig.call(cli, "watch", since=head)["events"]
        assert [(e["ext"], e["agent"], e["action"]) for e in events if e["kind"] == "ext"] == [
            ("board", "alice", "comment"),
            ("board", "bob", "comment"),
        ]

    def test_comment_notifications_do_not_reclaim_expired_claims(self, b: BoardRig) -> None:
        ticket = b.post()
        b.tool("bob", "claim", id=ticket)
        b.rig.extensions.pump(b.rig.store, b.rig.clock.now())
        b.rig.clock.advance(LEASE_S + 1)

        b.tool("alice", "comment", id=ticket, comment="Checking in")
        b.rig.extensions.pump(b.rig.store, b.rig.clock.now())

        assert b.state(ticket) == "in_progress"

    def test_comments_paginate_without_crowding_out_workflow_history(self, b: BoardRig) -> None:
        ticket = b.post()
        b.tool("bob", "claim", id=ticket)
        b.tool("bob", "update", id=ticket, note="Important progress note")
        for i in range(12):
            b.tool("alice", "comment", id=ticket, comment=f"Comment {i:02}")

        latest = b.text("alice", "get", id=ticket)
        assert "Important progress note" in latest
        assert "Comment 02" in latest
        assert "Comment 11" in latest
        assert "Comment 01" not in latest
        cursor = int(latest.rsplit("comments_before=", 1)[-1])
        older = b.text("alice", "get", id=ticket, comments_before=cursor)
        assert "Important progress note" in older
        assert older.index("Comment 00") < older.index("Comment 01")
        assert "Comment 02" not in older
        assert "comments_before=" not in older

    def test_comments_require_project_write_and_writable_tool_mode(self, b: BoardRig) -> None:
        ticket = b.post()
        assert b.refused("alice", "comment", id="web-2", comment="x").code == "not_found"
        assert b.refused("frank", "comment", id=ticket, comment="x").code == "not_allowed"
        assert b.refused("carol", "comment", id=ticket, comment="x").code == "not_found"
        b.human("archive_project", name="web")
        assert b.refused("alice", "comment", id=ticket, comment="x").code == "not_allowed"

    @pytest.mark.parametrize(
        "args",
        [
            {},
            {"comment": "   "},
            {"comment": 42},
            {"comment": "x" * 2001},
            {"comment": "x", "actor": "bob"},
            {"comment": "x", "at": 123},
            {"comment": "x", "state": "done"},
        ],
    )
    def test_comments_reject_invalid_arguments(self, b: BoardRig, args: dict[str, object]) -> None:
        ticket = b.post()
        assert b.refused("alice", "comment", id=ticket, **args).code == "invalid_args"
        assert " comment:" not in b.text("alice", "get", id=ticket)


class TestHumanActions:
    def test_the_user_approves_a_task_in_review(self, b: BoardRig) -> None:
        task = b.post()
        b.tool("bob", "claim", id=task)
        b.tool("bob", "update", id=task, state="review")

        assert b.human("approve", id=task) == f"approved {task}"
        assert "[done]" in b.text("alice", "get", id=task)

    def test_reassign_hands_the_task_over_with_a_notice(self, b: BoardRig) -> None:
        task = b.post()

        b.human("reassign", id=task, agent="bob")

        listing = b.text("bob", "list", project="web", mine=True)
        assert f"{task} [in_progress]" in listing
        assert f"your user gave you {task}" in listing

    def test_cancel_and_reprioritize(self, b: BoardRig) -> None:
        first, second = b.post(), b.post()

        b.human("reprioritize", id=second, priority=9)
        b.human("cancel", id=first, reason="duplicate")

        assert b.tool("bob", "claim", project="web")["id"] == second
        assert "user cancelled: duplicate" in b.text("alice", "get", id=first)


class TestInRelayd:
    def test_a_roster_that_enables_the_board_serves_its_tools_over_the_socket(
        self, relay_paths: Paths, relay_env: dict[str, str]
    ) -> None:
        roster = pull_roster(relay_paths.config_dir) + '\n[extensions]\nenabled = ["board"]\n'
        proof = project_operator(relay_paths)
        with running_daemon(relay_paths, roster_text=roster):
            with closing(RelayClient(relay_paths.socket)) as cli:
                cli.connect(client="cli")
                args = {"name": "web", "zone": "personal"}
                cli.call(
                    "ext_human",
                    {
                        "ext": "board",
                        "action": "create_project",
                        "args": args,
                        "operator_credential": proof,
                    },
                )
            with closing(RelayClient(relay_paths.socket)) as agent:
                agent.connect(client="mcp")
                reg = agent.call(
                    "register",
                    {
                        "name": "bob",
                        "harness": "opencode",
                        "cwd": str(relay_paths.config_dir),
                        "pid": 1,
                    },
                )
                call = {
                    "token": reg["token"],
                    "tool": "board_post",
                    "args": {"project": "web", **TASK},
                }
                posted = agent.call("ext_call", call)
            with closing(
                McpProc(
                    "alice",
                    relay_env,
                    cwd=relay_paths.config_dir,
                    log=relay_paths.state_dir / "comment-mcp.log",
                )
            ) as mcp:
                mcp.initialize()
                assert mcp.tool("board_comment", id="web-1", comment="Checking in") == (
                    "commented on web-1"
                )
                assert "alice comment: Checking in" in mcp.tool("board_get", id="web-1")
                assert mcp.finish() == 0

        tools = reg["ext_tools"]
        assert isinstance(tools, list)
        assert [t["name"] for t in tools][:2] == ["board_list", "board_get"]
        assert "board_comment" in {t["name"] for t in tools}
        assert posted["id"] == "web-1"
        assert (relay_paths.state_dir / "ext" / "board.db").exists()

    @contextmanager
    def claimed_task(self, paths: Paths, clock: Clock) -> Iterator[ClaimedTask]:
        """A running relayd with the board, where bob holds alice's task web-1."""
        roster = pull_roster(paths.config_dir) + '\n[extensions]\nenabled = ["board"]\n'
        proof = project_operator(paths)
        with running_daemon(paths, roster_text=roster, clock=clock), ExitStack() as stack:
            cli = stack.enter_context(closing(RelayClient(paths.socket)))
            cli.connect(client="cli")
            args = {"name": "web", "zone": "personal"}
            cli.call(
                "ext_human",
                {
                    "ext": "board",
                    "action": "create_project",
                    "args": args,
                    "operator_credential": proof,
                },
            )
            live = ClaimedTask(paths)
            for name in ("alice", "bob"):
                agent = stack.enter_context(closing(RelayClient(paths.socket)))
                agent.connect(client="mcp")
                where = {"harness": "opencode", "cwd": str(paths.config_dir), "pid": 1}
                token = str(agent.call("register", {"name": name, **where})["token"])
                live.agents[name] = (agent, token)
            post = {"project": "web", **TASK}
            live.call("alice", "ext_call", {"tool": "board_post", "args": post})
            live.call("bob", "ext_call", {"tool": "board_claim", "args": {"id": "web-1"}})
            yield live

    def test_relayds_event_pump_reclaims_an_expired_claim_when_a_message_arrives(
        self, relay_paths: Paths
    ) -> None:
        clock = FakeClock()
        with self.claimed_task(relay_paths, clock) as live:
            # The claim's own event must be handed over before the lease runs out.
            assert wait_until(live.pump_caught_up, WAIT_S)
            clock.advance(LEASE_S + 1)
            assert live.state() == "in_progress"

            live.message()

            assert wait_until(lambda: live.state() == "open", WAIT_S)

    def test_a_claim_lapses_on_the_system_clock(
        self, relay_paths: Paths, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The real lease is 30 minutes; the path from wall clock to reclaim is the same at 1 s.
        monkeypatch.setattr(board_data, "LEASE_S", 1)
        with self.claimed_task(relay_paths, SystemClock()) as live:
            assert live.state() == "in_progress"
            time.sleep(1.5)
            assert live.state() == "in_progress", "nothing sweeps without relay activity"

            live.message()

            assert wait_until(lambda: live.state() == "open", WAIT_S)


class ClaimedTask:
    """Agent connections to a running relayd and reads of its board DB, past the board."""

    def __init__(self, paths: Paths) -> None:
        self.paths = paths
        self.agents: dict[str, tuple[RelayClient, str]] = {}

    def call(self, name: str, op: str, args: dict[str, object]) -> dict[str, object]:
        agent, token = self.agents[name]
        reply: dict[str, object] = agent.call(op, {"token": token, **args})
        return reply

    def message(self) -> None:
        self.call("alice", "send", {"id": new_id(), "to": "bob", "kind": "inform", "body": "hi"})

    def query(self, db_name: str, sql: str) -> object:
        with closing(sqlite3.connect(self.paths.state_dir / db_name)) as db:
            return db.execute(sql).fetchone()[0]

    def state(self) -> object:
        return self.query("ext/board.db", "SELECT state FROM tasks WHERE id = 'web-1'")

    def pump_caught_up(self) -> bool:
        head = self.query("relay.db", "SELECT max(seq) FROM events")
        return head == self.query("ext/board.db", "SELECT seq FROM mz_ext_cursor")


class TestUserViews:
    def test_overview_shows_every_project_zone_and_task_and_records_no_event(
        self, b: BoardRig
    ) -> None:
        b.human("create_project", name="corp", zone="company-a")
        first = b.post()
        b.post(depends_on=[first])
        head = b.rig.call(b.rig.hello(client="cli"), "watch")["last_seq"]

        cli = b.rig.hello(client="cli")
        view = b.rig.call(
            cli,
            "ext_human",
            ext="board",
            action="overview",
            operator_credential=b.rig.project_operator(),
        )

        projects = {p["name"]: p for p in view["projects"]}
        assert projects["corp"]["zone"] == "company-a"
        assert projects["web"]["zone"] == "personal"
        assert [(t["id"], t["ready"]) for t in view["tasks"]] == [("web-1", True), ("web-2", False)]
        assert b.rig.call(cli, "watch")["last_seq"] == head

    def test_task_shows_body_dependencies_and_every_event(self, b: BoardRig) -> None:
        first = b.post()
        second = b.post(depends_on=[first])
        b.tool("bob", "claim", id=first)

        cli = b.rig.hello(client="cli")
        view = b.rig.call(
            cli,
            "ext_human",
            ext="board",
            action="task",
            args={"id": second},
            operator_credential=b.rig.project_operator(),
        )
        claimed = b.rig.call(
            cli,
            "ext_human",
            ext="board",
            action="task",
            args={"id": first},
            operator_credential=b.rig.project_operator(),
        )

        assert view["task"]["body"] == TASK["body"]
        assert view["deps"] == [{"id": first, "state": "in_progress"}]
        assert [e["kind"] for e in claimed["events"]] == ["posted", "claimed"]

    def test_a_change_is_an_ext_event_on_the_feed(self, b: BoardRig) -> None:
        head = b.rig.call(b.rig.hello(client="cli"), "watch")["last_seq"]

        b.post("bob")

        events = b.rig.call(b.rig.hello(client="cli"), "watch", since=head)["events"]
        changes = [(e["ext"], e["agent"]) for e in events if e["kind"] == "ext"]
        assert changes == [("board", "bob")]


class TestBoardCommand:
    @pytest.fixture
    def board_relayd(self, relay_paths: Paths, agent_free_env: dict[str, str]) -> Iterator[Paths]:
        roster = pull_roster(relay_paths.config_dir) + '\n[extensions]\nenabled = ["board"]\n'
        project_operator(relay_paths)
        with running_daemon(relay_paths, roster_text=roster):
            yield relay_paths

    def run(self, *argv: str, env: dict[str, str] | None = None) -> int:
        terminal = Terminal(isatty=lambda: True, ask=lambda _: "", env=env or {})
        return main(["board", *argv], terminal=terminal)

    def test_actions_take_key_value_pairs_and_print_the_result(
        self, board_relayd: Paths, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert self.run("create_project", "name=web", "zone=personal") == 0
        assert self.run("overview") == 0

        out = capsys.readouterr().out
        assert "created project web in zone personal" in out
        assert "1 projects, 0 tasks" in out

    def test_json_values_keep_their_type(
        self, board_relayd: Paths, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self.run("create_project", "name=web", "zone=personal")
        with closing(RelayClient(board_relayd.socket)) as agent:
            agent.connect(client="mcp")
            reg = agent.call(
                "register",
                {
                    "name": "bob",
                    "harness": "opencode",
                    "cwd": str(board_relayd.config_dir),
                    "pid": 1,
                },
            )
            call = {"token": reg["token"], "tool": "board_post", "args": {"project": "web", **TASK}}
            agent.call("ext_call", call)

        assert self.run("reprioritize", "id=web-1", "priority=7") == 0
        self.run("overview")
        assert "web-1  open  p7  Fix login" in capsys.readouterr().out

    def test_an_agent_session_is_refused(self, board_relayd: Paths) -> None:
        assert self.run("overview", env={"CODEX_THREAD_ID": "t1"}) == 2

    def test_a_pair_without_an_equals_sign_is_a_usage_error(self) -> None:
        with pytest.raises(SystemExit) as caught:
            self.run("approve", "web-1")

        assert caught.value.code == 2
