"""The operator's durable static Board reservations."""

from __future__ import annotations

import json
import socket
from collections.abc import Mapping
from contextlib import closing
from http.client import HTTPResponse
from io import BytesIO
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest
import test_board
from mz_relay.cli import EXIT_ERROR, EXIT_OK, Terminal, main
from mz_relay.client import RelayClient
from mz_relay.errors import RelayError
from mz_relay.ext.board import Board
from mz_relay.extensions import BOARD_RESERVATION_ACTIONS, Extensions
from mz_relay.launcher import DaemonLauncher
from mz_relay.relayd import relay_ui_config
from mz_relay.ui_server import UiServer, _Handler
from relay_rig import pull_roster
from test_board import BoardRig

base_board = test_board.b

OPERATOR = "reservation-fixture-proof"


class ReservationBoard(BoardRig):
    def human(self, action: str, **args: object) -> str:
        if action not in BOARD_RESERVATION_ACTIONS:
            return super().human(action, **args)
        client = self.rig.hello(client="cli")
        result = self.rig.call(
            client, "ext_human", ext="board", action=action, args=args, operator_credential=OPERATOR
        )
        return str(result["text"])


@pytest.fixture(name="b")
def reservation_board(base_board: BoardRig) -> BoardRig:
    root = base_board.rig.paths.config_dir
    for name, contents in (
        ("operator.key", f"{OPERATOR}\n"),
        ("managed.toml", 'operator_capability = "operator.key"\n'),
    ):
        path = root / name
        path.touch(mode=0o600)
        path.write_text(contents)
    return ReservationBoard(base_board.rig)


class ServiceClient(RelayClient):
    def __init__(self, board: BoardRig) -> None:
        super().__init__(board.rig.paths.socket)
        self.rig = board.rig
        self.conn = self.rig.hello(client="cli")

    def call(
        self, op: str, args: Mapping[str, object], *, timeout_s: float | None = None
    ) -> dict[str, object]:
        return self.rig.call(self.conn, op, **args)

    def close(self) -> None:
        self.rig.service.connection_closed(self.conn)


def browser_post(server: UiServer, path: str, args: Mapping[str, object], *, signed: bool) -> int:
    payload = json.dumps(args).encode()
    host = "127.0.0.1:12345"
    cookie = f"{server.cookie}={server.cfg.token}" if signed else ""
    request = (
        f"POST {path} HTTP/1.0\r\nHost: {host}\r\nOrigin: http://{host}\r\n"
        f"Cookie: {cookie}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(payload)}\r\n\r\n"
    )
    output = BytesIO()
    handler = Mock(spec=socket.socket)
    handler.makefile.return_value = BytesIO(request.encode() + payload)
    handler.sendall.side_effect = output.write
    _Handler(handler, ("127.0.0.1", 12345), server)
    client = Mock(spec=socket.socket)
    client.makefile.return_value = BytesIO(output.getvalue())
    with closing(HTTPResponse(client)) as response:
        response.begin()
        assert OPERATOR.encode() not in response.read()
        return response.status


def test_reservation_survives_board_reopen_and_preserves_exact_claim(b: BoardRig) -> None:
    ticket = b.post()
    other = b.post(priority=10)
    args = {"project": "web", "id": ticket, "agent": "bob", "operation_id": "reserve-1"}

    assert b.human("reserve", **args) == b.human("reserve", **args)
    assert b.state(ticket) == "open"
    assert not b.rig.store.log(None, 10)
    assert b.tool("alice", "reservation")["reservation"] is None
    assert b.refused("alice", "claim", id=ticket).code == "conflict"
    with pytest.raises(RelayError, match="already designated"):
        b.human("reserve", **{**args, "agent": "dave", "operation_id": "reserve-2"})
    with pytest.raises(RelayError, match="already used"):
        b.human("reserve", **{**args, "id": other})

    with closing(Extensions((Board(),), b.rig.paths.state_dir / "ext")) as reopened:
        worker = b.rig.roster.current().agents["bob"]
        result = reopened.call(worker, "board_reservation", {}, b.rig.clock.now())
    assert result["reservation"] == {
        "project": "web",
        "ticket_id": ticket,
        "worker": "bob",
        "operation_id": "reserve-1",
    }
    assert b.tool("bob", "claim", id=ticket)["id"] == ticket
    assert b.state(other) == "open"
    assert b.tool("bob", "reservation")["reservation"] is None
    with pytest.raises(RelayError, match="no longer eligible"):
        b.human("reserve", **args)


