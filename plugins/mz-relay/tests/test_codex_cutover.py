"""Board #8 cutover at the service boundary and over Unix RPC and stdio."""

from __future__ import annotations

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event, Semaphore

import pytest
from codex_rig import FAKE_CODEX, FAST_PATH, codex_agent, fake_calls, index_line, write_index
from mz_relay.adapters.codex import CodexAdapter
from mz_relay.client import RelayClient
from mz_relay.envelope import Status
from mz_relay.errors import RelayError
from mz_relay.ext.board import Board
from mz_relay.ext.notes import Notes
from mz_relay.ids import new_id
from mz_relay.roster import Harness
from relay_rig import (
    PROC_WAIT_S,
    FakeClock,
    McpProc,
    ServiceRig,
    paths_in,
    pull_roster,
    running_daemon,
    wait_until,
)

SOURCE = "reviewer"
DESTINATION = "recovered"
NATIVE_ID = "019a7c2e-5b1d-7f00-8c3a-2d4e6f8a0b1d"
DECOY_ID = "019a7c2e-5b1d-7f00-8c3a-2d4e6f8a0b1e"
OPERATOR = "test-operator-capability-404bd22f73179b2c"
RECONNECT = "test-reconnect-capability-97d9cb262e170a1e"


def private_file(path: Path, content: str) -> None:
    path.touch(mode=0o600, exist_ok=False)
    path.write_text(content, encoding="utf-8")


def configure_operator(config_dir: Path) -> None:
    private_file(config_dir / "operator.key", OPERATOR)
    private_file(config_dir / "managed.toml", 'operator_capability = "operator.key"\n')


def send(client: RelayClient, recipient: str, body: str) -> str:
    msg_id = new_id()
    client.call("send_as_user", {"id": msg_id, "to": recipient, "kind": "request", "body": body})
    return msg_id


def message_row(client: RelayClient, msg_id: str) -> dict[str, object]:
    rows = client.call("log", {})["messages"]
    assert isinstance(rows, list)
    row: dict[str, object] = next(row for row in rows if row["id"] == msg_id)
    return row


def assert_denied(client: RelayClient, op: str, args: dict[str, object], code: str) -> None:
    with pytest.raises(RelayError) as error:
        client.call(op, args)
    assert error.value.code == code


def assert_source_message_queued(client: RelayClient, msg_id: str) -> None:
    row = message_row(client, msg_id)
    assert (row["status"], row["to"]) == (Status.QUEUED, SOURCE)


def tool_names(tools: object) -> set[str]:
    assert isinstance(tools, list)
    return {str(tool["name"]) for tool in tools}


def destination_agent(source_spec: str, cwd: Path) -> str:
    renamed = source_spec.replace(SOURCE, DESTINATION)
    return renamed.replace(f'role = "{DESTINATION}"', 'role = "orchestrator"') + f'cwd = "{cwd}"\n'


@pytest.mark.parametrize("source_op", ["ext_call", "wait"], ids=["board-reader", "waiter"])
def test_token_readers_reach_project_gate_and_recheck_codex_cutover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_op: str
) -> None:
    codex_home = tmp_path / "codex"
    write_index(codex_home, index_line(NATIVE_ID, DESTINATION))
    destination_cwd = tmp_path / DESTINATION
    destination_cwd.mkdir()
    source_spec = codex_agent(codex_home)
    agents = source_spec + destination_agent(source_spec, destination_cwd)
    reached = Semaphore(0)
    resume = Event()

    @contextmanager
    def blocked_project_gate() -> Iterator[None]:
        reached.release()
        assert resume.wait(PROC_WAIT_S)
        yield

    with ServiceRig(tmp_path, extra_agents=agents, extensions=(Board(), Notes())) as rig:
        configure_operator(rig.paths.config_dir)
        cli = rig.hello(client="cli")
        codex, old_token = rig.connect(SOURCE)
        ordinary, ordinary_token = rig.connect("alice")
        monkeypatch.setattr(rig.service, "project_lock", blocked_project_gate)
        source_args: dict[str, object] = (
            {"tool": "board_list", "args": {}}
            if source_op == "ext_call"
            else {"session_id": "cutover-wait", "timeout_s": 1}
        )
        receipt = {"source": SOURCE, "destination": DESTINATION, "native_id": NATIVE_ID}
        cutover = {**receipt, "operator_credential": OPERATOR, "reconnect_credential": RECONNECT}
        with ThreadPoolExecutor(max_workers=3) as pool:
            old_read = pool.submit(rig.call, codex, source_op, token=old_token, **source_args)
            try:
                assert reached.acquire(timeout=PROC_WAIT_S), "Codex reader did not reach gate"
                available = rig.store.registration_lock.acquire(blocking=False)
                if available:
                    rig.store.registration_lock.release()
                assert available, "waiting for project gate held the registration lock"

                other_read = pool.submit(rig.call, ordinary, "work_get", token=ordinary_token)
                assert reached.acquire(timeout=PROC_WAIT_S), "ordinary reader did not reach gate"
                changing = pool.submit(rig.call, cli, "codex_cutover", **cutover)
                assert changing.result(timeout=PROC_WAIT_S) == receipt

                resume.set()
                with pytest.raises(RelayError) as refused:
                    old_read.result(timeout=PROC_WAIT_S)
                assert refused.value.code == "bad_token"
                assert other_read.result(timeout=PROC_WAIT_S) == {"report": None}
            finally:
                rig.service.stop_requested.set()
                resume.set()
                # The fake clock cannot time out a waiter if a regression admits its old token.
                with rig.changed:
                    rig.changed.notify_all()


