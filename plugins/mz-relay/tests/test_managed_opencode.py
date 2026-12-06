"""Managed OpenCode V2 wire tests, with a separate fake lease process."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import MagicMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from mz_relay.identity import ManagedIdentity
from mz_relay.managed import opencode_driver
from mz_relay.managed.attempts import AttemptStatus
from mz_relay.managed.config import HarnessProfile, ProfileScope, load_managed_config
from mz_relay.managed.contracts import (
    AttemptRef,
    JobState,
    NativeSessionState,
    ProcessState,
    SkillMode,
)
from mz_relay.managed.driver import (
    DeliveryAcceptance,
    DeliveryRequest,
    DriverEvent,
    LaunchRequest,
    NativeSession,
    ProbeRequest,
    ProbeResult,
    ProbeState,
)
from mz_relay.managed.keeper import _Keeper
from mz_relay.managed.keeper_client import KeeperClient, KeeperPhase, KeeperStatus
from mz_relay.managed.opencode_driver import OpenCodeDriver, _NativeError
from mz_relay.managed.resources import ResolvedGuide, ResolvedResources, ResolvedSkill
from mz_relay.managed.supervisor import ManagedSupervisor, SupervisorDeps
from mz_relay.managed.team_data import CurrentAttempt
from mz_relay.managed.workspace import PreparedWorkspace
from mz_relay.paths import Paths, user_home
from mz_relay.presence import MANAGED_AUTH_FILE, ORCHESTRATOR_AUTH_FILE, AttemptAuth
from mz_relay.roster import Harness, Label, ToolMode
from relay_rig import FakeClock, ServiceRig
from test_managed_identity import PROOF, add_worker
from test_managed_identity import launch as register_attempt
from test_managed_identity import managed_rig as managed_rig
from test_managed_mcp import auth_file, service_wire

FAKE = r"""
import base64
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

if sys.argv[1:] == ["--version"]:
    print("opencode " + os.environ.get("FAKE_OC_VERSION", "v2.4.2"))
    raise SystemExit

assert sys.argv[1:] == ["serve", "--stdio", "--hostname", "127.0.0.1", "--port", "0"]
assert "MZ_RELAY_MANAGED_AUTH_FILE" not in os.environ
assert "MZ_RELAY_ORCHESTRATOR_AUTH_FILE" not in os.environ
assert "OPENCODE_SIMULATE" not in os.environ
assert os.environ["FAKE_ACCOUNT_KEY"] == "only-selected-account"
config = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
Path("config-received").write_text(json.dumps(config))
password = os.environ["OPENCODE_PASSWORD"]
authorization = "Basic " + base64.b64encode(("opencode:" + password).encode()).decode()
session = {}
messages = []
connected = False
first_catalog = True

class Handler(BaseHTTPRequestHandler):
    def handle_request(self):
        global connected, session, first_catalog
        assert self.headers["Authorization"] == authorization
        url = urlsplit(self.path)
        path = url.path
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length)) if length else {}
        with Path("wire").open("a") as log:
            log.write(json.dumps([self.command, path, body]) + "\n")
        code = 200
        data = None
        if path == "/api/session" and self.command == "POST":
            session = {**body, "id": "ses_worker"}
            data = session
        elif path == "/api/session/ses_worker":
            data = session
        elif path == "/api/mcp":
            connected = True
            data = [] if first_catalog else [
                {"name": "mz_relay", "status": {"status": "connected"}}
            ]
            first_catalog = False
        elif path.endswith("/disconnect"):
            connected = False
        elif path.endswith("/connect"):
            connected = True
        elif path == "/api/skill":
            data = [{"id": p.parent.name, "path": str(p)} for root in config["skills"]
                    for p in Path(root).glob("*/SKILL.md")]
        elif path.endswith("/wait"):
            if Path("null-wait").exists():
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"data":null}')
                return
            if Path("slow-response").exists():
                self.send_response(200)
                self.end_headers()
                try:
                    for _ in range(40):
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(0.04)
                except OSError:
                    return
                return
            time.sleep(0.15)
        elif path.endswith("/inbox"):
            inbox = Path("native-inbox")
            data = json.loads(inbox.read_text()) if inbox.exists() else []
        elif path.endswith("/message"):
            history = Path("native-history")
            if "type=assistant" not in url.query and history.exists():
                data = json.loads(history.read_text())
            else:
                data = list(reversed(messages))
        elif path.endswith("/prompt"):
            assert isinstance(body["text"], str) and "parts" not in body
            code = {"invalid": 400, "ambiguous": 503}.get(body["text"], 200)
            data = {"id": body["id"], "sessionID": "ses_worker", "type": "user"}
            reject_once = Path("reject-initial")
            if reject_once.exists() and body["text"] == reject_once.read_text():
                reject_once.unlink()
                code = 400
            if body["text"] == "wrong session":
                data["sessionID"] = "ses_wrong"
            if "mz_relay_peers" in body["text"]:
                assert connected
                status = "error" if Path("fail-probe").exists() else "completed"
                messages.append({"id": "response-" + body["id"], "type": "assistant", "content": [
                    {"type": "tool", "name": "mz_relay_peers", "state": {
                        "status": status, "input": {"key": "discard-me"}, "content": ["discard-me"]
                    }},
                    {"type": "tool", "name": "FAKE-PROVIDER-TOKEN", "state": {"status": "error"}},
                ]})
        else:
            code = 404
        self.send_response(204 if code == 200 and data is None else code)
        self.end_headers()
        if data is not None:
            envelope = {"data": data}
            if path.endswith("/message"):
                query = parse_qs(url.query)
                offset = int(query.get("cursor", [0])[0])
                limit = int(query.get("limit", [len(data) or 1])[0])
                end = offset + limit
                envelope["data"] = data[offset:end]
                envelope["cursor"] = {"next": str(end)} if end < len(data) else {}
            self.wfile.write(json.dumps(envelope).encode())

    do_GET = do_POST = handle_request

