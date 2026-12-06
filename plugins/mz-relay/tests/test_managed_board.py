"""Managed tools use a project-scoped attempt with the project's zone."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest
from mz_relay.errors import RelayError
from mz_relay.ext.board import Board
from mz_relay.ext.board_admin import designate_worker
from mz_relay.ext.board_data import LEASE_S, release_attempt_claims, transaction
from mz_relay.ext.notes import Notes
from mz_relay.extensions import Extensions, ManagedAccess
from mz_relay.managed.contracts import AttemptRef, GrantSet, ProjectSpec, WorkerAction, WorkerSpec
from mz_relay.managed.driver import wire_items, wire_object
from mz_relay.managed.records import ManagedRecords, MutationScope, migrate_managed
from mz_relay.roster import AgentSpec, Harness, Label, ToolMode

GRANTS = GrantSet(frozenset(WorkerAction))
TICKET = {"title": "Implement", "body": "Make it work", "acceptance": "Tests pass"}


def agent(name: str, tools: ToolMode = ToolMode.READ_ONLY, role: str = "worker") -> AgentSpec:
    return AgentSpec(
        name,
        Harness.CODEX,
        Label.LOCAL,
        "personal",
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
    def __init__(self, path: Path, *, extra_workers: tuple[WorkerSpec, ...] = ()) -> None:
        self.ext = Extensions([Board(), Notes()], path)
        self.records = ManagedRecords(path / "board.db")
        with self.records.connect() as db:
            migrate_managed(db)
        scope = MutationScope("operator", lambda selection: True)
        self.records.create_project(
            ProjectSpec("team", "Team project", "main", "personal"),
            scope=scope,
            operation_id="create-team",
            workers=[
                WorkerSpec("build", Harness.CODEX, "primary", "worker", GRANTS),
                WorkerSpec("judge", Harness.CODEX, "primary", "reviewer", GRANTS),
                *extra_workers,
            ],
        )
        self.ext.human("board", "create_project", {"name": "other", "zone": "company-a"}, 0)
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
        self,
        tool: str,
        args: Mapping[str, object],
        *,
        slot: str = "build",
        now: float = 10,
        tools: ToolMode = ToolMode.READ_ONLY,
    ) -> dict[str, object]:
        managed = self.contexts[slot]
        caller = agent(managed.attempt.worker_id, tools)
        return self.ext.call(caller, tool, args, now, managed=managed)

    def post(self, project: str = "team") -> str:
        caller = agent("operator", ToolMode.FULL)
        if project == "other":
            caller = replace(caller, zone="company-a")
        return str(self.ext.call(caller, "board_post", {"project": project, **TICKET}, 1)["id"])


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


def test_managed_ticket_links_require_update_permission_and_the_current_claim(
    managed_tools: ManagedTools,
) -> None:
    rig = managed_tools
    ticket = rig.post()
    note = rig.call("notes_add", {"project": "team", "title": "Finding", "body": "Detail"})
    links = [{"kind": "note", "id": note["id"]}]
    rig.call("board_claim", {"id": ticket})
    args = {"id": ticket, "links": links}
    with pytest.raises(RelayError, match="not in progress with you"):
        rig.call("board_update", args, slot="judge")

    scope = rig.contexts["build"]
    rig.contexts["build"] = replace(
        scope, grants=replace(GRANTS, actions=GRANTS.actions - {WorkerAction.UPDATE})
    )
    with pytest.raises(RelayError, match="is not allowed for this worker"):
        rig.call("board_update", args)

    rig.contexts["build"] = scope
    rig.call("board_update", args)
    assert rig.call("board_get", {"id": ticket})["links"] == links


def test_managed_comments_require_active_project_write(managed_tools: ManagedTools) -> None:
    rig = managed_tools
    ticket, other = rig.post(), rig.post("other")
    rig.call("board_claim", {"id": ticket})
    scope = rig.contexts["judge"]
    name = scope.attempt.worker_id
    caller = agent(name, ToolMode.FULL)
    rig.contexts["judge"] = replace(scope, grants=GrantSet(frozenset()))
    tool = "board_comment"
    args = {"id": ticket, "comment": "Looks good so far."}

    read_only = agent(name)
    read_tools = rig.ext.tools_for(read_only, rig.contexts["judge"])
    assert tool not in {entry["name"] for entry in read_tools}
    with pytest.raises(RelayError, match="is not allowed for this worker"):
        rig.call(tool, args, slot="judge")

    listed = {entry["name"] for entry in rig.ext.tools_for(caller, rig.contexts["judge"])}
    assert tool in listed
    assert "board_update" not in listed
    rig.call(tool, args, slot="judge", tools=ToolMode.FULL)
    detail = str(rig.call("board_get", {"id": ticket})["text"])
    assert f"{name} comment: Looks good so far." in detail

    with pytest.raises(RelayError, match=f"no task {other}"):
        rig.call(tool, {**args, "id": other}, slot="judge", tools=ToolMode.FULL)

    rig.contexts["judge"] = scope
    with pytest.raises(RelayError) as denied:
        rig.ext.call(replace(caller, zone="company-a"), tool, args, 11, managed=scope)
    assert denied.value.code == "not_found"
    rig.contexts["judge"] = replace(scope, attempt=AttemptRef.fresh(name))
    with pytest.raises(RelayError, match="attempt is no longer active"):
        rig.call(tool, args, slot="judge", tools=ToolMode.FULL, now=12)

    rig.contexts["judge"] = scope
    rig.call("board_update", {"id": ticket, "state": "review"}, now=13)
    reviewed = rig.call("board_review", {"id": ticket, "decision": "approve"}, slot="judge", now=14)
    assert reviewed["text"] == f"approved {ticket}"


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
    caller = agent("operator", ToolMode.FULL)
    with pytest.raises(RelayError, match=f"no task {foreign}"):
        rig.ext.call(
            caller, "board_post", {"project": "team", **TICKET, "depends_on": [foreign]}, 1
        )
    rig.ext.human("board", "create_project", {"name": "shared", "zone": "personal"}, 1)
    shared = rig.post("shared")
    own = str(
        rig.ext.call(
            caller,
            "board_post",
            {"project": "team", **TICKET, "depends_on": [shared]},
            1,
        )["id"]
    )
    worker = rig.contexts["build"].attempt.worker_id
    with rig.records.connect() as db:
        db.execute(
            "INSERT INTO notices(agent,text,project) VALUES (?,?,?)",
            (worker, f"Notice for {foreign}", "other"),
        )
    details = str(rig.call("board_get", {"id": own})["text"])
    assert shared not in details
    assert foreign not in details
    assert foreign not in str(rig.call("board_list", {})["text"])


def test_designation_is_separate_from_claim_and_filters_the_queue(
    managed_tools: ManagedTools,
) -> None:
    rig = managed_tools
    routed, pullable = rig.post(), rig.post()
    worker = rig.contexts["build"].attempt.worker_id
    with rig.records.connect() as db, transaction(db):
        designate_worker(db, "team", routed, worker)
        row = db.execute(
            "SELECT designated_worker, assignee, attempt_id FROM tasks WHERE id = ?", (routed,)
        ).fetchone()
        assert tuple(row) == (worker, None, None)
        with pytest.raises(RelayError, match="eligible"):
            designate_worker(db, "team", pullable, "unknown")
        with pytest.raises(RelayError, match="no task"):
            designate_worker(db, "other", routed, worker)

    with pytest.raises(RelayError, match="designated"):
        rig.call("board_claim", {"id": routed}, slot="judge")
    assert rig.call("board_claim", {"project": "team"}, slot="judge")["id"] == pullable
    assert rig.call("board_claim", {"project": "team"})["id"] == routed
    with rig.records.connect() as db, transaction(db), pytest.raises(RelayError, match="open"):
        designate_worker(db, "team", routed, worker)


def test_team_save_retires_revoked_claim_and_designation(managed_tools: ManagedTools) -> None:
    rig = managed_tools
    first, second = rig.post(), rig.post()
    build = rig.contexts["build"].attempt.worker_id
    rig.call("board_claim", {"id": first})
    with rig.records.connect() as db, transaction(db):
        designate_worker(db, "team", second, build)
    project = rig.records.project("team")
    assert project is not None
    original = rig.records.worker_specs("team")
    revoked = replace(GRANTS, actions=GRANTS.actions - {WorkerAction.CLAIM})
    revised = tuple(
        replace(spec, grants=revoked) if spec.slot_key == "build" else spec for spec in original
    )
    scope = MutationScope("operator", lambda selection: True)
    revision = rig.records.save_team(
        "team", revised, expected_revision=project.revision, scope=scope, operation_id="demote-1"
    )
    overview = rig.ext.human("board", "overview", {}, 11)
    projects = {
        str(project["name"]): project
        for project in map(wire_object, wire_items(overview["projects"]))
    }
    assert projects["team"]["workers"] == [
        {"id": build, "role": "worker", "slot": "build", "assignable": False},
        {
            "id": rig.contexts["judge"].attempt.worker_id,
            "role": "reviewer",
            "slot": "judge",
            "assignable": True,
        },
    ]
    assert projects["other"]["workers"] is None
    rig.records.save_team(
        "team", original, expected_revision=revision, scope=scope, operation_id="restore-1"
    )
    with pytest.raises(RelayError, match="not in progress with you"):
        rig.call("board_update", {"id": first, "note": "former claim"}, now=12)
    rig.call("board_claim", {"id": second}, slot="judge", now=13)


def test_owner_move_and_reassign_retire_the_original_claim(managed_tools: ManagedTools) -> None:
    rig = managed_tools
    ticket = rig.post()
    build, judge = (rig.contexts[slot].attempt.worker_id for slot in ("build", "judge"))
    rig.call("board_claim", {"id": ticket})
    rig.call("board_update", {"id": ticket, "note": "owner may move this"})
    rig.ext.human("board", "move", {"id": ticket, "state": "review"}, 11)
    with rig.records.connect() as db:
        row = db.execute("SELECT state, assignee, attempt_id FROM tasks").fetchone()
        assert tuple(row) == ("review", build, None)
    rig.call(
        "board_review",
        {"id": ticket, "decision": "reject", "note": "Try again"},
        slot="judge",
        now=12,
    )
    with pytest.raises(RelayError, match="claim"):
        rig.ext.human("board", "move", {"id": ticket, "state": "in_progress"}, 13)
    rig.call("board_claim", {"id": ticket}, now=14)
    with pytest.raises(RelayError, match="eligible"):
        rig.ext.human("board", "reassign", {"id": ticket, "agent": "unknown"}, 15)
    rig.ext.human("board", "reassign", {"id": ticket, "agent": judge}, 15)
    rig.call("board_get", {"id": ticket}, now=16)
    with pytest.raises(RelayError, match="not in progress with you"):
        rig.call("board_update", {"id": ticket, "note": "former holder"}, now=16)
    with rig.records.connect() as db:
        row = db.execute(
            "SELECT state, designated_worker, assignee, attempt_id, lease_until FROM tasks"
        ).fetchone()
        assert tuple(row) == ("open", judge, None, None, None)
    assert rig.call("board_claim", {"id": ticket}, slot="judge", now=17)["id"] == ticket
    with rig.records.connect() as db:
        assert (
            db.execute(
                "SELECT count(*) FROM task_events WHERE kind = 'note' AND note = ?",
                ("owner may move this",),
            ).fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("submitted", [False, True])
def test_owner_move_cannot_make_the_submitter_an_independent_reviewer(
    managed_tools: ManagedTools, submitted: bool
) -> None:
    rig = managed_tools
    ticket = rig.post()
    rig.call("board_claim", {"id": ticket})
    report = {"id": ticket, "note": "Report"}
    if submitted:
        report["state"] = "review"
    rig.call("board_update", report)
    for state in ("open", "review"):
        rig.ext.human("board", "move", {"id": ticket, "state": state}, 11)
    with pytest.raises(RelayError, match="cannot review its own work"):
        rig.call("board_review", {"id": ticket, "decision": "approve"})
    rig.call("board_review", {"id": ticket, "decision": "approve"}, slot="judge")


def test_legacy_board_is_rejected_without_reassigning_its_data(tmp_path: Path) -> None:
    path = tmp_path / "board.db"
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("PRAGMA user_version = 1")
        db.execute("CREATE TABLE projects(name TEXT, default_access TEXT)")
        db.execute("INSERT INTO projects VALUES ('legacy', 'write')")
    with pytest.raises(RuntimeError, match="requires a new Board database"):
        Extensions([Board()], tmp_path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT * FROM projects").fetchall() == [("legacy", "write")]


def test_rejection_resumes_a_live_claim_until_its_lease_expires(
    managed_tools: ManagedTools,
) -> None:
    rig = managed_tools
    ticket = rig.post()
    ref = rig.contexts["build"].attempt
    rig.call("board_claim", {"id": ticket})
    rig.call("board_update", {"id": ticket, "state": "review"})
    rig.call(
        "board_review",
        {"id": ticket, "decision": "reject", "note": "Fix the report"},
        slot="judge",
        now=20,
    )
    with rig.records.connect() as db, transaction(db):
        current = db.execute("SELECT state, attempt_id, lease_until FROM tasks").fetchone()
        assert tuple(current) == ("in_progress", ref.attempt_id, 20 + LEASE_S)
        release_attempt_claims(db, ref, 20 + LEASE_S)
    with pytest.raises(RelayError, match="not in progress with you"):
        rig.call("board_update", {"id": ticket, "note": "Expired report"}, now=21 + LEASE_S)
    assert rig.call("board_claim", {"id": ticket}, now=21 + LEASE_S)["id"] == ticket
