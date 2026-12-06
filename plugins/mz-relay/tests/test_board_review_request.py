"""An authenticated planner can request review of one exact submission."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from mz_relay.envelope import Kind, Status
from mz_relay.errors import RelayError
from mz_relay.ext import board_handoff
from mz_relay.extensions import ExtensionError
from mz_relay.roster import Harness
from mz_relay.store import Store
from relay_rig import running_daemon
from test_board import REVIEWER
from test_board_observation import PLANNER, board, planner_tool
from test_managed_control import (
    OPERATOR,
    ORCHESTRATOR,
    ManagedFiles,
    call,
    catalog,
    create,
    post,
    rows,
    team,
)
from test_managed_control import managed_files as managed_files


def test_planner_queues_review_once_and_resubmission_can_be_reviewed(relay_home: Path) -> None:
    with board(relay_home, PLANNER + REVIEWER) as active:
        active.human("create_project", name="web", zone="personal")
        ticket = active.post()
        active.tool("alice", "claim", id=ticket)
        active.tool("alice", "update", id=ticket, state="review", note="Implemented")
        args = {"id": ticket, "expected_version": 3, "worker": "dave"}

        receipt = planner_tool(active, "review", **args)
        [sent] = active.rig.store.sent_by("bob")
        assert receipt["id"] == sent.envelope.id
        assert sent.envelope.to == "dave"
        assert sent.envelope.kind is Kind.REQUEST
        assert sent.status is Status.QUEUED
        assert sent.envelope.body.startswith(f"Ticket: {ticket}\n")
        assert active.state(ticket) == "review"

        active.tool("alice", "comment", id=ticket, comment="Added evidence to the report.")
        assert planner_tool(active, "review", **args)["id"] == receipt["id"]
        active.human("reprioritize", id=ticket, priority=2)
        with pytest.raises(RelayError, match="version changed"):
            planner_tool(active, "review", **args)
        args["expected_version"] = 4
        assert planner_tool(active, "review", **args)["id"] == receipt["id"]
        assert len(active.rig.store.sent_by("bob")) == 1

    with board(relay_home, PLANNER + REVIEWER) as restarted:
        assert planner_tool(restarted, "review", **args)["id"] == receipt["id"]
        restarted.tool("dave", "review", id=ticket, decision="reject", note="Add the edge case")
        restarted.tool("alice", "update", id=ticket, state="review", note="Edge case added")
        args["expected_version"] = 6
        assert planner_tool(restarted, "review", **args)["id"] != receipt["id"]
        assert len(restarted.rig.store.sent_by("bob")) == 2


def test_review_handoff_requires_current_planner_scope_and_eligible_reviewer(
    relay_home: Path,
) -> None:
    with board(relay_home, PLANNER + REVIEWER) as active:
        active.human("create_project", name="web", zone="personal")
        active.human("create_project", name="other", zone="personal")
        ticket = active.post()
        other = active.post(project="other")
        active.tool("alice", "claim", id=ticket)
        active.tool("alice", "update", id=ticket, state="review")
        payload = {"id": ticket, "expected_version": 3, "worker": "dave"}

        with pytest.raises(RelayError, match="planner authority"):
            active.tool("bob", "planner_review", **payload)
        with pytest.raises(RelayError, match="no task"):
            planner_tool(active, "review", **{**payload, "id": other})
        for worker in ("alice", "frank", "carol"):
            with pytest.raises(RelayError, match="eligible reviewer"):
                planner_tool(active, "review", **{**payload, "worker": worker})

        active.rig.write_roster(
            active.rig.roster_path.read_text() + '\n[inbound]\ndave = ["alice"]\n'
        )
        with pytest.raises(RelayError, match="inbound policy"):
            planner_tool(active, "review", **payload)
        assert active.rig.store.sent_by("bob") == []


def test_panel_dispatch_queues_each_review_of_the_same_round_once(
    relay_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewers = ("dave", "jordan", "taylor")
    extra = "".join(
        f'\n[agents.{name}]\nharness = "opencode"\nlabel = "personal"\n'
        'zone = "personal"\nrole = "reviewer"\ndescription = "Independent reviewer."\n'
        for name in (*reviewers[1:], "extra")
    )
    candidate = "a" * 40

    def panel_target(db: sqlite3.Connection, ticket: str, reviewer: str) -> tuple[int, str]:
        assert db.in_transaction
        assert ticket == "web-1"
        if reviewer not in reviewers:
            raise ExtensionError("not_allowed", "reviewer is outside the panel")
        return 7, candidate

    monkeypatch.setattr(board_handoff, "panel_review_target", panel_target, raising=False)

    with board(relay_home, PLANNER + REVIEWER + extra) as active:
        active.human("create_project", name="web", zone="personal")
        ticket = active.post()
        active.tool("alice", "claim", id=ticket)
        active.tool("alice", "update", id=ticket, state="review")
        args = {"id": ticket, "expected_version": 3}

        receipts = [planner_tool(active, "review", **args, worker=name) for name in reviewers]
        assert len({receipt["id"] for receipt in receipts}) == len(reviewers)
        assert (
            planner_tool(active, "review", **args, worker=reviewers[0])["id"] == receipts[0]["id"]
        )
        with pytest.raises(RelayError, match="outside the panel"):
            planner_tool(active, "review", **args, worker="extra")
        sent = active.rig.store.sent_by("bob")
        assert {message.envelope.to for message in sent} == set(reviewers)
        for message in sent:
            body = message.envelope.body
            assert "Review round: 7" in body
            assert candidate in body
            assert "board_review" in body
            assert "finished=true" in body


def test_planner_routes_review_to_managed_worker_with_review_grant(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    roster = f'{files.roster}\n[planner]\nprincipal = "alice"\nproject = "team"\n'
    with (
        running_daemon(files.paths, roster_text=roster),
        files.mcp(files.orchestrator(relay_env)) as mcp,
        files.client() as operator,
        files.client("mcp") as planner,
    ):
        assert "project_create" in catalog(mcp)
        create(mcp)
        team(mcp, profiles=(Harness.CODEX, Harness.OPENCODE))
        workers = {
            row["slot_key"]: row["worker_id"]
            for row in rows(call(mcp, "project_status", project="team"), "workers")
        }
        ticket = post(files)
        operator.call(
            "ext_human",
            {
                "ext": "board",
                "action": "move",
                "args": {"id": ticket, "state": "review"},
                "operator_credential": OPERATOR,
            },
        )
        registration = planner.call(
            "register",
            {
                "name": "alice",
                "harness": "opencode",
                "pid": os.getpid(),
                "cwd": str(files.paths.config_dir / "alice"),
                "orchestrator_credential": ORCHESTRATOR,
            },
        )
        assert "board_planner_review" in {tool["name"] for tool in rows(registration, "ext_tools")}
        wire = {
            "token": registration["token"],
            "tool": "board_planner_review",
            "orchestrator_credential": ORCHESTRATOR,
        }
        args = {"id": ticket, "expected_version": 2}
        with pytest.raises(RelayError, match="not an eligible reviewer"):
            planner.call("ext_call", {**wire, "args": {**args, "worker": workers["opencode"]}})
        result = planner.call("ext_call", {**wire, "args": {**args, "worker": workers["codex"]}})
        with closing(Store(files.paths.db)) as store:
            stored = store.get("alice", str(result["id"]))
            assert stored is not None
            assert stored.envelope.to == workers["codex"]
            assert stored.envelope.kind is Kind.REQUEST