def test_reservation_rejects_ineligible_ticket_or_worker(b: BoardRig) -> None:
    ticket = b.post()
    blocked = b.post(depends_on=[ticket])
    args = {"project": "web", "id": ticket, "agent": "bob", "operation_id": "reserve-1"}
    conn, _ = b.tokens["alice"]
    with pytest.raises(RelayError) as denied:
        b.rig.call(conn, "ext_human", ext="board", action="reserve", args=args)
    assert denied.value.code == "not_allowed"
    for changes, code in (
        ({"project": "other"}, "not_found"),
        ({"agent": "missing"}, "not_allowed"),
        ({"agent": "frank"}, "not_allowed"),
        ({"id": blocked}, "conflict"),
    ):
        with pytest.raises(RelayError) as caught:
            b.human("reserve", **{**args, **changes})
        assert caught.value.code == code
    b.tool("alice", "claim", id=ticket)
    with pytest.raises(RelayError, match="must be open and unheld"):
        b.human("reserve", **args)
    b.human("move", id=ticket, state="open")
    b.human("archive_project", name="web")
    with pytest.raises(RelayError, match="eligible to claim"):
        b.human("reserve", **args)


def test_revocation_and_reassign_invalidate_only_the_old_reservation(b: BoardRig) -> None:
    ticket = b.post()
    args = {"project": "web", "id": ticket, "agent": "bob", "operation_id": "reserve-1"}
    b.human("reserve", **args)
    b.human("revoke_reservation", operation_id="reserve-1")
    replacement = {**args, "agent": "dave", "operation_id": "reserve-2"}
    b.human("reserve", **replacement)
    b.human("revoke_reservation", operation_id="reserve-1")
    assert b.tool("bob", "reservation")["reservation"] is None
    assert isinstance(b.tool("dave", "reservation")["reservation"], dict)

    b.human("set_access", project="web", agent="dave", access="read")
    assert "no longer has Board write access" in b.human("task", id=ticket)
    b.human("set_access", project="web", agent="dave", access="write")
    assert b.tool("dave", "reservation")["reservation"] is None
    b.human("reserve", **{**replacement, "operation_id": "reserve-3"})
    b.human("reassign", id=ticket, agent="bob")
    assert b.tool("dave", "reservation")["reservation"] is None
    assert b.state(ticket) == "in_progress"
    assert "held by bob" in b.text("bob", "get", id=ticket)


def test_ready_read_rechecks_dependencies_and_operator_state(b: BoardRig) -> None:
    prerequisite = b.post()
    ticket = b.post(depends_on=[prerequisite])
    b.human("move", id=prerequisite, state="done")
    b.human("reserve", project="web", id=ticket, agent="bob", operation_id="reserve-1")
    assert isinstance(b.tool("bob", "reservation")["reservation"], dict)

    b.human("move", id=prerequisite, state="open")
    assert b.tool("bob", "reservation")["reservation"] is None
    assert b.refused("bob", "claim", id=ticket).code == "conflict"
    b.human("move", id=ticket, state="cancelled")
    b.human("move", id=ticket, state="open")
    b.human("move", id=prerequisite, state="done")
    assert b.tool("bob", "reservation")["reservation"] is None