def test_codex_cutover_survives_restart_and_reconnects_over_stdio(
    relay_home: Path, relay_env: dict[str, str]
) -> None:
    paths = paths_in(relay_home)
    paths.ensure_dirs()
    configure_operator(paths.config_dir)
    reconnect_file = relay_home / "codex-reconnect.key"
    private_file(reconnect_file, RECONNECT + "\n")

    codex_home = relay_home / "codex"
    call_log = relay_home / "fake-codex.log"
    destination_cwd = relay_home / DESTINATION
    destination_cwd.mkdir()
    roster = (
        pull_roster(relay_home).replace(
            "version = 1\n", 'version = 1\n\n[extensions]\nenabled = ["board", "notes"]\n', 1
        )
        + codex_agent(codex_home)
        + 'tools = "read_only"\n'
        + destination_agent(codex_agent(codex_home), destination_cwd)
    )
    clock = FakeClock()
    adapter_env = {
        "PATH": FAST_PATH,
        "FAKE_CODEX_LOG": str(call_log),
        "FAKE_CODEX_MODE": "deliver",
    }
    register: dict[str, object] = {
        "harness": "codex",
        "cwd": str(destination_cwd),
        "pid": os.getpid(),
    }
    receipt = {"source": SOURCE, "destination": DESTINATION, "native_id": NATIVE_ID}
    cutover: dict[str, object] = {
        **receipt,
        "operator_credential": OPERATOR,
        "reconnect_credential": RECONNECT,
    }
    write_index(codex_home)
    with (
        running_daemon(
            paths,
            {Harness.CODEX: CodexAdapter(pw_home=relay_home, base_env=adapter_env)},
            roster_text=roster,
            clock=clock,
        ),
        closing(RelayClient(paths.socket)) as cli,
        closing(RelayClient(paths.socket)) as agent,
    ):
        cli.connect(client="cli")
        agent.connect(client="mcp")
        source_registration = agent.call("register", {**register, "name": SOURCE})
        old_token = source_registration["token"]
        source_tool_names = tool_names(source_registration["ext_tools"])
        assert {"board_list", "notes_search"} <= source_tool_names
        assert "board_claim" not in source_tool_names
        old_id = send(cli, SOURCE, "Queued before the cutover.")
        assert wait_until(
            lambda: str(message_row(cli, old_id)["reason"]).startswith("pull-only:"),
            PROC_WAIT_S,
        )
        assert_source_message_queued(cli, old_id)
        assert fake_calls(call_log) == []

        write_index(codex_home, index_line(NATIVE_ID, DESTINATION))
        assert_denied(agent, "codex_cutover", cutover, "not_allowed")
        assert_denied(
            cli, "codex_cutover", {**cutover, "operator_credential": RECONNECT}, "bad_token"
        )
        assert cli.call("codex_cutover", cutover) == receipt
        assert cli.call("codex_cutover", cutover) == receipt
        assert_denied(agent, "inbox", {"token": old_token}, "bad_token")
        assert_source_message_queued(cli, old_id)
        assert fake_calls(call_log) == []

    # A fresh adapter must use the stored UUID even when name lookup points at a different thread.
    write_index(codex_home, index_line(NATIVE_ID, SOURCE), index_line(DECOY_ID, DESTINATION))
    with (
        running_daemon(
            paths,
            {Harness.CODEX: CodexAdapter(pw_home=relay_home, base_env=adapter_env)},
            roster_text=roster,
            clock=clock,
        ),
        closing(RelayClient(paths.socket)) as cli,
        closing(RelayClient(paths.socket)) as agent,
    ):
        cli.connect(client="cli")
        agent.connect(client="mcp")
        assert_denied(agent, "inbox", {"token": old_token}, "bad_token")

        for identity in (register, {**register, "name": DESTINATION}):
            assert_denied(agent, "register", identity, "bad_token")
            assert_denied(agent, "register", {**identity, "native_id": NATIVE_ID}, "bad_token")
        assert_denied(
            agent,
            "register",
            {**register, "native_id": NATIVE_ID, "reconnect_credential": OPERATOR},
            "bad_token",
        )
        assert_denied(
            agent,
            "register",
            {**register, "native_id": DECOY_ID, "reconnect_credential": RECONNECT},
            "bad_token",
        )

        mcp_env = {
            **relay_env,
            "CODEX_THREAD_ID": NATIVE_ID,
            "MZ_RELAY_CODEX_RECONNECT_FILE": str(reconnect_file),
        }
        reconnect_file.chmod(0o644)
        with closing(
            McpProc(
                None, mcp_env, cwd=destination_cwd, log=relay_home / "insecure.log", harness="codex"
            )
        ) as insecure:
            insecure.initialize()
            assert insecure.tool_result("inbox").get("isError") is True
        reconnect_file.chmod(0o600)

        with closing(
            McpProc(
                None,
                mcp_env,
                cwd=destination_cwd,
                log=relay_home / "reconnected.log",
                harness="codex",
            )
        ) as mcp:
            initialized = mcp.initialize()
            assert 'You are "recovered"' in initialized["instructions"]
            listed = mcp.request("tools/list", {})["result"]["tools"]
            assert source_tool_names | {"board_claim"} <= tool_names(listed)
            assert "Queued before the cutover." not in mcp.tool("inbox")
            new_message = send(cli, DESTINATION, "Send to the exact recovered Codex thread.")
            assert wait_until(
                lambda: message_row(cli, new_message)["status"] == Status.HANDED_OFF, PROC_WAIT_S
            ), message_row(cli, new_message)
            clock.advance(1)
            assert wait_until(
                lambda: message_row(cli, new_message)["status"] == Status.DELIVERED, PROC_WAIT_S
            ), message_row(cli, new_message)
            assert mcp.tool("ack", id=new_message) == f"acked {new_message}"

        assert cli.call("codex_cutover", cutover) == receipt
        assert_source_message_queued(cli, old_id)
        [call] = fake_calls(call_log)
        argv = call["argv"]
        assert argv[:4] == [str(FAKE_CODEX), "queue", "--thread", NATIVE_ID]
        assert new_message in argv[argv.index("--message") + 1]


