"""Managed Notes use the current Board zone and the operator's decision log."""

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


def test_notes_require_the_project_zone_and_note_action(managed_tools: ManagedTools) -> None:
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
    no_action = replace(managed, grants=GrantSet())
    tools = {entry["name"] for entry in rig.ext.tools_for(caller, managed=no_action)}
    assert {"notes_add", "notes_add_links"}.isdisjoint(tools)
    with pytest.raises(RelayError, match="not allowed"):
        rig.ext.call(caller, "notes_add", {"project": "team", **NOTE}, 10, managed=no_action)

    search = rig.ext.call(caller, "notes_search", {}, 12, managed=no_action)
    assert "Decision" in str(search["text"])
    with pytest.raises(RelayError) as denied:
        rig.ext.call(replace(caller, zone="company-a"), "notes_search", {}, 14, managed=managed)
    assert denied.value.code == "not_found"


def test_note_writes_recheck_actions_from_the_current_team(managed_tools: ManagedTools) -> None:
    rig = managed_tools
    note_id = rig.call("notes_add", {"project": "team", **NOTE})["id"]
    link = {"kind": "file", "path": "README.md"}
    assert rig.call("notes_add_links", {"id": note_id, "links": [link]})["links"] == [link]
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
    with pytest.raises(RelayError, match="action grant was revoked"):
        rig.call("notes_add_links", {"id": note_id, "links": [{"kind": "file", "path": "new.md"}]})
    assert rig.call("notes_search", {"id": note_id})["notes"] == [
        {"id": note_id, "title": NOTE["title"], "links": [link]}
    ]
