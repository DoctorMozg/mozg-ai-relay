"""The repository and wheel version fields agree."""

from __future__ import annotations

import importlib
import json
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MARKETPLACE = ROOT / ".claude-plugin" / "marketplace.json"
PLUGIN_MANIFEST = ROOT / "plugins" / "mz-relay" / ".claude-plugin" / "plugin.json"
CODEX_MANIFEST = PLUGIN_MANIFEST.parent.parent / ".codex-plugin" / "plugin.json"
AGY_MANIFEST = PLUGIN_MANIFEST.parent.parent / ".antigravity-plugin" / "plugin.json"
WHEEL_PROJECT = ROOT / "plugins" / "mz-relay" / "pyproject.toml"
EXPECTED = "0.7.1"


def read_json(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def marketplace_entry() -> dict[str, Any]:
    entries = [entry for entry in read_json(MARKETPLACE)["plugins"] if entry["name"] == "mz-relay"]
    assert len(entries) == 1, f"marketplace lists mz-relay {len(entries)} times"
    entry: dict[str, Any] = entries[0]
    return entry


def version_fields() -> dict[str, object]:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert WHEEL_PROJECT.is_file(), f"missing wheel project manifest: {WHEEL_PROJECT}"
    wheel_project = tomllib.loads(WHEEL_PROJECT.read_text(encoding="utf-8"))
    return {
        "pyproject.toml": pyproject["project"]["version"],
        "plugins/mz-relay/pyproject.toml": wheel_project["project"]["version"],
        "marketplace metadata": read_json(MARKETPLACE)["metadata"]["version"],
        "marketplace entry": marketplace_entry()["version"],
        "plugin.json": read_json(PLUGIN_MANIFEST)["version"],
        "Codex plugin manifest": read_json(CODEX_MANIFEST)["version"],
        "Antigravity plugin manifest": read_json(AGY_MANIFEST)["version"],
        "mz_relay.__version__": importlib.import_module("mz_relay").__version__,
    }


class TestVersions:
    def test_repository_and_wheel_versions_agree(self) -> None:
        assert version_fields() == {
            "pyproject.toml": EXPECTED,
            "plugins/mz-relay/pyproject.toml": EXPECTED,
            "marketplace metadata": EXPECTED,
            "marketplace entry": EXPECTED,
            "plugin.json": EXPECTED,
            "Codex plugin manifest": EXPECTED,
            "Antigravity plugin manifest": EXPECTED,
            "mz_relay.__version__": EXPECTED,
        }

    def test_marketplace_entry_points_at_the_plugin_directory(self) -> None:
        entry = marketplace_entry()
        assert entry["source"] == "./plugins/mz-relay"
        manifest = ROOT / entry["source"] / ".claude-plugin" / "plugin.json"
        assert read_json(manifest)["name"] == "mz-relay"

    def test_codex_marketplace_uses_the_same_plugin_and_skills(self) -> None:
        (entry,) = read_json(ROOT / ".agents" / "plugins" / "marketplace.json")["plugins"]
        assert entry["name"] == "mz-relay"
        assert entry["source"]["path"] == marketplace_entry()["source"]
        manifest = read_json(CODEX_MANIFEST)
        assert manifest["name"] == entry["name"]
        plugin = ROOT / entry["source"]["path"]
        skills = plugin / manifest["skills"]
        assert {path.parent.name for path in skills.glob("*/SKILL.md")} == {
            "relay-setup",
            "relay-crew",
            "relay-plan",
            "relay-task",
            "relay-notes",
            "relay-report",
        }
        servers = read_json(plugin / manifest["mcpServers"])["mcpServers"]
        relay = servers["mz-relay"]
        launcher, *args = relay["args"]
        assert (plugin / relay["cwd"] / launcher).is_file()
        assert args == ["mcp", "--harness", "codex"]

    def test_antigravity_plugin_uses_the_same_skills_and_mcp(self) -> None:
        manifest = read_json(AGY_MANIFEST)
        assert manifest["name"] == "mz-relay"
        plugin = AGY_MANIFEST.parent.parent
        assert {path.parent.name for path in (plugin / "skills").glob("*/SKILL.md")} == {
            "relay-setup",
            "relay-crew",
            "relay-plan",
            "relay-task",
            "relay-notes",
            "relay-report",
        }
        servers = read_json(plugin / "mcp_config.json")["mcpServers"]
        relay = servers["mz-relay"]
        assert (plugin / relay["command"]).is_file()
        assert relay["args"] == ["mcp", "--harness", "agy"]
        hooks = read_json(plugin / "hooks.json")["mz-relay-gate"]["PreToolUse"]
        assert len(hooks) == 1
        assert hooks[0]["matcher"] == "*"
        assert hooks[0]["hooks"][0]["command"] == "./bin/mz-relay hook agy-gate"
