"""Managed tools use a project-scoped attempt and stored board permissions."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest
from mz_relay.errors import RelayError
from mz_relay.ext.board import Board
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
