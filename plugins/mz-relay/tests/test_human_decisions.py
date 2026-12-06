"""Human decisions through the relay's workflow and operator APIs."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from mz_relay.errors import RelayError
from mz_relay.ext.board import Board
from mz_relay.ids import new_id
from relay_rig import ServiceRig, running_daemon
from test_daemon_managed_ui import Browser, DaemonUi, launch_ui
from test_daemon_managed_ui import managed_home as managed_home
from test_daemon_managed_ui import operator_tty as operator_tty
from test_managed_control import OPERATOR as UI_OPERATOR_PROOF
from test_managed_control import ManagedFiles, call, catalog, human
from test_managed_control import managed_files as managed_files
from test_relayd_lifecycle import Home

REQUEST: Mapping[str, object] = {
    "operation_id": "build-7:release",
    "ticket": "team-7",
    "kind": "approval",
    "question": "Deploy this revision?",
    "context": "Checks passed on the candidate.",
}
PROOF = "fixture-orchestrator"
OPERATOR = "fixture-operator"


def test_authorized_workflow_can_request_and_poll_over_mcp(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    files.edit_config("[orchestrators.alice]", "[orchestrators.alice]\nhuman_decisions = true")
    with running_daemon(files.paths, roster_text=files.roster):
        with files.client() as cli:
            cli.call(
                "ext_human",
                {
                    "ext": "board",
                    "action": "create_project",
                    "args": {"name": "team", "zone": "personal"},
                    "operator_credential": UI_OPERATOR_PROOF,
                },
            )
        with files.mcp(relay_env) as unspecified:
            assert "decision_request" not in catalog(unspecified)
        with files.mcp(files.orchestrator(relay_env)) as mcp:
            assert {"decision_request", "decision_result"} <= catalog(mcp)
            pending = call(mcp, "decision_request", **REQUEST)
        with files.client() as cli:
            answered = human(cli, "decision_answer", id=pending["id"], status="approved")
        with files.mcp(files.orchestrator(relay_env)) as mcp:
            assert "decision_result" in catalog(mcp)
            result = call(
                mcp, "decision_result", project="team", operation_id=REQUEST["operation_id"]
            )
            assert result == answered
            assert result["operator"] == "user"
            assert result["reason"] is None


@pytest.fixture(params=[False, True], ids=["daemon-ui", "standalone-ui"])
def decision_ui(
    request: pytest.FixtureRequest, managed_home: Home, operator_tty: int
) -> Iterator[DaemonUi]:
    standalone = request.param is True
    if standalone:
        managed_home.connect(managed_home.start()).close()
    with launch_ui(managed_home, operator_tty, standalone=standalone) as ui:
        ui.sign_in()
        yield ui
    if standalone:
        assert UI_OPERATOR_PROOF not in ui.stdout.read_text()
        stderr = ui.stderr.read_text()
        assert UI_OPERATOR_PROOF not in stderr
        assert ui.browser.cookie.partition("=")[2] not in stderr
    else:
        ui.assert_clean_logs()


def test_browser_decision_actions_require_sign_in_and_same_origin(
    decision_ui: DaemonUi, managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    files.edit_config("[orchestrators.alice]", "[orchestrators.alice]\nhuman_decisions = true")
    decision_ui.browser.ok("/api/ext/board/create_project", {"name": "team", "zone": "personal"})
    with files.mcp(files.orchestrator(relay_env)) as mcp:
        assert "decision_request" in catalog(mcp)
        pending = call(mcp, "decision_request", **REQUEST)
        later = call(mcp, "decision_request", **{**REQUEST, "operation_id": "another-request"})
    held_id = new_id()
    with files.client("mcp") as agent:
        registration = agent.call(
            "register",
            {"name": "carol", "harness": "opencode", "cwd": str(files.repo), "pid": 1},
        )
        held = agent.call(
            "send",
            {
                "id": held_id,
                "token": registration["token"],
                "to": "alice",
                "kind": "request",
                "body": "Legacy hold",
            },
        )
        assert held["status"] == "held"
    browser = decision_ui.browser
    listed, answer = "/api/managed/decision_list", "/api/managed/decision_answer"
    lookup = "/api/managed/decision_result"
    target = {"id": pending["id"]}
    args = {**target, "status": "denied", "reason": "Wait for sign-off."}
    browser.expect(401, listed, {}, headers={"Cookie": ""})
    browser.expect(401, answer, args, headers={"Cookie": ""})
    browser.expect(401, lookup, target, headers={"Cookie": ""})
    foreign = {"Origin": "http://other.example"}
    browser.expect(403, listed, {}, headers=foreign)
    browser.expect(403, answer, args, headers=foreign)
    browser.expect(403, lookup, target, headers=foreign)
    first = browser.ok(listed, {"limit": 1})
    assert first == {"decisions": [pending], "next_after": pending["id"]}
    assert browser.ok(listed, {"after": first["next_after"], "limit": 1}) == {
        "decisions": [later],
        "next_after": None,
    }
    assert browser.ok(lookup, target) == pending
    browser.expect(400, answer, {**args, "operator_credential": OPERATOR})
    denied = browser.ok(answer, {**args, "operator": "alice"})
    assert denied["status"] == "denied"
    assert denied["operator"] == "user"
    assert denied["reason"] == args["reason"]
    recovery = Browser(browser.port, browser.cookie)
    assert recovery.ok(lookup, target) == denied
    recovery.expect(404, lookup, {"id": 999})
    recovery.expect(400, lookup, {"id": True})
    assert browser.ok(answer, args) == denied
    browser.expect(409, answer, {**args, "reason": "Changed."})
    assert browser.ok(listed, {}) == {"decisions": [later], "next_after": None}
    release = browser.ok("/api/decide", {"source": "carol", "id": held_id, "decision": "approve"})
    assert release["status"] == "queued"
    assert browser.ok(listed, {}) == {"decisions": [later], "next_after": None}


@pytest.fixture
def rig(relay_home: Path) -> Iterator[ServiceRig]:
    with ServiceRig(relay_home, extensions=(Board(),)) as service:
        yield service


def config(rig: ServiceRig, *, grant: bool = True) -> Path:
    root = rig.paths.config_dir
    for name, proof in (("workflow", PROOF), ("human", OPERATOR), ("other", "fixture-other")):
        key = root / f"{name}.key"
        key.write_text(proof)
        key.chmod(0o600)
    path = root / "managed.toml"
    path.write_text(
        f"""
