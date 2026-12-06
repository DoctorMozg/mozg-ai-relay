"""Protected Board tasks require an attributable, revision-bound test handoff."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from mz_relay.errors import RelayError
from mz_relay.ext import board_handoff
from mz_relay.ext.board_data import transaction
from mz_relay.managed.contracts import WorkerSpec
from mz_relay.roster import Harness
from test_managed_board import GRANTS, ManagedTools


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


class HandoffRig:
    def __init__(self, root: Path) -> None:
        self.tools = ManagedTools(
            root, extra_workers=(WorkerSpec("tests", Harness.CODEX, "primary", "tester", GRANTS),)
        )
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "Relay test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "src").mkdir()
        (self.repo / "tests").mkdir()
        self.base = self.commit("src/feature.py", "broken\n")
        self.red = self.tools.post()
        self.work = self.tools.post()
        worker = self.tools.contexts
        with self.tools.records.connect() as db, transaction(db):
            board_handoff.install_policy(
                db,
                self.work,
                board_handoff.AcceptancePolicy(
                    repository=self.repo,
                    base_commit=self.base,
                    owned_paths=("src",),
                    test_paths=("tests",),
                    coder=worker["build"].attempt.worker_id,
                    test_writer=worker["tests"].attempt.worker_id,
                    reviewer=worker["judge"].attempt.worker_id,
                    red_ticket=self.red,
                ),
            )

    def commit(self, filename: str, contents: str) -> str:
        (self.repo / filename).write_text(contents)
        git(self.repo, "add", "--", filename)
        git(self.repo, "commit", "-qm", f"change {filename}")
        return git(self.repo, "rev-parse", "HEAD")

    def claim(self, ticket: str, slot: str) -> None:
        self.tools.call("board_claim", {"id": ticket}, slot=slot)

    def report(self, ticket: str, commit: str, *, result: str = "red") -> None:
        self.tools.call(
            "board_update",
            {
                "id": ticket,
                "state": "review",
                "test_report": {
                    "commit": commit,
                    "command": "pytest",
                    "result": result,
                    "details": "the regression assertion failed" if result == "red" else "passed",
                },
            },
            slot="tests",
        )

    def review(self, ticket: str, *, candidate: str | None = None) -> None:
        args = {"id": ticket, "decision": "approve"}
        if candidate:
            args.update(candidate_commit=candidate, note="Owned paths and acceptance verified")
        self.tools.call("board_review", args, slot="judge")

    def accept_red(self) -> None:
        self.claim(self.red, "tests")
        revision = self.commit("tests/test_feature.py", "regression\n")
        self.report(self.red, revision)
        self.review(self.red)
        self.claim(self.work, "build")

    def submit(self, candidate: str) -> None:
        self.tools.call(
            "board_update",
            {
                "id": self.work,
                "state": "review",
                "candidate_commit": candidate,
                "green_report": {"command": "pytest", "details": "all assertions passed"},
            },
        )


@pytest.fixture
def handoff(tmp_path: Path) -> Iterator[HandoffRig]:
    rig = HandoffRig(tmp_path)
    try:
        yield rig
    finally:
        rig.tools.ext.close()


def test_implementation_acceptance_requires_claimed_red_and_exact_reviewer(
    handoff: HandoffRig,
) -> None:
    with pytest.raises(RelayError, match="unfinished dependencies"):
        handoff.claim(handoff.work, "build")
    with pytest.raises(RelayError, match="test writer"):
        handoff.claim(handoff.red, "build")
    handoff.accept_red()
    candidate = handoff.commit("src/feature.py", "fixed\n")
    handoff.submit(candidate)
    for action, args in (("move", {"state": "done"}), ("approve", {})):
        with pytest.raises(RelayError, match="reviewer"):
            handoff.tools.ext.human("board", action, {"id": handoff.work, **args}, 20)
    with pytest.raises(RelayError, match="candidate"):
        handoff.review(handoff.work, candidate=handoff.base)
    handoff.review(handoff.work, candidate=candidate)
    result = handoff.tools.ext.human("board", "task", {"id": handoff.work}, 21)
    assert "done" in str(result["text"])
    assert candidate in str(result["test_handoff"])


@pytest.mark.parametrize("path", ["tests/test_feature.py", "unowned.py"])
def test_candidate_cannot_modify_files_outside_owned_paths(handoff: HandoffRig, path: str) -> None:
    handoff.accept_red()
    candidate = handoff.commit(path, "out of scope\n")
    handoff.submit(candidate)
    with pytest.raises(RelayError, match="owned paths"):
        handoff.review(handoff.work, candidate=candidate)


def test_explicit_exception_is_bound_to_initial_test_commit(handoff: HandoffRig) -> None:
    handoff.claim(handoff.red, "tests")
    revision = handoff.commit("tests/test_feature.py", "existing behavior\n")
    handoff.report(handoff.red, revision, result="green")
    with pytest.raises(RelayError, match="RED"):
        handoff.review(handoff.red)
    with pytest.raises(RelayError, match="current test commit"):
        handoff.tools.ext.human(
            "board",
            "allow_red_exception",
            {"id": handoff.red, "commit": handoff.base, "reason": "characterization"},
            11,
        )
    handoff.tools.ext.human(
        "board",
        "allow_red_exception",
        {"id": handoff.red, "commit": revision, "reason": "characterization"},
        11,
    )
    handoff.review(handoff.red)
    handoff.claim(handoff.work, "build")


def test_planned_ticket_requires_dispatched_attempt(handoff: HandoffRig) -> None:
    with handoff.tools.records.connect() as db:
        worker = handoff.tools.contexts["tests"].attempt.worker_id
        db.execute(
            "INSERT INTO managed_plan_tickets VALUES (?, ?, ?)", (handoff.red, worker, "user")
        )
    with pytest.raises(RelayError, match="admitted dispatch"):
        handoff.claim(handoff.red, "tests")
    with pytest.raises(RelayError, match="test writer"):
        handoff.claim(handoff.red, "judge")


def test_dependent_unit_uses_accepted_predecessor_commit(handoff: HandoffRig) -> None:
    handoff.accept_red()
    candidate = handoff.commit("src/feature.py", "first implementation\n")
    handoff.submit(candidate)
    handoff.review(handoff.work, candidate=candidate)
    next_red, next_work = handoff.tools.post(), handoff.tools.post()
    with handoff.tools.records.connect() as db, transaction(db):
        previous_policy = board_handoff._implementation(db, handoff.work)
        assert previous_policy is not None
        board_handoff.install_policy(db, next_work, replace(previous_policy, red_ticket=next_red))
        db.execute("INSERT INTO task_deps VALUES (?, ?)", (next_red, handoff.work))
    handoff.claim(next_red, "tests")
    red_candidate = handoff.commit("tests/test_next.py", "second regression\n")
    handoff.report(next_red, red_candidate)
    handoff.review(next_red)
    handoff.claim(next_work, "build")
    final = handoff.commit("src/next.py", "second implementation\n")
    handoff.work = next_work
    handoff.submit(final)
    handoff.review(next_work, candidate=final)


def test_followup_must_be_linked_reported_and_reviewed(handoff: HandoffRig) -> None:
    handoff.accept_red()
    candidate = handoff.commit("src/feature.py", "new behavior\n")
    args = {
        "id": handoff.work,
        "candidate_commit": candidate,
        "expected_behavior": "Handle empty input",
    }
    request = handoff.tools.call("board_request_test", args)
    assert handoff.tools.call("board_request_test", args)["request_id"] == request["request_id"]
    handoff.submit(candidate)
    with pytest.raises(RelayError, match="test handoff"):
        handoff.review(handoff.work, candidate=candidate)
    test_ticket = handoff.tools.post()
    with handoff.tools.records.connect() as db, transaction(db):
        board_handoff.attach_test(db, handoff.work, int(str(request["request_id"])), test_ticket)
    handoff.claim(test_ticket, "tests")
    test_commit = handoff.commit("tests/test_edge.py", "empty case\n")
    handoff.report(test_ticket, test_commit)
    with pytest.raises(RelayError, match="test handoff"):
        handoff.review(handoff.work, candidate=candidate)
    handoff.review(test_ticket)
    with pytest.raises(RelayError, match="contain"):
        handoff.review(handoff.work, candidate=candidate)
    handoff.tools.call(
        "board_review",
        {"id": handoff.work, "decision": "reject", "note": "Integrate tests"},
        slot="judge",
    )
    handoff.submit(test_commit)
    handoff.review(handoff.work, candidate=test_commit)
