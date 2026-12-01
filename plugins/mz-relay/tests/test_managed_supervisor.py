"""Durable launch intents and operator restart receipts."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from mz_relay.errors import RelayError
from mz_relay.ext.board_data import transaction
from mz_relay.identity import ManagedIdentity
from mz_relay.managed.contracts import JobState, ProcessState
from mz_relay.managed.records import MutationScope
from relay_rig import ServiceRig
from test_managed_identity import SCOPE, WORKER, add_worker, launch
from test_managed_identity import managed_rig as managed_rig


def test_concurrent_start_replays_persisted_jobs(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    from mz_relay.managed.attempts import AttemptRecords

    _, identity = managed_rig
    add_worker(identity, "first")
    attempts = AttemptRecords(identity.records)
    gate = Barrier(2)

    def start() -> tuple[str, ...]:
        gate.wait(timeout=5)
        return attempts.start(
            "first", 0, operation_id="start-first", scope=SCOPE, owner="relay"
        ).jobs

    with ThreadPoolExecutor(2) as pool:
        left, right = pool.submit(start), pool.submit(start)
        jobs = left.result(timeout=5)
        assert right.result(timeout=5) == jobs
    current = AttemptRecords(identity.records).status("first")
    assert tuple(item.job_id for item in current) == jobs
    assert current[0].job is JobState.PENDING
    assert current[0].attempt.process_state is ProcessState.STARTING
    for revision, operation in ((0, "start-other"), (1, "start-first")):
        with pytest.raises(RelayError, match=r"conflict|different|already"):
            attempts.start("first", revision, operation_id=operation, scope=SCOPE, owner="relay")
    with pytest.raises(RelayError, match="not authorized"):
        attempts.start(
            "first",
            0,
            operation_id="start-first",
            scope=MutationScope("alice", lambda _: False),
            owner="relay",
        )


def test_restart_requires_exact_unconsumed_approval(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    from mz_relay.managed.attempts import AttemptRecords, RestartApproval

    _, identity = managed_rig
    worker = add_worker(identity, "first")
    ref = launch(identity, worker, identity.records.board_db.parent)
    records = AttemptRecords(identity.records)
    approval = RestartApproval("approved-1", "first", ref, 0)
    with pytest.raises(RelayError, match="confirmed"):
        records.restart(approval, owner="new-relay", now=100)
    with identity.records.connect() as db, transaction(db):
        db.execute(
            "UPDATE managed_attempts SET process_state='lost' WHERE attempt_id=?", (ref.attempt_id,)
        )
    with pytest.raises(RelayError, match="revision"):
        records.restart(RestartApproval("approved-1", "first", ref, 1), owner="new-relay", now=100)
    fresh = records.restart(approval, owner="new-relay", now=100)
    current = records.status("first")[0]
    assert current.job_id == fresh
    assert current.attempt.ref != ref
    with pytest.raises(RelayError, match="consumed"):
        records.restart(approval, owner="new-relay", now=100)


def test_attempt_status_pages_by_worker(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    from mz_relay.managed.attempts import AttemptRecords

    _, identity = managed_rig
    add_worker(identity, "first")
    team = tuple(replace(WORKER, slot_key=f"worker-{n}") for n in range(3))
    identity.records.save_team(
        "first", team, expected_revision=0, scope=SCOPE, operation_id="save-team"
    )
    records = AttemptRecords(identity.records)
    records.start("first", 1, operation_id="start-first", scope=SCOPE, owner="relay")

    page = records.status("first", limit=2)
    assert len(page) == 2
    rest = records.status("first", after=page[-1].attempt.ref.worker_id, limit=2)
    workers = [row.attempt.ref.worker_id for row in (*page, *rest)]
    assert workers == sorted(worker.worker_id for worker in identity.records.team("first"))
    with pytest.raises(RelayError, match="limit"):
        records.status("first", limit=0)
