"""Managed Notes use the current board grants and the operator decision log."""

from __future__ import annotations

from dataclasses import replace

import pytest
from mz_relay.errors import RelayError
from mz_relay.managed.contracts import GrantSet, WorkerAction
from mz_relay.managed.records import MutationScope
from test_managed_board import ManagedTools, agent
from test_managed_board import managed_tools as managed_tools_fixture

__all__ = ["managed_tools_fixture"]

NOTE = {"title": "Decision", "body": "Keep this"}


def test_notes_are_scoped_and_recheck_owner_revocation(managed_tools: ManagedTools) -> None:
    rig = managed_tools
    rig.ext.human("notes", "add", {"project": "other", "title": "Unrelated", "body": "Other"}, 1)
    rig.ext.human("notes", "add", {"project": "team", **NOTE}, 2)
    rig.call("notes_add", {"project": "team", "title": "Worker note", "body": "Managed report"})

    result = str(rig.call("notes_search", {})["text"])
    assert "Unrelated" not in result
    assert "by user: Decision" in result
    assert "Managed report" in result
    with pytest.raises(RelayError, match="no project other"):
        rig.call("notes_search", {"project": "other"})
    with pytest.raises(RelayError, match="no project other"):
        rig.call("notes_add", {"project": "other", **NOTE})

    managed = rig.contexts["build"]
    caller = agent(managed.attempt.worker_id)
    no_action = replace(managed, grants=GrantSet(True, True))
    assert "notes_add" not in {
        entry["name"] for entry in rig.ext.tools_for(caller, managed=no_action)
    }
    with pytest.raises(RelayError, match="not allowed"):
        rig.ext.call(caller, "notes_add", {"project": "team", **NOTE}, 10, managed=no_action)

    rig.ext.human(
        "board", "set_access", {"project": "team", "agent": caller.name, "access": "read"}, 11
    )
    assert "Decision" in str(rig.call("notes_search", {}, now=12)["text"])
    with pytest.raises(RelayError) as denied:
        rig.call("notes_add", {"project": "team", **NOTE}, now=12)
    assert denied.value.code == "not_allowed"
    rig.ext.human(
        "board", "set_access", {"project": "team", "agent": caller.name, "access": "none"}, 13
    )
    with pytest.raises(RelayError) as denied:
        rig.call("notes_search", {}, now=14)
    assert denied.value.code == "not_found"


def test_notes_add_rechecks_actions_from_the_current_team(managed_tools: ManagedTools) -> None:
    rig = managed_tools
    project = rig.records.project("team")
    assert project is not None
    workers = [
        replace(
            worker,
            grants=replace(worker.grants, actions=worker.grants.actions - {WorkerAction.NOTE}),
        )
        if worker.slot_key == "build"
        else worker
        for worker in rig.records.worker_specs("team")
    ]
    rig.records.save_team(
        "team",
        workers,
        expected_revision=project.revision,
        scope=MutationScope("operator", lambda selection: True),
        operation_id="revoke-note-action",
    )
    with pytest.raises(RelayError, match="action grant was revoked"):
        rig.call("notes_add", {"project": "team", **NOTE})
    assert rig.call("notes_search", {})["text"] == "no notes in team"
