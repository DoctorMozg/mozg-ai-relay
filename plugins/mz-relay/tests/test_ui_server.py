"""The local web UI server: its guards, its JSON routes onto relayd and its event stream."""

from __future__ import annotations

import http.client
import json
import logging
import os
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from unittest.mock import Mock

import pytest
from mz_relay import service
from mz_relay.cli import Terminal, main
from mz_relay.client import RelayClient
from mz_relay.errors import RelayError
from mz_relay.ids import new_id
from mz_relay.paths import Paths
from mz_relay.relayd import read_operator_proof
from mz_relay.roster import USER_NAME
from mz_relay.ui_server import (
    KEEPALIVE_S,
    MAX_BODY_BYTES,
    UiConfig,
    UiServer,
    _Handler,
    bundled_static,
    new_token,
    write_launch_page,
)
from relay_rig import InThread, ServiceRig, pull_roster, running_daemon

BODY = "please look at src/app.py"
STREAM_S = 5.0

Headers = dict[str, str]


@dataclass
class Ui:
    """A UI server on a free port in front of an in-process relayd, plus agents kept online."""

    server: UiServer
    paths: Paths
    clients: list[RelayClient] = field(default_factory=list)

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.server.port}"

    @property
    def cookie(self) -> str:
        return f"{self.server.cookie}={self.server.cfg.token}"

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: Headers | None = None,
    ) -> http.client.HTTPResponse:
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=STREAM_S)
        conn.request(method, path, body=body, headers={"Host": self.host, **(headers or {})})
        return conn.getresponse()

    def get(self, path: str, headers: Headers | None = None) -> http.client.HTTPResponse:
        return self.request("GET", path, headers={"Cookie": self.cookie, **(headers or {})})

    def post(
        self, path: str, payload: object, headers: dict[str, str | None] | None = None
    ) -> http.client.HTTPResponse:
        """A same-origin JSON POST; a header set to None is left out."""
        merged: dict[str, str | None] = {
            "Cookie": self.cookie,
            "Origin": f"http://{self.host}",
            "Content-Type": "application/json",
            **(headers or {}),
        }
        sent = {name: value for name, value in merged.items() if value is not None}
        return self.request("POST", path, json.dumps(payload).encode(), sent)

    def agent(self, name: str) -> tuple[RelayClient, str]:
        client = RelayClient(self.paths.socket)
        client.connect(client="mcp")
        self.clients.append(client)
        reg = client.call(
            "register",
            {"name": name, "harness": "opencode", "cwd": str(self.paths.config_dir), "pid": 1},
        )
        return client, str(reg["token"])

    def agent_send(self, name: str, to: str) -> str:
        client, token = self.agent(name)
        args = {"token": token, "id": new_id(), "to": to, "kind": "request", "body": BODY}
        return str(client.call("send", args)["id"])

    def query(self, op: str, args: dict[str, object]) -> dict[str, object]:
        with closing(cli_client(self.paths)) as client:
            return client.call(op, args)


def configure_project_operator(paths: Paths) -> None:
    config = paths.config_dir / "managed.toml"
    proof = paths.config_dir / "operator.key"
    config.touch(mode=0o600)
    proof.touch(mode=0o600)
    config.write_text('operator_capability = "operator.key"\n')
    proof.write_text("fixture-project-operator-capability\n")


def cli_client(paths: Paths) -> RelayClient:
    client = RelayClient(paths.socket)
    client.connect(client="cli")
    return client


def read_json(resp: http.client.HTTPResponse) -> dict[str, object]:
    data = json.loads(resp.read())
    assert isinstance(data, dict)
    return data


def read_event(resp: http.client.HTTPResponse) -> dict[str, str]:
    """The next SSE frame as its fields; comment lines (keepalives) are skipped."""
    frame: dict[str, str] = {}
    while True:
        line = resp.fp.readline().decode().rstrip("\n")
        if not line:
            if frame:
                return frame
            continue
        if line.startswith(":"):
            continue
        name, _, value = line.partition(": ")
        frame[name] = value


@contextmanager
def serving_ui(paths: Paths) -> Iterator[Ui]:
    cfg = UiConfig(
        connect=lambda: cli_client(paths),
        token=new_token(),
        static=bundled_static(),
        operator_proof=lambda: read_operator_proof(paths),
    )
    server = UiServer(cfg)
    serving = InThread(server.serve_forever)
    live = Ui(server=server, paths=paths)
    try:
        yield live
    finally:
        for client in live.clients:
            client.close()
        server.shutdown()
        serving.result(STREAM_S)
        server.server_close()


