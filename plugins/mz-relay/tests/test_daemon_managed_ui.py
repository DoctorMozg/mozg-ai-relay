"""Daemon UI through the public CLI, loopback HTTP and the local relay socket."""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest
from mz_relay import relayd
from mz_relay.client import RelayClient
from mz_relay.envelope import Envelope, Kind, Status
from mz_relay.errors import DaemonUnavailable, RelayError
from mz_relay.ids import new_id
from mz_relay.managed.archive_data import ARCHIVE_LIMIT
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.driver import wire_items, wire_object
from mz_relay.managed.records import ManagedRecords
from mz_relay.protocol import MAX_LINE_BYTES
from mz_relay.roster import USER_NAME, Harness, Label
from mz_relay.store import RouteZones, StatusChange, Store
from mz_relay.ui_server import MAX_BODY_BYTES
from relay_rig import BIN, PROC_WAIT_S, envelope, reap, running_daemon, wait_until
from test_managed_archive import destination as destination
from test_managed_archive import isolated_fixture_git as isolated_fixture_git
from test_managed_archive import sql_rows
from test_managed_control import OPERATOR, ManagedFiles, call, catalog, human, rows, worker_specs
from test_managed_control import managed_files as managed_files
from test_managed_daemon import OfflineRuntime
from test_relayd_lifecycle import Home, lock_is_free, run_cli

MANAGED = "/api/managed"
CREATE = {
    "slug": "team",
    "title": "UI fixture",
    "repo_alias": "local",
    "zone": "personal",
    "operation_id": "op-create",
}
NOTE = {"project": "team", "title": "Decision", "body": "Keep the relay local"}
URL_PATTERN = re.compile(r"http://127\.0\.0\.1:[0-9]+/")
FORGED_OPERATOR_PROOF = "browser-proof"


