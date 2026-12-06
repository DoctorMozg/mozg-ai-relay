"""Check the operator guide's examples without running a daemon or harness."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from mz_relay.cli import main
from mz_relay.managed.archive_data import decode_worker
from mz_relay.managed.config import ControlSelection, load_managed_config
from mz_relay.managed.contracts import ControlAction, ProjectSpec, SkillMode, WorkspaceMode
from mz_relay.managed.resources import ResourceRequest, resolve_resources
from mz_relay.paths import Paths
from mz_relay.roster import Harness, ToolMode, parse_roster

if TYPE_CHECKING:
    from collections.abc import Sequence

PLUGIN = Path(__file__).resolve().parents[1]
GUIDE = PLUGIN / "docs" / "managed-relay.md"


@pytest.fixture
def guide() -> str:
    return GUIDE.read_text(encoding="utf-8")


def fenced_blocks(guide: str, language: str) -> list[str]:
    return re.findall(rf"^```{language}\n(.*?)^```$", guide, re.MULTILINE | re.DOTALL)


def test_sample_config_and_team_agree(guide: str, tmp_path: Path) -> None:
    roster_example, config_example = fenced_blocks(guide, "toml")
    roster = parse_roster(roster_example, pw_home=tmp_path)
    assert set(roster.extensions) >= {"board", "notes"}
    assert roster.get("planner").tools is ToolMode.FULL
    (team_example,) = fenced_blocks(guide, "json")
    root = tmp_path / "relay"
    root.mkdir()
    for name in ("repo", "bin"):
        (root / name).mkdir()
    for harness in Harness:
        (root / "bin" / harness.value).touch(mode=0o700)
    for name in ("operator", "planner"):
        proof = root / f"{name}.key"
        proof.write_text(f"offline-fixture-{name}\n", encoding="utf-8")
        proof.chmod(0o600)
    config_file = root / "managed.toml"
    config_file.write_text(config_example.replace("/srv/relay", str(root)), encoding="utf-8")
    config_file.chmod(0o600)

    config = load_managed_config(Paths(root / "state", root / "run", root, tmp_path))
    assert config is not None
    zone = roster.get("planner").zone
    project = ProjectSpec("demo-team", "Demo", "local", zone)
    assert config.resolve_repository(project) == root / "repo"

    workers = [decode_worker(row) for row in json.loads(team_example)]
    profiles = frozenset(config.resolve_profile(worker, zone=zone).id for worker in workers)
    assert len(workers) == len(profiles) == len(Harness)
    assert {worker.harness for worker in workers} == set(Harness)
    assert profiles == config.profiles.keys()
    assert {worker.workspace.mode for worker in workers} == set(WorkspaceMode)
    assert {(skill.mode, skill.required) for worker in workers for skill in worker.skills} == {
        (SkillMode.PRELOAD, True),
        (SkillMode.REQUEST, False),
    }

    catalog_skill = root / "repo" / ".agents" / "skills" / "review" / "SKILL.md"
    shared_skill = root / "skills" / "review" / "SKILL.md"
    for skill in (catalog_skill, shared_skill):
        skill.parent.mkdir(parents=True)
        skill.write_text("# Review\n", encoding="utf-8")
    (reviewer,) = [worker for worker in workers if worker.harness is Harness.CODEX]
    resources = resolve_resources(
        ResourceRequest(reviewer, config.guide_roots, config.skill_roots, True)
    )
    assert [skill.path for skill in resources.skills] == [catalog_skill]

    sample_actions = {
        ControlAction.CREATE,
        ControlAction.TEAM_SAVE,
        ControlAction.START,
        ControlAction.STATUS,
        ControlAction.DISPATCH,
        ControlAction.SAVE,
        ControlAction.EXPORT,
    }
    for action in ControlAction:
        selection = ControlSelection(action, "demo-team", "local", profiles, zone=zone)
        assert config.allows_orchestrator("planner", selection) is (action in sample_actions)
    assert not config.allows_orchestrator(
        "planner",
        ControlSelection(ControlAction.START, "another-team", "local", profiles, zone=zone),
    )


def test_documented_daemon_flags(guide: str, capsys: pytest.CaptureFixture[str]) -> None:
    (line,) = [block for block in fenced_blocks(guide, "bash") if block.startswith("mz-relay ")]
    program, command, *flags = shlex.split(line)
    assert (program, command) == ("mz-relay", "daemon")
    assert "--ui" in flags
    with pytest.raises(SystemExit) as help_exit:
        main([command, "--help"])
    assert help_exit.value.code == 0
    help_text = capsys.readouterr().out
    assert "--ui-port" in help_text
    assert all(flag in help_text for flag in flags)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            ["bash", str(PLUGIN / "scripts" / "build_pyapp.sh")],
            (
                "--wheel",
                "--wheel-sha256",
                "--output",
                "--source-archive",
                "--source-sha256",
                "--distribution-archive",
                "--distribution-sha256",
            ),
        ),
        (
            [sys.executable, "-I", str(PLUGIN / "scripts" / "smoke_package.py")],
            ("wheel", "pyapp", "--work-dir", "--report", "--offline"),
        ),
    ],
)
def test_documented_release_cli_help(
    guide: str, command: Sequence[str], expected: Sequence[str]
) -> None:
    help_text = subprocess.run(
        [*command, "--help"], check=True, capture_output=True, text=True, timeout=10
    ).stdout
    for token in expected:
        assert token in guide
        assert token in help_text