@pytest.fixture
def ui(daemon_paths: Paths) -> Iterator[Ui]:
    with serving_ui(daemon_paths) as live:
        yield live


@pytest.fixture
def board_ui(relay_paths: Paths) -> Iterator[Ui]:
    configure_project_operator(relay_paths)
    roster = pull_roster(relay_paths.config_dir) + '\n[extensions]\nenabled = ["board", "notes"]\n'
    with running_daemon(relay_paths, roster_text=roster), serving_ui(relay_paths) as live:
        yield live


@pytest.fixture
def work_ui(relay_paths: Paths, monkeypatch: pytest.MonkeyPatch) -> Iterator[Ui]:
    monkeypatch.setattr(service, "PEER_PAGE_SIZE", 2)
    configure_project_operator(relay_paths)
    roster = pull_roster(relay_paths.config_dir) + '\n[extensions]\nenabled = ["board", "notes"]\n'
    with running_daemon(relay_paths, roster_text=roster), serving_ui(relay_paths) as live:
        yield live


def test_work_pages_require_sign_in_and_read_the_latest_report(work_ui: Ui) -> None:
    ui = work_ui
    agent, token = ui.agent("carol")
    assert ui.request("GET", "/api/work").status == 401
    assert ui.request("GET", "/api/work?after=bob").status == 401
    signed_in = ui.request("GET", "/")
    assert signed_in.status == 200
    cookie = (signed_in.getheader("Set-Cookie") or "").split(";")[0]
    signed_in.read()

    with closing(ui.request("GET", "/api/events", headers={"Cookie": cookie})) as stream:
        assert read_event(stream)["event"] == "hello"
        report = agent.call(
            "work_report", {"token": token, "summary": "Checking the build", "reference": "job-1"}
        )["report"]
        event = read_event(stream)
        assert event["event"] == "ext"
        assert json.loads(event["data"])["ext"] == "work"
        assert "Checking the build" not in event["data"]

    first = ui.request("GET", "/api/work", headers={"Cookie": cookie})
    assert first.status == 200
    assert read_json(first) == {"reports": [], "next_cursor": "bob"}
    second = ui.request("GET", "/api/work?after=bob", headers={"Cookie": cookie})
    assert second.status == 200
    assert read_json(second) == {"reports": [report]}


@pytest.mark.parametrize("query", ["after=", "after=bob&after=alice", "agent=carol", "after=%20"])
def test_work_pages_reject_bad_queries(work_ui: Ui, query: str) -> None:
    assert work_ui.get(f"/api/work?{query}").status == 400


class TestBrowserSession:
    def test_root_serves_the_app_and_sets_a_strict_httponly_cookie(self, ui: Ui) -> None:
        resp = ui.request(
            "GET",
            "/",
            headers={
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "document",
            },
        )

        cookie = resp.getheader("Set-Cookie") or ""
        assert resp.status == 200
        assert b"/static/app.js" in resp.read()
        assert cookie.startswith(f"mzr_ui_{ui.server.port}=")
        assert {"HttpOnly", "SameSite=Strict", "Path=/"} <= {
            part.strip() for part in cookie.split(";")
        }
        assert (
            ui.request("GET", "/api/state", headers={"Cookie": cookie.split(";")[0]}).status == 200
        )
        assert ui.request("GET", "/api/state").status == 401

    @pytest.mark.parametrize(("dest", "mode"), [("iframe", "navigate"), ("empty", "cors")])
    def test_embedded_requests_do_not_start_a_session(self, ui: Ui, dest: str, mode: str) -> None:
        resp = ui.request("GET", "/", headers={"Sec-Fetch-Dest": dest, "Sec-Fetch-Mode": mode})

        assert resp.status == 403
        assert resp.getheader("Set-Cookie") is None

    def test_a_cookie_named_for_another_port_does_not_sign_in(self, ui: Ui) -> None:
        other = f"mzr_ui_{ui.server.port + 1}={ui.server.cfg.token}"

        assert ui.request("GET", "/api/state", headers={"Cookie": other}).status == 401

    def test_the_token_is_never_logged(self, ui: Ui, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG)

        ui.request("GET", "/").read()
        ui.get("/api/state").read()

        assert ui.server.cfg.token not in caplog.text


