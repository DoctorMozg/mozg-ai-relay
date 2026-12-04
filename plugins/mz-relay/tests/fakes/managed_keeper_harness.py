"""Fake driver loaded by an isolated keeper, with a real native-side MCP subprocess."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from mz_relay.managed.config import HarnessProfile
    from mz_relay.managed.driver import DeliveryRequest, HarnessDriver, LaunchRequest, ProbeRequest

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from mz_relay import cli, launcher
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.driver import (
    DeliveryAcceptance,
    DriverCapabilities,
    DriverEvent,
    DriverInspection,
    NativeSession,
)
from mz_relay.managed.keeper_client import KeeperClient
from mz_relay.presence import MANAGED_AUTH_FILE, ORCHESTRATOR_AUTH_FILE, read_attempt_auth
from mz_relay.roster import Harness


def fake_command(*args: str) -> list[str]:
    return [sys.executable, "-I", __file__, *args]


class FakeDriver:
    def __init__(self) -> None:
        self.child: subprocess.Popen[str] | None = None
        self.auth_file: Path | None = None

    def validate(self, profile: HarnessProfile) -> DriverCapabilities:
        self.account = profile.account
        if profile.account == "invalid-profile":
            raise ValueError("invalid fake profile")
        return DriverCapabilities(
            delivery=True,
            inspection=True,
            readiness_probe=profile.account in {"ok", "stall"},
        )

    def start(self, request: LaunchRequest) -> NativeSession:
        assert request.auth_file is not None
        assert MANAGED_AUTH_FILE not in os.environ
        assert ORCHESTRATOR_AUTH_FILE not in os.environ
        self.auth_file = request.auth_file
        command = (
            ["/no/such/native-harness"]
            if request.profile.account == "spawn-error"
            else fake_command("native", request.profile.account)
        )
        self.child = subprocess.Popen(
            command,
            cwd=request.workspace.path,
            env={**os.environ, **request.auth_environment()},
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert self.child.stdout is not None
        assert self.child.stdout.readline() == "started\n"
        return NativeSession("stable-session", self.child.pid)

    def attach(self, reference: NativeSession) -> bool:
        return (
            self.child is not None and reference.pid == self.child.pid and self.child.poll() is None
        )

    def deliver(self, request: DeliveryRequest) -> DeliveryAcceptance:
        self._send("deliver", request.body)
        return (
            DeliveryAcceptance.ACCEPTED
            if self._reply() == "accepted"
            else DeliveryAcceptance.REJECTED
        )

    def inspect(self, reference: NativeSession) -> DriverInspection:
        assert self.auth_file is not None
        proof = read_attempt_auth(self.auth_file).credential
        return DriverInspection(
            self.account != "session-only-exit" and self.attach(reference),
            (
                *(DriverEvent("tool", "activity") for _ in range(40)),
                DriverEvent("tool", proof),
                DriverEvent("tool", "\x1b[31m"),
                DriverEvent("tool", "peers"),
            ),
        )

    def probe(self, request: ProbeRequest) -> bool:
        # The deliberate stall must stay in flight even if the worker starts after its deadline.
        if self.account != "stall":
            assert request.deadline > time.monotonic()
        self._send("probe", "refresh" if request.refresh else "startup")
        return self._reply() == "ready"

    def stop(self, reference: NativeSession) -> None:
        if self.child is not None:
            self.child.terminate()
            self.child.wait(timeout=2)

    def _send(self, operation: str, body: str) -> None:
        assert self.child is not None
        assert self.child.stdin is not None
        self.child.stdin.write(json.dumps([operation, body]) + "\n")
        self.child.stdin.flush()

    def _reply(self) -> str:
        assert self.child is not None
        assert self.child.stdout is not None
        return self.child.stdout.readline().rstrip("\n")


def close_mcp(mcp: subprocess.Popen[str]) -> None:
    mcp.terminate()
    mcp.wait(timeout=2)


def native_probe(previous: subprocess.Popen[str] | None) -> subprocess.Popen[str]:
    if previous is not None:
        close_mcp(previous)
    mcp = subprocess.Popen(
        launcher.relay_command("mcp", "--harness", "opencode"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert mcp.stdin is not None
    assert mcp.stdout is not None
    for rid, method, params in (
        (1, "initialize", {"protocolVersion": "2025-06-18"}),
        (None, "notifications/initialized", {}),
        (2, "tools/list", {}),
        (3, "tools/call", {"name": "peers", "arguments": {}}),
    ):
        wire: dict[str, object] = {"jsonrpc": "2.0", "method": method, "params": params}
        if rid is not None:
            wire["id"] = rid
        mcp.stdin.write(json.dumps(wire) + "\n")
        mcp.stdin.flush()
        if rid is not None:
            reply = cast(Mapping[str, object], json.loads(mcp.stdout.readline()))
            result = reply.get("result")
            assert reply["id"] == rid
            assert isinstance(result, dict)
            assert not result.get("isError")
    return mcp


def native(account: str) -> None:
    with Path("starts").open("a") as starts:
        starts.write("start\n")
    print("started", flush=True)
    mcp = None
    try:
        for raw in sys.stdin:
            operation, body = json.loads(raw)
            if operation == "probe":
                if account == "stall":
                    Path("stalled-probe-started").write_text(body)
                    time.sleep(60)
                mcp = native_probe(mcp)
                print("ready", flush=True)
            elif operation == "deliver":
                with Path("deliveries").open("a") as deliveries:
                    deliveries.write(body + "\n")
                print("accepted", flush=True)
                if account == "exit-after-delivery":
                    return
        # Simulate a native process which can still be doing work after keeper death.
        time.sleep(60)
    finally:
        if mcp is not None:
            close_mcp(mcp)


def main(args: list[str]) -> int:
    if args[0] == "native":
        native(args[1])
        return 0
    if args[0] == "launch":
        root, worker, attempt = args[1:]
        client = KeeperClient(Path(root), AttemptRef(worker, attempt), command=fake_command)
        print(int(client.start()))
        return 0

    def driver() -> HarnessDriver:
        return FakeDriver()

    return cli.main(args, keeper_drivers={Harness.OPENCODE: driver})


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