@dataclass
class Browser:
    port: int
    cookie: str = ""

    @contextmanager
    def request(
        self,
        path: str,
        payload: Mapping[str, object] | None = None,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> Iterator[http.client.HTTPResponse]:
        with self.exchange(path, payload, headers) as (response, _):
            yield response

    @contextmanager
    def events(self, *, since: object = None) -> Iterator[EventStream]:
        headers = {} if since is None else {"Last-Event-ID": str(since)}
        with self.exchange("/api/events", None, headers) as (response, transport):
            assert response.status == 200
            assert response.headers.get_content_type() == "text/event-stream"
            assert all(OPERATOR not in value for _, value in response.getheaders())
            yield EventStream(response, transport)

    @contextmanager
    def exchange(
        self, path: str, payload: Mapping[str, object] | None, headers: Mapping[str, str] | None
    ) -> Iterator[tuple[http.client.HTTPResponse, socket.socket]]:
        host = f"127.0.0.1:{self.port}"
        sent = {"Host": host, "Cookie": self.cookie}
        if payload is not None:
            sent.update({"Content-Type": "application/json", "Origin": f"http://{host}"})
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            if payload is None:
                conn.request("GET", path, headers={**sent, **(headers or {})})
            else:
                conn.request("POST", path, json.dumps(payload), headers={**sent, **(headers or {})})
            transport = conn.sock
            assert transport is not None
            # The response file keeps the socket descriptor open on HTTP/1.0.
            with conn.getresponse() as response:
                yield response, transport

    def ok(self, path: str, payload: Mapping[str, object] | None = None) -> dict[str, object]:
        with self.request(path, payload) as response:
            raw = response.read()
            assert OPERATOR.encode() not in raw
            assert response.status == 200, (path, response.status, raw[:300])
            return wire_object(json.loads(raw))

    def expect(
        self,
        status: int | tuple[int, ...],
        path: str,
        payload: Mapping[str, object] | None = None,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, object]:
        with self.request(path, payload, headers=headers) as response:
            raw = response.read()
            assert OPERATOR.encode() not in raw
            assert response.status in ((status,) if isinstance(status, int) else status)
            return wire_object(json.loads(raw))


@dataclass
class EventStream:
    response: http.client.HTTPResponse
    transport: socket.socket
    buffered: bytes = b""

    def read(self, deadline: float) -> bytes:
        remaining = deadline - time.monotonic()
        assert remaining > 0, "timed out waiting on the SSE connection"
        self.transport.settimeout(remaining)
        return self.response.read1(4096)

    def event(self) -> dict[str, str]:
        deadline = time.monotonic() + 5
        while True:
            if b"\n\n" not in self.buffered:
                chunk = self.read(deadline)
                assert chunk, "SSE connection closed before the expected frame"
                self.buffered += chunk
                assert len(self.buffered) <= 16_384, "unexpectedly large SSE frame"
                continue
            frame, self.buffered = self.buffered.split(b"\n\n", 1)
            assert OPERATOR.encode() not in frame
            fields = {}
            for line in frame.decode().splitlines():
                name, separator, value = line.partition(": ")
                if name and separator:
                    fields[name] = value
            if "event" in fields:
                return fields

    def expect_eof(self) -> None:
        deadline = time.monotonic() + 2
        tail = self.buffered
        while chunk := self.read(deadline):
            tail += chunk
            assert len(tail) <= 16_384, "unexpected SSE output during shutdown"
        assert OPERATOR.encode() not in tail


@dataclass(frozen=True)
class DaemonUi:
    browser: Browser
    process: subprocess.Popen[bytes]
    stdout: Path
    stderr: Path
    page: Path

    def sign_in(self) -> None:
        with self.browser.request("/") as response:
            cookie = response.getheader("Set-Cookie") or ""
            assert response.status == 200
            assert "HttpOnly" in cookie
            assert "SameSite=Strict" in cookie
            assert OPERATOR not in cookie
            html = response.read()
            assert OPERATOR.encode() not in html
            assert b"/static/app.js" in html
        self.browser.cookie = cookie.split(";", 1)[0]

    def assert_clean_logs(self, *, standalone: bool = False) -> None:
        assert self.process.returncode is not None
        stdout, stderr = self.stdout.read_text(), self.stderr.read_text()
        forbidden = (self.browser.cookie, OPERATOR, FORGED_OPERATOR_PROOF)
        if any(value and (value in stdout or value in stderr) for value in forbidden):
            pytest.fail("UI output contained the session cookie or an operator proof")
        if standalone:
            launch = f"mz-relay UI: http://127.0.0.1:{self.browser.port}/\n"
            if stdout.splitlines(keepends=True).count(launch) != 1:
                pytest.fail("standalone UI did not print exactly one expected address")


def home_for(files: ManagedFiles, env: Mapping[str, str]) -> Home:
    files.paths.roster.write_text(files.roster, encoding="utf-8")
    root = files.paths.config_dir
    browser = root / "fake-browser"
    browser.write_text(f"""#!{sys.executable}
import json
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

record = Path(__file__).with_name("browser-handoff.json")
argument = urlsplit(sys.argv[1]) if len(sys.argv) == 2 else urlsplit("")
local_file = argument.scheme == "file" and not (
    argument.netloc or argument.query or argument.fragment
)
has_proof = any({OPERATOR!r} in unquote(arg) for arg in sys.argv[1:])
pending = record.with_suffix(".pending")
pending.write_text(json.dumps({{
    "argc": len(sys.argv) - 1,
    "file": argument.path if local_file and not has_proof else None,
    "has_proof": has_proof,
}}))
pending.replace(record)
""")
    browser.chmod(0o700)
    return Home(
        root,
        files.paths,
        {**env, "MZ_RELAY_HOME": str(root), "BROWSER": str(browser), "LC_ALL": "C"},
    )


def launched_page(home: Home, record: Path) -> tuple[Path, str]:
    handoff = wire_object(json.loads(record.read_text()))
    assert handoff["argc"] == 1
    assert handoff["has_proof"] is False
    assert isinstance(handoff["file"], str), "browser was not given a plain local file URI"
    page = Path(unquote(handoff["file"]))
    assert page.parent == home.paths.runtime_dir
    assert page.stat().st_uid == os.getuid()
    assert stat.S_IMODE(page.stat().st_mode) == 0o600
    html = page.read_text()
    assert OPERATOR not in html
    match = URL_PATTERN.search(html)
    assert match is not None, "launch page lacks a loopback sign-in URL"
    assert f'content="0;url={match.group()}"' in html
    return page, match.group()


def listener_addresses(pid: int, port: int) -> set[str]:
    proc = Path(f"/proc/{pid}")
    owned = set()
    for descriptor in (proc / "fd").iterdir():
        try:
            owned.add(os.readlink(descriptor))
        except FileNotFoundError:
            continue
    addresses = set()
    for table in ("tcp", "tcp6"):
        try:
            lines = (proc / "net" / table).read_text().splitlines()
        except FileNotFoundError:
            if table == "tcp6" and proc.is_dir():
                continue
            raise
        for line in lines[1:]:
            fields = line.split()
            address, local_port = fields[1].split(":")
            if (
                fields[3] == "0A"
                and int(local_port, 16) == port
                and f"socket:[{fields[9]}]" in owned
            ):
                addresses.add(address)
    assert proc.is_dir(), "daemon exited during listener inspection"
    return addresses


def wait_for_handoff(record: Path, process: subprocess.Popen[bytes], stderr: Path) -> None:
    completed = wait_until(lambda: record.exists() or process.poll() is not None, PROC_WAIT_S)
    assert completed, f"timed out waiting for the browser handoff; see {stderr}"


@pytest.fixture
def operator_tty() -> Iterator[int]:
    master, terminal = os.openpty()
    try:
        yield terminal
    finally:
        os.close(terminal)
        os.close(master)


@contextmanager
def launch_ui(
    home: Home,
    terminal: int,
    *,
    port_kind: str = "default",
    standalone: bool = False,
    shared_daemon: bool = False,
) -> Iterator[DaemonUi]:
    """Launch a UI child. Its caller owns teardown of an explicitly shared daemon."""
    if shared_daemon and not standalone:
        raise ValueError("a shared daemon requires a standalone UI")
    record = home.path / "browser-handoff.json"
    process: subprocess.Popen[bytes] | None = None
    try:
        for _ in range(3 if port_kind == "fixed" else 1):
            record.unlink(missing_ok=True)
            index = len(home.procs)
            stdout, stderr = home.path / f"daemon-stdout-{index}.txt", home.stderr_file(index)
            port = 0
            if port_kind == "fixed":
                with socket.socket() as candidate:
                    candidate.bind(("127.0.0.1", 0))
                    port = int(candidate.getsockname()[1])
            args = () if port_kind == "default" else ("--ui-port", str(port))
            command = ("ui",) if standalone else ("daemon", "--ui", *args)
            with stdout.open("wb") as out, stderr.open("wb") as err:
                child = subprocess.Popen(
                    [str(BIN), *command],
                    env=home.env,
                    stdin=terminal,
                    stdout=out,
                    stderr=err,
                )
            process = child
            home.procs.append(child)
            wait_for_handoff(record, process, stderr)
            if (
                port
                and not record.exists()
                and process.poll() not in (None, 0)
                and "Address already in use" in stderr.read_text()
            ):
                assert not home.paths.socket.exists()
                continue
            assert record.exists(), f"no browser handoff (exit={process.poll()}); see {stderr}"
            page, address = launched_page(home, record)
            url = urlsplit(address)
            assert url.port is not None
            assert url.port == port if port else url.port > 0
            assert url.path == "/"
            assert not url.query
            if not standalone:
                with closing(home.connect(process)) as relay:
                    assert relay.call("status", {})["pid"] == process.pid
            yield DaemonUi(Browser(url.port), process, stdout, stderr, page)
            return
        pytest.fail("fixed UI port was claimed during startup in all three attempts")
    finally:
        try:
            if process is not None and process.poll() is None:
                process.terminate()
                if shared_daemon:
                    reap(process)
                else:
                    process.wait(timeout=PROC_WAIT_S)
        finally:
            if not shared_daemon:
                home.cleanup()


@pytest.fixture
def managed_home(managed_files: ManagedFiles, relay_env: dict[str, str]) -> Iterator[Home]:
    home = home_for(managed_files, relay_env)
    try:
        yield home
    finally:
        home.cleanup()


@pytest.fixture
def signed_in_ui(managed_home: Home, operator_tty: int) -> Iterator[DaemonUi]:
    with launch_ui(managed_home, operator_tty) as ui:
        ui.sign_in()
        yield ui
    ui.assert_clean_logs()


@pytest.mark.parametrize(
    ("args", "diagnostic"),
    [
        (("--ui-port", "0"), "--ui"),
        (("--ui", "--ui-port", "-1"), "0..65535"),
        (("--ui", "--ui-port", "65536"), "0..65535"),
        (("--ensure", "--ui"), "--ensure"),
    ],
)
def test_daemon_ui_flag_validation(
    managed_home: Home, args: tuple[str, ...], diagnostic: str
) -> None:
    result = run_cli(managed_home, "daemon", *args)
    assert result.returncode == 2
    assert diagnostic in result.stderr
    assert "unrecognized arguments" not in result.stderr
    assert not managed_home.paths.socket.exists()


@pytest.mark.parametrize("agent", [False, True], ids=["no-terminal", "agent-terminal"])
def test_daemon_ui_requires_operator_admission(
    managed_home: Home, operator_tty: int, agent: bool
) -> None:
    env = {**managed_home.env, "CLAUDECODE": "1"} if agent else managed_home.env
    result = subprocess.run(
        [str(BIN), "daemon", "--ui", "--idle-exit-s", "0.2"],
        env=env,
        stdin=operator_tty if agent else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 2
    assert "must be run in a terminal, not by an agent" in result.stderr
    assert not managed_home.paths.socket.exists()
    assert not (managed_home.path / "browser-handoff.json").exists()


@pytest.mark.parametrize("lockless", [False, True], ids=["held-lock", "live-socket"])
def test_explicit_ui_reports_existing_daemon(
    managed_home: Home, operator_tty: int, lockless: bool
) -> None:
    with ExitStack() as stack:
        running = None
        if lockless:
            listener = stack.enter_context(socket.socket(socket.AF_UNIX))
            listener.bind(str(managed_home.paths.socket))
            listener.listen()
        else:
            running = managed_home.start()
            managed_home.connect(running).close()
        path = managed_home.paths.socket
        inode = path.stat().st_ino
        result = subprocess.run(
            [str(BIN), "daemon", "--ui", "--ui-port", "0"],
            env=managed_home.env,
            stdin=operator_tty,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert result.returncode != 0
        assert "already running" in result.stderr
        assert "mz-relay stop" in result.stderr
        assert run_cli(managed_home, "daemon").returncode == 0
        assert path.stat().st_ino == inode
        assert not (managed_home.path / "browser-handoff.json").exists()
        if running is not None:
            assert running.poll() is None


@pytest.mark.parametrize("port_kind", ["default", "ephemeral", "fixed"])
def test_daemon_ui_and_relay_share_the_foreground_lifecycle(
    managed_home: Home, operator_tty: int, port_kind: str
) -> None:
    with launch_ui(managed_home, operator_tty, port_kind=port_kind) as ui:
        loopback = f"{int.from_bytes(socket.inet_aton('127.0.0.1'), sys.byteorder):08X}"
        assert listener_addresses(ui.process.pid, ui.browser.port) == {loopback}
        ui.sign_in()
        with ui.browser.request("/") as page:
            assert page.status == 200
            assert b"mz-relay" in page.read()
        assert ui.browser.ok("/api/state")["status"]
        with ui.browser.events() as stream:
            assert stream.event()["event"] == "hello"
            ui.process.send_signal(signal.SIGTERM)
            assert ui.process.wait(timeout=PROC_WAIT_S) == 0
            stream.expect_eof()
        assert not managed_home.paths.socket.exists()
        assert not ui.page.exists()
        assert lock_is_free(managed_home.paths.lock)
        with closing(socket.socket()) as connection:
            assert connection.connect_ex(("127.0.0.1", ui.browser.port)) != 0
        ui.assert_clean_logs()


def collision_run(home: Home, port: int, terminal: int) -> tuple[dict[str, object], str]:
    stderr = home.path / "collision-stderr.txt"
    # The isolated harness adopts detached descendants even before they create a socket.
    harness = """
import ctypes
import json
import os
import signal
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

binary, port, stderr = sys.argv[1:]
prctl = ctypes.CDLL(None, use_errno=True).prctl
PR_SET_CHILD_SUBREAPER = 36
if prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0):
    raise OSError(ctypes.get_errno(), "could not isolate daemon descendants")
children = Path(f"/proc/self/task/{os.getpid()}/children")
adopted = []
try:
    with open(stderr, "wb") as diagnostics:
        result = subprocess.run(
            [binary, "daemon", "--ui", "--ui-port", port],
            stdout=subprocess.DEVNULL,
            stderr=diagnostics,
            timeout=10,
            check=False,
        )
finally:
    while pending := children.read_text().split():
        for child in map(int, pending):
            adopted.append(child)
            with suppress(ProcessLookupError):
                os.kill(child, signal.SIGKILL)
            os.waitpid(child, 0)
print(json.dumps({"returncode": result.returncode, "adopted": adopted}))
"""
    result = subprocess.run(
        [sys.executable, "-c", harness, str(BIN), str(port), str(stderr)],
        env=home.env,
        stdin=terminal,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    return wire_object(json.loads(result.stdout)), stderr.read_text()


def test_ui_port_collision_leaves_no_relay_listener(managed_home: Home, operator_tty: int) -> None:
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        result, stderr = collision_run(managed_home, int(occupied.getsockname()[1]), operator_tty)
        assert result["returncode"] != 0
        assert "127.0.0.1" in stderr
        assert result["adopted"] == []
        assert not managed_home.paths.socket.exists()
        assert lock_is_free(managed_home.paths.lock)


def test_managed_routes_use_the_existing_browser_sign_in_and_origin(signed_in_ui: DaemonUi) -> None:
    browser = signed_in_ui.browser
    browser.expect(401, MANAGED, headers={"Cookie": ""})
    browser.expect(401, f"{MANAGED}/create", CREATE, headers={"Cookie": ""})
    browser.expect(403, MANAGED, headers={"Host": f"other.example:{browser.port}"})
    browser.expect(403, f"{MANAGED}/create", CREATE, headers={"Origin": "http://other.example"})
    assert browser.ok(MANAGED)["projects"] == []
    created = browser.ok(f"{MANAGED}/create", CREATE)
    assert created["project_id"] == "team"
    (project,) = rows(browser.ok(MANAGED), "projects")
    assert (project["project_id"], project["revision"]) == ("team", created["revision"])
    browser.expect(404, f"{MANAGED}/unlisted", {})


def test_agent_directory_and_exact_permission_edit(signed_in_ui: DaemonUi) -> None:
    browser = signed_in_ui.browser
    directory = "/api/agents"
    permissions = f"{directory}/permissions"
    browser.expect(401, directory, headers={"Cookie": ""})
    browser.expect(400, f"{directory}?id=alice&id=bob")
    browser.expect(404, f"{directory}?id=unknown")
    standalone = browser.ok(f"{directory}?id=alice")
    assert wire_object(standalone["agent"])["project"] is None
    assert wire_object(standalone["permissions"])["editable"] is False
    assert standalone["revision"] is None

    browser.ok(f"{MANAGED}/create", CREATE)
    (template,) = worker_specs((Harness.OPENCODE,))
    first = {**template, "slot_key": "test-writer"}
    second = {**template, "slot_key": "writer-2"}
    save = {"project": "team", "expected_revision": 0, "operation_id": "save-agent-team"}
    browser.ok(f"{MANAGED}/team_save", {**save, "workers": [first, second]})
    team = {
        row["slot_key"]: row
        for row in rows(browser.ok(directory), "agents")
        if row["project"] == "team"
    }
    assert team["test-writer"]["display_name"] == "writer#1"
    assert team["writer-2"]["display_name"] == "writer#2"
    assert team["writer-2"]["team"] == CREATE["title"]
    target = team["writer-2"]["id"]
    change = {
        "id": target,
        "expected_revision": 1,
        "operation_id": "change-agent-grants",
        "actions": ["note"],
        "send_peers": ["bob"],
    }
    browser.expect(403, permissions, change, headers={"Origin": "http://other.example"})
    browser.expect(403, permissions, {**change, "id": "alice"})
    browser.expect(400, permissions, {**change, "actions": ["unknown"]})
    receipt = browser.ok(permissions, change)
    assert receipt == {"project_id": "team", "revision": 2}
    assert browser.ok(permissions, change) == receipt
    browser.expect(409, permissions, {**change, "operation_id": "stale-agent-grants"})
    saved = browser.ok(f"{directory}?id={target}")
    assert saved["permissions"] == {"actions": ["note"], "send_peers": ["bob"], "editable": True}
    assert saved["revision"] == 2
    peers = browser.ok(f"{directory}?id={team['test-writer']['id']}")
    assert "claim" in wire_items(wire_object(peers["permissions"])["actions"])

    browser.ok(
        f"{MANAGED}/team_save",
        {
            "project": "team",
            "expected_revision": 2,
            "operation_id": "reserve-agent-labels",
            "workers": [second, {**template, "slot_key": "aaa-writer"}],
        },
    )
    remaining = {
        row["slot_key"]: row["display_name"]
        for row in rows(browser.ok(directory), "agents")
        if row["project"] == "team"
    }
    assert remaining == {"writer-2": "writer#2", "aaa-writer": "writer#3"}
    assert browser.ok(permissions, change) == receipt
    export = browser.ok(f"{MANAGED}/export", {"project": "team", "operation_id": "export-labels"})
    archive = browser.ok(f"{MANAGED}/download", {"export_id": export["export_id"]})["archive"]
    assert isinstance(archive, str)
    portable = wire_object(json.loads(base64.b64decode(archive)))
    assert [row["slot_key"] for row in rows(portable, "workers")] == [
        "test-writer",
        "writer-2",
        "aaa-writer",
    ]


@pytest.mark.parametrize("standalone", [False, True], ids=["daemon-ui", "standalone-ui"])
def test_signed_in_schedule_actions(
    managed_home: Home,
    operator_tty: int,
    standalone: bool,
) -> None:
    if standalone:
        managed_home.connect(managed_home.start()).close()
    with launch_ui(managed_home, operator_tty, standalone=standalone) as ui:
        browser = ui.browser
        runs = f"{MANAGED}/schedule_runs"
        selector = {"schedule_id": "nightly"}
        browser.expect(401, runs, selector)
        ui.sign_in()
        browser.expect(403, runs, selector, headers={"Origin": "http://other.example"})
        browser.expect(400, runs, {**selector, "operator_credential": FORGED_OPERATOR_PROOF})
        assert wire_object(browser.expect(404, runs, selector)["error"])["code"] == "not_found"

        browser.ok(f"{MANAGED}/create", CREATE)
        browser.ok(
            f"{MANAGED}/team_save",
            {
                "project": "team",
                "expected_revision": 0,
                "operation_id": "schedule-team",
                "workers": worker_specs((Harness.OPENCODE,)),
            },
        )
        (worker,) = rows(browser.ok(f"{MANAGED}?project=team"), "workers")
        created = browser.ok(
            f"{MANAGED}/schedule_create",
            {
                **selector,
                "project": "team",
                "worker_id": worker["worker_id"],
                "interval_s": 3600,
                "intent": "Check the nightly build.",
            },
        )
        assert created["enabled"] is True
        assert browser.ok(runs, selector)["runs"] == []
        assert browser.ok(f"{MANAGED}/schedule_pause", selector)["enabled"] is False
        assert browser.ok(f"{MANAGED}/schedule_resume", selector)["enabled"] is True
    ui.assert_clean_logs(standalone=standalone)


def test_signed_in_board_archives_and_restores_managed_tasks(
    signed_in_ui: DaemonUi, managed_files: ManagedFiles
) -> None:
    browser = signed_in_ui.browser
    browser.ok(f"{MANAGED}/create", CREATE)
    board = ManagedRecords(managed_files.paths.state_dir / "ext" / "board.db")
    now = time.time()
    with board.connect() as db:
        db.execute(
            "INSERT INTO tasks (id, project, n, title, body, acceptance, state, creator, "
            "created_at, updated_at) VALUES ('team-1', 'team', 1, 'Finished work', 'Body', "
            "'Acceptance', 'done', 'user', ?, ?)",
            (now, now),
        )

    archive = "/api/ext/board/archive_task"
    restore = "/api/ext/board/restore_task"
    overview = "/api/ext/board/overview"
    ticket = {"id": "team-1"}
    browser.expect(401, archive, ticket, headers={"Cookie": ""})
    browser.expect(403, archive, ticket, headers={"Origin": "http://other.example"})
    assert browser.ok(archive, ticket)["archived"] is True
    assert browser.ok(overview, {})["tasks"] == []
    assert browser.ok(f"{MANAGED}?project=team")["tickets"] == []
    (archived,) = rows(browser.ok(overview, {"project": "team", "archived": True}), "tasks")
    assert (archived["id"], archived["state"], archived["archived"]) == ("team-1", "done", True)
    assert browser.ok(restore, ticket)["archived"] is False
    (restored,) = rows(browser.ok(overview, {}), "tasks")
    assert (restored["id"], restored["state"], restored["archived"]) == ("team-1", "done", False)


def test_dashboard_statistics_are_signed_in_and_validate_the_query(signed_in_ui: DaemonUi) -> None:
    browser = signed_in_ui.browser
    route = "/api/dashboard"
    browser.expect(401, route, headers={"Cookie": ""})
    assert browser.ok(route)["hours"] == 168
    for suffix in ("?hours=", "?hours=0", "?hours=24&hours=168", "?project=", "?other=1"):
        browser.expect(400, route + suffix)
    browser.ok(f"{MANAGED}/create", CREATE)
    result = browser.ok(route + "?hours=24&project=team")
    assert result["hours"] == 24
    assert result["project"] == "team"
    assert FORGED_OPERATOR_PROOF not in json.dumps(result)


def test_dashboard_board_catalog_contains_only_project_summaries(signed_in_ui: DaemonUi) -> None:
    browser = signed_in_ui.browser
    route = "/api/ext/board/projects"
    browser.ok(
        "/api/ext/board/create_project",
        {"name": "atlas", "title": "Atlas", "zone": "company-a"},
    )
    browser.expect(401, route, {}, headers={"Cookie": ""})
    result = browser.ok(route, {})
    assert result == {
        "text": "1 projects",
        "projects": [{"name": "atlas", "title": "Atlas", "zone": "company-a", "archived": False}],
        "next_cursor": None,
    }
    assert browser.ok(route, {"after": "atlas"}) == {
        "text": "0 projects",
        "projects": [],
        "next_cursor": None,
    }


def test_missing_managed_configuration_is_distinct_from_invalid_credentials(
    signed_in_ui: DaemonUi, managed_files: ManagedFiles
) -> None:
    browser = signed_in_ui.browser
    config_dir = managed_files.paths.config_dir
    (config_dir / "operator.key").write_text("invalid proof\n")
    denied = browser.expect(403, MANAGED)
    assert wire_object(denied["error"])["code"] == "bad_token"
    (config_dir / "managed.toml").unlink()
    browser.expect(401, MANAGED, headers={"Cookie": ""})
    response = browser.expect(404, MANAGED)
    assert wire_object(response["error"])["code"] == "managed_setup_required"


def test_standalone_ui_uses_the_existing_daemons_operator_route(
    managed_home: Home, operator_tty: int
) -> None:
    daemon = managed_home.start()
    managed_home.connect(daemon).close()
    with launch_ui(managed_home, operator_tty, standalone=True) as ui:
        ui.browser.expect(401, MANAGED)
        ui.sign_in()
        browser = ui.browser
        assert browser.ok(MANAGED)["projects"] == []
        browser.expect(403, f"{MANAGED}/create", CREATE, headers={"Origin": "http://other.example"})
        browser.expect(400, f"{MANAGED}/create", {**CREATE, "operator_credential": "browser-proof"})
        assert browser.ok(f"{MANAGED}/create", CREATE)["project_id"] == "team"
        assert rows(browser.ok(MANAGED), "projects")[0]["project_id"] == "team"
        (managed_home.path / "operator.key").unlink()
        browser.expect(403, MANAGED)
        browser.expect(403, f"{MANAGED}/create", CREATE)
        assert daemon.poll() is None
    assert OPERATOR not in ui.stdout.read_text()
    assert OPERATOR not in ui.stderr.read_text()


@pytest.mark.parametrize("shared_daemon", [False, True], ids=["owned", "shared"])
def test_ui_startup_failure_respects_daemon_ownership(
    managed_files: ManagedFiles,
    relay_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    shared_daemon: bool,
) -> None:
    home = home_for(managed_files, relay_env)
    child = Mock(spec=subprocess.Popen)
    child.poll.return_value = None
    child.stdin = None
    cleanup = Mock()
    monkeypatch.setattr(home, "cleanup", cleanup)
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=child))
    failed = Mock(side_effect=RuntimeError("fixture UI startup failed"))
    monkeypatch.setattr(sys.modules[__name__], "wait_for_handoff", failed)
    with (
        pytest.raises(RuntimeError, match="fixture UI startup failed"),
        launch_ui(home, -1, standalone=True, shared_daemon=shared_daemon),
    ):
        pytest.fail("UI startup unexpectedly succeeded")
    child.terminate.assert_called_once_with()
    child.wait.assert_called_once_with(timeout=PROC_WAIT_S)
    if shared_daemon:
        cleanup.assert_not_called()
    else:
        cleanup.assert_called_once_with()


@pytest.mark.parametrize("standalone", [False, True], ids=["daemon-ui", "standalone-ui"])
def test_bound_operator_browser_routes(
    managed_home: Home, managed_files: ManagedFiles, operator_tty: int, standalone: bool
) -> None:
    managed_home.paths.roster.write_text(managed_files.roster + '\n[inbound]\nbob = ["alice"]\n')
    if standalone:
        managed_home.connect(managed_home.start()).close()
    operator_key = managed_files.config.with_name("operator.key")
    with launch_ui(managed_home, operator_tty, standalone=standalone) as ui:
        browser = ui.browser
        send = {"to": "bob", "body": "Browser operator request"}
        now = time.time()
        approved, still_held, ordinary = new_id(), new_id(), new_id()
        with closing(Store(managed_home.paths.db)) as store:
            for msg_id, recipient in ((approved, "bob"), (still_held, "bob"), (ordinary, "alice")):
                store.insert_message(
                    envelope(msg_id, to=recipient, at=now),
                    Status.HELD,
                    now,
                    next_attempt_at=None,
                    route_zones=RouteZones("personal", "personal"),
                )
            approve = {"source": "alice", "id": approved, "decision": "approve"}
            browser.expect(401, "/api/send", send)
            browser.expect(401, "/api/decide", approve)
            ui.sign_in()
            bob = wire_object(browser.ok("/api/agents?id=bob")["permissions"])
            assert bob["inbound"] == ["alice"]
            assert "inbound" not in wire_object(browser.ok("/api/agents?id=alice")["permissions"])
            foreign = {"Origin": "http://other.example"}
            browser.expect(403, "/api/send", send, headers=foreign)
            browser.expect(403, "/api/decide", approve, headers=foreign)
            assert browser.ok("/api/send", send)["status"] == "queued"
            # A browser field cannot replace the locally loaded proof.
            browser_proof = {"operator_credential": FORGED_OPERATOR_PROOF}
            assert browser.ok("/api/decide", {**approve, **browser_proof})["status"] == "queued"

            approve = {**approve, "id": still_held}
            before = store.get("alice", still_held)
            assert before is not None
            assert before.status is Status.HELD
            user_ids = {
                row.envelope.id for row in store.log(None, 10) if row.envelope.source == USER_NAME
            }
            operator_key.write_text("invalid proof\n")
            # Sending loads the managed roster. Approval checks the stored recipient.
            denied_send = browser.expect(403, "/api/send", send)
            denied_approval = browser.expect(403, "/api/decide", approve)
            assert wire_object(denied_send["error"])["code"] == "managed_config_invalid"
            assert wire_object(denied_approval["error"])["code"] == "bad_token"

            operator_key.unlink()
            for path, payload in (("/api/send", send), ("/api/decide", approve)):
                denied = browser.expect(403, path, {**payload, **browser_proof})
                assert wire_object(denied["error"])["code"] == "bad_token"

            managed_files.config.unlink()
            for path, payload in (("/api/send", send), ("/api/decide", approve)):
                denied = browser.expect(403, path, payload)
                assert wire_object(denied["error"])["code"] == "bad_token"
            assert {
                row.envelope.id for row in store.log(None, 10) if row.envelope.source == USER_NAME
            } == user_ids
            assert store.get("alice", still_held) == before

            assert browser.ok("/api/send", {**send, "to": "alice"})["status"] == "queued"
            assert browser.ok("/api/decide", {**approve, "id": ordinary})["status"] == "queued"
            deny = {**approve, "decision": "deny", "reason": "Keep this held request out"}
            assert browser.ok("/api/decide", deny)["status"] == "denied"
            result = store.get("alice", still_held)
            assert result is not None
            assert result.reason == deny["reason"]
    ui.assert_clean_logs(standalone=standalone)


@pytest.mark.parametrize("standalone", [False, True], ids=["daemon-ui", "standalone-ui"])
def test_static_ui_keeps_relay_available_without_operator_capability(
    managed_home: Home, managed_files: ManagedFiles, operator_tty: int, standalone: bool
) -> None:
    managed_files.config.unlink()
    codex_home = managed_files.repo / "codex"
    day = codex_home / "sessions" / "2026" / "10" / "01"
    day.mkdir(parents=True)
    native_id = str(uuid4())
    entries = [
        {"type": "session_meta", "payload": {"id": native_id}},
        {"type": "turn_context", "payload": {"model": "fixture-model"}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"input_tokens": 120, "output_tokens": 30},
                    "last_token_usage": {"total_tokens": 90},
                    "model_context_window": 200_000,
                },
            },
        },
    ]
    (day / f"rollout-2026-10-01T08-00-00-{native_id}.jsonl").write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries)
    )
    (codex_home / "session_index.jsonl").write_text(
        json.dumps(
            {
                "id": native_id,
                "thread_name": "fixture",
                "updated_at": "2026-10-01T08:00:00Z",
            }
        )
        + "\n"
    )
    managed_home.paths.roster.write_text(
        managed_files.roster
        + f'''
[agents.telemetry]
harness = "codex"
label = "personal"
zone = "personal"
role = "test"
description = "Static Codex telemetry fixture"
codex_home = "{codex_home}"
codex_thread = "fixture"
'''
    )
    if standalone:
        managed_home.connect(managed_home.start()).close()
    with launch_ui(managed_home, operator_tty, standalone=standalone) as ui:
        usage_path = "/api/usage?worker_id=alice&worker_id=telemetry&worker_id=unknown-agent"
        ui.browser.expect(401, usage_path)
        ui.sign_in()
        browser = ui.browser
        usage = wire_object(browser.ok(usage_path)["usage"])
        assert set(usage) == {"alice", "telemetry"}
        assert wire_object(usage["alice"]) == {
            "attempt_id": None,
            "native_session_id": None,
            "model": None,
            "context_tokens": None,
            "context_capacity": None,
            "input_tokens": None,
            "output_tokens": None,
            "context_current": False,
        }
        assert wire_object(usage["telemetry"]) == {
            "attempt_id": None,
            "native_session_id": native_id,
            "model": "fixture-model",
            "context_tokens": "90",
            "context_capacity": "200000",
            "input_tokens": "120",
            "output_tokens": "30",
            "context_current": False,
        }
        response = browser.expect(404, MANAGED)
        assert wire_object(response["error"])["code"] == "managed_setup_required"
        browser.expect(404, f"{MANAGED}/create", CREATE)
        state = browser.ok("/api/state")
        assert "alice" in {agent["name"] for agent in rows(wire_object(state["peers"]), "agents")}
        assert rows(wire_object(state["log"]), "messages") == []
        browser.expect(
            403, "/api/ext/board/create_project", {"name": "static-board", "zone": "personal"}
        )
        browser.expect(403, "/api/ext/board/overview", {})