class TestRequestGuards:
    def test_a_foreign_host_header_is_refused_even_with_the_cookie(self, ui: Ui) -> None:
        resp = ui.get("/api/state", headers={"Host": f"evil.example:{ui.server.port}"})

        assert resp.status == 403

    @pytest.mark.parametrize("origin", [None, "http://evil.example", "null"])
    def test_a_post_without_our_origin_is_refused(self, ui: Ui, origin: str | None) -> None:
        resp = ui.post("/api/send", {"to": "bob", "body": BODY}, {"Origin": origin})

        assert resp.status == 403
        assert ui.query("log", {})["messages"] == []

    def test_a_post_that_is_not_json_is_refused(self, ui: Ui) -> None:
        resp = ui.post("/api/send", {"to": "bob"}, {"Content-Type": "text/plain"})

        assert resp.status == 415

    def test_an_oversized_body_is_refused(self, ui: Ui) -> None:
        resp = ui.post("/api/send", {"to": "bob", "body": "x" * MAX_BODY_BYTES})

        assert resp.status == 413

    def test_every_answer_carries_the_csp_and_no_cors(self, ui: Ui) -> None:
        resp = ui.get("/api/state")

        assert "frame-ancestors 'none'" in (resp.getheader("Content-Security-Policy") or "")
        assert resp.getheader("X-Content-Type-Options") == "nosniff"
        assert resp.getheader("Access-Control-Allow-Origin") is None

    @pytest.mark.parametrize("name", ["..%2Fservice.py", ".hidden.js", "service.py", "nope.js"])
    def test_only_bundled_static_files_are_served(self, ui: Ui, name: str) -> None:
        assert ui.get(f"/static/{name}").status == 404

    def test_the_index_page_is_served_once_signed_in(self, ui: Ui) -> None:
        resp = ui.get("/")

        assert resp.status == 200
        assert resp.getheader("Content-Type") == "text/html; charset=utf-8"

    @pytest.mark.parametrize(
        ("name", "content_type"),
        [
            ("app.js", "text/javascript; charset=utf-8"),
            ("view.js", "text/javascript; charset=utf-8"),
            ("board.js", "text/javascript; charset=utf-8"),
            ("preact-htm.module.js", "text/javascript; charset=utf-8"),
            ("fonts.css", "text/css; charset=utf-8"),
            ("tokens.css", "text/css; charset=utf-8"),
            ("sgon.css", "text/css; charset=utf-8"),
            ("app.css", "text/css; charset=utf-8"),
            ("relay-mark-paper.svg", "image/svg+xml"),
        ],
    )
    def test_the_front_end_files_are_served(self, ui: Ui, name: str, content_type: str) -> None:
        resp = ui.get(f"/static/{name}")

        assert (resp.status, resp.getheader("Content-Type")) == (200, content_type)


