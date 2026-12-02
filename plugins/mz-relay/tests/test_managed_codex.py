"""Managed Codex acceptance at the App Server wire and real relay stdio boundaries."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from mz_relay.envelope import Status
from mz_relay.errors import RelayError
from mz_relay.managed.config import HarnessProfile, ProfileScope
from mz_relay.managed.contracts import AttemptRef, ProjectSpec, SkillMode
from mz_relay.managed.driver import (
    DeliveryAcceptance,
    DeliveryRequest,
    LaunchRequest,
    NativeSession,
    ProbeRequest,
    ProbeState,
    wire_items,
    wire_object,
    wire_text,
)
from mz_relay.managed.keeper_client import KeeperClient, KeeperPhase, ProcessIdentity
from mz_relay.managed.resources import ResolvedGuide, ResolvedResources, ResolvedSkill
from mz_relay.managed.workspace import PreparedWorkspace
from mz_relay.presence import ORCHESTRATOR_AUTH_FILE
from mz_relay.roster import Harness, Label, ToolMode
from mz_relay.store import StatusChange
from relay_rig import SRC, ServiceRig, envelope, wait_until
from test_managed_identity import SCOPE, WORKER, compose_service
from test_managed_identity import managed_rig as managed_rig
from test_managed_mcp import service_wire

if TYPE_CHECKING:
    from mz_relay.identity import ManagedIdentity
    from mz_relay.managed.driver import HarnessDriver

THREAD = "fake-codex-thread"
MODEL = "fixture-model"
WAIT = 8.0
CANARY = "fixture-private-account-data"
FIRST_PROMPT = "Summarize the guide."
SKILL_PATH = Path(".agents/skills/fixture-skill/SKILL.md")


def _reply(rid: object, result: object) -> None:
    print(json.dumps({"id": rid, "result": result}), flush=True)


def _event(method: str, params: object) -> None:
    print(json.dumps({"method": method, "params": params}), flush=True)


class _FakeAppServer:
    """Native-side fixture. Only App Server requests can cause MCP traffic."""

    def __init__(self) -> None:
        self.home = Path(os.environ["CODEX_HOME"])
        self.scenario = (self.home / "scenario").read_text()
        self.mcp: subprocess.Popen[str] | None = None
        self.server: dict[str, object] = {}
        self.tools: dict[str, object] = {}
        self.turns = 0
        self.initialized = False
        self.handshake = False
        self.permission = ""
        self.record("spawned")

    def record(self, event: str) -> None:
        with (self.home / "observed").open("a") as log:
            log.write(event + "\n")

    def call_stdio(self, method: str, params: object, *, notify: bool = False) -> dict[str, object]:
        child = self.mcp
        assert child is not None
        assert child.stdin is not None
        assert child.stdout is not None
        rpc = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            rpc["id"] = 1
        child.stdin.write(json.dumps(rpc) + "\n")
        child.stdin.flush()
        return (
            {}
            if notify
            else wire_object(wire_object(json.loads(child.stdout.readline()))["result"])
        )

    def close_mcp(self) -> None:
        if self.mcp is not None:
            self.mcp.terminate()
            self.mcp.wait(timeout=2)
            self.mcp = None

    def discover(self) -> dict[str, object]:
        if self.mcp is None:
            argv = [wire_text(self.server["command"])]
            argv.extend(map(wire_text, wire_items(self.server["args"])))
            env = {
                key: os.environ[key]
                for key in map(wire_text, wire_items(self.server.get("env_vars", [])))
                if key in os.environ
            }
            env.update(
                {
                    key: wire_text(value)
                    for key, value in wire_object(self.server.get("env", {})).items()
                }
            )
            self.mcp = subprocess.Popen(
                argv,
                env=env,
                cwd=wire_text(self.server["cwd"]),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            initialized = self.call_stdio("initialize", {"protocolVersion": "2025-06-18"})
            self.call_stdio("notifications/initialized", {}, notify=True)
            advertised = map(wire_object, wire_items(self.call_stdio("tools/list", {})["tools"]))
            names: dict[str, object] = {wire_text(tool["name"]): tool for tool in advertised}
            self.record("mcp/raw-catalog:" + ",".join(sorted(names)))
            allowed = self.server.get("enabled_tools")
            self.tools = (
                names
                if allowed is None
                else {
                    name: names[name]
                    for name in map(wire_text, wire_items(allowed))
                    if name in names
                }
            )
            self.record("mcp/initialized+discovered")
            self.record("mcp/catalog:" + ",".join(sorted(self.tools)))
            return wire_object(initialized["capabilities"])
        return {"tools": {}}

    def thread_metadata(self) -> dict[str, object]:
        return {
            "id": THREAD,
            "sessionId": THREAD,
            "source": "cli",
            "status": {"type": "idle"},
            "cwd": str(Path.cwd()),
            "createdAt": 0,
            "updatedAt": 0,
            "preview": "",
            "cliVersion": "0.172.0",
            "projectId": None,
            "ephemeral": False,
            "modelProvider": "fixture",
            "turns": [],
            "path": str(self.home / "fixture-rollout.jsonl") if self.turns else None,
        }

    def thread(self, params: dict[str, object]) -> dict[str, object]:
        config = wire_object(params["config"])
        self.server = wire_object(wire_object(config["mcp_servers"])["mz-relay"])
        cwd = wire_text(params["cwd"])
        roots = wire_items(params["runtimeWorkspaceRoots"])
        assert Path(cwd) == Path.cwd()
        assert roots == [cwd]
        approval = wire_text(params["approvalPolicy"])
        assert approval == "never"
        model = wire_text(params["model"])
        assert model == MODEL
        permission = wire_text(params["permissions"])
        self.permission = permission
        assert config["default_permissions"] == permission
        policy = wire_object(wire_object(config["permissions"])[permission])
        fs = wire_object(policy["filesystem"])
        read_only = self.scenario == "read-only" or self.scenario.startswith("wrong-read-only-")
        access = "read" if read_only else "write"
        assert fs == {":minimal": "read", ":workspace_roots": {".": access}}
        assert set(policy) == {"filesystem", "network"}
        network = wire_object(policy["network"])["enabled"]
        assert network is False
        if self.scenario == "read-only":
            instructions = wire_text(params["developerInstructions"])
            assert "Follow the reviewed workspace guide." in instructions
        assert ORCHESTRATOR_AUTH_FILE not in os.environ
        assert "U9_UNLISTED_SECRET" not in os.environ
        assert os.getenv("U9_ALLOWED_FIXTURE") == "allowed" or self.scenario != "read-only"
        effective_sandbox = "readOnly" if access == "read" else "workspaceWrite"
        return {
            "thread": self.thread_metadata(),
            "model": "wrong-effective-model" if self.scenario == "wrong-effective-model" else model,
            "modelProvider": "fixture",
            "cwd": cwd,
            "runtimeWorkspaceRoots": ["/other"]
            if self.scenario == "wrong-read-only-roots"
            else roots,
            "approvalPolicy": "on-request"
            if self.scenario == "wrong-read-only-approval"
            else approval,
            "approvalsReviewer": "user",
            "activePermissionProfile": {
                "id": ":workspace" if self.scenario == "wrong-read-only-profile" else permission,
            },
            "sandbox": {
                "type": "workspaceWrite"
                if self.scenario == "wrong-read-only-sandbox"
                else effective_sandbox,
                "networkAccess": True if self.scenario == "wrong-read-only-network" else network,
            },
        }

    def peers(self) -> dict[str, object]:
        result = self.call_stdio("tools/call", {"name": "peers", "arguments": {}})
        self.record("mcp/peers")
        return result

    def completed_item(self, thread: str, turn: object, tool: str) -> None:
        _event(
            "item/completed",
            {
                "threadId": thread,
                "turnId": turn,
                "completedAtMs": 0,
                "item": {
                    "type": "mcpToolCall",
                    "id": f"{turn}-{tool}",
                    "status": "completed",
                    "server": "mz-relay",
                    "tool": tool,
                    "arguments": {"fixture": CANARY},
                },
            },
        )

    def turn(self, rid: object, params: dict[str, object]) -> None:
        assert params.get("model", MODEL) == MODEL
        assert params.get("approvalPolicy", "never") == "never"
        assert "sandboxPolicy" not in params
        assert params.get("permissions") in {None, self.permission}
        assert params.get("runtimeWorkspaceRoots", [str(Path.cwd())]) == [str(Path.cwd())]
        assert params.get("cwd", str(Path.cwd())) == str(Path.cwd())
        inputs = list(map(wire_object, wire_items(params["input"])))
        texts = [wire_text(item["text"]) for item in inputs if item["type"] == "text"]
        assert texts
        assert all(text.strip() for text in texts)
        prompt = "\n".join(texts)
        self.turns += 1
        turn_id = f"turn-{self.turns}"
        turn: dict[str, object] = {"id": turn_id, "items": [], "status": "completed"}
        item_tool = "peers"
        if "peers" in prompt.lower() and "relay" in prompt.lower():
            self.record("bootstrap")
            if self.scenario == "stall-discovery":
                return
            if self.scenario == "mcpServer/tool/call":
                _reply(rid, {"turn": {**turn, "status": "failed"}})
                return
            self.discover()
            assert self.peers().get("isError") is False
        elif self.scenario == "read-only":
            assert FIRST_PROMPT in prompt
            workspace = Path.cwd()
            assert {
                "type": "skill",
                "name": "fixture-skill",
                "path": str(workspace / SKILL_PATH),
            } in inputs
            self.record("initial-prompt+resolved-skill")
        elif "explicit relay ack" in prompt:
            ack = self.call_stdio(
                "tools/call",
                {
                    "name": "ack",
                    "arguments": {"id": "codex-message"},
                },
            )
            assert ack.get("isError") is False
            item_tool = "ack"
        elif self.scenario in {"failed-turn", "interrupted-turn"}:
            assert "accept even if inference fails" in prompt
            _reply(rid, {"turn": {**turn, "status": "inProgress"}})
            turn["status"] = self.scenario.removesuffix("-turn")
            _event("turn/completed", {"threadId": THREAD, "turn": turn})
            return
        elif self.scenario == "lose-turn-response":
            assert "test body" in prompt
            self.record("turn-accepted-without-reply")
        else:
            assert "first native delivery" in prompt
            self.record("ordinary-delivery-body")
            _reply(rid, {"turn": {**turn, "status": "inProgress"}})
            release = self.home / "release-turn"
            assert wait_until(release.exists, 4.0)
        self.completed_item("foreign", "foreign-turn", "foreign")
        self.completed_item(THREAD, turn_id, item_tool)
        _event("turn/completed", {"threadId": THREAD, "turn": turn})
        if not ("first native delivery" in prompt or self.scenario == "lose-turn-response"):
            _reply(rid, {"turn": turn})