def test_dashboard_keeps_dispatch_sender_and_inbox_receipt_after_ack(
    signed_in_ui: DaemonUi, managed_files: ManagedFiles
) -> None:
    browser = signed_in_ui.browser
    browser.ok(f"{MANAGED}/create", CREATE)
    message_id = new_id()
    board = ManagedRecords(managed_files.paths.state_dir / "ext" / "board.db")
    body = "Ticket: team-1"
    now = time.time()
    with board.connect() as db:
        db.execute(
            "INSERT INTO managed_dispatch_outbox "
            "(message_id, principal, operation_id, project, ticket_id, worker_id, attempt_id, "
            "designation_version, repo_alias, profile_id, body, retry_at) "
            "VALUES (?, ?, ?, 'team', 'team-1', 'bob', ?, 1, 'local', 'fixture', ?, ?)",
            (message_id, USER_NAME, CREATE["operation_id"], new_id(), body, now + 300),
        )
    path = f"{MANAGED}?project=team"
    browser.expect(401, path, headers={"Cookie": ""})
    (pending,) = rows(browser.ok(path), "dispatches")
    assert pending["source"] == USER_NAME
    assert pending["pull_received"] is None
    assert pending["acknowledged"] is False

    with closing(Store(managed_files.paths.db)) as store:
        store.insert_message(
            Envelope(
                id=message_id,
                source=USER_NAME,
                to="bob",
                kind=Kind.REQUEST,
                context_id=message_id,
                in_reply_to=None,
                hop=0,
                time="2026-12-02T00:00:00.000Z",
                ttl_s=300,
                label=Label.LOCAL,
                ack_required=True,
                body=body,
            ),
            Status.QUEUED,
            now,
            next_attempt_at=None,
        )
        (pulled,) = store.pull_for("bob", 1, now)
        assert pulled.envelope.id == message_id
        (delivered,) = rows(browser.ok(path), "dispatches")
        assert delivered["pull_received"] is True
        assert delivered["acknowledged"] is False
        assert store.update(
            USER_NAME, message_id, StatusChange(Status.ACKED), now, expected=Status.DELIVERED
        )

    (acknowledged,) = rows(browser.ok(path), "dispatches")
    assert acknowledged["source"] == USER_NAME
    assert acknowledged["pull_received"] is True
    assert acknowledged["acknowledged"] is True