def test_codex_cutover_service_rejects_occupied_destination_and_fences_registrations(
    tmp_path: Path,
) -> None:
    ordinary = "ordinary"
    codex_home = tmp_path / "codex"
    write_index(codex_home, index_line(NATIVE_ID, DESTINATION))
    destination_cwd = tmp_path / DESTINATION
    destination_cwd.mkdir()
    source_spec = codex_agent(codex_home)
    agents = (
        source_spec
        + 'tools = "read_only"\n'
        + destination_agent(source_spec, destination_cwd)
        + source_spec.replace(SOURCE, ordinary)
    )
    receipt = {"source": SOURCE, "destination": DESTINATION, "native_id": NATIVE_ID}
    cutover = {**receipt, "operator_credential": OPERATOR, "reconnect_credential": RECONNECT}
    proof = {"native_id": NATIVE_ID, "reconnect_credential": RECONNECT}
    conflicting_proof = "test-reconnect-capability-d4d1a1f168374c6d"

    with ServiceRig(tmp_path, extra_agents=agents, extensions=(Board(), Notes())) as rig:
        configure_operator(rig.paths.config_dir)
        cli = rig.hello(client="cli")
        old = rig.hello()
        source_registration = rig.register(old, SOURCE, harness="codex")
        old_token = source_registration["token"]
        source_tool_names = tool_names(source_registration["ext_tools"])
        assert {"board_list", "notes_search"} <= source_tool_names
        assert "board_claim" not in source_tool_names
        occupied, occupied_token = rig.connect(DESTINATION)

        with pytest.raises(RelayError) as error:
            rig.call(cli, "codex_cutover", **cutover)
        assert error.value.code == "not_allowed"
        assert rig.call(old, "inbox", token=old_token)["messages"] == []
        assert rig.call(occupied, "inbox", token=occupied_token)["messages"] == []

        rig.service.connection_closed(occupied)
        assert rig.call(cli, "codex_cutover", **cutover) == receipt
        with pytest.raises(RelayError) as error:
            rig.call(cli, "codex_cutover", **{**cutover, "reconnect_credential": conflicting_proof})
        assert error.value.code == "not_allowed"
        with pytest.raises(RelayError) as error:
            rig.call(old, "inbox", token=old_token)
        assert error.value.code == "bad_token"

        mcp = rig.hello()
        for name, fields in (
            (SOURCE, {}),
            (SOURCE, proof),
            (ordinary, {"native_id": NATIVE_ID}),
            (DESTINATION, {}),
            (None, {"native_id": NATIVE_ID}),
            (None, {**proof, "reconnect_credential": conflicting_proof}),
        ):
            with pytest.raises(RelayError) as error:
                rig.register(mcp, name, harness="codex", cwd=str(destination_cwd), **fields)
            assert error.value.code == "bad_token", (name, tuple(fields))

        ordinary_agent = rig.register(mcp, ordinary, harness="codex")
        assert ordinary_agent["agent"]["name"] == ordinary
        destination = rig.register(mcp, None, harness="codex", cwd=str(destination_cwd), **proof)
        assert destination["agent"]["name"] == DESTINATION
        assert destination["agent"]["role"] == "orchestrator"
        assert source_tool_names | {"board_claim"} <= tool_names(destination["ext_tools"])
        assert rig.call(cli, "codex_cutover", **cutover) == receipt
        assert rig.call(mcp, "inbox", token=destination["token"])["messages"] == []
        explicit = rig.register(mcp, DESTINATION, harness="codex", **proof)
        assert explicit["agent"]["name"] == DESTINATION
