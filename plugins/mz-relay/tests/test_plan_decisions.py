from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import pytest
from mz_relay.errors import EnvelopeError, RelayError
from mz_relay.human_decisions import (
    PLAN_CONTEXT_LIMIT,
    DecisionAnswer,
    DecisionRequest,
    DispatchApproval,
)
from mz_relay.store import Store

PROJECT = "team"
REQUESTER = "alice"
OPERATION = "plan-1"
DIGEST = "a" * 64
CONTEXT = "RED test by writer, GREEN implementation by coder."


def test_plan_approval_is_bound_to_the_exact_proposal(tmp_path: Path) -> None:
    request = DecisionRequest.for_plan(PROJECT, OPERATION, DIGEST, CONTEXT)
    with closing(Store(tmp_path / "relay.db")) as store:
        queue = store.decisions
        pending = queue.submit(REQUESTER, request, 1)
        decision_id = pending["id"]
        assert type(decision_id) is int
        assert pending["kind"] == "approval"
        assert pending["context"] == CONTEXT
        assert pending["plan_digest"] == DIGEST
        assert "ticket" not in pending
        assert queue.pending(0, 10)["decisions"] == [pending]
        assert queue.submit(REQUESTER, request, 2) == pending
        assert not queue.approves_plan(
            REQUESTER, PROJECT, OPERATION, DIGEST, decision_id=decision_id
        )

        approval = DecisionAnswer("approved", None, None)
        approved = queue.answer(decision_id, approval, 3, operator="user")
        assert queue.submit(REQUESTER, request, 4) == approved
        assert queue.approves_plan(REQUESTER, PROJECT, OPERATION, DIGEST, decision_id=decision_id)
        for requester, project, digest, id_ in (
            (REQUESTER, PROJECT, "b" * 64, decision_id),
            (REQUESTER, PROJECT, DIGEST, decision_id + 1),
            (REQUESTER, "another", DIGEST, decision_id),
            ("bob", PROJECT, DIGEST, decision_id),
        ):
            assert not queue.approves_plan(requester, project, OPERATION, digest, decision_id=id_)
        dispatch = DispatchApproval(REQUESTER, PROJECT, "team-1", OPERATION, "worker", None)
        assert not queue.approves_dispatch(dispatch)
        another = DecisionRequest.for_plan("another", OPERATION, DIGEST, CONTEXT)
        with pytest.raises(RelayError, match="different request"):
            queue.submit(REQUESTER, another, 4)


def test_denial_and_non_operator_receipt_cannot_approve_plan(tmp_path: Path) -> None:
    with closing(Store(tmp_path / "relay.db")) as store:
        queue = store.decisions
        for key, state, actor in (("denied", "denied", "user"), ("other", "approved", "bob")):
            request = DecisionRequest.for_plan(PROJECT, key, DIGEST, CONTEXT)
            row = queue.submit(REQUESTER, request, 1)
            decision_id = row["id"]
            assert type(decision_id) is int
            queue.answer(decision_id, DecisionAnswer(state, None, None), 2, operator=actor)
            assert not queue.approves_plan(REQUESTER, PROJECT, key, DIGEST, decision_id=decision_id)


def test_ordinary_decision_request_cannot_submit_a_plan_digest() -> None:
    with pytest.raises(EnvelopeError, match="plan_digest"):
        DecisionRequest.parse(
            {
                "operation_id": OPERATION,
                "ticket": "team-1",
                "kind": "approval",
                "question": "Approve?",
                "context": CONTEXT,
                "plan_digest": DIGEST,
            }
        )


def test_plan_context_accepts_larger_proposals_with_a_byte_bound() -> None:
    context = "ø" * (PLAN_CONTEXT_LIMIT // 2)
    request = DecisionRequest.for_plan(PROJECT, OPERATION, DIGEST, context)
    assert json.loads(request.payload)["context"] == context
    with pytest.raises(EnvelopeError, match="16 KiB"):
        DecisionRequest.for_plan(PROJECT, OPERATION, DIGEST, context + "ø")