def test_saved_team_definitions_are_operator_only_and_revision_paged(
    signed_in_ui: DaemonUi, managed_files: ManagedFiles, managed_home: Home
) -> None:
    browser = signed_in_ui.browser
    browser.ok(f"{MANAGED}/create", CREATE)
    workers = worker_specs((Harness.CODEX, Harness.OPENCODE))
    for index, worker in enumerate(workers):
        worker.update(
            workspace={
                "mode": "worktree" if index else "current",
                "base_ref": "HEAD" if index else None,
            },
            initial_prompt=f"Start with fixture {index}",
            guides=[f"guide-{index}"],
            skills=[{"skill_id": f"skill-{index}", "mode": "request", "required": False}],
        )
        grants = wire_object(worker["grants"])
        actions = grants["actions"]
        assert isinstance(actions, list)
        grants["actions"] = sorted(str(action) for action in actions)
        grants["send_peers"] = ["bob"] if index else []
    saved = browser.ok(
        f"{MANAGED}/team_save",
        {
            "project": "team",
            "expected_revision": 0,
            "operation_id": "saved-team",
            "workers": workers,
        },
    )
    path = f"{MANAGED}?project=team&definitions=1&limit=1"
    browser.expect(401, path, headers={"Cookie": ""})
    browser.expect(400, f"{MANAGED}?definitions=1")
    browser.expect(400, f"{MANAGED}?project=team&definitions=0")
    first = browser.ok(path)
    cursor = first["next_cursor"]
    assert isinstance(cursor, str)
    second = browser.ok(f"{path}&after={cursor}")
    assert first["revision"] == second["revision"] == saved["revision"]
    assert second["next_cursor"] is None
    cards = rows(first, "workers") + rows(second, "workers")
    actual = [wire_object(row["definition"]) for row in cards]
    assert sorted(actual, key=lambda row: str(row["slot_key"])) == workers
    dashboard = browser.ok(f"{MANAGED}?project=team")
    assert all("definition" not in row for row in rows(dashboard, "workers"))
    with managed_files.mcp(managed_files.orchestrator(managed_home.env)) as mcp:
        assert "project_status" in catalog(mcp)
        status = call(mcp, "project_status", project="team")
        assert len(rows(status, "workers")) == 2
        assert all("definition" not in row for row in rows(status, "workers"))
        assert mcp.tool_result("project_status", project="team", definitions=True)["isError"]

    edited = [dict(worker) for worker in actual]
    edited[0]["role"] = "updated role"
    browser.ok(
        f"{MANAGED}/team_save",
        {
            "project": "team",
            "expected_revision": saved["revision"],
            "operation_id": "edited-team",
            "workers": edited,
        },
    )
    browser.expect(409, f"{path}&after={cursor}")
    current = browser.ok(f"{MANAGED}?project=team&definitions=1")
    assert [wire_object(row["definition"]) for row in rows(current, "workers")] == edited