class TestActions:
    @pytest.mark.parametrize("settles", [False, True])
    def test_state_only_returns_rows_with_a_stable_event_head(self, settles: bool) -> None:
        relay = Mock()
        heads = iter([10, 12, 12, 12] if settles else [10, 11, 11, 12, 12, 13])
        samples: list[int] = []

        def call(op: str, _args: dict[str, object]) -> dict[str, object]:
            if op == "watch":
                samples.append(next(heads))
                return {"last_seq": samples[-1]}
            if op == "peers":
                return {"agents": []}
            if op == "log":
                return {"messages": [{"status": "acked", "read_head": samples[-1]}]}
            return {}

        relay.call.side_effect = call
        handler = object.__new__(_Handler)
        handler.server = Mock(spec=UiServer)
        handler.server.cfg = UiConfig(lambda: relay, new_token(), bundled_static())

        if settles:
            state = handler._state()
            assert state["head"] == 12
            assert state["log"] == {"messages": [{"status": "acked", "read_head": 12}]}
            assert samples == [10, 12, 12, 12]
        else:
            with pytest.raises(RelayError) as raised:
                handler._state()
            assert raised.value.code == "state_unstable"
            assert samples == [10, 11, 11, 12, 12, 13]

    @pytest.mark.parametrize(("cursor", "head", "reset_head"), [(90, 2, 2), (2, 90, 120)])
    def test_stream_hello_announces_an_initial_resume_gap(
        self, monkeypatch: pytest.MonkeyPatch, cursor: int, head: int, reset_head: int
    ) -> None:
        relay = Mock()
        pages = [{"last_seq": head, "stream_id": "fixture"}]
        if cursor <= head:
            pages.append({"last_seq": 104, "head": reset_head, "gap": True})
        event = {"kind": "message", "seq": reset_head + 1}
        pages.append({"last_seq": reset_head + 1, "gap": False, "events": [event]})
        relay.call.side_effect = pages
        handler = object.__new__(_Handler)
        handler.server = Mock(spec=UiServer)
        handler.server.cfg = UiConfig(lambda: relay, new_token(), bundled_static())
        handler.server.stopping = Mock(is_set=Mock(side_effect=[False, True]))
        send = Mock()
        monkeypatch.setattr(handler, "_event", send)

        handler._stream(cursor)

        expected_calls: list[tuple[str, dict[str, int]]] = [("watch", {})]
        if cursor <= head:
            expected_calls.append(("watch", {"since": cursor, "timeout_s": 0}))
        expected_calls.append(("watch", {"since": reset_head, "timeout_s": KEEPALIVE_S}))
        assert [call.args for call in relay.call.call_args_list] == expected_calls
        assert [call.args for call in send.call_args_list] == [
            (
                "hello",
                {
                    "last_seq": cursor,
                    "head": reset_head,
                    "stream_id": "fixture",
                    "reset_pending": True,
                },
                cursor,
            ),
            ("reset", {"last_seq": reset_head, "stream_id": "fixture"}, reset_head),
            ("message", event, reset_head + 1),
        ]

    def test_stream_replays_the_initial_page_and_still_resets_on_a_later_gap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        relay = Mock()
        event = {"kind": "message", "seq": 3}
        relay.call.side_effect = [
            {"last_seq": 4, "stream_id": "fixture"},
            {"last_seq": 3, "gap": False, "events": [event]},
            {"last_seq": 90, "head": 100, "gap": True},
        ]
        handler = object.__new__(_Handler)
        handler.server = Mock(spec=UiServer)
        handler.server.cfg = UiConfig(lambda: relay, new_token(), bundled_static())
        handler.server.stopping = Mock(is_set=Mock(side_effect=[False, False, True]))
        send = Mock()
        monkeypatch.setattr(handler, "_event", send)

        handler._stream(2)

        assert [call.args for call in send.call_args_list] == [
            (
                "hello",
                {"last_seq": 2, "head": 4, "stream_id": "fixture", "reset_pending": False},
                2,
            ),
            ("message", event, 3),
            ("reset", {"last_seq": 100, "stream_id": "fixture"}, 100),
        ]

    @pytest.mark.parametrize("later_batch_fails", [False, True])
    def test_agent_usage_is_batched_only_after_browser_sign_in(
        self, monkeypatch: pytest.MonkeyPatch, later_batch_fails: bool
    ) -> None:
        names = [f"mzr-worker-{number}" for number in range(65)]
        agent_cards = [{"name": name} for name in [*names, "legacy"]]
        telemetry = {"input_tokens": "0"}
        relay = Mock()
        relay.call.side_effect = lambda op, _: {
            "peers": {"agents": agent_cards},
            "watch": {"last_seq": 0},
        }.get(op, {})

        def observe(_action: str, args: dict[str, list[str]]) -> dict[str, object]:
            if later_batch_fails and args["worker_ids"] == names[64:]:
                raise RelayError("daemon_unavailable", "fixture telemetry timeout")
            return {"usage": {**dict.fromkeys(args["worker_ids"], telemetry), "foreign": telemetry}}

        managed = Mock(side_effect=observe)
        handler = object.__new__(_Handler)
        handler.server = Mock(spec=UiServer)
        handler.server.cfg = UiConfig(lambda: relay, new_token(), bundled_static(), managed)
        handler.server.cookie = "relay-test"
        handler.server.allowed_hosts = {"127.0.0.1"}
        handler.headers = http.client.HTTPMessage()
        handler.headers["Host"] = "127.0.0.1"
        handler.path = "/api/usage?" + "&".join(f"worker_id={name}" for name in names)
        handler.command = "GET"
        send = Mock()
        monkeypatch.setattr(handler, "_json", send)

        handler.do_GET()
        assert send.call_args.args[0] == HTTPStatus.UNAUTHORIZED
        managed.assert_not_called()
        relay.call.assert_not_called()

        handler.headers["Cookie"] = f"relay-test={handler.server.cfg.token}"
        usage_path = handler.path
        handler.path = "/api/state"
        handler.do_GET()
        status, core = send.call_args.args
        assert status == HTTPStatus.OK
        assert "usage" not in core
        assert relay.call.call_args_list[0].args == ("watch", {})
        managed.assert_not_called()

        handler.path = usage_path
        handler.do_GET()
        status, response = send.call_args.args
        assert status == HTTPStatus.OK
        assert response["usage"] == dict.fromkeys(
            names[:64] if later_batch_fails else names, telemetry
        )
        assert [call.args for call in managed.call_args_list] == [
            ("usage", {"worker_ids": names[:64]}),
            ("usage", {"worker_ids": names[64:]}),
        ]

    def test_state_lists_agents_held_messages_the_log_and_the_event_head(self, ui: Ui) -> None:
        held_id = ui.agent_send("carol", "alice")

        state = read_json(ui.get("/api/state"))

        held = state["held"]
        assert isinstance(held, dict)
        assert [m["id"] for m in held["messages"]] == [held_id]
        assert isinstance(state["head"], int)
        assert state["head"] > 0
        status = state["status"]
        assert isinstance(status, dict)
        assert "agents" in status

    def test_send_reaches_the_agent_as_the_user(self, ui: Ui) -> None:
        resp = ui.post("/api/send", {"to": "bob", "body": BODY})

        sent = read_json(resp)
        detail = ui.query("message", {"source": USER_NAME, "id": sent["id"]})
        assert resp.status == 200
        assert detail["envelope"]["body"] == BODY  # type: ignore[index]

    def test_approve_releases_a_held_message(self, ui: Ui) -> None:
        held_id = ui.agent_send("carol", "alice")

        resp = ui.post("/api/decide", {"source": "carol", "id": held_id, "decision": "approve"})

        assert (resp.status, read_json(resp)["status"]) == (200, "queued")

    def test_deciding_an_unknown_message_answers_404_with_the_relay_code(self, ui: Ui) -> None:
        resp = ui.post("/api/decide", {"source": "carol", "id": new_id(), "decision": "deny"})

        assert resp.status == 404
        assert read_json(resp)["error"]["code"] == "not_found"  # type: ignore[index]

    def test_the_message_route_shows_one_message_whole(self, ui: Ui) -> None:
        held_id = ui.agent_send("carol", "alice")

        detail = read_json(ui.get(f"/api/message?source=carol&id={held_id}"))

        assert detail["status"] == "held"
        assert detail["envelope"]["body"] == BODY  # type: ignore[index]

    def test_inbox_then_ack_clear_a_message_to_the_user(self, ui: Ui) -> None:
        msg_id = ui.agent_send("bob", USER_NAME)

        inbox = read_json(ui.post("/api/inbox", {}))
        ui.post("/api/ack", {"id": msg_id}).read()
        after = read_json(ui.post("/api/inbox", {}))

        messages = inbox["messages"]
        assert isinstance(messages, list)
        assert [m["id"] for m in messages] == [msg_id]
        assert after == {"messages": [], "awaiting_ack": []}

    def test_a_bad_log_limit_is_a_400(self, ui: Ui) -> None:
        assert ui.get("/api/log?limit=lots").status == 400


