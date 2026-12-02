"""Offline checks for the opt-in managed release gate."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from typing import TypedDict, cast

import pytest

ROOT = Path(__file__).resolve().parents[3]
HARNESSES = ("claude", "codex", "pi", "opencode")


class MessageEvent(TypedDict):
    status: str
    message_id: str
    attempt_id: str
    actor: str


class ProviderEvidence(TypedDict):
    harness: str
    profile: str
    cli_version: str
    configured_provider: str
    configured_model: str
    resolved_provider: str
    resolved_model: str
    worker_id: str
    attempt_id: str
    native_session_id: str
    transport: str
    mcp_worker_id: str
    mcp_initialized: bool
    mcp_listed: bool
    mcp_called: bool
    skill_available: bool
    skill_loaded: bool
    unsupported_probe_observed: bool
    delivery_trace: list[MessageEvent]
    reconnected_worker_id: str
    reconnected_attempt_id: str
    reconnected_native_session_id: str
    mcp_called_after_restart: bool


class SharedEvidence(TypedDict):
    dispatch_target: str
    dispatch_ticket_id: str
    claimant: str
    claimed_ticket_id: str
    refused_claimant: str
    refused_ticket_id: str
    competing_claim_denied: bool
    pull_worker: str
    ready_ticket_id: str
    pulled_ticket_id: str
    report_id: str
    report_ticket_id: str
    report_author: str
    reviewer: str
    reviewed_report_id: str
    verdict: str
    review_grant_distinct: bool
    notes_round_trip: bool
    access_denied: bool
    escalation_denied: bool
    launch_failed: bool
    registration_failed: bool
    retry_idempotent: bool
    crash_reattached: bool
    restart_denied_without_approval: bool
    restart_with_approval: bool
    workspace_preserved: bool
    restored_without_launch: bool


class ReleaseEvidence(TypedDict):
    providers: list[ProviderEvidence]
    shared: SharedEvidence


def validate_release_evidence(evidence: object) -> None:
    # Defer the import until the test calls the gate, so RED can collect every case.
    require_evidence = cast(
        Callable[[object], None],
        import_module("managed_live_rig").require_release_evidence,
    )
    require_evidence(evidence)


def provider_evidence(harness: str) -> ProviderEvidence:
    worker = f"worker-{harness}"
    attempt = f"attempt-{harness}"
    session = f"session-{harness}"
    statuses = (("queued", "orchestrator"), ("delivered", worker), ("acked", worker))
    return {
        "harness": harness,
        "profile": f"offline-{harness}",
        "cli_version": "1.2.3",
        "configured_provider": f"fixture-{harness}",
        "configured_model": "fixture-model",
        "resolved_provider": f"fixture-{harness}",
        "resolved_model": "fixture-model",
        "worker_id": worker,
        "attempt_id": attempt,
        "native_session_id": session,
        "transport": {"pi": "pi_native", "opencode": "opencode_v2"}.get(harness, "relay_mcp"),
        "mcp_worker_id": worker,
        "mcp_initialized": True,
        "mcp_listed": True,
        "mcp_called": True,
        "skill_available": True,
        "skill_loaded": True,
        "unsupported_probe_observed": True,
        "delivery_trace": [
            {
                "status": status,
                "message_id": f"message-{harness}",
                "attempt_id": attempt,
                "actor": actor,
            }
            for status, actor in statuses
        ],
        "reconnected_worker_id": worker,
        "reconnected_attempt_id": attempt,
        "reconnected_native_session_id": session,
        "mcp_called_after_restart": True,
    }


@pytest.fixture
def evidence() -> ReleaseEvidence:
    return {
        "providers": [provider_evidence(harness) for harness in HARNESSES],
        "shared": {
            "dispatch_target": "worker-claude",
            "dispatch_ticket_id": "designated-ticket",
            "claimant": "worker-claude",
            "claimed_ticket_id": "designated-ticket",
            "refused_claimant": "worker-pi",
            "refused_ticket_id": "designated-ticket",
            "competing_claim_denied": True,
            "pull_worker": "worker-pi",
            "ready_ticket_id": "unassigned-ticket",
            "pulled_ticket_id": "unassigned-ticket",
            "report_id": "durable-report",
            "report_ticket_id": "designated-ticket",
            "report_author": "worker-claude",
            "reviewer": "worker-codex",
            "reviewed_report_id": "durable-report",
            "verdict": "approve",
            "review_grant_distinct": True,
            "notes_round_trip": True,
            "access_denied": True,
            "escalation_denied": True,
            "launch_failed": True,
            "registration_failed": True,
            "retry_idempotent": True,
            "crash_reattached": True,
            "restart_denied_without_approval": True,
            "restart_with_approval": True,
            "workspace_preserved": True,
            "restored_without_launch": True,
        },
    }


@pytest.mark.parametrize("pi_transport", ["pi_native", "pi_bridge"])
def test_complete_evidence_passes(evidence: ReleaseEvidence, pi_transport: str) -> None:
    evidence["providers"][2]["transport"] = pi_transport
    validate_release_evidence(evidence)


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize("replace_with_duplicate", [False, True])
def test_each_provider_must_supply_one_row(
    evidence: ReleaseEvidence,
    harness: str,
    replace_with_duplicate: bool,
) -> None:
    providers = [row for row in evidence["providers"] if row["harness"] != harness]
    if replace_with_duplicate:
        providers.append(providers[0].copy())
    with pytest.raises(ValueError, match=harness):
        validate_release_evidence({**evidence, "providers": providers})


def test_one_worker_cannot_supply_two_provider_identities(evidence: ReleaseEvidence) -> None:
    claude, codex, *_ = evidence["providers"]
    worker = claude["worker_id"]
    codex["worker_id"] = worker
    codex["mcp_worker_id"] = worker
    codex["reconnected_worker_id"] = worker
    for event in codex["delivery_trace"][1:]:
        event["actor"] = worker
    with pytest.raises(ValueError, match=r"claude|codex"):
        validate_release_evidence(evidence)


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("profile", ""),
        ("cli_version", ""),
        ("resolved_provider", "different-provider"),
        ("resolved_model", "different-model"),
        ("configured_model", ""),
        ("transport", "legacy_socket"),
        ("mcp_worker_id", "orchestrator"),
        ("mcp_initialized", False),
        ("mcp_listed", False),
        ("mcp_called", False),
        ("skill_available", False),
        ("skill_loaded", False),
        ("unsupported_probe_observed", False),
        ("reconnected_worker_id", "replacement-worker"),
        ("reconnected_attempt_id", "replacement-attempt"),
        ("reconnected_native_session_id", "replacement-session"),
        ("mcp_called_after_restart", False),
    ],
)
def test_provider_rows_fail_independently(
    evidence: ReleaseEvidence,
    harness: str,
    field: str,
    invalid_value: object,
) -> None:
    providers = [
        dict(row) | {field: invalid_value} if row["harness"] == harness else row
        for row in evidence["providers"]
    ]
    with pytest.raises(ValueError, match=harness):
        validate_release_evidence({**evidence, "providers": providers})


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize(
    "defect", ["missing_ack", "wrong_actor", "wrong_message", "stale", "order"]
)
def test_native_delivery_requires_a_separate_attempt_bound_ack(
    evidence: ReleaseEvidence, harness: str, defect: str
) -> None:
    row = next(item for item in evidence["providers"] if item["harness"] == harness)
    queued, delivered, acked = row["delivery_trace"]
    variants = {
        "missing_ack": [queued, delivered],
        "wrong_actor": [queued, delivered, {**acked, "actor": "orchestrator"}],
        "wrong_message": [queued, delivered, {**acked, "message_id": "other-message"}],
        "stale": [queued, {**delivered, "attempt_id": "old-attempt"}, acked],
        "order": [queued, acked, delivered],
    }
    providers = [
        {**row, "delivery_trace": variants[defect]} if item is row else item
        for item in evidence["providers"]
    ]
    with pytest.raises(ValueError, match=harness):
        validate_release_evidence({**evidence, "providers": providers})


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("dispatch_target", "unknown-worker"),
        ("claimant", "worker-pi"),
        ("claimed_ticket_id", "different-ticket"),
        ("refused_claimant", "worker-claude"),
        ("refused_ticket_id", "different-ticket"),
        ("competing_claim_denied", False),
        ("pull_worker", "worker-claude"),
        ("ready_ticket_id", "designated-ticket"),
        ("pulled_ticket_id", "designated-ticket"),
        ("report_id", ""),
        ("report_ticket_id", "different-ticket"),
        ("report_author", "worker-pi"),
        ("reviewer", "worker-claude"),
        ("reviewed_report_id", "different-report"),
        ("verdict", ""),
        ("verdict", "unrecognized"),
        ("review_grant_distinct", False),
        ("notes_round_trip", False),
        ("access_denied", False),
        ("escalation_denied", False),
        ("launch_failed", False),
        ("registration_failed", False),
        ("retry_idempotent", False),
        ("crash_reattached", False),
        ("restart_denied_without_approval", False),
        ("restart_with_approval", False),
        ("workspace_preserved", False),
        ("restored_without_launch", False),
    ],
)
def test_shared_scenario_requires_all_its_evidence(
    evidence: ReleaseEvidence,
    field: str,
    invalid_value: object,
) -> None:
    shared = dict(evidence["shared"]) | {field: invalid_value}
    with pytest.raises(ValueError, match=field):
        validate_release_evidence({**evidence, "shared": shared})


def pytest_project(root: Path, source: str) -> Path:
    for name in ("Makefile", "pyproject.toml"):
        shutil.copyfile(ROOT / name, root / name)
    suite = root / "plugins/mz-relay/tests/live"
    suite.mkdir(parents=True)
    test = suite / "test_live_managed.py"
    test.write_text(source)
    return test.relative_to(root)


def run_offline(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=root,
        env={
            "HOME": str(root),
            "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath)),
            "PYTHONPATH": os.pathsep.join(
                str(ROOT / name) for name in ("plugins/mz-relay/tests", "plugins/mz-relay/src")
            ),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        },
        timeout=30,
        capture_output=True,
        text=True,
        check=False,
    )


def test_default_pytest_deselects_managed_live_tests(tmp_path: Path) -> None:
    test = pytest_project(
        tmp_path,
        "import pytest\n"
        "@pytest.mark.live_managed\n"
        "def test_provider(): raise AssertionError('must be deselected')\n"
        "def test_offline(): pass\n",
    )
    result = run_offline(tmp_path, sys.executable, "-m", "pytest", "-q", str(test))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed, 1 deselected" in result.stdout


@pytest.mark.parametrize(
    ("case", "body", "passes"),
    [
        ("passing", "def test_provider(): pass\n", True),
        ("failing", "def test_provider(): assert False\n", False),
        ("skip", "def test_provider(): pytest.skip('fixture skip')\n", False),
        ("xfail", "@pytest.mark.xfail\ndef test_provider(): assert False\n", False),
        ("xpass", "@pytest.mark.xfail\ndef test_provider(): pass\n", False),
        ("zero", "def helper(): pass\n", False),
    ],
)
def test_live_make_target_requires_executed_passing_cases(
    tmp_path: Path, case: str, body: str, passes: bool
) -> None:
    pytest_project(tmp_path, f"import pytest\npytestmark = pytest.mark.live_managed\n{body}")
    result = run_offline(tmp_path, "make", "live-managed")
    output = result.stdout + result.stderr
    assert "No rule to make target" not in output, output
    assert (result.returncode == 0) == passes, output
    expected = {"failing": "failed", "skip": "skipped", "zero": "no tests ran"}.get(case, case)
    assert ("1 passed" if passes else expected) in output.lower(), output


def test_live_target_rejects_collection_skip_even_with_a_passing_case(tmp_path: Path) -> None:
    test = pytest_project(
        tmp_path,
        "import pytest\npytestmark = pytest.mark.live_managed\ndef test_provider(): pass\n",
    )
    (tmp_path / test.with_name("test_unavailable.py")).write_text(
        "import pytest\npytest.skip('fixture unavailable', allow_module_level=True)\n"
    )
    result = run_offline(tmp_path, "make", "live-managed")
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "1 passed" in output, output
    assert "1 skipped" in output, output