def test_revisioned_snapshot_pagination_and_stream_rehydration(
    signed_in_ui: DaemonUi, managed_files: ManagedFiles
) -> None:
    browser = signed_in_ui.browser
    browser.ok(f"{MANAGED}/create", CREATE)
    saved = browser.ok(
        f"{MANAGED}/team_save",
        {
            "project": "team",
            "expected_revision": 0,
            "operation_id": "team-for-ui",
            "workers": worker_specs((Harness.CODEX, Harness.OPENCODE)),
        },
    )
    first = browser.ok(f"{MANAGED}?project=team&limit=1")
    cursor = first["next_cursor"]
    assert first["project_id"] == "team"
    assert first["revision"] == saved["revision"] == 1
    assert isinstance(cursor, str)
    second = browser.ok(f"{MANAGED}?project=team&limit=1&after={cursor}")
    assert second["revision"] == first["revision"]
    assert second["next_cursor"] is None
    (first_worker,) = rows(first, "workers")
    (second_worker,) = rows(second, "workers")
    assert first_worker["worker_id"] != second_worker["worker_id"]
    message = {"id": new_id(), "to": "bob", "kind": "request", "body": "stream fixture"}
    with managed_files.client() as local:
        local.call("send_as_user", message)
    with browser.events(since=first["watch_seq"]) as stream:
        hello = stream.event()
        assert (hello["event"], hello["id"]) == ("hello", str(first["watch_seq"]))
        event = stream.event()
        assert event["event"] == "message"
        assert wire_object(json.loads(event["data"]))["id"] == message["id"]
        assert int(event["id"]) > int(str(first["watch_seq"]))
    # A browser can carry a cursor from a relay database with a higher event head.
    resume = str(int(event["id"]) + 100)
    with browser.events(since=resume) as stream:
        assert stream.event()["event"] == "hello"
        reset = stream.event()
        assert reset["event"] == "reset"
        with managed_files.client() as local:
            changed = human(
                local,
                "team_save",
                project="team",
                expected_revision=1,
                operation_id="team-after-reconnect",
                workers=worker_specs((Harness.OPENCODE,)),
            )
    fresh = browser.ok(f"{MANAGED}?project=team&limit=1")
    assert fresh["revision"] == changed["revision"] == 2
    (remaining,) = rows(fresh, "workers")
    assert remaining["harness"] == Harness.OPENCODE.value
    assert fresh["next_cursor"] is None
    assert int(str(fresh["watch_seq"])) >= int(reset["id"])
    started = browser.ok(
        f"{MANAGED}/start", {"project": "team", "expected_revision": 2, "operation_id": "ui-start"}
    )
    jobs = started["jobs"]
    assert isinstance(jobs, list)
    assert len(jobs) == 1