class TestEventStream:
    def test_the_stream_opens_at_the_head_then_carries_a_new_send(self, ui: Ui) -> None:
        stream = ui.get("/api/events")
        hello = read_event(stream)

        sent = read_json(ui.post("/api/send", {"to": "bob", "body": BODY}))
        event = read_event(stream)

        assert stream.getheader("Content-Type") == "text/event-stream; charset=utf-8"
        assert hello["event"] == "hello"
        data = json.loads(event["data"])
        assert (event["event"], data["source"], data["id"]) == ("message", USER_NAME, sent["id"])
        assert int(event["id"]) > int(hello["id"])
        assert BODY not in event["data"]
        stream.close()

    def test_last_event_id_replays_what_happened_since(self, ui: Ui) -> None:
        head = ui.query("watch", {})["last_seq"]
        first = ui.agent_send("alice", "bob")
        ui.agent_send("alice", "bob")

        stream = ui.get("/api/events", headers={"Last-Event-ID": str(head)})
        replayed = [read_event(stream) for _ in range(3)]

        messages = [json.loads(e["data"]) for e in replayed if e["event"] == "message"]
        assert messages[0]["id"] == first
        assert [int(e["id"]) for e in replayed] == sorted(int(e["id"]) for e in replayed)
        stream.close()

    def test_a_resumed_stream_says_hello_once_relayd_answers(self, ui: Ui) -> None:
        head = ui.query("watch", {})["last_seq"]

        stream = ui.get("/api/events", headers={"Last-Event-ID": str(head)})
        first = read_event(stream)

        # The page shows "live" on hello, so an open stream without relayd shows nothing.
        assert (first["event"], first["id"]) == ("hello", str(head))
        stream.close()

    def test_without_relayd_the_stream_sends_an_error_and_no_hello(
        self, relay_paths: Paths
    ) -> None:
        with serving_ui(relay_paths) as live:
            stream = live.get("/api/events", headers={"Last-Event-ID": "7"})
            first = read_event(stream)

        assert first["event"] == "relay-error"
        stream.close()


