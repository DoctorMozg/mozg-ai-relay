"""Committed Board observations for an operator-selected planner."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import cast

import pytest
from mz_relay.client import RelayClient
from mz_relay.errors import RelayError, RosterError
from mz_relay.ext import board_observation
from mz_relay.ext.board import Board
from mz_relay.ext.board_data import transaction
from mz_relay.ext.board_observation import Observation, PlannerNotice, pending
from mz_relay.ext.board_planner import Handoff
from mz_relay.launcher import DaemonLauncher
from mz_relay.managed.config import load_managed_config
from mz_relay.managed.records import migrate_managed
from mz_relay.presence import ORCHESTRATOR_AUTH_FILE, PresenceSession
from mz_relay.roster import Harness
from mz_relay.tool_backend import RelayToolBackend, _register_args
from relay_rig import ServiceRig
from test_board import BoardRig

PLANNER = '\n[planner]\nprincipal = "bob"\nproject = "web"\n'
PLANNER_PROOF = "bob-test-planner-proof"
PLANNER_TOOLS = {"board_planner_notices", "board_planner_ack"}


@contextmanager
def board(home: Path, planner: str = PLANNER) -> Iterator[BoardRig]:
    rig = ServiceRig(home, extra_agents=planner, extensions=[Board()])
    try:
        for file, content in (
            (
                "managed.toml",
                '[orchestrators.bob]\ncapability="bob.key"\n'
                "projects=[]\nprofiles=[]\nrepositories=[]\nactions=[]\n",
            ),
            ("bob.key", PLANNER_PROOF + "\n"),
        ):
            path = rig.paths.config_dir / file
            path.touch(mode=0o600)
            path.write_text(content)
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


def planner_tool(active: BoardRig, tool: str, **args: object) -> dict[str, object]:
    if "bob" not in active.tokens:
        active.tokens["bob"] = active.rig.connect("bob")
    conn, token = active.tokens["bob"]
    return active.rig.call(
        conn,
        "ext_call",
        token=token,
        tool=f"board_planner_{tool}",
        args=args,
        orchestrator_credential=PLANNER_PROOF,
    )


def test_planner_discovery_and_calls_require_named_proof_and_own_connection(
    relay_home: Path,
) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        active.post()
        workdir = relay_home / "bob"
        workdir.mkdir()
        path = active.rig.roster_path
        path.write_text(path.read_text().replace("[agents.bob]", f'[agents.bob]\ncwd="{workdir}"'))
        for claimed_name in ("bob", None):
            untrusted = active.rig.hello()
            reg = active.rig.register(untrusted, claimed_name, cwd=str(workdir))
            assert reg["agent"]["name"] == "bob"
            assert PLANNER_TOOLS.isdisjoint(tool["name"] for tool in reg["ext_tools"])
            with pytest.raises(RelayError, match="planner notice"):
                active.rig.call(
                    untrusted, "ext_call", token=reg["token"], tool="board_planner_notices"
                )

        trusted = active.rig.hello()
        reg = active.rig.register(trusted, "bob", orchestrator_credential=PLANNER_PROOF)
        tools = {tool["name"] for tool in reg["ext_tools"]}
        assert tools >= PLANNER_TOOLS
        assert PLANNER_PROOF not in json.dumps(reg)
        current = active.rig.store.registration(reg["token"])
        config = load_managed_config(active.rig.paths)
        roster = active.rig.roster.current()
        assert current is not None
        assert config is not None
        assert config.discover_actions(current, roster, PLANNER_PROOF) == set()
        assert not config.allows_human_decisions(current, roster, PLANNER_PROOF)
        assert config.authorize_operator(PLANNER_PROOF) is None
        payload = {"token": reg["token"], "tool": "board_planner_notices"}
        for proof in (None, "incorrect-proof"):
            with pytest.raises(RelayError, match="planner notice"):
                active.rig.call(trusted, "ext_call", **payload, orchestrator_credential=proof)
        with pytest.raises(RelayError, match="planner notice"):
            active.rig.call(
                active.rig.hello(), "ext_call", **payload, orchestrator_credential=PLANNER_PROOF
            )
        reply = active.rig.call(
            trusted, "ext_call", **payload, orchestrator_credential=PLANNER_PROOF
        )
        [notice] = notice_page(reply)
        assert PLANNER_PROOF not in json.dumps(reply)
        receipt = {"id": notice["id"], "ticket_id": notice["ticket_id"]}
        with pytest.raises(RelayError, match="planner notice"):
            active.rig.call(
                active.rig.hello(),
                "ext_call",
                token=reg["token"],
                tool="board_planner_ack",
                args=receipt,
                orchestrator_credential=PLANNER_PROOF,
            )
        assert (
            active.rig.call(trusted, "ext_call", **payload, orchestrator_credential=PLANNER_PROOF)
            == reply
        )
        (active.rig.paths.config_dir / "bob.key").unlink()
        with pytest.raises(RelayError, match="planner notice"):
            active.rig.call(trusted, "ext_call", **payload, orchestrator_credential=PLANNER_PROOF)


def test_mcp_uses_private_planner_proof_on_the_registered_socket(
    relay_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        ticket = active.post()
        rig = active.rig

        class LocalClient(RelayClient):
            def __init__(self, client: str) -> None:
                super().__init__(rig.paths.socket)
                self.conn = rig.hello(client=client)

            def call(
                self, op: str, args: Mapping[str, object], *, timeout_s: float | None = None
            ) -> dict[str, object]:
                return rig.call(self.conn, op, **args)

            def close(self) -> None:
                rig.service.connection_closed(self.conn)

        launcher = DaemonLauncher(rig.paths, clock=rig.clock, command=["/bin/true"], env={})
        monkeypatch.setattr(launcher, "connect", lambda *, client, wait_s=3.0: LocalClient(client))
        proof = rig.paths.config_dir / "bob.key"
        args = _register_args(
            Harness.OPENCODE, {"MZ_RELAY_NAME": "bob", ORCHESTRATOR_AUTH_FILE: str(proof)}
        )
        presence = PresenceSession(launcher, args, clock=rig.clock, owned_calls=True)
        presence.start()
        backend = RelayToolBackend(presence, launcher, orchestrator_auth=proof)
        try:
            assert {tool["name"] for tool in backend.extension_tools()} >= PLANNER_TOOLS
            assert "Check board_planner_notices" in backend.instructions()
            [notice] = notice_page({"text": backend.ext_call("board_planner_notices", {})})
            assert notice["ticket_id"] == ticket
            receipt = {"id": notice["id"], "ticket_id": ticket}
            assert json.loads(backend.ext_call("board_planner_ack", receipt))["acknowledged"]
            proof.write_text("rotated-test-proof\n")
            assert json.loads(backend.ext_call("board_planner_ack", receipt))["acknowledged"]
        finally:
            backend.close()


def test_offline_notice_replays_and_exact_receipts_survive_restart(relay_home: Path) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        active.human("create_project", name="other", default_access="write")
        active.post(project="other")
        ticket = active.post(title="Untrusted title", body="Untrusted body")
        active.human("reprioritize", id=ticket, priority=2)
        assert "bob" not in active.rig.store.online_names()

    with board(relay_home) as active:
        page = planner_tool(active, "notices")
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
        assert page == planner_tool(active, "notices")

    with board(relay_home) as active:
        assert planner_tool(active, "notices") == page
        active.human("reprioritize", id=ticket, priority=3)
        assert not planner_tool(active, "ack", ticket_id=ticket, id=original)["acknowledged"]
        [current] = notice_page(planner_tool(active, "notices"))
        latest = current["id"]
        assert latest != original
        assert current["version"] == 3
        assert planner_tool(active, "ack", ticket_id=ticket, id=latest)["acknowledged"]
        assert planner_tool(active, "ack", ticket_id=ticket, id=latest)["acknowledged"]

    with board(relay_home) as active:
        assert planner_tool(active, "notices")["notices"] == []
        active.human("reprioritize", id=ticket, priority=4)
        assert planner_tool(active, "notices")["notices"]


def test_notice_access_is_rechecked_and_receipts_leave_claims_untouched(relay_home: Path) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        active.human("set_access", project="web", agent="bob", access="read")
        ticket = active.post()
        active.tool("alice", "claim", id=ticket)
        with closing(sqlite3.connect(db_path(active))) as db:
            before = db.execute("SELECT * FROM tasks WHERE id=?", (ticket,)).fetchone()
            conn = active.rig.hello()
            reg = active.rig.register(conn, "bob", orchestrator_credential=PLANNER_PROOF)
            assert {tool["name"] for tool in reg["ext_tools"]} >= PLANNER_TOOLS
            active.rig.service.connection_closed(conn)
            with pytest.raises(RelayError, match="planner notice"):
                active.rig.call(
                    active.rig.hello(),
                    "ext_call",
                    token=reg["token"],
                    tool="board_planner_notices",
                    orchestrator_credential=PLANNER_PROOF,
                )
            with pytest.raises(RelayError, match="planner notice"):
                active.tool("alice", "planner_notices")
            reply = planner_tool(active, "notices")
            [notice] = notice_page(reply)
            receipt = {"ticket_id": ticket, "id": notice["id"]}
            assert notice["ready"] is False
            active.human("set_access", project="web", agent="bob", access="none")
            denied = active.rig.register(
                active.rig.hello(), "bob", orchestrator_credential=PLANNER_PROOF
            )
            assert PLANNER_TOOLS.isdisjoint(tool["name"] for tool in denied["ext_tools"])
            for tool, args in (("notices", {}), ("ack", receipt)):
                with pytest.raises(RelayError, match="planner notice"):
                    planner_tool(active, tool, **args)
            active.human("set_access", project="web", agent="bob", access="read")
            assert planner_tool(active, "notices") == reply
            assert planner_tool(active, "ack", **receipt)["acknowledged"]
            assert db.execute("SELECT * FROM tasks WHERE id=?", (ticket,)).fetchone() == before

            path = active.rig.roster_path
            path.write_text(path.read_text().replace('principal = "bob"', 'principal = "alice"'))
            with pytest.raises(RelayError, match="planner notice"):
                planner_tool(active, "ack", **receipt)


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
        [blocked] = notice_page(planner_tool(active, "notices"))
        assert blocked["ticket_id"] == ticket
        assert not blocked["ready"]
        assert planner_tool(active, "ack", ticket_id=ticket, id=blocked["id"])["acknowledged"]
        [next_notice] = notice_page(planner_tool(active, "notices"))
        assert next_notice["ticket_id"] == next_ticket

        active.human("move", id=dependency, state="done")
        [ready] = notice_page(planner_tool(active, "notices"))
        assert ready["ticket_id"] == ticket
        assert ready["version"] == blocked["version"]
        assert ready["ready_generation"] == blocked["ready_generation"] + 1
        assert ready["ready"]
        assert ready["id"] != blocked["id"]
        assert not planner_tool(active, "ack", ticket_id=ticket, id=blocked["id"])["acknowledged"]
        assert not planner_tool(active, "ack", ticket_id=dependency, id=ready["id"])["acknowledged"]
        assert notice_page(planner_tool(active, "notices")) == [ready]


def test_planner_edits_are_reasoned_cas_and_do_not_requeue_themselves(relay_home: Path) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        task, dependency = active.post(), active.post()
        edit = dict(id=task, expected_version=1, reason="Clarify the acceptance checks")
        result = planner_tool(active, "edit", **edit, priority=4, depends_on=[dependency])
        assert result["changed"] is True
        assert [notice["ticket_id"] for notice in notice_page(planner_tool(active, "notices"))] == [
            dependency
        ]
        with pytest.raises(RelayError, match="revision"):
            planner_tool(active, "edit", **edit, priority=5)
        assert (
            planner_tool(active, "edit", **{**edit, "expected_version": 2}, priority=4)["changed"]
            is False
        )
        with pytest.raises(RelayError, match="cycle"):
            planner_tool(
                active,
                "edit",
                id=dependency,
                expected_version=1,
                reason="Review",
                depends_on=[task],
            )
        active.tool("alice", "claim", id=dependency)
        with pytest.raises(RelayError, match="unheld"):
            planner_tool(
                active, "edit", id=dependency, expected_version=2, reason="Review", priority=9
            )
        with closing(sqlite3.connect(db_path(active))) as db:
            assert db.execute(
                "SELECT actor,note FROM task_events WHERE task=? AND kind='planner_edited'", (task,)
            ).fetchall() == [("bob", edit["reason"])]


def test_planner_routes_exact_ready_generation_once_across_restart(relay_home: Path) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        dependency = active.post()
        ticket = active.post(depends_on=[dependency])
        handoff = dict(id=ticket, expected_version=1, ready_generation=1, worker="alice")
        with pytest.raises(RelayError, match="ready generation"):
            planner_tool(active, "handoff", **handoff)
        active.human("move", id=dependency, state="done")
        active.human("move", id=dependency, state="open")
        active.human("move", id=dependency, state="done")
        with pytest.raises(RelayError, match="ready generation"):
            planner_tool(active, "handoff", **handoff)
        handoff["ready_generation"] = 2
        original = planner_tool(active, "handoff", **handoff)
        assert original["replayed"] is False

    with board(relay_home) as active:
        replay = planner_tool(active, "handoff", **handoff)
        assert replay["replayed"] is True
        assert replay["reservation"] == original["reservation"]
        received = active.tool("alice", "reservation")
        assert received["reservation"] == original["reservation"]
        assert active.tool("alice", "claim", id=ticket)["id"] == ticket
        assert planner_tool(active, "handoff", **handoff)["replayed"] is True
        with closing(sqlite3.connect(db_path(active))) as db:
            assert db.execute("SELECT count(*) FROM static_reservations").fetchone() == (1,)


def test_planner_handoff_binds_required_human_approval(relay_home: Path) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        ticket = active.post()
        config_dir = active.rig.paths.config_dir
        operator = config_dir / "operator.key"
        operator.touch(mode=0o600)
        operator.write_text("test-board-operator\n")
        (config_dir / "managed.toml").write_text(
            'operator_capability="operator.key"\n[orchestrators.bob]\ncapability="bob.key"\n'
            'projects=["web"]\nprofiles=[]\nrepositories=[]\nactions=[]\n'
            "human_decisions=true\ndispatch_approval=true\n"
        )
        arguments = dict(id=ticket, expected_version=1, ready_generation=1, worker="alice")
        handoff = Handoff.parse(arguments)
        with pytest.raises(RelayError, match=handoff.approval_id):
            planner_tool(active, "handoff", **arguments)

        def approve(request: Handoff, *, version: int) -> object:
            conn, token = active.tokens["bob"]
            row = active.rig.call(
                conn,
                "decision_request",
                token=token,
                orchestrator_credential=PLANNER_PROOF,
                ticket=ticket,
                operation_id=request.approval_id,
                kind="approval",
                question="Reserve the ticket?",
                context="Planner handoff",
                dispatch=dict(worker_id=request.worker, ticket_version=version, ready_generation=1),
            )
            decision = row["id"]
            active.rig.call(
                active.rig.hello(client="cli"),
                "managed_human",
                action="decision_answer",
                operator_credential="test-board-operator",
                args={"id": decision, "status": "approved"},
            )
            return decision

        old = approve(handoff, version=2)
        with pytest.raises(RelayError, match="matching approval"):
            planner_tool(active, "handoff", **arguments, decision_id=old)
        active.human("reprioritize", id=ticket, priority=3)
        revised = {**arguments, "expected_version": 2}
        with pytest.raises(RelayError, match="matching approval"):
            planner_tool(active, "handoff", **revised, decision_id=old)
        approval = approve(Handoff.parse(revised), version=2)
        result = planner_tool(active, "handoff", **revised, decision_id=approval)
        assert result["replayed"] is False
        assert active.tool("alice", "reservation")["reservation"] == result["reservation"]
        # A different persisted receipt must not stand in for the exact approval.
        with closing(sqlite3.connect(db_path(active))) as db, db:
            db.execute("UPDATE board_handoff_origins SET decision_id=?", (old,))
        assert active.tool("alice", "reservation")["reservation"] is None
        with pytest.raises(RelayError, match="already been routed"):
            planner_tool(active, "handoff", **revised, decision_id=approval)
        with pytest.raises(RelayError, match="authority changed"):
            active.tool("alice", "claim", id=ticket)


def test_planner_write_admission_checks_grant_scope_and_caller_edge(relay_home: Path) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        active.human("create_project", name="other", default_access="write")
        local, foreign = active.post(), active.post(project="other")
        with pytest.raises(RelayError, match="no task"):
            planner_tool(
                active, "edit", id=local, expected_version=1, reason="Plan", depends_on=[foreign]
            )
        active.human("set_access", project="web", agent="bob", access="read")
        with pytest.raises(RelayError, match="Board write access"):
            planner_tool(active, "edit", id=local, expected_version=1, reason="Plan", priority=4)
        active.human("set_access", project="web", agent="bob", access="write")
        path = active.rig.roster_path
        path.write_text(path.read_text() + '\n[inbound]\nalice=["carol"]\n')
        with pytest.raises(RelayError, match="inbound"):
            planner_tool(
                active, "handoff", id=local, expected_version=1, ready_generation=1, worker="alice"
            )
        with closing(sqlite3.connect(db_path(active))) as db:
            assert db.execute("SELECT count(*) FROM static_reservations").fetchone() == (0,)


def test_managed_board_notices_do_not_grant_static_planner_writes(relay_home: Path) -> None:
    with board(relay_home) as active:
        active.human("create_project", name="web", default_access="write")
        ticket = active.post()
        with closing(sqlite3.connect(db_path(active), isolation_level=None)) as db:
            migrate_managed(db)
            with transaction(db):
                db.execute("INSERT INTO managed_projects(project,repo_alias) VALUES('web','repo')")
        assert notice_page(planner_tool(active, "notices"))[0]["ticket_id"] == ticket
        with pytest.raises(RelayError, match="static project"):
            planner_tool(active, "edit", id=ticket, expected_version=1, reason="Plan", priority=1)