def test_restart_requires_exact_fresh_confirmation(
    managed_home: Home, managed_files: ManagedFiles, operator_tty: int
) -> None:
    records = ManagedRecords(managed_files.paths.state_dir / "ext" / "board.db")
    with (
        running_daemon(managed_files.paths, roster_text=managed_files.roster),
        managed_files.client() as local,
    ):
        human(local, "create", **CREATE)
        human(
            local,
            "team_save",
            project="team",
            expected_revision=0,
            operation_id="team-for-restart",
            workers=worker_specs((Harness.OPENCODE,)),
        )
    (worker,) = records.team("team")
    old = AttemptRef.fresh(worker.worker_id)
    with records.connect() as database:
        database.execute(
            "INSERT INTO managed_attempts(attempt_id, worker_id, revision, process_state)"
            " VALUES (?, ?, 1, 'lost')",
            (old.attempt_id, old.worker_id),
        )
    args = {
        "project": "team",
        "worker_id": old.worker_id,
        "attempt_id": old.attempt_id,
        "expected_revision": 1,
    }
    with launch_ui(managed_home, operator_tty) as ui:
        ui.sign_in()
        browser = ui.browser
        path = f"{MANAGED}/restart"
        missing = wire_object(browser.expect(400, path, args)["error"])
        assert "approval" in str(missing["message"])
        approval_id = new_id()
        confirmed = {**args, "approval_id": approval_id}
        for overrides, reason in (
            ({"expected_revision": 0}, "revision changed"),
            ({"attempt_id": new_id()}, "exact current confirmed dead attempt"),
        ):
            rejected = browser.expect((400, 409), path, {**confirmed, **overrides})
            error = wire_object(rejected["error"])
            assert error["code"] == "conflict"
            assert reason in str(error["message"])
        restarted = browser.ok(path, confirmed)
        (current,) = rows(browser.ok(f"{MANAGED}?project=team"), "attempts")
        assert current["attempt_id"] != old.attempt_id
        assert current["job_id"] == restarted["job_id"]
        replay = browser.expect((400, 409), path, confirmed)
        assert "already consumed" in str(wire_object(replay["error"])["message"])
    assert sql_rows(
        managed_files, "board", "SELECT receipt_id, old_attempt FROM managed_restart_receipts"
    ) == [(approval_id, old.attempt_id)]