with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
    print(json.dumps({"url": "http://127.0.0.1:" + str(server.server_port)}), flush=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    sys.stdin.read()
"""


@pytest.fixture
def launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LaunchRequest:
    executable = tmp_path / "opencode"
    executable.write_text(f"#!{sys.executable}\n{FAKE}")
    executable.chmod(0o700)
    monkeypatch.setenv("FAKE_ACCOUNT_KEY", "only-selected-account")
    monkeypatch.setenv(ORCHESTRATOR_AUTH_FILE, "/operator/auth")
    monkeypatch.setenv("OPENCODE_SIMULATE", "1")
    config_root = tmp_path / "isolated-relay"
    monkeypatch.setenv("MZ_RELAY_HOME", str(config_root))
    return LaunchRequest(
        attempt=AttemptRef.fresh("mzr-opencode"),
        profile=HarnessProfile(
            "fixture",
            Harness.OPENCODE,
            executable,
            "env",
            "openrouter/vendor/model#fast",
            Label.LOCAL,
            frozenset({"FAKE_ACCOUNT_KEY", "FAKE_OC_VERSION"}),
            ToolMode.READ_ONLY,
            ProfileScope.READ_ONLY,
            zone="personal",
        ),
        workspace=PreparedWorkspace(tmp_path, tmp_path / ".git", "a" * 40, None),
        resources=ResolvedResources(
            guides=(ResolvedGuide("guide", tmp_path / "guide", "Only the scoped guide."),),
            skills=(
                ResolvedSkill(
                    "scope", tmp_path / "source-skill", "# Scoped skill", SkillMode.PRELOAD, True
                ),
            ),
        ),
        auth_file=tmp_path / "attempt.auth",
    )


@pytest.fixture
def native(launch: LaunchRequest) -> Iterator[tuple[OpenCodeDriver, NativeSession]]:
    driver = OpenCodeDriver()
    session = driver.start(launch)
    try:
        yield driver, session
    finally:
        driver.stop(session)


def wire(launch: LaunchRequest) -> list[list[object]]:
    path = launch.workspace.path / "wire"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


class IdleWire:
    def __init__(self, session: str, workspace: Path) -> None:
        self.session = session
        self.workspace = workspace
        self.prompts: list[str] = []
        self.history: list[dict[str, object]] = []
        self.inbox: list[str] = []
        self.receipt = "exact"
        self.waiting = False
        self.foreign = False
        self.history_queries: list[dict[str, list[str]]] = []
        self.cursor_override: object = None

    def __call__(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        deadline: float | None = None,
        require_no_content: bool = False,
        include_cursor: bool = False,
    ) -> object:
        assert self.session in path
        if path.endswith("/prompt"):
            assert method == "POST"
            assert body is not None
            prompt = body["id"]
            assert isinstance(prompt, str)
            self.prompts.append(prompt)
            if self.receipt == "lost":
                raise TimeoutError
            if self.receipt == "rejected":
                raise _NativeError(400)
            if self.receipt == "malformed":
                return None
            session = self.session if self.receipt == "exact" else "ses_foreign"
            return {"type": "user", "id": prompt, "sessionID": session}
        if path.endswith("/wait"):
            assert method == "POST"
            assert deadline is not None
            if self.waiting:
                raise TimeoutError
            return None
        if path.endswith("/inbox"):
            return self.inbox
        if "/message?" in path:
            if "type=assistant" in path:
                return []
            assert include_cursor
            query = parse_qs(urlsplit(path).query)
            self.history_queries.append(query)
            offset = int(query.get("cursor", ["0"])[0])
            limit = int(query["limit"][0])
            next_cursor = str(offset + limit) if offset + limit < len(self.history) else None
            return {
                "data": self.history[offset : offset + limit],
                "cursor": {
                    "next": self.cursor_override
                    if self.cursor_override is not None
                    else next_cursor
                },
            }
        return {
            "id": "ses_foreign" if self.foreign else self.session,
            "location": {"directory": str(self.workspace)},
        }

    def settle(self, *prompts: str) -> None:
        turns: list[dict[str, object]] = []
        for index, prompt in reversed(list(enumerate(prompts, start=1))):
            turns.extend(
                [
                    {
                        "type": "assistant",
                        "id": f"response-{index}",
                        "finish": "stop",
                        "time": {"completed": 10 * index + 1},
                    },
                    {"type": "user", "id": prompt, "time": {"created": 10 * index}},
                ]
            )
        self.history = [
            {
                "type": "idle",
                "id": "idle-1",
                "outcome": "succeeded",
                "time": {"created": 10 * len(prompts) + 2},
            },
            *turns,
        ]


@pytest.fixture
def idle_opencode(
    launch: LaunchRequest, monkeypatch: pytest.MonkeyPatch
) -> tuple[OpenCodeDriver, _Keeper, IdleWire, FakeClock, Mock]:
    driver = OpenCodeDriver()
    session = NativeSession("ses_idle")
    process = Mock(poll=Mock(return_value=None))
    driver._session, driver._process, driver._workspace = session, process, launch.workspace.path
    native = IdleWire(session.reference, launch.workspace.path)
    monkeypatch.setattr(driver, "_api", native)
    close = Mock()
    monkeypatch.setattr(driver, "_close", close)
    clock = FakeClock()
    keeper = _Keeper(
        launch.workspace.path,
        KeeperStatus(
            launch.attempt,
            KeeperPhase.RUNNING,
            native=session,
            probe=ProbeState.SUCCEEDED,
            capabilities=driver.validate(launch.profile),
        ),
        launch,
        AttemptAuth(launch.attempt, PROOF),
        now=clock.now,
    )
    return driver, keeper, native, clock, close


def test_opencode_queued_and_running_followup_requires_terminal_history(
    idle_opencode: tuple[OpenCodeDriver, _Keeper, IdleWire, FakeClock, Mock],
) -> None:
    driver, keeper, native, clock, close = idle_opencode
    session = keeper.status.native
    assert session is not None
    delivery = DeliveryRequest(session, "alice", "message-1", "follow up")
    assert driver.deliver(delivery) is DeliveryAcceptance.ACCEPTED
    first = native.prompts[-1]
    native.settle(first)
    keeper.inspect(driver)
    clock.advance(299)
    assert driver.deliver(delivery) is DeliveryAcceptance.ACCEPTED
    followup = native.prompts[-1]
    native.inbox = [followup]
    clock.advance(300)
    assert keeper.inspect(driver).idle_generation is None
    native.inbox = []
    assert keeper.inspect(driver).idle_generation is None  # /wait alone misses absent history.
    native.settle(first, followup)
    terminal = native.history.pop(0)
    native.history.pop(0)
    assert keeper.inspect(driver).idle_generation is None
    native.settle(first, followup)
    native.history[0] = {**terminal, "outcome": {"type": "succeeded"}}
    assert keeper.inspect(driver).idle_generation is None
    native.history[0] = terminal
    assistant = native.history[1]
    native.history[1] = {**assistant, "time": {"completed": True}}
    assert keeper.inspect(driver).idle_generation is None
    native.history[1] = assistant
    native.waiting = True
    assert keeper.inspect(driver).idle_generation is None
    native.waiting = False
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(299)
    assert keeper.inspect(driver).idle_generation is None
    clock.advance(1)
    generation = keeper.inspect(driver).idle_generation
    assert generation is not None
    keeper.release(driver, generation)
    assert keeper.status.phase is KeeperPhase.RELEASED
    close.assert_called_once()


@pytest.mark.parametrize("receipt", ["lost", "foreign", "malformed"])
def test_opencode_retains_unconfirmed_prompt_until_exact_history_accounts_for_it(
    idle_opencode: tuple[OpenCodeDriver, _Keeper, IdleWire, FakeClock, Mock], receipt: str
) -> None:
    driver, keeper, native, _, _ = idle_opencode
    session = keeper.status.native
    assert session is not None
    delivery = DeliveryRequest(session, "alice", "message-1", "follow up")
    native.receipt = receipt
    assert driver.deliver(delivery) is DeliveryAcceptance.UNKNOWN
    unconfirmed = native.prompts[-1]
    native.receipt = "exact"
    assert driver.deliver(delivery) is DeliveryAcceptance.ACCEPTED
    latest = native.prompts[-1]
    native.settle(latest)
    assert driver.inspect(session).activity is None
    native.settle(unconfirmed, latest)
    native.foreign = True
    assert driver.inspect(session).activity is None
    native.foreign = False
    idle = driver.inspect(session).activity
    assert idle is not None
    assert not idle.busy

    native.receipt = "rejected"
    assert driver.deliver(delivery) is DeliveryAcceptance.REJECTED
    current = driver.inspect(session).activity
    assert current is not None
    assert not current.busy
    assert current.generation > idle.generation


@pytest.mark.parametrize("receipt", ["exact", "lost", "malformed"])
def test_opencode_defers_inputs_at_capacity_until_exact_history_frees_space(
    idle_opencode: tuple[OpenCodeDriver, _Keeper, IdleWire, FakeClock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    receipt: str,
) -> None:
    driver, keeper, native, clock, close = idle_opencode
    monkeypatch.setattr(opencode_driver, "_MAX_PENDING_PROMPTS", 2)
    session = keeper.status.native
    assert session is not None
    delivery = DeliveryRequest(session, "alice", "message-1", "follow up")
    native.receipt = receipt
    expected = DeliveryAcceptance.ACCEPTED if receipt == "exact" else DeliveryAcceptance.UNKNOWN
    for _ in range(2):
        assert driver.deliver(delivery) is expected
    pending = tuple(native.prompts)
    native.receipt = "exact"
    assert driver.deliver(delivery) is DeliveryAcceptance.REJECTED
    assert tuple(native.prompts) == pending
    native.settle(pending[-1])
    clock.advance(600)
    assert keeper.inspect(driver).idle_generation is None
    close.assert_not_called()
    native.settle(*pending)
    assert driver.inspect(session).activity is not None
    assert driver.deliver(delivery) is DeliveryAcceptance.ACCEPTED


@pytest.mark.parametrize("case", ["later", "full", "unresolved", "mcp_failure"])
def test_opencode_reconnect_at_full_prompt_ledger(
    idle_opencode: tuple[OpenCodeDriver, _Keeper, IdleWire, FakeClock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    driver, keeper, native, clock, _ = idle_opencode
    session = keeper.status.native
    assert session is not None
    capacity = opencode_driver._MAX_PENDING_PROMPTS
    delivery = DeliveryRequest(session, "alice", "message-1", "follow up")
    for _ in range(capacity):
        assert driver.deliver(delivery) is DeliveryAcceptance.ACCEPTED
    pending = tuple(native.prompts)
    initially_settled = case in {"full", "mcp_failure"}
    native.settle(*(pending if initially_settled else pending[1:]))
    reconnect_calls: list[str] = []

    def api(
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        deadline: float | None = None,
        require_no_content: bool = False,
        include_cursor: bool = False,
    ) -> object:
        if path.startswith("/api/experimental/mcp/"):
            assert method == "POST"
            reconnect_calls.append(path.rsplit("/", 1)[-1])
            return None
        if path == "/api/mcp":
            status = "failed" if case == "mcp_failure" else "connected"
            return [{"name": "mz_relay", "status": {"status": status}}]
        return native(
            method,
            path,
            body=body,
            deadline=deadline,
            require_no_content=require_no_content,
            include_cursor=include_cursor,
        )

    monkeypatch.setattr(driver, "_api", api)
    event = DriverEvent("tool.completed", opencode_driver._PEERS)
    monkeypatch.setattr(driver, "_tools", Mock(side_effect=[[], [("bootstrap-tool", event)]]))

    epoch = Mock(return_value="old-epoch")
    client = Mock(spec=KeeperClient)
    client.probe.side_effect = lambda: keeper.schedule_probe(driver, session, refresh=True)
    supervisor = ManagedSupervisor(
        Mock(),
        Mock(),
        SupervisorDeps(
            config=Mock(),
            worktree_root=keeper.request.workspace.path,
            keeper=Mock(return_value=client),
            set_credential=Mock(),
            mcp_epoch=epoch,
            authorize_restart=Mock(),
            notify=Mock(),
            monotonic=clock.now,
        ),
    )
    row = AttemptStatus(
        attempt=CurrentAttempt(
            keeper.request.attempt,
            0,
            ProcessState.RUNNING,
            NativeSessionState.BOUND,
            session.reference,
            str(keeper.request.workspace.path),
        ),
        job_id=None,
        job=JobState.RUNNING,
        reason=None,
        stage=None,
        owner=None,
        deadline=None,
        keeper_pid=None,
        probe=ProbeState.SUCCEEDED,
        ready_epoch=None,
    )

    def finish_probe(row: AttemptStatus) -> AttemptStatus:
        assert row.probe is ProbeState.PENDING
        assert keeper.probe is not None
        keeper.probe.result.result(timeout=2)
        keeper.settle_probe()
        return supervisor._readiness(client, row, keeper.status)

    row = finish_probe(supervisor._readiness(client, row, keeper.status))
    if case == "mcp_failure":
        assert row.job is JobState.FAILED
        assert row.reason == "probe_failed"
        assert native.prompts == list(pending)
        clock.advance(30)
        assert supervisor._readiness(client, row, keeper.status) == row
        client.probe.assert_called_once()
        return
    if not initially_settled:
        for attempt in (1, 2):
            assert row.job is JobState.RUNNING
            assert row.reason is None
            assert row.probe is ProbeState.DEFERRED
            assert reconnect_calls == []
            assert native.prompts == list(pending)
            clock.advance(0.5)
            row = supervisor._readiness(client, row, keeper.status)
            assert client.probe.call_count == attempt
            if attempt == 2:
                if case == "unresolved":
                    clock.advance(28.5)
                    row = supervisor._readiness(client, row, keeper.status)
                    assert row.job is JobState.FAILED
                    assert row.reason == "probe_timed_out"
                    assert supervisor._readiness(client, row, keeper.status) == row
                    assert client.probe.call_count == 2
                    return
                native.settle(*pending)
            clock.advance(0.5)
            row = finish_probe(supervisor._readiness(client, row, keeper.status))

    assert epoch.return_value == "old-epoch"
    assert row.probe is ProbeState.SUCCEEDED
    assert row.job is JobState.RUNNING
    assert row.ready_epoch is None
    assert reconnect_calls == ["disconnect", "connect"]
    assert len(native.history_queries) > 1
    assert native.prompts[:capacity] == list(pending)
    assert len(native.prompts) == capacity + 1

    epoch.return_value = "fresh-epoch"
    row = supervisor._readiness(client, row, keeper.status)
    assert row.job is JobState.SUCCEEDED
    assert row.ready_epoch == "fresh-epoch"
    assert supervisor._readiness(client, row, keeper.status) == row
    assert client.probe.call_count == (1 if initially_settled else 3)


def test_opencode_accounts_for_a_settled_burst_across_history_pages(
    idle_opencode: tuple[OpenCodeDriver, _Keeper, IdleWire, FakeClock, Mock],
) -> None:
    driver, keeper, native, clock, _ = idle_opencode
    session = keeper.status.native
    assert session is not None
    delivery = DeliveryRequest(session, "alice", "message-1", "follow up")
    for _ in range(64):
        assert driver.deliver(delivery) is DeliveryAcceptance.ACCEPTED
    native.settle(*native.prompts)
    assert len(native.history) == 129
    assert keeper.inspect(driver).idle_generation is None
    assert native.history_queries == [
        {"limit": ["128"], "order": ["desc"]},
        {"limit": ["128"], "cursor": ["128"]},
    ]
    clock.advance(300)
    assert keeper.inspect(driver).idle_generation is not None


@pytest.mark.parametrize("cursor", [True, "2"])
def test_opencode_malformed_or_repeated_history_cursor_cannot_prove_idle(
    idle_opencode: tuple[OpenCodeDriver, _Keeper, IdleWire, FakeClock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    cursor: object,
) -> None:
    driver, keeper, native, _, _ = idle_opencode
    monkeypatch.setattr(opencode_driver, "_IDLE_HISTORY_LIMIT", 2)
    session = keeper.status.native
    assert session is not None
    delivery = DeliveryRequest(session, "alice", "message-1", "follow up")
    assert driver.deliver(delivery) is DeliveryAcceptance.ACCEPTED
    native.receipt = "malformed"
    assert driver.deliver(delivery) is DeliveryAcceptance.UNKNOWN
    native.settle(*native.prompts)
    native.cursor_override = cursor
    assert driver.inspect(session).activity is None
    assert len(native.history_queries) == (1 if cursor is True else 2)
    native.cursor_override = None
    assert driver.inspect(session).activity is not None


@pytest.mark.parametrize("status", [200, 204])
def test_opencode_idle_wait_requires_http_no_content(
    idle_opencode: tuple[OpenCodeDriver, _Keeper, IdleWire, FakeClock, Mock],
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    driver, keeper, native, _, _ = idle_opencode
    session = keeper.status.native
    assert session is not None
    assert driver.deliver(DeliveryRequest(session, "alice", "message-1", "task")) is (
        DeliveryAcceptance.ACCEPTED
    )
    native.settle(native.prompts[-1])
    response = MagicMock(status=status)
    response.__enter__.return_value = response
    response.read.return_value = b'{"data":null}'
    connection = Mock(getresponse=Mock(return_value=response))
    monkeypatch.setattr(opencode_driver, "HTTPConnection", Mock(return_value=connection))

    def api(
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        deadline: float | None = None,
        require_no_content: bool = False,
        include_cursor: bool = False,
    ) -> object:
        if path.endswith("/wait"):
            return OpenCodeDriver._api(
                driver,
                method,
                path,
                body=body,
                deadline=deadline,
                require_no_content=require_no_content,
            )
        return native(method, path, body=body, deadline=deadline, include_cursor=include_cursor)

    monkeypatch.setattr(driver, "_api", api)
    assert (driver.inspect(session).activity is not None) is (status == 204)


def test_opencode_release_rechecks_generation_after_an_accepted_followup(
    idle_opencode: tuple[OpenCodeDriver, _Keeper, IdleWire, FakeClock, Mock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver, keeper, native, clock, close = idle_opencode
    session = keeper.status.native
    assert session is not None
    delivery = DeliveryRequest(session, "alice", "message-1", "follow up")
    assert driver.deliver(delivery) is DeliveryAcceptance.ACCEPTED
    native.settle(native.prompts[-1])
    keeper.inspect(driver)
    clock.advance(300)
    generation = keeper.inspect(driver).idle_generation
    assert generation is not None
    inspect = keeper.inspect

    def inspect_with_arrival(driver: OpenCodeDriver) -> KeeperStatus:
        state = inspect(driver)
        assert driver.deliver(delivery) is DeliveryAcceptance.ACCEPTED
        native.settle(*native.prompts)
        return state

    monkeypatch.setattr(keeper, "inspect", inspect_with_arrival)
    keeper.release(driver, generation)
    assert keeper.status.phase is KeeperPhase.RUNNING
    assert keeper.status.idle_generation is None
    close.assert_not_called()


def test_opencode_release_holds_the_input_lock_through_close(
    idle_opencode: tuple[OpenCodeDriver, _Keeper, IdleWire, FakeClock, Mock],
) -> None:
    driver, keeper, native, clock, close = idle_opencode
    session = keeper.status.native
    assert session is not None
    delivery = DeliveryRequest(session, "alice", "message-1", "follow up")
    assert driver.deliver(delivery) is DeliveryAcceptance.ACCEPTED
    native.settle(native.prompts[-1])
    keeper.inspect(driver)
    clock.advance(300)
    generation = keeper.inspect(driver).idle_generation
    assert generation is not None

    def competing_delivery(_process: object) -> None:
        assert driver.deliver(delivery) is DeliveryAcceptance.REJECTED

    close.side_effect = competing_delivery
    keeper.release(driver, generation)
    assert keeper.status.phase is KeeperPhase.RELEASED
    assert len(native.prompts) == 1


def test_opencode_explicit_stop_works_while_input_is_busy(
    idle_opencode: tuple[OpenCodeDriver, _Keeper, IdleWire, FakeClock, Mock],
) -> None:
    driver, keeper, _, _, close = idle_opencode
    with driver._transition:
        keeper.dispatch(
            driver, {"operation": "stop", "proof": PROOF, "attempt": asdict(keeper.auth.attempt)}
        )
    assert keeper.status.phase is KeeperPhase.STOPPED
    close.assert_called_once()


def test_opencode_reads_idle_witness_over_the_native_lease(
    launch: LaunchRequest, native: tuple[OpenCodeDriver, NativeSession]
) -> None:
    driver, session = native
    assert driver.deliver(DeliveryRequest(session, "alice", "message-1", "task")) is (
        DeliveryAcceptance.ACCEPTED
    )
    body = next(body for _, path, body in wire(launch) if str(path).endswith("/prompt"))
    assert isinstance(body, dict)
    prompt = body["id"]
    assert isinstance(prompt, str)
    evidence = IdleWire(session.reference, launch.workspace.path)
    evidence.settle(prompt)
    (launch.workspace.path / "native-history").write_text(json.dumps(evidence.history))
    activity = driver.inspect(session).activity
    assert activity is not None
    assert not activity.busy
    null_wait = launch.workspace.path / "null-wait"
    null_wait.touch()
    assert driver.inspect(session).activity is None
    null_wait.unlink()
    (launch.workspace.path / "native-inbox").write_text(json.dumps([prompt]))
    activity = driver.inspect(session).activity
    assert activity is not None
    assert activity.busy


def test_v2_scope_and_delivery(
    launch: LaunchRequest, native: tuple[OpenCodeDriver, NativeSession]
) -> None:
    driver, session = native
    config = json.loads((launch.workspace.path / "config-received").read_text())
    mcp = config["mcp"]["servers"]["mz_relay"]
    assert mcp["protocol"] == "legacy"  # The stdio MCP dialect is independent of the V2 API.
    assert mcp["command"][-3:] == ["mcp", "--harness", "opencode"]
    assert mcp["cwd"] == str(launch.workspace.path)
    assert mcp["environment"][MANAGED_AUTH_FILE] == str(launch.auth_file)
    assert mcp["environment"]["MZ_RELAY_HOME"] == str(launch.workspace.path / "isolated-relay")
    assert ORCHESTRATOR_AUTH_FILE not in mcp["environment"]
    create = next(
        body for method, path, body in wire(launch) if (method, path) == ("POST", "/api/session")
    )
    assert isinstance(create, dict)
    assert create["model"] == {"providerID": "openrouter", "id": "vendor/model", "variant": "fast"}
    assert create["location"] == {"directory": str(launch.workspace.path)}
    assert {"action": "*", "resource": "*", "effect": "deny"} in create["permissions"]
    assert (Path(config["skills"][0]) / "scope" / "SKILL.md").read_text() == "# Scoped skill"
    assert Path(config["instructions"][0]).read_text() == "Only the scoped guide."
    assert driver.attach(session)
    assert not driver.attach(NativeSession("ses_other", session.pid))
    request = DeliveryRequest(session, "boss", launch.attempt.attempt_id, "peer message")
    assert driver.deliver(request) is DeliveryAcceptance.ACCEPTED
    assert driver.deliver(replace(request, body="invalid")) is DeliveryAcceptance.REJECTED
    for body in ("ambiguous", "wrong session"):
        assert driver.deliver(replace(request, body=body)) is DeliveryAcceptance.UNKNOWN
    posted = [body for _, path, body in wire(launch) if str(path).endswith("/prompt")]
    assert posted
    for call_body in posted:
        assert isinstance(call_body, dict)
        assert call_body.get("skills") == [{"id": "scope"}]
    assert all("ack" not in str(path) for _, path, _ in wire(launch))


@pytest.mark.parametrize("initial", ["", "Summarize this fixture."])
def test_empty_start_and_refresh_use_same_session(launch: LaunchRequest, initial: str) -> None:
    driver = OpenCodeDriver()
    session = driver.start(replace(launch, initial_prompt=initial))
    try:
        check_start_and_refresh(launch, driver, session, initial)
    finally:
        driver.stop(session)


def check_start_and_refresh(
    launch: LaunchRequest, driver: OpenCodeDriver, session: NativeSession, initial: str
) -> None:
    assert driver.probe(ProbeRequest(session, time.monotonic() + 4, False)) is True
    assert driver.probe(ProbeRequest(session, time.monotonic() + 4, True)) is True
    calls = wire(launch)
    prompts = [body for _, path, body in calls if path == "/api/session/ses_worker/prompt"]
    assert len(prompts) == 2 + bool(initial)
    assert all(isinstance(body, dict) for body in prompts)
    if initial:
        assert any(
            isinstance(body, dict)
            and body["text"] == initial
            and body.get("skills") == [{"id": "scope"}]
            for body in prompts
        )
    boot = prompts[0]
    assert isinstance(boot, dict)
    assert boot["skills"] == [{"id": "scope"}]
    assert calls.count(["POST", "/api/experimental/mcp/mz_relay/disconnect", {}]) == 1
    assert calls.count(["POST", "/api/experimental/mcp/mz_relay/connect", {}]) == 1
    assert DriverEvent("tool.completed", "mz_relay_peers") in driver.inspect(session).events
    assert "FAKE-PROVIDER-TOKEN" not in repr(driver.inspect(session))
    (launch.workspace.path / "fail-probe").touch()
    assert driver.probe(ProbeRequest(session, time.monotonic() + 4, True)) is False


def test_probe_deadline_and_concurrent_delivery(
    launch: LaunchRequest, native: tuple[OpenCodeDriver, NativeSession]
) -> None:
    driver, session = native
    with pytest.raises(TimeoutError):
        driver.probe(ProbeRequest(session, time.monotonic() - 1, False))
    with pytest.raises(TimeoutError):
        driver.probe(ProbeRequest(session, time.monotonic() + 0.04, False))
    previous_waits = sum(str(path).endswith("/wait") for _, path, _ in wire(launch))
    result: list[ProbeResult] = []
    thread = threading.Thread(
        target=lambda: result.append(
            driver.probe(ProbeRequest(session, time.monotonic() + 4, True))
        )
    )
    thread.start()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        waits = sum(str(path).endswith("/wait") for _, path, _ in wire(launch))
        if waits > previous_waits:
            break
        time.sleep(0.005)
    try:
        assert driver.attach(session)
        message = DeliveryRequest(session, "boss", launch.attempt.attempt_id, "concurrent")
        assert driver.deliver(message) is DeliveryAcceptance.REJECTED
    finally:
        thread.join(timeout=5)
    assert result == [True]


def test_probe_bounds_time_even_if_response_stays_active(
    launch: LaunchRequest, native: tuple[OpenCodeDriver, NativeSession]
) -> None:
    driver, session = native
    (launch.workspace.path / "slow-response").touch()
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        driver.probe(ProbeRequest(session, started + 0.2, False))
    assert time.monotonic() - started < 0.9


def test_explicit_initial_rejection_does_not_discard_prompt(launch: LaunchRequest) -> None:
    prompt = "Summarize the workspace."
    (launch.workspace.path / "reject-initial").write_text(prompt)
    driver = OpenCodeDriver()
    session = driver.start(replace(launch, initial_prompt=prompt))
    try:
        assert driver.probe(ProbeRequest(session, time.monotonic() + 4, False)) is False
        assert driver.probe(ProbeRequest(session, time.monotonic() + 4, True)) is True
        submitted = [
            body.get("text")
            for _, path, body in wire(launch)
            if str(path).endswith("/prompt") and isinstance(body, dict)
        ]
        assert submitted.count(prompt) == 2
    finally:
        driver.stop(session)


def test_v1_and_implicit_model_are_rejected(
    launch: LaunchRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    driver = OpenCodeDriver()
    with pytest.raises(ValueError, match="environment"):
        driver.validate(replace(launch.profile, account="named-oauth"))
    with pytest.raises(ValueError, match="provider/model"):
        driver.validate(replace(launch.profile, model="implicit"))
    monkeypatch.setenv("FAKE_OC_VERSION", "v1.19.5")
    with pytest.raises(ValueError, match=r"2\.4\.2"):
        driver.validate(launch.profile)


@pytest.mark.live_opencode
def test_live_managed_opencode_exact_profile(
    managed_rig: tuple[ServiceRig, ManagedIdentity], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opt in with MZ_U11_PROFILE, MZ_U11_ACCOUNT and MZ_U11_MODEL from managed.toml."""
    profile_id, account, model = (
        os.environ.get(name) for name in ("MZ_U11_PROFILE", "MZ_U11_ACCOUNT", "MZ_U11_MODEL")
    )
    if not profile_id or not account or not model:
        pytest.skip("set MZ_U11_PROFILE, MZ_U11_ACCOUNT and MZ_U11_MODEL to authorize live use")
    config = load_managed_config(Paths.from_env(os.environ, uid=os.getuid(), pw_home=user_home()))
    assert config is not None, "missing managed profile configuration"
    assert profile_id in config.profiles, "unknown approved profile"
    profile = config.profiles[profile_id]
    assert (account, model) == (profile.account, profile.model), "approved profile facts changed"
    assert account == "env", "the live probe requires the scoped environment profile"
    assert any(profile.executable.is_relative_to(root) for root in config.executable_roots), (
        "profile executable is outside trusted roots"
    )
    rig, identity = managed_rig
    monkeypatch.setenv("MZ_RELAY_HOME", str(rig.home))
    worker = add_worker(identity, "opencode-probe")
    attempt = register_attempt(identity, worker, rig.home)
    proof = auth_file(rig.home / "worker.auth", worker, attempt.attempt_id, PROOF)
    request = LaunchRequest(
        attempt,
        profile,
        PreparedWorkspace(rig.home, rig.home / ".git", "a" * 40, None),
        ResolvedResources(
            skills=(
                ResolvedSkill(
                    "probe",
                    rig.home / "fixture.md",
                    "---\nname: probe\ndescription: Scoped probe skill\n---\n"
                    "For the probe, call the requested peers tool and finish.\n",
                    SkillMode.PRELOAD,
                    True,
                ),
            ),
        ),
        auth_file=proof,
        probe_timeout_s=90,
    )
    driver = OpenCodeDriver()
    with service_wire(rig):
        session = driver.start(request)
        try:
            assert driver.attach(session)
            for refresh in (False, True):
                assert driver.probe(ProbeRequest(session, time.monotonic() + 90, refresh)) is True
                assert worker in rig.store.ready_names({worker: attempt.attempt_id})
            assert DriverEvent("tool.completed", "mz_relay_peers") in driver.inspect(session).events
            print(
                f"OpenCode profile={profile_id} account={account} model={model} "
                f"session={session.reference}"
            )
        finally:
            driver.stop(session)
