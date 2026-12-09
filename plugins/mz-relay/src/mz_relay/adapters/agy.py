"""Antigravity CLI static delivery: pull-only through MCP inbox; managed uses keeper."""

from __future__ import annotations

from collections.abc import Mapping

from mz_relay.delivery import DeliveryBinding, DeliveryJob, DeliveryResult, Outcome
from mz_relay.envelope import Status
from mz_relay.errors import BindingError
from mz_relay.roster import AgentSpec


class AgyAdapter:
    """Static Antigravity CLI sessions pull messages via MCP inbox; managed runs use keeper."""

    exhausted_status: Status = Status.FALLBACK
    via: str = "agy"

    def validate_binding(
        self, spec: AgentSpec, binding: Mapping[str, object] | None
    ) -> DeliveryBinding | None:
        if binding is None:
            return None
        raise BindingError("static agy sessions do not use a push delivery binding")

    def deliver(self, job: DeliveryJob) -> DeliveryResult:
        return DeliveryResult(
            Outcome.PULL_ONLY, "Antigravity CLI static sessions pull messages through inbox"
        )

    def confirm(self, job: DeliveryJob) -> DeliveryResult:
        return DeliveryResult(
            Outcome.PULL_ONLY, "Antigravity CLI static sessions pull messages through inbox"
        )