def test_managed_notes_use_operator_routes_and_legacy_inbox_still_works(
    signed_in_ui: DaemonUi, managed_files: ManagedFiles
) -> None:
    browser = signed_in_ui.browser
    browser.ok(f"{MANAGED}/create", CREATE)
    browser.expect(403, "/api/ext/notes/add", NOTE, headers={"Origin": "http://other.example"})
    assert browser.ok(f"{MANAGED}/notes_list", {"project": "team"})["notes"] == []
    added = browser.ok(f"{MANAGED}/notes_add", NOTE)
    file_link = {"kind": "file", "path": "README.md", "line": 1}
    link_request = {"id": added["id"], "links": [file_link]}
    browser.expect(
        403, f"{MANAGED}/notes_add_links", link_request, headers={"Origin": "http://other.example"}
    )
    assert browser.ok(f"{MANAGED}/notes_add_links", link_request)["links"] == [file_link]
    (operator_note,) = rows(browser.ok("/api/ext/notes/list", {"project": "team"}), "notes")
    assert operator_note["id"] == added["id"]
    (note,) = rows(
        browser.ok(f"{MANAGED}/notes_list", {"project": "team", "id": added["id"]}), "notes"
    )
    assert (note["id"], note["title"], note["body"]) == (added["id"], NOTE["title"], NOTE["body"])
    assert note["links"] == [file_link]
    browser.ok(f"{MANAGED}/notes_delete", {"id": added["id"]})
    assert browser.ok(f"{MANAGED}/notes_list", {"project": "team"})["notes"] == []
    with managed_files.client("mcp") as agent:
        registration = agent.call(
            "register",
            {"name": "carol", "harness": "opencode", "cwd": str(managed_files.repo), "pid": 1},
        )
        held_id, inbox_id = new_id(), new_id()
        for target, mid in (("alice", held_id), (USER_NAME, inbox_id)):
            agent.call(
                "send",
                {
                    "token": registration["token"],
                    "id": mid,
                    "to": target,
                    "kind": "request",
                    "body": "UI fixture",
                },
            )
    decision = browser.ok("/api/decide", {"source": "carol", "id": held_id, "decision": "approve"})
    assert decision["status"] == "queued"
    assert [msg["id"] for msg in rows(browser.ok("/api/inbox", {}), "messages")] == [inbox_id]
    browser.ok("/api/ack", {"id": inbox_id})
    assert browser.ok("/api/inbox", {})["messages"] == []


