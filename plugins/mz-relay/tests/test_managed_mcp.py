"""Managed MCP across real stdio pipes and the U4 service's Unix socket."""

from __future__ import annotations

import json
import socket
import socketserver
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from mz_relay.errors import RelayError
from mz_relay.identity import ManagedIdentity
from mz_relay.launcher import daemon_env
from mz_relay.protocol import LineReader, Response, decode_request, encode
from relay_rig import (
    WAIT_S,
    FakeRelayd,
    McpProc,
    Message,
    Reply,
    ServiceRig,
    fail,
    hello_then,
    ok,
    token,
    wait_until,
)
from test_hook_wait import WaiterProc
from test_managed_identity import PROOF, add_worker, compose_service, launch
from test_managed_identity import managed_rig as managed_rig
from test_mcp_stdio import DISCOVER, INITIALIZED, assert_json_rpc_lines

ATTEMPT_ENV = "MZ_RELAY_MANAGED_AUTH_FILE"
CONTROL_ENV = "MZ_RELAY_ORCHESTRATOR_AUTH_FILE"


@contextmanager
def service_wire(rig: ServiceRig) -> Iterator[None]:
    active: set[socket.socket] = set()
    lock = threading.Lock()

    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            sock = self.request
            assert isinstance(sock, socket.socket)
            with lock:
                active.add(sock)
            conn = rig.new_conn()
            reader = LineReader(sock)
            try:
                while (line := reader.next_line()) is not None:
                    request = decode_request(line)
                    try:
                        result = rig.service.dispatch(conn, request)
                    except RelayError as exc:
                        reply = Response(rid=request.rid, ok=False, error=exc.to_wire())
                    else:
                        reply = Response(rid=request.rid, ok=True, result=result)
                    sock.sendall(encode(reply))
            finally:
                rig.service.connection_closed(conn)
                with lock:
                    active.remove(sock)

    path = rig.paths.socket
    with socketserver.ThreadingUnixStreamServer(str(path), Handler) as server:
        path.chmod(0o600)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            with lock:
                for sock in active:
                    sock.shutdown(socket.SHUT_RDWR)
            thread.join()
    path.unlink()