class TestMessageOp:
    def test_it_returns_the_body_to_the_cli(self, rig: ServiceRig) -> None:
        conn, token = rig.connect("alice")
        sent = rig.send(conn, token, "bob", BODY)

        detail = rig.call(rig.hello(client="cli"), "message", source="alice", id=sent["id"])

        assert (detail["status"], detail["envelope"]["body"]) == ("queued", BODY)

    def test_it_refuses_a_non_cli_connection(self, rig: ServiceRig) -> None:
        conn, token = rig.connect("alice")
        sent = rig.send(conn, token, "bob", BODY)

        with pytest.raises(RelayError) as caught:
            rig.call(rig.hello(client="mcp"), "message", source="alice", id=sent["id"])

        assert caught.value.code == "not_allowed"


class TestUiCommand:
    def test_an_agent_session_is_refused(self, agent_free_env: dict[str, str]) -> None:
        terminal = Terminal(isatty=lambda: True, ask=lambda _: "", env={"CLAUDECODE": "1"})

        assert main(["ui", "--no-open"], terminal=terminal) == 2

    def test_a_port_out_of_range_is_a_usage_error(self) -> None:
        with pytest.raises(SystemExit) as caught:
            main(["ui", "--port", "70000"])

        assert caught.value.code == 2

    def test_the_launch_page_is_owner_only_and_forwards_to_the_address(
        self, tmp_path: Path
    ) -> None:
        url = "http://127.0.0.1:5/"

        page = write_launch_page(tmp_path, url)

        assert os.stat(page).st_mode & 0o777 == 0o600
        assert f'content="0;url={url}"' in page.read_text()


class TestExtensionActions:
    def test_a_board_action_runs_as_the_user_and_answers_its_data(self, board_ui: Ui) -> None:
        created = ui_ok(
            board_ui.post("/api/ext/board/create_project", {"name": "web", "zone": "company-a"})
        )
        overview = ui_ok(board_ui.post("/api/ext/board/overview", {}))

        assert created["text"] == "created project web in zone company-a"
        projects = overview["projects"]
        assert isinstance(projects, list)
        assert [(p["name"], p["zone"]) for p in projects] == [("web", "company-a")]

    @pytest.mark.parametrize("ext", ["board", "notes"])
    def test_project_data_requires_local_operator_proof(self, board_ui: Ui, ext: str) -> None:
        (board_ui.paths.config_dir / "operator.key").unlink()
        action = "overview" if ext == "board" else "list"
        response = board_ui.post(f"/api/ext/{ext}/{action}", {})
        assert response.status == 403
        assert read_json(response)["error"]["code"] == "bad_token"  # type: ignore[index]

    def test_an_action_error_keeps_its_relay_code(self, board_ui: Ui) -> None:
        resp = board_ui.post("/api/ext/board/approve", {"id": "web-9"})

        assert resp.status == 404
        assert read_json(resp)["error"]["code"] == "not_found"  # type: ignore[index]

    @pytest.mark.parametrize("path", ["/api/ext/board", "/api/ext/board/overview/x"])
    def test_a_malformed_extension_path_has_no_route(self, ui: Ui, path: str) -> None:
        assert ui.post(path, {}).status == 404

    def test_extension_actions_need_our_origin(self, board_ui: Ui) -> None:
        resp = board_ui.post(
            "/api/ext/board/create_project", {"name": "web", "zone": "personal"}, {"Origin": None}
        )

        assert resp.status == 403


def ui_ok(resp: http.client.HTTPResponse) -> dict[str, object]:
    assert resp.status == 200, resp.read()
    return read_json(resp)
