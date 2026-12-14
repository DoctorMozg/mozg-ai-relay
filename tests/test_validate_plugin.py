"""Behavior of the strict-validation wrapper that tolerates the claude.ai bin/ warning."""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest
import validate_plugin as wrapper

BIN = {
    "path": "bin",
    "message": "claude.ai refuses a plugin with files in its bin/ folder, though ...",
}
UNKNOWN_FIELD = {"path": "bogus", "message": "Unknown field 'bogus'."}


def report(
    *,
    success: bool = False,
    errors: list[dict[str, str]] | None = None,
    warnings: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "success": success,
        "target": "plugins/p",
        "manifest": {"file": "plugin.json", "errors": [], "warnings": []},
        "contents": [{"file": "p", "errors": errors or [], "warnings": warnings or []}],
    }


class TestProblems:
    def test_bin_warning_alone_passes(self) -> None:
        assert wrapper.problems(report(warnings=[BIN])) == []

    def test_clean_report_passes(self) -> None:
        assert wrapper.problems(report(success=True)) == []

    def test_other_warning_fails_beside_bin(self) -> None:
        assert wrapper.problems(report(warnings=[BIN, UNKNOWN_FIELD])) == [
            "p: bogus: Unknown field 'bogus'."
        ]

    def test_another_bin_warning_fails(self) -> None:
        other = {"path": "bin", "message": "bin/tool is not executable"}
        assert wrapper.problems(report(warnings=[other])) == ["p: bin: bin/tool is not executable"]

    def test_error_fails(self) -> None:
        error = {"path": "frontmatter", "message": "YAML failed to parse"}
        assert wrapper.problems(report(errors=[error], warnings=[BIN])) == [
            "p: frontmatter: YAML failed to parse"
        ]

    def test_unexplained_failure_fails(self) -> None:
        expected = "plugins/p: validation failed without naming a reason"

        assert wrapper.problems(report()) == [expected]


class TestMain:
    @pytest.mark.parametrize(
        ("stdout", "status"),
        [(json.dumps(report(warnings=[BIN])), 0), ("error: unknown option '--json'", 1)],
    )
    def test_exit_status(self, monkeypatch: pytest.MonkeyPatch, stdout: str, status: int) -> None:
        def fake_run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(command, 1, stdout=stdout, stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)

        assert wrapper.main(["plugins/p"]) == status