def auth_file(path: Path, worker: str, attempt: str, proof: str) -> Path:
    path.write_text(
        json.dumps({"worker_id": worker, "attempt_id": attempt, "credential": proof}),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def test_managed_readiness_is_bound_to_stdio_and_relay_epochs(
    managed_rig: tuple[ServiceRig, ManagedIdentity], relay_env: dict[str, str]
) -> None:
    rig, identity = managed_rig
    worker = add_worker(identity, "alpha")
    attempt = launch(identity, worker, rig.home)
    proof = auth_file(rig.home / "worker.auth", worker, attempt.attempt_id, PROOF)
    mcp: McpProc | None = None

    def ready() -> bool:
        return worker in rig.store.ready_names({worker: attempt.attempt_id})

    try:
        with service_wire(rig):
            mcp = McpProc(
                worker,
                {**relay_env, ATTEMPT_ENV: str(proof)},
                cwd=rig.home,
                log=rig.home / "managed-mcp.log",
            )
            mcp.write(DISCOVER)
            assert mcp.read()["error"]["code"] == -32601
            mcp.request("tools/list", {})
            init = mcp.request("initialize", {"protocolVersion": "2025-06-18"})["result"]
            assert init["protocolVersion"] == "2025-06-18"
            assert f'You are "{worker}"' in init["instructions"]
            mcp.write(INITIALIZED)
            mcp.tool("peers")
            assert not ready()
            listed = mcp.request("tools/list", {})["result"]["tools"]
            assert "peers" in {tool["name"] for tool in listed}
            assert not ready()
            mcp.tool("peers")
            assert ready()
        assert not ready()
        rig.service = compose_service(rig, identity)
        with service_wire(rig):
            mcp.tool("peers")
            assert not ready()
            mcp.initialize()
            mcp.request("tools/list", {})
            mcp.tool("peers")
            assert ready()
            assert mcp.finish() == 0
            assert wait_until(lambda: not ready(), WAIT_S)
        mcp.drain()
        assert_json_rpc_lines(mcp.seen)
        assert PROOF.encode() not in b"".join(mcp.seen)
        assert PROOF not in mcp.log.read_text()
    finally:
        if mcp is not None:
            mcp.close()


def test_managed_extension_write_does_not_replay_after_disconnect(
    relay_home: Path, relay_env: dict[str, str], fake_relayd: Callable[[Reply], FakeRelayd]
) -> None:
    worker, attempt = f"mzr-{token(1)[:26]}", "01JC0000000000000000000001"
    path = auth_file(relay_home / "worker.auth", worker, attempt, PROOF)

    def answer(req: Message) -> Message | None:
        if req["op"] == "register":
            return ok(
                req,
                {
                    "token": token(1),
                    "agent": {"name": worker},
                    "managed_attempt": attempt,
                    "brief": "managed worker",
                    "ext_tools": [{"name": "notes_add", "inputSchema": {"type": "object"}}],
                },
            )
        if req["op"] == "ext_call":
            return None
        return fail(req, "invalid_request", "unexpected operation")

    relayd = fake_relayd(hello_then(answer))
    mcp = McpProc(
        worker,
        {**relay_env, ATTEMPT_ENV: str(path)},
        cwd=relay_home,
        log=relay_home / "managed-mcp.log",
    )
    try:
        mcp.initialize()
        result = mcp.tool_result("notes_add", body="decision")
        assert result["isError"]
        assert relayd.ops() == ["hello", "register", "ext_call"]
    finally:
        mcp.close()


@pytest.mark.parametrize("mode", [0o600, 0o644])
def test_managed_discovery_fails_with_redacted_diagnostics(
    managed_rig: tuple[ServiceRig, ManagedIdentity], relay_env: dict[str, str], mode: int
) -> None:
    rig, identity = managed_rig
    worker = add_worker(identity, "alpha")
    attempt = launch(identity, worker, rig.home)
    wrong_proof = "fixture-wrong-proof"
    path = auth_file(rig.home / "sensitive-path", worker, attempt.attempt_id, wrong_proof)
    path.chmod(mode)
    with service_wire(rig):
        mcp = McpProc(
            worker,
            {**relay_env, ATTEMPT_ENV: str(path)},
            cwd=rig.home,
            log=rig.home / "managed-error.log",
        )
        try:
            reply = mcp.request("initialize", {})
            assert reply["error"]["code"] == -32603
            assert mcp.finish() == 0
            diagnostics = str(reply) + mcp.log.read_text()
            assert wrong_proof not in diagnostics
            assert str(path) not in diagnostics
            assert not rig.store.online_names({worker: attempt.attempt_id}) & {worker}
        finally:
            mcp.close()


def test_pi_accepts_stdio_discovery(relay_home: Path, relay_env: dict[str, str]) -> None:
    from relay_rig import pull_roster

    with ServiceRig(relay_home) as rig:
        rig.roster_path.write_text(pull_roster(relay_home).replace("opencode", "pi"))
        with service_wire(rig):
            mcp = McpProc("alice", relay_env, cwd=rig.home, log=rig.home / "pi.log", harness="pi")
            try:
                assert 'You are "alice"' in mcp.initialize()["instructions"]
                tools = mcp.request("tools/list", {})["result"]["tools"]
                assert [tool["name"] for tool in tools] == [
                    "send",
                    "inbox",
                    "ack",
                    "peers",
                    "work_report",
                    "work_get",
                ]
                assert mcp.finish() == 0
                mcp.drain()
                assert_json_rpc_lines(mcp.seen)
            finally:
                mcp.close()


def test_relaunch_inherits_only_supported_relay_config(tmp_path: Path) -> None:
    from mz_relay import launcher

    env = {
        ATTEMPT_ENV: "worker-auth",
        CONTROL_ENV: "orchestrator-auth",
        "MZ_RELAY_HOME": str(tmp_path),
        "MZ_RELAY_PYTHON": "/bin/python",
        "MZ_RELAY_NAME": "session-only",
    }
    assert daemon_env(env, tmp_path) == {
        "HOME": str(tmp_path),
        "MZ_RELAY_HOME": str(tmp_path),
        "MZ_RELAY_PYTHON": "/bin/python",
    }
    command = launcher.relay_command("mcp", "--harness", "pi")
    assert command[1:3] == ["-I", "-B"]
    assert Path(command[3]).is_file()
    assert command[4:] == ["mcp", "--harness", "pi"]


def test_orchestrator_sends_proof_over_registered_socket(
    relay_home: Path, relay_env: dict[str, str], fake_relayd: Callable[[Reply], FakeRelayd]
) -> None:
    def answer(req: Message) -> Message:
        if req["op"] == "register":
            return ok(
                req,
                {
                    "token": token(1),
                    "agent": {"name": "alice"},
                    "brief": "static orchestrator",
                    "ext_tools": [{"name": "project_create", "inputSchema": {"type": "object"}}],
                },
            )
        if req["op"] == "managed_control":
            proof = req["args"]["orchestrator_credential"]
            if proof != PROOF:
                return fail(req, "bad_token", f"invalid proof {proof}")
            operation_id = req["args"]["args"]["operation_id"]
            if operation_id == "conflict":
                return fail(req, "conflict", "operation ID already used with different input")
            return ok(req, {"project_id": "alpha", "operation_id": operation_id})
        return fail(req, "invalid_request", "unexpected operation")

    relayd = fake_relayd(hello_then(answer))
    path = relay_home / "orchestrator.auth"
    path.write_text(f"{PROOF}\n")
    path.chmod(0o400)
    mcp = McpProc(
        "alice",
        {**relay_env, CONTROL_ENV: str(path)},
        cwd=relay_home,
        log=relay_home / "orchestrator.log",
    )
    try:
        mcp.initialize()
        mcp.request("tools/list", {})
        result = mcp.tool("project_create", operation_id="op-1")
        assert json.loads(result) == {"project_id": "alpha", "operation_id": "op-1"}
        assert relayd.ops() == ["hello", "register", "managed_control"]
        assert relayd.args_of("managed_control")[0]["action"] == "create"
        conflict = mcp.tool_result("project_create", operation_id="conflict")
        assert conflict["isError"]
        assert "error conflict:" in conflict["content"][0]["text"]
        path.chmod(0o600)
        path.write_text("rotated-proof")
        failed = mcp.tool_result("project_create", operation_id="op-2")
        assert failed["isError"]
        assert "rotated-proof" not in str(failed)
        assert mcp.finish() == 0
        assert PROOF.encode() not in b"".join(mcp.seen)
        assert PROOF not in mcp.log.read_text()
        assert "rotated-proof" not in mcp.log.read_text()
    finally:
        mcp.close()


def test_hook_registers_with_managed_credentials(
    relay_home: Path, relay_env: dict[str, str], fake_relayd: Callable[[Reply], FakeRelayd]
) -> None:
    from mz_relay.managed.contracts import AttemptRef

    relayd = fake_relayd(hello_then(lambda req: fail(req, "bad_token", PROOF)))
    attempt = AttemptRef.fresh("mzr-fixture")
    path = auth_file(relay_home / "hook.auth", attempt.worker_id, attempt.attempt_id, PROOF)
    hook = WaiterProc(
        "SessionStart",
        json.dumps(
            {
                "session_id": "s-fixture",
                "cwd": str(relay_home),
                "hook_event_name": "SessionStart",
            }
        ),
        {**relay_env, ATTEMPT_ENV: str(path), "CLAUDE_CONFIG_DIR": str(relay_home)},
        relay_home / "waiter.log",
    )
    try:
        assert hook.exit_code() == 0
        (registered,) = relayd.args_of("register")
        assert registered["name"] == attempt.worker_id
        assert registered["managed_attempt"] == attempt.attempt_id
        assert registered["managed_credential"] == PROOF
        assert registered["delivery"]["rewake"] is True
        assert PROOF not in hook.stderr()
        from relay_rig import paths_in

        assert PROOF not in paths_in(relay_home).hooks_log.read_text()
    finally:
        hook.kill()