operator_capability = "human.key"
[orchestrators.alice]
capability = "workflow.key"
projects = ["team"]
profiles = []
repositories = []
actions = []
human_decisions = {str(grant).lower()}

[orchestrators.bob]
capability = "other.key"
projects = ["team"]
profiles = []
repositories = []
actions = []
human_decisions = true
"""
    )
    path.chmod(0o600)
    if not rig.extensions.can_access_board_project("team", "personal"):
        rig.call(
            rig.hello(client="cli"),
            "ext_human",
            ext="board",
            action="create_project",
            args={"name": "team", "zone": "personal"},
            operator_credential=OPERATOR,
        )
    return path


def request(rig: ServiceRig, **changes: object) -> dict[str, object]:
    conn, token = rig.connect("alice")
    args = {**REQUEST, "token": token, "orchestrator_credential": PROOF, **changes}
    return rig.call(conn, "decision_request", **args)


def operator(
    rig: ServiceRig, action: str, args: Mapping[str, object], *, proof: str = OPERATOR
) -> dict[str, object]:
    return rig.call(
        rig.hello(client="cli"),
        "managed_human",
        action=action,
        args=dict(args),
        operator_credential=proof,
    )


def test_pending_and_denied_survive_restart_without_workers(relay_home: Path) -> None:
    with ServiceRig(relay_home, extensions=(Board(),)) as rig:
        config(rig)
        pending = request(rig)
        assert pending["status"] == "pending"
        assert pending["answer"] is None
        assert pending["operator"] is None
        assert pending["reason"] is None
        assert pending["ticket"] == "team-7"
        assert rig.store.counts().get("queued", 0) == 0
        assert request(rig) == pending
        with pytest.raises(RelayError) as caught:
            request(rig, question="Changed question?")
        assert caught.value.code == "conflict"

    with ServiceRig(relay_home, extensions=(Board(),)) as rig:
        assert operator(rig, "decision_list", {}) == {"decisions": [pending], "next_after": None}
        args = {"id": pending["id"], "status": "denied", "reason": "Checks are stale."}
        denied = operator(rig, "decision_answer", args)
        assert denied["status"] == "denied"
        assert denied["answer"] is None
        assert denied["operator"] == "user"
        assert denied["reason"] == args["reason"]
        assert operator(rig, "decision_answer", args) == denied
        with pytest.raises(RelayError) as caught:
            operator(rig, "decision_answer", {**args, "reason": "Different reason."})
        assert caught.value.code == "conflict"
        with pytest.raises(RelayError) as caught:
            operator(rig, "decision_answer", {"id": pending["id"], "status": "approved"})
        assert caught.value.code == "conflict"
        assert operator(rig, "decision_list", {})["decisions"] == []

    with ServiceRig(relay_home, extensions=(Board(),)) as rig:
        assert operator(rig, "decision_result", {"id": pending["id"]}) == denied
        conn, token = rig.connect("alice")
        assert (
            rig.call(
                conn,
                "decision_result",
                token=token,
                orchestrator_credential=PROOF,
                project="team",
                operation_id=REQUEST["operation_id"],
            )
            == denied
        )
        assert request(rig) == denied
        assert rig.store.counts().get("queued", 0) == 0


def test_requests_require_a_scoped_capability_on_the_original_connection(rig: ServiceRig) -> None:
    config(rig, grant=False)
    with pytest.raises(RelayError) as caught:
        request(rig)
    assert caught.value.code == "bad_token"

    config(rig)
    conn, token = rig.connect("alice")
    args = {**REQUEST, "token": token, "orchestrator_credential": PROOF}
    for caller, changes in (
        (rig.hello(), {}),
        (conn, {"orchestrator_credential": "wrong", "role": "orchestrator"}),
        (conn, {"orchestrator_credential": OPERATOR}),
        (conn, {"ticket": "team-other-7"}),
        (conn, {"ticket": "other-7"}),
    ):
        with pytest.raises(RelayError) as caught:
            rig.call(caller, "decision_request", **{**args, **changes})
        assert caught.value.code == "bad_token"
    assert operator(rig, "decision_list", {})["decisions"] == []


def test_operator_proof_and_requester_identity_are_independent(rig: ServiceRig) -> None:
    config(rig)
    pending = request(rig)
    answer = {"id": pending["id"], "status": "approved"}
    for action, args in (
        ("decision_list", {}),
        ("decision_answer", answer),
        ("decision_result", {"id": pending["id"]}),
    ):
        with pytest.raises(RelayError) as caught:
            operator(rig, action, args, proof=PROOF)
        assert caught.value.code == "bad_token"
        with pytest.raises(RelayError) as caught:
            rig.call(
                rig.hello(), "managed_human", action=action, args=args, operator_credential=OPERATOR
            )
        assert caught.value.code == "not_allowed"

    approved = operator(rig, "decision_answer", answer)
    assert approved["status"] == "approved"
    conn, token = rig.connect("bob")
    with pytest.raises(RelayError) as caught:
        rig.call(
            conn,
            "decision_result",
            token=token,
            orchestrator_credential="fixture-other",
            project="team",
            operation_id=REQUEST["operation_id"],
        )
    assert caught.value.code == "not_found"
    assert request(rig) == approved


def test_choice_and_clarification_answers_are_validated_and_replayable(rig: ServiceRig) -> None:
    config(rig)
    choice = request(rig, kind="choice", choices=["blue", "green"])
    clarify = request(rig, operation_id="follow-up", kind="clarification")
    page = operator(rig, "decision_list", {"limit": 1})
    assert page == {"decisions": [choice], "next_after": choice["id"]}
    assert operator(rig, "decision_list", {"after": choice["id"]}) == {
        "decisions": [clarify],
        "next_after": None,
    }

    for invalid in (
        {"status": "approved"},
        {"status": "answered", "answer": "red"},
        {"status": "answered", "answer": " "},
        {"status": "pending"},
    ):
        with pytest.raises(RelayError) as caught:
            operator(rig, "decision_answer", {"id": choice["id"], **invalid})
        assert caught.value.code == "invalid_args"
    for row, answer in ((choice, "blue"), (clarify, "Use the staging credentials.")):
        args = {"id": row["id"], "status": "answered", "answer": answer}
        saved = operator(rig, "decision_answer", args)
        assert saved["status"] == "answered"
        assert saved["answer"] == answer
        assert operator(rig, "decision_answer", args) == saved


@pytest.mark.parametrize(
    "changes",
    [
        {"question": "x" * 1025},
        {"context": "\x00"},
        {"operation_id": " "},
        {"ticket": "team"},
        {"kind": "choice", "choices": ["same", "same"]},
        {"kind": "choice", "choices": ["x"] * 9},
    ],
)
def test_malformed_or_oversized_requests_are_refused(
    rig: ServiceRig, changes: Mapping[str, object]
) -> None:
    config(rig)
    with pytest.raises(RelayError) as caught:
        request(rig, **changes)
    assert caught.value.code == "invalid_args"


@pytest.mark.parametrize(
    "changes",
    [
        {"dispatch": None},
        {"dispatch": {"worker_id": "alice"}},
        {"dispatch": {"worker_id": "mzr-target", "attempt_id": "short"}},
        {"dispatch": {"worker_id": "mzr-target", "action": "restart"}},
        {"dispatch": {"worker_id": "mzr-target"}, "kind": "clarification"},
        {"dispatch": {"worker_id": "mzr-target"}, "operation_id": REQUEST["operation_id"]},
    ],
)
def test_invalid_dispatch_proposals_do_not_create_decisions(
    rig: ServiceRig, changes: Mapping[str, object]
) -> None:
    config(rig)
    args = {"operation_id": "dispatch-bad", **changes}
    with pytest.raises(RelayError) as caught:
        request(rig, **args)
    assert caught.value.code == "invalid_args"
    assert operator(rig, "decision_list", {})["decisions"] == []


def test_migration_keeps_corporate_message_holds(relay_home: Path) -> None:
    with ServiceRig(relay_home, extensions=(Board(),)) as rig:
        config(rig)
        path = rig.paths.db
        conn, token = rig.connect("carol")
        held = rig.send(conn, token, "alice")
        assert held["status"] == "held"

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE IF EXISTS human_decisions")
        db.execute("UPDATE meta SET value = '3' WHERE key = 'schema_version'")

    with ServiceRig(relay_home, extensions=(Board(),)) as rig:
        pending = request(rig)
        assert operator(rig, "decision_list", {})["decisions"] == [pending]
        cli = rig.hello(client="cli")
        assert [row["id"] for row in rig.call(cli, "held")["messages"]] == [held["id"]]
        released = rig.call(cli, "decide", id=held["id"], source="carol", decision="approve")
        assert released["status"] == "queued"
        assert operator(rig, "decision_list", {})["decisions"] == [pending]


def test_version_four_migration_preserves_decision_without_inventing_attribution(
    relay_home: Path,
) -> None:
    with ServiceRig(relay_home, extensions=(Board(),)) as rig:
        config(rig)
        path = rig.paths.db
        pending = request(rig)
        args = {"id": pending["id"], "status": "denied"}
        previous = operator(rig, "decision_answer", args)

    with closing(sqlite3.connect(path)) as db, db:
        columns = {column[1] for column in db.execute("PRAGMA table_info(human_decisions)")}
        for name in ("operator", "reason"):
            if name in columns:
                db.execute(f"ALTER TABLE human_decisions DROP COLUMN {name}")
        db.execute("UPDATE meta SET value = '4' WHERE key = 'schema_version'")

    with ServiceRig(relay_home, extensions=(Board(),)) as rig:
        result = operator(rig, "decision_result", {"id": pending["id"]})
        assert result == {**previous, "operator": None, "reason": None}
        assert operator(rig, "decision_answer", args) == result


@pytest.mark.parametrize(
    ("status", "reason"),
    [("denied", " "), ("denied", 1), ("denied", "x" * 4097), ("approved", "No")],
)
def test_invalid_denial_reason_does_not_answer(
    rig: ServiceRig, status: str, reason: object
) -> None:
    config(rig)
    pending = request(rig)
    with pytest.raises(RelayError) as caught:
        operator(rig, "decision_answer", {"id": pending["id"], "status": status, "reason": reason})
    assert caught.value.code == "invalid_args"
    assert operator(rig, "decision_list", {})["decisions"] == [pending]


def test_concurrent_mutations_emit_only_committed_decision_events(rig: ServiceRig) -> None:
    config(rig)
    first = rig.store.events_after(None, 1).last_seq
    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = list(pool.map(lambda _: request(rig), range(4)))
        assert pending == [pending[0]] * 4
        args = {"id": pending[0]["id"], "status": "approved"}
        answers = list(pool.map(lambda _: operator(rig, "decision_answer", args), range(4)))
        assert answers == [answers[0]] * 4
    events = rig.store.events_after(first, 100).events
    assert [event.agent for event in events if event.source == "decisions"] == ["alice", "user"]