def test_reservation_changes_require_operator_proof(b: BoardRig) -> None:
    ticket = b.post()
    args = {"project": "web", "id": ticket, "agent": "bob", "operation_id": "reserve-1"}
    cli = b.rig.hello(client="cli")
    for proof in (None, "wrong-fixture-proof"):
        with pytest.raises(RelayError) as denied:
            b.rig.call(
                cli,
                "ext_human",
                ext="board",
                action="reserve",
                args=args,
                operator_credential=proof,
            )
        assert denied.value.code == "bad_token"
    assert b.tool("bob", "reservation")["reservation"] is None
    b.human("reserve", **args)
    for proof in (None, "wrong-fixture-proof"):
        with pytest.raises(RelayError) as denied:
            b.rig.call(
                cli,
                "ext_human",
                ext="board",
                action="revoke_reservation",
                args={"operation_id": "reserve-1"},
                operator_credential=proof,
            )
        assert denied.value.code == "bad_token"
    assert isinstance(b.tool("bob", "reservation")["reservation"], dict)


def test_cli_and_signed_in_ui_load_local_operator_proof(
    b: BoardRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticket = b.post()
    args = {"project": "web", "id": ticket, "agent": "bob", "operation_id": "reserve-1"}
    terminal = Terminal(env={}, isatty=lambda: True, ask=lambda _: "")

    def connect(_launcher: DaemonLauncher, *, client: str) -> RelayClient:
        assert client == "cli"
        return ServiceClient(b)

    monkeypatch.setenv("MZ_RELAY_HOME", str(b.rig.home))
    monkeypatch.setattr(DaemonLauncher, "connect", connect)
    command = ["reserve", *(f"{key}={value}" for key, value in args.items())]
    assert main(["board", *command], terminal=terminal) == EXIT_ERROR
    assert main(["board", "--operator", *command], terminal=terminal) == EXIT_OK

    cfg = relay_ui_config(b.rig.paths, lambda: ServiceClient(b))
    server = cast(
        UiServer,
        SimpleNamespace(cfg=cfg, allowed_hosts={"127.0.0.1:12345"}, cookie="mzr-ui-fixture"),
    )
    revoke = "/api/ext/board/revoke_reservation"
    assert browser_post(server, revoke, {"operation_id": "reserve-1"}, signed=False) == 401
    assert browser_post(server, revoke, {"operation_id": "reserve-1"}, signed=True) == 200
    next_request = {**args, "operation_id": "reserve-2"}
    assert browser_post(server, "/api/ext/board/reserve", next_request, signed=True) == 200
    assert (
        main(
            ["board", "--operator", "revoke_reservation", "operation_id=reserve-2"],
            terminal=terminal,
        )
        == EXIT_OK
    )
    (b.rig.paths.config_dir / "operator.key").unlink()
    supplied = {**args, "operation_id": "reserve-3", "operator_credential": OPERATOR}
    assert browser_post(server, "/api/ext/board/reserve", supplied, signed=True) == 403


@pytest.mark.parametrize("removed", [False, True], ids=["read-only", "removed"])
def test_other_worker_can_claim_after_roster_change(b: BoardRig, removed: bool) -> None:
    ticket, unrelated = b.post(), b.post()
    b.human("reserve", project="web", id=ticket, agent="bob", operation_id="reserve-1")
    b.human("reserve", project="web", id=unrelated, agent="alice", operation_id="reserve-2")
    assert b.refused("alice", "claim", id=ticket).code == "conflict"
    roster = pull_roster(b.rig.home)
    before, _, rest = roster.partition("[agents.bob]")
    bob, _, after = rest.partition("[agents.carol]")
    replacement = "" if removed else f'[agents.bob]\ntools = "read_only"\n{bob}'
    b.rig.write_roster(f"{before}{replacement}[agents.carol]{after}")
    claim = {"project": "web"} if removed else {"id": ticket}
    assert b.tool("alice", "claim", **claim)["id"] == ticket
    history = b.text("alice", "get", id=ticket)
    assert "reservation_revoked" in history
    reason = "no longer in the static roster" if removed else "read-only"
    assert reason in history
    assert b.tool("alice", "reservation")["reservation"] == {
        "project": "web",
        "ticket_id": unrelated,
        "worker": "alice",
        "operation_id": "reserve-2",
    }
