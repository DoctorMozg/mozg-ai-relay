"""Read-only telemetry projection for the signed-in operator views."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TypedDict

from mz_relay.managed.contracts import ProcessState
from mz_relay.managed.keeper_client import KeeperPhase, KeeperStatus
from mz_relay.managed.records import ManagedRecords

USAGE_PAGE_LIMIT = 64


class UsageCard(TypedDict):
    model: str | None
    context_tokens: str | None
    context_capacity: str | None
    input_tokens: str | None
    output_tokens: str | None
    context_current: bool


def _decimal(value: int | None) -> str | None:
    # JavaScript Number cannot represent every supported 64-bit token count.
    return None if value is None else str(value)


def usage_cards(
    records: ManagedRecords,
    worker_ids: tuple[str, ...],
    observations: Mapping[str, KeeperStatus],
) -> dict[str, UsageCard]:
    if not worker_ids:
        return {}
    if len(worker_ids) > USAGE_PAGE_LIMIT:
        raise ValueError("usage page exceeds the worker limit")
    placeholders = ",".join("?" for _ in worker_ids)
    with records.connect() as db:
        rows = db.execute(
            f"""WITH selected AS (
                SELECT worker_id FROM managed_workers
                WHERE profile_id IS NOT NULL AND worker_id IN ({placeholders})
            ), sessions AS (
                SELECT s.* FROM managed_session_usage s JOIN selected USING (worker_id)
            ), gaps AS (
                SELECT worker_id, MAX(input_incomplete) AS missing_input,
                       MAX(output_incomplete) AS missing_output
                FROM sessions GROUP BY worker_id
            ), totals AS (
                SELECT worker_id,
                       SUM(CASE WHEN missing_input = 0 THEN input_tokens END) AS input_tokens,
                       SUM(CASE WHEN missing_output = 0 THEN output_tokens END) AS output_tokens
                FROM sessions JOIN gaps USING (worker_id) GROUP BY worker_id
            )
            SELECT selected.worker_id, a.attempt_id, a.native_session_id, a.process_state,
                   totals.input_tokens, totals.output_tokens
            FROM selected LEFT JOIN managed_attempts a
                ON a.worker_id = selected.worker_id AND a.is_current = 1
            LEFT JOIN totals ON totals.worker_id = selected.worker_id""",
            worker_ids,
        ).fetchall()
    cards: dict[str, UsageCard] = {}
    for row in rows:
        worker: str = row["worker_id"]
        seen = observations.get(worker)
        if seen is not None and (
            seen.attempt.worker_id != worker
            or seen.attempt.attempt_id != row["attempt_id"]
            or seen.native is None
            or seen.native.reference != row["native_session_id"]
        ):
            seen = None
        sample = None if seen is None else seen.usage
        cards[worker] = UsageCard(
            model=None if seen is None else seen.model,
            context_tokens=None if sample is None else _decimal(sample.context_tokens),
            context_capacity=None if sample is None else _decimal(sample.context_capacity),
            input_tokens=_decimal(row["input_tokens"]),
            output_tokens=_decimal(row["output_tokens"]),
            context_current=bool(
                seen is not None
                and seen.phase is KeeperPhase.RUNNING
                and row["process_state"] == ProcessState.RUNNING
            ),
        )
    return cards
