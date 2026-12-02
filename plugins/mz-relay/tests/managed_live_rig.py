"""Validation and pytest outcome enforcement for the opt-in managed release suite."""

from __future__ import annotations

import logging
from collections.abc import Mapping

import pytest

log = logging.getLogger(__name__)
TRANSPORTS = {
    "claude": ("relay_mcp",),
    "codex": ("relay_mcp",),
    "pi": ("pi_native", "pi_bridge"),
    "opencode": ("opencode_v2",),
}
PROVIDER_FLAGS = (
    "mcp_initialized",
    "mcp_listed",
    "mcp_called",
    "skill_available",
    "skill_loaded",
    "unsupported_probe_observed",
    "mcp_called_after_restart",
)
SHARED_FLAGS = (
    "competing_claim_denied",
    "review_grant_distinct",
    "notes_round_trip",
    "access_denied",
    "escalation_denied",
    "launch_failed",
    "registration_failed",
    "retry_idempotent",
    "crash_reattached",
    "restart_denied_without_approval",
    "restart_with_approval",
    "workspace_preserved",
    "restored_without_launch",
)


class Evidence:
    def __init__(self, raw: object, path: str) -> None:
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: expected evidence object")
        self.data: Mapping[str, object] = raw
        self.path = path

    def text(self, field: str) -> str:
        value = self.data.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{self.path}.{field}: expected nonempty text")
        return value

    def items(self, field: str) -> list[object]:
        value = self.data.get(field)
        if not isinstance(value, list):
            raise ValueError(f"{self.path}.{field}: expected evidence list")
        return value

    def child(self, field: str) -> Evidence:
        return Evidence(self.data.get(field), f"{self.path}.{field}")

    def require(self, fields: str, observed: bool) -> None:
        if not observed:
            raise ValueError(f"{self.path}.{fields}: evidence is absent or inconsistent")

    def flags(self, fields: tuple[str, ...]) -> None:
        for field in fields:
            self.require(field, self.data.get(field) is True)

    def same(self, *fields: str) -> str:
        value = self.text(fields[0])
        for field in fields[1:]:
            self.require("/".join(fields), self.text(field) == value)
        return value


def _provider(row: Evidence) -> str:
    harness = row.text("harness")
    for field in ("profile", "cli_version"):
        row.text(field)
    row.same("configured_provider", "resolved_provider")
    row.same("configured_model", "resolved_model")
    row.require("transport", row.text("transport") in TRANSPORTS[harness])
    row.flags(PROVIDER_FLAGS)
    worker = row.same(
        "worker_id", "mcp_worker_id", "reconnected_worker_id", "post_restart_mcp_worker_id"
    )
    attempt = row.same("attempt_id", "reconnected_attempt_id", "post_restart_mcp_attempt_id")
    row.same("native_session_id", "reconnected_native_session_id")
    trace = row.items("delivery_trace")
    row.require("delivery_trace", len(trace) == 3)
    events = [Evidence(event, f"{row.path}.delivery_trace") for event in trace]
    message = events[0].text("message_id")
    for event, status in zip(events, ("queued", "delivered", "acked"), strict=True):
        event.require("status", event.text("status") == status)
        event.require("message_id", event.text("message_id") == message)
        event.require("attempt_id", event.text("attempt_id") == attempt)
        actor = event.text("actor")
        event.require("actor", actor != worker if status == "queued" else actor == worker)
    return worker


def _review(shared: Evidence, ticket: str, author: str, workers: set[str]) -> None:
    reviewer = shared.text("reviewer")
    shared.require("reviewer/report_author", reviewer in workers and reviewer != author)
    report = shared.same("report_id", "reviewed_report_id")
    decision = shared.text("verdict")
    shared.require("verdict", decision in ("approve", "reject"))
    readback = shared.child("report_readback")
    readback.require("report_id", readback.text("report_id") == report)
    readback.require("ticket_id", readback.text("ticket_id") == ticket)
    readback.require("actor", readback.text("actor") == author)
    readback.require("text", readback.text("text") == shared.text("report_text"))
    verdict = shared.child("verdict_readback")
    for key, expected in (
        ("report_id", report),
        ("ticket_id", ticket),
        ("actor", reviewer),
        ("decision", decision),
    ):
        verdict.require(key, verdict.text(key) == expected)
    author_grant = shared.child("author_authority")
    reviewer_grant = shared.child("reviewer_authority")
    author_grant.require("worker_id", author_grant.text("worker_id") == author)
    reviewer_grant.require("worker_id", reviewer_grant.text("worker_id") == reviewer)
    reviewer_grant.require("role", reviewer_grant.text("role") != author_grant.text("role"))
    author_actions = _actions(author_grant)
    review_actions = _actions(reviewer_grant)
    author_grant.require("actions", {"claim", "update"} <= author_actions)
    reviewer_grant.require(
        "actions", "review" in review_actions and review_actions != author_actions
    )


def _actions(authority: Evidence) -> set[str]:
    actions: set[str] = set()
    for action in authority.items("actions"):
        if not isinstance(action, str) or action not in {"claim", "update", "review", "note"}:
            raise ValueError(f"{authority.path}.actions: invalid action")
        actions.add(action)
    return actions


def require_release_evidence(raw: object) -> None:
    evidence = Evidence(raw, "release")
    workers: set[str] = set()
    harnesses: set[str] = set()
    for item in evidence.items("providers"):
        harness = Evidence(item, "provider harness").text("harness")
        if harness not in TRANSPORTS:
            raise ValueError(f"unsupported harness {harness}")
        if harness in harnesses:
            raise ValueError(f"duplicate harness {harness}")
        row = Evidence(item, harness)
        worker = _provider(row)
        row.require("worker_id", worker not in workers)
        workers.add(worker)
        harnesses.add(harness)
    missing = TRANSPORTS.keys() - harnesses
    if missing:
        raise ValueError(f"missing harnesses: {', '.join(sorted(missing))}")

    shared = evidence.child("shared")
    shared.flags(SHARED_FLAGS)
    author = shared.same("dispatch_target", "claimant", "report_author")
    shared.require("dispatch_target/claimant/report_author", author in workers)
    ticket = shared.same(
        "dispatch_ticket_id", "claimed_ticket_id", "refused_ticket_id", "report_ticket_id"
    )
    puller = shared.same("refused_claimant", "pull_worker")
    shared.require("refused_claimant/pull_worker", puller in workers and puller != author)
    pulled = shared.same("ready_ticket_id", "pulled_ticket_id")
    shared.require("ready_ticket_id/pulled_ticket_id", pulled != ticket)
    _review(shared, ticket, author, workers)
    log.info("Managed release evidence verified for all four harnesses")


class _StrictOutcomes:
    def __init__(self) -> None:
        self.invalid = False
        self.passes = 0

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        self.invalid |= report.skipped

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self.invalid |= report.skipped or hasattr(report, "wasxfail")
        if report.when == "call" and report.passed:
            self.passes += 1

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if session.exitstatus == pytest.ExitCode.OK and (self.invalid or self.passes == 0):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_configure(config: pytest.Config) -> None:
    config.pluginmanager.register(_StrictOutcomes())
