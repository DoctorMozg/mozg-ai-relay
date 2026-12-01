"""Managed tools use a project-scoped attempt and stored board permissions."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest
from mz_relay.errors import RelayError
from mz_relay.ext.board import Board
from mz_relay.ext.board_data import LEASE_S, release_attempt_claims, transaction
from mz_relay.ext.notes import Notes
from mz_relay.extensions import Extensions, ManagedAccess
from mz_relay.managed.contracts import AttemptRef, GrantSet, ProjectSpec, WorkerAction, WorkerSpec
from mz_relay.managed.records import ManagedRecords, MutationScope, migrate_managed
from mz_relay.roster import AgentSpec, Harness, Label, ToolMode

GRANTS = GrantSet(True, True, frozenset(WorkerAction))
TICKET = {"title": "Implement", "body": "Make it work", "acceptance": "Tests pass"}


def agent(name: str, tools: ToolMode = ToolMode.READ_ONLY, role: str = "worker") -> AgentSpec:
    return AgentSpec(
        name,
        Harness.CODEX,
        Label.LOCAL,
        role,
        "",
        frozenset(),
        tools,
        None,
        None,
        None,
        None,
        "codex",
    )


class ManagedTools:
    def __init__(self, path: Path) -> None:
        self.ext = Extensions([Board(), Notes()], path)
        self.records = ManagedRecords(path / "board.db")
        with self.records.connect() as db:
            migrate_managed(db)
        scope = MutationScope("operator", lambda selection: True)
        self.records.create_project(
            ProjectSpec("team", "Team project", "main"),
            scope=scope,
            operation_id="create-team",
            workers=[
                WorkerSpec("build", Harness.CODEX, "primary", "worker", GRANTS),
                WorkerSpec("judge", Harness.CODEX, "primary", "reviewer", GRANTS),
            ],
        )
        self.ext.human("board", "set_access", {"project": "team", "access": "write"}, 0)
        self.ext.human("board", "create_project", {"name": "other", "default_access": "write"}, 0)
        self.contexts = {}
        for worker in self.records.team("team"):
            ref = AttemptRef.fresh(worker.worker_id)
            with self.records.connect() as db:
                db.execute(
                    "INSERT INTO managed_attempts(attempt_id, worker_id, revision, process_state)"
                    " VALUES (?, ?, 0, 'running')",
                    (ref.attempt_id, ref.worker_id),
                )
            self.contexts[worker.slot_key] = ManagedAccess("team", ref, GRANTS)

    def call(
        self, tool: str, args: Mapping[str, object], *, slot: str = "build", now: float = 10
    ) -> dict[str, object]:
        managed = self.contexts[slot]
        return self.ext.call(agent(managed.attempt.worker_id), tool, args, now, managed=managed)

    def post(self, project: str = "team") -> str:
        return str(
            self.ext.call(
                agent("operator", ToolMode.FULL), "board_post", {"project": project, **TICKET}, 1
            )["id"]
        )


@pytest.fixture(name="managed_tools")
def managed_tools(tmp_path: Path) -> Iterator[ManagedTools]:
    rig = ManagedTools(tmp_path)
    try:
        yield rig
    finally:
        rig.ext.close()


def test_managed_visibility_and_unlisted_calls(managed_tools: ManagedTools) -> None:
    rig = managed_tools
    own, other = rig.post(), rig.post("other")
    managed = rig.contexts["build"]
    caller = agent(managed.attempt.worker_id)
    listed = {entry["name"] for entry in rig.ext.tools_for(caller, managed=managed)}

    assert {"board_get", "board_claim", "board_update", "board_review"} <= listed
    assert "board_post" not in listed
    assert own in str(rig.call("board_get", {"id": own})["text"])
    assert "Team project" in str(rig.call("board_list", {})["text"])
    assert "other" not in str(rig.call("board_list", {})["text"])
    for tool, args in [
        ("board_get", {"id": other}),
        ("board_list", {"project": "other"}),
        ("board_claim", {"id": other}),
        ("board_claim", {"project": "other"}),
        ("board_post", {"project": "team", **TICKET}),
    ]:
        with pytest.raises(RelayError) as caught:
            rig.call(tool, args)
        assert caught.value.code in {"not_found", "not_allowed"}


def test_loss_releases_in_progress_and_preserves_independent_review(
    managed_tools: ManagedTools,
) -> None:
    rig = managed_tools
    working, rejected, approved = (rig.post() for _ in range(3))
    for ticket in (working, rejected, approved):
        rig.call("board_claim", {"id": ticket})
        rig.call(
            "board_update",
            {
                "id": ticket,
                "note": "durable report",
                "state": None if ticket == working else "review",
            },
        )
    with pytest.raises(RelayError, match="cannot review its own work"):
        rig.call("board_review", {"id": approved, "decision": "approve"})

    old = rig.contexts["build"].attempt
    with rig.records.connect() as db, transaction(db):
        release_attempt_claims(db, old, 11)
        assert db.execute("SELECT state FROM tasks WHERE id = ?", (working,)).fetchone()[0] == (
            "in_progress"
        )
        db.execute(
            "UPDATE managed_attempts SET process_state = 'lost' WHERE attempt_id = ?",
            (old.attempt_id,),
        )
        release_attempt_claims(db, old, 12)

    rig.call("board_review", {"id": approved, "decision": "approve"}, slot="judge", now=13)
    rig.call(
        "board_review",
        {"id": rejected, "decision": "reject", "note": "Run it again"},
        slot="judge",
        now=13,
    )
    with rig.records.connect() as db:
        assert [
            tuple(row) for row in db.execute("SELECT state, attempt_id FROM tasks ORDER BY n")
        ] == [("open", None), ("open", None), ("done", None)]
        assert (
            db.execute(
                "SELECT count(*) FROM task_events WHERE kind = 'note' AND note = 'durable report'"
            ).fetchone()[0]
            == 3
        )


def test_two_connections_cannot_renew_or_claim_as_superseded_attempt(
    managed_tools: ManagedTools,
) -> None:
    rig = managed_tools
    ticket = rig.post()
    context = rig.contexts["build"]
    old = context.attempt
    new = AttemptRef.fresh(old.worker_id)
    rig.call("board_claim", {"id": ticket})
    with rig.records.connect() as db, transaction(db):
        db.execute(
            "UPDATE managed_attempts SET process_state = 'lost', is_current = 0 "
            "WHERE attempt_id = ?",
            (old.attempt_id,),
        )
        db.execute(
            "INSERT INTO managed_attempts(attempt_id, worker_id, revision, process_state)"
            " VALUES (?, ?, 0, 'running')",
            (new.attempt_id, new.worker_id),
        )

    barrier = Barrier(2)

    def claim(ext: Extensions, attempt: AttemptRef) -> object:
        barrier.wait(timeout=5)
        scope = replace(context, attempt=attempt)
        return ext.call(agent(attempt.worker_id), "board_claim", {"id": ticket}, 20, scope)["id"]

    peer = Extensions([Board()], rig.records.board_db.parent)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            stale = pool.submit(claim, rig.ext, old)
            current = pool.submit(claim, peer, new)
            with pytest.raises(RelayError, match="no longer active"):
                stale.result(timeout=10)
            assert current.result(timeout=10) == ticket
    finally:
        peer.close()

    with pytest.raises(RelayError, match="no longer active"):
        rig.call("board_update", {"id": ticket, "note": "stale report"}, now=30)
    with pytest.raises(RelayError, match="no longer active"):
        rig.call("board_get", {"id": ticket}, now=30)
    with rig.records.connect() as db:
        row = db.execute("SELECT attempt_id, lease_until FROM tasks").fetchone()
        assert tuple(row) == (new.attempt_id, 20 + LEASE_S)
        assert db.execute("SELECT count(*) FROM task_events WHERE kind = 'note'").fetchone()[0] == 0


def test_managed_board_does_not_expose_foreign_dependencies_or_notices(
    managed_tools: ManagedTools,
) -> None:
    rig = managed_tools
    foreign = rig.post("other")
    own = str(
        rig.ext.call(
            agent("operator", ToolMode.FULL),
            "board_post",
            {"project": "team", **TICKET, "depends_on": [foreign]},
            1,
        )["id"]
    )
    worker = rig.contexts["build"].attempt.worker_id
    rig.ext.human("board", "reassign", {"id": foreign, "agent": worker}, 2)
    assert foreign not in str(rig.call("board_get", {"id": own})["text"])
    assert foreign not in str(rig.call("board_list", {})["text"])
