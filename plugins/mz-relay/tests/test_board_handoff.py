"""Protected Board tasks require an attributable, revision-bound test handoff."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import cast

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
    def __init__(self, root: Path, *, panel: bool = False) -> None:
        panel_slots = ("judge", "panel-two", "panel-three") if panel else ()
        self.tools = ManagedTools(
            root,
            extra_workers=(
                WorkerSpec("tests", Harness.CODEX, "primary", "tester", GRANTS),
                *(
                    WorkerSpec(slot, Harness.CODEX, "primary", "reviewer", GRANTS)
                    for slot in panel_slots[1:]
                ),
            ),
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
                    panel_reviewers=tuple(worker[slot].attempt.worker_id for slot in panel_slots),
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

    def panel(self) -> board_handoff.ReviewPanelEvidence:
        result = self.tools.ext.human("board", "task", {"id": self.work}, 21)
        handoff = cast(dict[str, object], result["test_handoff"])
        return cast(board_handoff.ReviewPanelEvidence, handoff["review_panel"])

    def round(self) -> board_handoff.CurrentRound:
        current = self.panel()["current"]
        assert current is not None
        return current

    def vote(
        self, slot: str, candidate: str, round_id: int, decision: str, note: str
    ) -> dict[str, object]:
        return self.tools.call(
            "board_review",
            {
                "id": self.work,
                "decision": decision,
                "candidate_commit": candidate,
                "review_round": round_id,
                "note": note,
            },
            slot=slot,
        )


@pytest.fixture
def handoff(tmp_path: Path) -> Iterator[HandoffRig]:
    rig = HandoffRig(tmp_path)
    try:
        yield rig
    finally:
        rig.tools.ext.close()


@pytest.fixture
def panel(tmp_path: Path) -> Iterator[HandoffRig]:
    rig = HandoffRig(tmp_path, panel=True)
    try:
        rig.accept_red()
        yield rig
    finally:
        rig.tools.ext.close()


def test_panel_seals_notes_until_every_verdict_and_requires_fresh_votes(panel: HandoffRig) -> None:
    candidate = panel.commit("src/feature.py", "needs work\n")
    panel.submit(candidate)
    initial = panel.round()
    round_id = initial["id"]
    assert len(initial["pending"]) == 3
    panel.vote("judge", candidate, round_id, "reject", "Test error branch")
    panel.vote("judge", candidate, round_id, "reject", "Test error branch")
    early = panel.tools.call("board_get", {"id": panel.work})
    assert "Test error branch" not in str(early)
    with pytest.raises(RelayError, match="already"):
        panel.vote("judge", candidate, round_id, "approve", "Changed verdict")
    with pytest.raises(RelayError, match="selected"):
        panel.vote("tests", candidate, round_id, "approve", "Unassigned test writer")
    panel.vote("panel-two", candidate, round_id, "approve", "Reviewed dependencies")
    assert len(panel.round()["pending"]) == 1
    with pytest.raises(RelayError, match="review"):
        panel.tools.ext.human("board", "approve", {"id": panel.work}, 21)
    panel.vote("panel-three", candidate, round_id, "approve", "Reviewed edge cases")
    feedback = panel.tools.call("board_get", {"id": panel.work})
    assert "in_progress" in str(feedback["text"])
    last = panel.panel()
    assert last["current"] is None
    [history] = last["history"]
    assert history["outcome"] == "reject"
    assert [vote["note"] for vote in history["verdicts"]] == [
        "Test error branch",
        "Reviewed dependencies",
        "Reviewed edge cases",
    ]

    updated = panel.commit("src/feature.py", "fixed\n")
    panel.submit(updated)
    new_round = panel.round()
    assert new_round["id"] != round_id
    assert len(new_round["pending"]) == 3
    with pytest.raises(RelayError, match="round"):
        panel.vote("judge", updated, round_id, "approve", "Stale round")
    with pytest.raises(RelayError, match="candidate"):
        panel.vote("judge", candidate, new_round["id"], "approve", "Stale candidate")
    for slot in ("judge", "panel-two", "panel-three"):
        panel.vote(slot, updated, new_round["id"], "approve", "Pinned evidence verified")
    repeat = panel.vote(
        "panel-three", updated, new_round["id"], "approve", "Pinned evidence verified"
    )
    assert repeat["outcome"] == "approve"
    assert panel.panel()["history"][0]["outcome"] == "approve"
    result = panel.tools.ext.human("board", "task", {"id": panel.work}, 21)
    assert cast(dict[str, object], result["task"])["state"] == "done"


def test_out_of_scope_changes_cannot_open_a_panel_round(panel: HandoffRig) -> None:
    candidate = panel.commit("unowned.py", "out of scope\n")
    with pytest.raises(RelayError, match="owned paths"):
        panel.submit(candidate)
    assert panel.panel()["current"] is None


def test_panel_can_return_candidate_when_evidence_changes_after_submission(
    panel: HandoffRig,
) -> None:
    candidate = panel.commit("src/feature.py", "verified\n")
    panel.submit(candidate)
    review_round = panel.round()["id"]
    panel.vote("judge", candidate, review_round, "approve", "Verified candidate")
    panel.vote("panel-two", candidate, review_round, "approve", "Verified candidate")
    panel.tools.ext.human("board", "move", {"id": panel.red, "state": "open"}, 20)
    with pytest.raises(RelayError, match="Submit a rejection to return the ticket"):
        panel.vote("panel-three", candidate, review_round, "approve", "Verified candidate")
    assert len(panel.round()["pending"]) == 1
    assert panel.panel()["history"] == []
    panel.vote("panel-three", candidate, review_round, "reject", "RED evidence no longer accepted")
    assert panel.panel()["history"][0]["outcome"] == "reject"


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