def test_archive_download_and_restore_across_two_daemons(
    signed_in_ui: DaemonUi,
    destination: OfflineRuntime,
    relay_env: dict[str, str],
    operator_tty: int,
) -> None:
    source = signed_in_ui.browser
    source.ok(f"{MANAGED}/create", CREATE)
    notes = [
        (f"Note {index:02d}", f"Fixture note {index:02d}\n".ljust(8000, "n")) for index in range(64)
    ]
    for title, body in notes:
        source.ok(f"{MANAGED}/notes_add", {**NOTE, "title": title, "body": body})
    checkpoint = source.ok(f"{MANAGED}/save", {"project": "team", "operation_id": "save-arc"})
    assert checkpoint["checkpoint_id"]
    export = source.ok(f"{MANAGED}/export", {"project": "team", "operation_id": "archive-export"})
    identifier = {"export_id": export["export_id"]}
    source.expect(401, f"{MANAGED}/download", identifier, headers={"Cookie": ""})
    archive = source.ok(f"{MANAGED}/download", identifier)["archive"]
    assert isinstance(archive, str)
    assert len(archive) > MAX_BODY_BYTES
    decoded = base64.b64decode(archive, validate=True)
    assert ARCHIVE_LIMIT - 8192 <= len(decoded) <= ARCHIVE_LIMIT
    assert OPERATOR.encode() not in decoded
    with launch_ui(home_for(destination.files, relay_env), operator_tty) as restore:
        restore.sign_in()
        target = restore.browser
        payload = {"archive": archive, "operation_id": "archive-restore"}
        target.expect(401, f"{MANAGED}/restore", payload, headers={"Cookie": ""})
        oversized = "A" * (4 * ((ARCHIVE_LIMIT + 2) // 3) + MAX_BODY_BYTES)
        target.expect(413, f"{MANAGED}/restore", {**payload, "archive": oversized})
        target.expect(413, f"{MANAGED}/notes_add", {**NOTE, "body": "n" * MAX_BODY_BYTES})
        assert target.ok(MANAGED)["projects"] == []
        restored_project = target.ok(f"{MANAGED}/restore", payload)
        assert restored_project["project_id"] == "team"
        assert target.ok(f"{MANAGED}/restore", payload) == restored_project
        restored = sql_rows(
            destination.files, "notes", "SELECT title, body FROM notes ORDER BY title"
        )
        assert restored == notes
        assert target.ok(f"{MANAGED}?project=team")["attempts"] == []


def test_operator_can_resave_a_large_restored_team(
    signed_in_ui: DaemonUi,
    destination: OfflineRuntime,
    relay_env: dict[str, str],
    operator_tty: int,
) -> None:
    source = signed_in_ui.browser
    source.ok(f"{MANAGED}/create", CREATE)
    exported = source.ok(f"{MANAGED}/export", {"project": "team", "operation_id": "export-large"})
    archive = source.ok(f"{MANAGED}/download", {"export_id": exported["export_id"]})["archive"]
    assert isinstance(archive, str)
    portable = wire_object(json.loads(base64.b64decode(archive)))
    prompt = "é" + "x" * 7998
    portable["workers"] = [
        {
            "worker_id": f"mzr-slot-{index:02d}",
            "slot_key": f"slot-{index:02d}",
            "harness": "codex",
            "profile_id": "codex",
            "role": "Review",
            "initial_prompt": prompt,
        }
        for index in range(64)
    ]
    raw = json.dumps(portable, ensure_ascii=False, separators=(",", ":")).encode()
    assert len(raw) <= ARCHIVE_LIMIT
    archive = base64.b64encode(raw).decode("ascii")

    with launch_ui(home_for(destination.files, relay_env), operator_tty) as restore:
        restore.sign_in()
        target = restore.browser
        target.ok(f"{MANAGED}/restore", {"archive": archive, "operation_id": "restore-large"})
        definitions = f"{MANAGED}?project=team&definitions=1"
        team = target.ok(definitions)
        definitions_read = [wire_object(card["definition"]) for card in rows(team, "workers")]
        cursor = team["next_cursor"]
        while cursor is not None:
            page = target.ok(f"{definitions}&after={cursor}")
            assert page["revision"] == team["revision"]
            definitions_read.extend(
                wire_object(card["definition"]) for card in rows(page, "workers")
            )
            cursor = page["next_cursor"]
        assert len(definitions_read) == 64
        assert all(worker["initial_prompt"] == prompt for worker in definitions_read)
        edited = {**definitions_read[0], "role": "Review the restored team"}
        save = {
            "project": "team",
            "expected_revision": team["revision"],
            "workers": [edited, *definitions_read[1:]],
            "operation_id": "resave-large",
        }
        path = f"{MANAGED}/team_save"
        assert len(json.dumps(save, ensure_ascii=False, separators=(",", ":")).encode()) > (
            ARCHIVE_LIMIT + 1024
        )
        target.expect(401, path, save, headers={"Cookie": ""})
        target.expect(403, path, save, headers={"Origin": "http://other.example"})
        oversized = {**edited, "initial_prompt": "x" * MAX_LINE_BYTES}
        target.expect(413, path, {**save, "workers": [oversized]})
        target.expect(413, f"{MANAGED}/notes_add", {**NOTE, "body": "x" * MAX_BODY_BYTES})
        receipt = target.ok(path, save)
        assert target.ok(path, save) == receipt
        current = target.ok(definitions)
        assert current["revision"] == receipt["revision"]
        saved = rows(current, "workers")[0]
        assert saved["definition"] == edited


def test_operator_can_resave_a_large_team_from_multiple_definition_pages(
    signed_in_ui: DaemonUi, managed_files: ManagedFiles, managed_home: Home
) -> None:
    browser = signed_in_ui.browser
    browser.ok(f"{MANAGED}/create", CREATE)
    workers = worker_specs((Harness.CODEX, Harness.OPENCODE, Harness.PI))
    for worker in workers:
        worker["initial_prompt"] = "x" * 340_000
    with managed_files.mcp(managed_files.orchestrator(managed_home.env)) as mcp:
        assert "project_team_save" in catalog(mcp)
        call(
            mcp,
            "project_team_save",
            project="team",
            expected_revision=0,
            workers=workers,
            operation_id="seed-large-team",
        )
    path = f"{MANAGED}?project=team&definitions=1"
    first = browser.ok(path)
    assert first["next_cursor"]
    second = browser.ok(f"{path}&after={first['next_cursor']}")
    assert second["next_cursor"]
    third = browser.ok(f"{path}&after={second['next_cursor']}")
    assert third["next_cursor"] is None
    assert third["revision"] == second["revision"] == first["revision"]
    definitions = [
        wire_object(card["definition"])
        for page in (first, second, third)
        for card in rows(page, "workers")
    ]
    assert len(definitions) == 3
    definitions[0]["role"] = "Changed role"
    write = f"{MANAGED}/team_save"
    save = {
        "project": "team",
        "expected_revision": first["revision"],
        "workers": definitions,
        "operation_id": "resave-large-mcp-team",
    }
    browser.expect(413, write, save)
    patch = {**save, "workers": definitions[:1], "removed_slots": []}
    browser.expect(401, write, patch, headers={"Cookie": ""})
    browser.expect(403, write, patch, headers={"Origin": "http://other.example"})
    with managed_files.mcp(managed_files.orchestrator(managed_home.env)) as mcp:
        assert "project_team_save" in catalog(mcp)
        assert mcp.tool_result("project_team_save", **patch)["isError"]
    browser.expect(409, write, {**patch, "expected_revision": 0})
    browser.expect(400, write, {**patch, "removed_slots": ["missing-slot"]})
    assert browser.ok(path)["revision"] == first["revision"]
    receipt = browser.ok(write, patch)
    assert receipt["revision"] == 2
    assert browser.ok(write, patch) == receipt
    browser.expect(409, write, {**patch, "removed_slots": [definitions[1]["slot_key"]]})
    saved = browser.ok(path)
    assert saved["revision"] == receipt["revision"]
    assert rows(saved, "workers")[0]["definition"] == definitions[0]
    assert saved["next_cursor"]
    tail = browser.ok(f"{path}&after={saved['next_cursor']}")
    assert tail["revision"] == saved["revision"]
    assert rows(tail, "workers")[0]["definition"] == definitions[1]
    last = browser.ok(f"{path}&after={tail['next_cursor']}")
    assert last["next_cursor"] is None
    assert rows(last, "workers")[0]["definition"] == definitions[2]
    remove = {
        **patch,
        "workers": [],
        "removed_slots": [definitions[1]["slot_key"]],
        "expected_revision": 2,
        "operation_id": "remove-large-mcp-worker",
    }
    removal = browser.ok(write, remove)
    assert removal["revision"] == 3
    assert browser.ok(write, remove) == removal
    current = browser.ok(path)
    remaining = browser.ok(f"{path}&after={current['next_cursor']}")
    assert rows(remaining, "workers")[0]["definition"] == definitions[2]
    assert remaining["next_cursor"] is None


@pytest.mark.parametrize("action", ["restore", "save", "export"])
def test_archive_bridge_uses_a_separate_response_budget_and_keeps_retry_identity(
    action: str, managed_files: ManagedFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = RelayClient(managed_files.paths.socket)
    calls: list[tuple[str, Mapping[str, object], float | None]] = []

    def call(
        op: str, args: Mapping[str, object], *, timeout_s: float | None = None
    ) -> dict[str, object]:
        calls.append((op, args, timeout_s))
        if len(calls) == 2:
            raise DaemonUnavailable("fixture response deadline expired")
        return {"project_id": "team"}

    monkeypatch.setattr(client, "call", call)
    managed = relayd.relay_ui_config(managed_files.paths, lambda: client).managed
    assert managed is not None
    assert managed("list", {}) == {"project_id": "team"}
    payload = {"operation_id": f"test-{action}"}
    if action == "restore":
        payload["archive"] = "e30="
        code, match = "restore_outcome_unknown", "same archive and operation ID"
    else:
        payload["project"] = "team"
        code, match = "archive_outcome_unknown", "same project and operation ID"
    with pytest.raises(RelayError, match=match) as lost:
        managed(action, payload)
    assert lost.value.code == code
    assert managed(action, payload) == {"project_id": "team"}
    assert calls[0][2] is None
    _, _, timeout = calls[1]
    assert timeout is not None
    assert 120 <= timeout < 300
    assert (
        calls[1]
        == calls[2]
        == (
            "managed_human",
            {"action": action, "args": payload, "operator_credential": OPERATOR},
            timeout,
        )
    )
