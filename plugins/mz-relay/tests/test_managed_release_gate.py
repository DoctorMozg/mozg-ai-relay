"""Offline checks for the opt-in managed release gate."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from typing import TypedDict, cast, get_type_hints

import pytest
from managed_live_rig import (
    LiveRelay,
    expect_policy_error,
    live_profiles,
    probe_unsupported_profile,
    require_ack_order,
    require_native_observations,
)
from mz_relay.errors import RelayError
from mz_relay.ids import new_id
from mz_relay.managed.config import HarnessProfile, ProfileScope
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.keeper_client import ProcessIdentity
from mz_relay.roster import Harness, Label, ToolMode

ROOT = Path(__file__).resolve().parents[3]
HARNESSES = ("claude", "codex", "pi", "opencode", "agy")


@pytest.fixture
def release_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    executable = Path(sys.executable).resolve()
    path = tmp_path / "managed.toml"
    profiles = [
        f"""[profiles.{harness}-release]
harness = "{harness}"
executable = {json.dumps(str(executable))}
account = "{"openrouter" if harness == "pi" else "env"}"
model = "{"anthropic/fixture" if harness == "opencode" else "fixture"}"
label = "personal"
zone = "personal"
tools = "full"
scope = "workspace"
environment = ["RELEASE_FIXTURE_KEY"]
"""
        for harness in HARNESSES
    ]
    path.write_text(
        f"executable_roots = [{json.dumps(str(executable.parent))}]\n" + "\n".join(profiles)
    )
    path.chmod(0o600)
    monkeypatch.setenv("RELEASE_FIXTURE_KEY", "fixture")
    return path


def test_live_profiles_read_managed_toml(release_config: Path) -> None:
    profiles = live_profiles(str(release_config), "openai")
    assert {key.value: profile.provider for key, profile in profiles.items()} == {
        "claude": "anthropic",
        "codex": "openai",
        "pi": "openrouter",
        "opencode": "anthropic",
        "agy": "google",
    }
    assert profiles[Harness.CODEX].fields["environment"] == ["RELEASE_FIXTURE_KEY"]
    assert profiles[Harness.CODEX].fields["model"] == "fixture"


def test_live_profiles_reject_mismatched_harness(release_config: Path) -> None:
    text = release_config.read_text().replace('harness = "pi"', 'harness = "codex"')
    release_config.write_text(text)
    with pytest.raises(ValueError, match="requires exactly one"):
        live_profiles(str(release_config), "openai")


def test_live_profiles_require_expected_codex_provider(release_config: Path) -> None:
    with pytest.raises(ValueError, match="--expected-codex-provider"):
        live_profiles(str(release_config), "")


def test_live_profiles_reject_config_readable_by_other_users(release_config: Path) -> None:
    release_config.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only regular file"):
        live_profiles(str(release_config), "openai")


def test_live_profiles_reject_missing_environment(
    release_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELEASE_FIXTURE_KEY")
    with pytest.raises(ValueError, match="unavailable or invalid scoped environment"):
        live_profiles(str(release_config), "openai")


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
    post_restart_mcp_worker_id: str
    post_restart_mcp_attempt_id: str


class ReportReadback(TypedDict):
    report_id: str
    ticket_id: str
    actor: str
    text: str


class ReviewAuthority(TypedDict):
    worker_id: str
    role: str
    actions: list[str]


class VerdictReadback(TypedDict):
    report_id: str
    ticket_id: str
    actor: str
    decision: str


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
    report_text: str
    report_readback: ReportReadback
    reviewer: str
    reviewed_report_id: str
    verdict: str
    review_grant_distinct: bool
    author_authority: ReviewAuthority
    reviewer_authority: ReviewAuthority
    verdict_readback: VerdictReadback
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
        "post_restart_mcp_worker_id": worker,
        "post_restart_mcp_attempt_id": attempt,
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
            "report_text": "[durable-report] completed the fixture task",
            "report_readback": {
                "report_id": "durable-report",
                "ticket_id": "designated-ticket",
                "actor": "worker-claude",
                "text": "[durable-report] completed the fixture task",
            },
            "reviewer": "worker-codex",
            "reviewed_report_id": "durable-report",
            "verdict": "approve",
            "review_grant_distinct": True,
            "author_authority": {
                "worker_id": "worker-claude",
                "role": "implementer",
                "actions": ["claim", "update"],
            },
            "reviewer_authority": {
                "worker_id": "worker-codex",
                "role": "reviewer",
                "actions": ["review"],
            },
            "verdict_readback": {
                "report_id": "durable-report",
                "ticket_id": "designated-ticket",
                "actor": "worker-codex",
                "decision": "approve",
            },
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
    diagnostic = harness
    if replace_with_duplicate:
        duplicate = providers[0]
        providers.append(duplicate.copy())
        diagnostic = f"{harness}|{duplicate['harness']}"
    with pytest.raises(ValueError, match=diagnostic):
        validate_release_evidence({**evidence, "providers": providers})


@pytest.mark.parametrize("extra_harness", ["claude", "unknown-harness"])
def test_complete_evidence_rejects_an_extra_provider(
    evidence: ReleaseEvidence, extra_harness: str
) -> None:
    providers = [*evidence["providers"], provider_evidence(extra_harness)]
    with pytest.raises(ValueError, match=extra_harness):
        validate_release_evidence({**evidence, "providers": providers})


def test_one_worker_cannot_supply_two_provider_identities(evidence: ReleaseEvidence) -> None:
    worker = provider_row(evidence, "claude")["worker_id"]
    opencode = provider_row(evidence, "opencode")
    opencode["worker_id"] = worker
    opencode["mcp_worker_id"] = worker
    opencode["reconnected_worker_id"] = worker
    opencode["post_restart_mcp_worker_id"] = worker
    for event in opencode["delivery_trace"][1:]:
        event["actor"] = worker
    with pytest.raises(ValueError, match=r"claude|opencode"):
        validate_release_evidence(evidence)


@pytest.mark.parametrize("harness", ["pi", "opencode"])
def test_generic_relay_mcp_does_not_prove_harness_transport(
    evidence: ReleaseEvidence, harness: str
) -> None:
    row = provider_row(evidence, harness)
    reject_provider_row(evidence, row, {**row, "transport": "relay_mcp"})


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
        ("post_restart_mcp_worker_id", "different-worker"),
        ("post_restart_mcp_attempt_id", "old-attempt"),
    ],
)
def test_provider_rows_fail_independently(
    evidence: ReleaseEvidence,
    harness: str,
    field: str,
    invalid_value: object,
) -> None:
    row = provider_row(evidence, harness)
    reject_provider_row(evidence, row, dict(row) | {field: invalid_value})


def provider_row(evidence: ReleaseEvidence, harness: str) -> ProviderEvidence:
    return next(row for row in evidence["providers"] if row["harness"] == harness)


def reject_provider_row(
    evidence: ReleaseEvidence, row: ProviderEvidence, replacement: object
) -> None:
    providers = [replacement if item is row else item for item in evidence["providers"]]
    with pytest.raises(ValueError, match=row["harness"]):
        validate_release_evidence({**evidence, "providers": providers})


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize(("field", "annotation"), get_type_hints(ProviderEvidence).items())
@pytest.mark.parametrize("defect", ["missing", "wrong-type"])
def test_required_provider_observations_reject_missing_and_wrong_types(
    evidence: ReleaseEvidence, harness: str, field: str, annotation: object, defect: str
) -> None:
    row = provider_row(evidence, harness)
    malformed: dict[str, object] = dict(row)
    if defect == "missing":
        del malformed[field]
    else:
        malformed[field] = 1 if annotation is bool or annotation is str else {"status": "acked"}
    # The harness label is unavailable as a diagnostic when that field is the defect.
    if field == "harness":
        providers = [malformed if item is row else item for item in evidence["providers"]]
        with pytest.raises(ValueError, match="harness"):
            validate_release_evidence({**evidence, "providers": providers})
    else:
        reject_provider_row(evidence, row, malformed)


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize(
    "field_pair",
    [
        ("configured_provider", "resolved_provider"),
        ("configured_model", "resolved_model"),
        ("native_session_id", "reconnected_native_session_id"),
    ],
)
def test_matching_blank_provider_identities_are_rejected(
    evidence: ReleaseEvidence, harness: str, field_pair: tuple[str, str]
) -> None:
    row = provider_row(evidence, harness)
    reject_provider_row(evidence, row, dict(row) | dict.fromkeys(field_pair, ""))


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize("identity", ["attempt_id", "worker_id"])
def test_coherently_blank_delivery_and_mcp_identities_are_rejected(
    evidence: ReleaseEvidence, harness: str, identity: str
) -> None:
    row = provider_row(evidence, harness)
    blank: dict[str, object] = dict.fromkeys(
        (identity, f"reconnected_{identity}", f"post_restart_mcp_{identity}"), ""
    )
    if identity == "worker_id":
        blank["mcp_worker_id"] = ""
        for event in row["delivery_trace"][1:]:
            event["actor"] = ""
    else:
        for event in row["delivery_trace"]:
            event["attempt_id"] = ""
    reject_provider_row(evidence, row, dict(row) | blank)


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize(
    "defect", ["missing_ack", "wrong_actor", "wrong_message", "stale", "stale_ack", "order"]
)
def test_native_delivery_requires_a_separate_attempt_bound_ack(
    evidence: ReleaseEvidence, harness: str, defect: str
) -> None:
    row = provider_row(evidence, harness)
    queued, delivered, acked = row["delivery_trace"]
    variants = {
        "missing_ack": [queued, delivered],
        "wrong_actor": [queued, delivered, {**acked, "actor": "orchestrator"}],
        "wrong_message": [queued, delivered, {**acked, "message_id": "other-message"}],
        "stale": [queued, {**delivered, "attempt_id": "old-attempt"}, acked],
        "stale_ack": [queued, delivered, {**acked, "attempt_id": "old-attempt"}],
        "order": [queued, acked, delivered],
    }
    reject_provider_row(evidence, row, {**row, "delivery_trace": variants[defect]})


@pytest.mark.parametrize("harness", HARNESSES)
@pytest.mark.parametrize("field", sorted(MessageEvent.__required_keys__))
@pytest.mark.parametrize("defect", ["missing", "wrong-type"])
def test_ack_observation_requires_typed_fields(
    evidence: ReleaseEvidence, harness: str, field: str, defect: str
) -> None:
    row = provider_row(evidence, harness)
    queued, delivered, acked = row["delivery_trace"]
    malformed: dict[str, object] = dict(acked)
    if defect == "missing":
        del malformed[field]
    else:
        malformed[field] = 1
    reject_provider_row(evidence, row, {**row, "delivery_trace": [queued, delivered, malformed]})


@pytest.mark.parametrize("harness", HARNESSES)
def test_blank_message_ids_do_not_prove_ack(evidence: ReleaseEvidence, harness: str) -> None:
    row = provider_row(evidence, harness)
    for event in row["delivery_trace"]:
        event["message_id"] = ""
    reject_provider_row(evidence, row, row)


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
        ("report_text", ""),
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


@pytest.mark.parametrize(
    "field",
    [name for name, annotation in get_type_hints(SharedEvidence).items() if annotation is bool],
)
@pytest.mark.parametrize("value", [None, "false", 1], ids=["missing", "truthy-text", "truthy-int"])
def test_shared_lifecycle_requires_explicit_boolean_evidence(
    evidence: ReleaseEvidence, field: str, value: object
) -> None:
    shared: dict[str, object] = dict(evidence["shared"])
    if value is None:
        del shared[field]
    else:
        shared[field] = value
    with pytest.raises(ValueError, match=field):
        validate_release_evidence({**evidence, "shared": shared})


@pytest.mark.parametrize(
    ("observation", "field", "value"),
    [
        ("report_readback", None, None),
        ("report_readback", "report_id", "unrelated-report"),
        ("report_readback", "ticket_id", "unassigned-ticket"),
        ("report_readback", "actor", "worker-codex"),
        ("report_readback", "text", "[durable-report] different content"),
        ("author_authority", None, None),
        ("author_authority", "worker_id", "worker-pi"),
        ("author_authority", "actions", ["review"]),
        ("reviewer_authority", None, None),
        ("reviewer_authority", "worker_id", "worker-pi"),
        ("reviewer_authority", "role", "implementer"),
        ("reviewer_authority", "role", ""),
        ("reviewer_authority", "actions", ["claim", "update"]),
        ("reviewer_authority", "actions", "review"),
        ("verdict_readback", None, None),
        ("verdict_readback", "report_id", "unrelated-report"),
        ("verdict_readback", "ticket_id", "unassigned-ticket"),
        ("verdict_readback", "actor", "worker-claude"),
        ("verdict_readback", "decision", "reject"),
    ],
)
def test_durable_readback_and_review_provenance_match_the_shared_scenario(
    evidence: ReleaseEvidence, observation: str, field: str | None, value: object
) -> None:
    shared: dict[str, object] = dict(evidence["shared"])
    if field is None:
        del shared[observation]
    else:
        record = shared[observation]
        assert isinstance(record, dict)
        shared[observation] = dict(record) | {field: value}
    with pytest.raises(ValueError, match=f"{observation}|{field}" if field else observation):
        validate_release_evidence({**evidence, "shared": shared})


def test_reviewer_must_have_a_different_grant_even_when_both_can_review(
    evidence: ReleaseEvidence,
) -> None:
    evidence["shared"]["author_authority"]["actions"] = ["claim", "update", "review"]
    evidence["shared"]["reviewer_authority"]["actions"] = ["review", "update", "claim"]
    with pytest.raises(ValueError, match=r"grant|authority|actions"):
        validate_release_evidence(evidence)


def pytest_project(root: Path, source: str, *, canonical_gate: bool = False) -> Path:
    for name in ("Makefile", "pyproject.toml"):
        shutil.copyfile(ROOT / name, root / name)
    if not canonical_gate:
        # These synthetic suites exercise marker selection and outcome handling only.
        makefile = root / "Makefile"
        makefile.write_text(makefile.read_text().replace(" --managed-release", ""))
    suite = root / "plugins/mz-relay/tests/live"
    suite.mkdir(parents=True)
    test = suite / "test_live_managed.py"
    test.write_text(source)
    return test.relative_to(root)


@pytest.mark.parametrize("case", ["test_other_provider", "test_real_managed_mixed_team_release"])
def test_real_make_gate_requires_canonical_node_with_evidence(tmp_path: Path, case: str) -> None:
    pytest_project(
        tmp_path,
        f"import pytest\npytestmark = pytest.mark.live_managed\ndef {case}(): pass\n",
        canonical_gate=True,
    )
    result = run_offline(tmp_path, "make", "live-managed")
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "1 passed" in output, output
    assert "canonical managed release scenario and evidence are required" in output, output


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


def test_live_make_target_forwards_managed_config_and_provider(tmp_path: Path) -> None:
    config = tmp_path / "release config" / "managed.toml"
    pytest_project(
        tmp_path,
        "import pytest\n"
        "@pytest.mark.live_managed\n"
        "def test_options(request):\n"
        f"    assert request.config.getoption('--managed-config') == {str(config)!r}\n"
        "    assert request.config.getoption('--expected-codex-provider') == 'openai'\n",
    )
    result = run_offline(
        tmp_path,
        "make",
        "live-managed",
        f"MANAGED_CONFIG={config}",
        "EXPECTED_CODEX_PROVIDER=openai",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout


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


@pytest.mark.parametrize(
    ("body", "outcome"),
    [
        ("def test_provider(): pytest.skip('fixture skip')\n", "skipped"),
        ("@pytest.mark.xfail\ndef test_provider(): assert False\n", "xfailed"),
        ("@pytest.mark.xfail\ndef test_provider(): pass\n", "xpass"),
    ],
    ids=["runtime-skip", "xfail", "xpass"],
)
def test_live_target_rejects_non_passing_outcomes_among_passes(
    tmp_path: Path, body: str, outcome: str
) -> None:
    pytest_project(
        tmp_path,
        "import pytest\npytestmark = pytest.mark.live_managed\n"
        f"def test_passing_provider(): pass\n{body}",
    )
    result = run_offline(tmp_path, "make", "live-managed")
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "1 passed" in output, output
    assert outcome in output.lower(), output


def test_live_target_deselects_an_unrelated_live_marker(tmp_path: Path) -> None:
    pytest_project(
        tmp_path,
        "import pytest\n"
        "@pytest.mark.live_managed\n"
        "def test_managed_provider(): pass\n"
        "@pytest.mark.live_codex\n"
        "def test_unrelated_provider(): raise AssertionError('unrelated live marker ran')\n",
    )
    result = run_offline(tmp_path, "make", "live-managed")
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "1 passed" in output, output
    assert "1 deselected" in output, output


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


@pytest.mark.parametrize("ack_seq", [3, 4, 5, 6])
def test_ack_must_follow_delivery_of_its_instruction(ack_seq: int) -> None:
    events = [
        {
            "seq": seq,
            "message_id": message,
            "status": status,
            "actor": actor,
            "attempt_id": "attempt",
        }
        for seq, message, status, actor in (
            (1, "work", "queued", "alice"),
            (2, "work", "delivered", "worker"),
            (3, "instruction", "queued", "user"),
            (5, "instruction", "delivered", "worker"),
            (ack_seq, "work", "acked", "worker"),
        )
    ]
    receipt = {
        "delivery_trace": [*events[:2], events[-1]],
        "ack_instruction": events[2:4],
        "ack_instruction_for": "work",
    }
    if ack_seq > 5:
        require_ack_order(receipt)
    else:
        with pytest.raises(ValueError, match="ACK must follow"):
            require_ack_order(receipt)


@pytest.mark.parametrize("native_accepted_at", [3.5, 4.5])
def test_ack_order_uses_native_receipt_when_relay_observation_lags(
    native_accepted_at: float,
) -> None:
    work = [
        {"seq": 1, "status": "queued", "actor": "alice", "event_at": 1.0},
        {"seq": 2, "status": "delivered", "actor": "worker", "event_at": 2.0},
        {"seq": 4, "status": "acked", "actor": "worker", "event_at": 4.0},
    ]
    command = [
        {"seq": 3, "status": "queued", "actor": "user", "event_at": 3.0},
        {
            "seq": 5,
            "status": "delivered",
            "actor": "worker",
            "event_at": 5.0,
            "native_accepted_at": native_accepted_at,
        },
    ]
    evidence = {
        "delivery_trace": [dict(event, message_id="work", attempt_id="attempt") for event in work],
        "ack_instruction": [
            dict(event, message_id="command", attempt_id="attempt") for event in command
        ],
        "ack_instruction_for": "work",
    }
    if native_accepted_at < 4.0:
        require_ack_order(evidence)
    else:
        with pytest.raises(ValueError, match="ACK must follow"):
            require_ack_order(evidence)


@pytest.mark.parametrize("actual", ["not_found", "invalid_args", "internal_error"])
def test_policy_evidence_requires_the_specific_result(actual: str) -> None:
    def read() -> None:
        raise RelayError(actual, "no project private")

    if actual == "not_found":
        assert expect_policy_error(read, "not_found", "no project private") == actual
    else:
        with pytest.raises(AssertionError, match="specific not_found"):
            expect_policy_error(read, "not_found", "no project private")


@pytest.mark.parametrize("harness", list(Harness))
def test_native_profile_rejection_is_observed_without_launch(harness: Harness) -> None:
    profile = HarnessProfile(
        harness.value,
        harness,
        Path("/nonexistent/release-fixture"),
        "env",
        "fixture-model",
        Label.PERSONAL,
        frozenset(),
        ToolMode.FULL,
        ProfileScope.WORKSPACE,
        zone="personal",
    )
    ref = AttemptRef("mzr-offline", new_id())
    observed = probe_unsupported_profile(profile, ref)
    assert observed["attempt_id"] == ref.attempt_id
    assert observed["harness"] == harness.value
    assert observed["result"] == "profile_rejected"


def test_native_preload_evidence_rejects_ambient_or_reused_challenges() -> None:
    unsupported = {
        "harness": "pi",
        "attempt_id": "attempt",
        "probe": "read_only_scope",
        "result": "profile_rejected",
    }
    skill = {
        "attempt_id": "attempt",
        "skill": "relay-release-pi",
        "availability": "scoped_guidance",
        "admission": "appended_system_prompt",
        "challenge_sha256": "a" * 64,
    }
    row = {
        "harness": "pi",
        "attempt_id": "attempt",
        "unsupported_profile": unsupported,
        "skill_observation": skill,
        "transport": "pi_native",
        "transport_observation": {"route": "scoped_builtin_stdio", "registered_mcp_pid": 123},
    }
    seen: set[str] = set()
    require_native_observations(row, seen)
    with pytest.raises(ValueError, match="unique challenge"):
        require_native_observations(row, seen)
    with pytest.raises(ValueError, match="native preload"):
        require_native_observations(
            {**row, "skill_observation": dict(skill) | {"admission": "ambient"}}, set()
        )
    with pytest.raises(ValueError, match=r"unsupported_profile\.attempt_id"):
        require_native_observations(
            {**row, "unsupported_profile": {**unsupported, "attempt_id": "old-attempt"}}, set()
        )
    with pytest.raises(ValueError, match=r"transport_observation\.route"):
        require_native_observations(
            {**row, "transport_observation": {"route": "legacy_socket"}}, set()
        )


def test_cleanup_continues_after_daemon_and_record_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = LiveRelay.__new__(LiveRelay)
    rig.child = None
    rig.keepers = tmp_path
    rig.tracked = {}
    existing = tmp_path / "broken"
    existing.mkdir()
    corrupt = existing / "status.json"
    corrupt.write_text("fixture sensitive value")
    corrupt.chmod(0o600)

    def failed_stop() -> None:
        raise TimeoutError("fixture sensitive value")

    monkeypatch.setattr(rig, "stop", failed_stop)
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"]) as process:
        try:
            owner = ProcessIdentity.capture(process.pid)
            assert owner is not None
            rig.owned_processes = {owner}
            with pytest.raises(
                AssertionError, match=r"daemon: TimeoutError.*keeper status"
            ) as error:
                rig.close()
            assert "fixture sensitive value" not in str(error.value)
            assert process.wait(timeout=2) != 0
        finally:
            if process.poll() is None:
                process.kill()
