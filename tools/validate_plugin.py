#!/usr/bin/env python3
"""Run `claude plugin validate --strict`, accepting only the claude.ai bin/ warning."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

# The plugins ship launchers in bin/, which Claude Code loads and claude.ai refuses.
_ACCEPTED_PATH = "bin"
_ACCEPTED_START = "claude.ai refuses a plugin with files in its bin/ folder"


def _is_accepted(warning: dict[str, Any]) -> bool:
    path, message = str(warning["path"]), str(warning["message"])
    return path == _ACCEPTED_PATH and message.startswith(_ACCEPTED_START)


def problems(report: dict[str, Any]) -> list[str]:
    """Return what still fails a strict report; an empty list means the target passes."""
    found: list[str] = []
    accepted = False
    for part in (report["manifest"], *report["contents"]):
        for finding in part["errors"]:
            found.append(f"{part['file']}: {finding['path']}: {finding['message']}")
        for finding in part["warnings"]:
            if _is_accepted(finding):
                accepted = True
            else:
                found.append(f"{part['file']}: {finding['path']}: {finding['message']}")
    if not report["success"] and not found and not accepted:
        found.append(f"{report['target']}: validation failed without naming a reason")
    return found


def main(argv: Sequence[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: validate_plugin.py <plugin or marketplace folder>", file=sys.stderr)
        return 2
    target = args[0]
    run = subprocess.run(
        ["claude", "plugin", "validate", target, "--strict", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    try:
        report = json.loads(run.stdout)
    except json.JSONDecodeError:
        output = run.stderr.strip() or run.stdout.strip()
        print(f"no JSON report for {target} (exit {run.returncode}): {output}", file=sys.stderr)
        return 1
    found = problems(report)
    for problem in found:
        print(problem, file=sys.stderr)
    print(f"{'✘' if found else '✔'} validate {target}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
