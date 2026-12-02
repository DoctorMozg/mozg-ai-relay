"""Daemon UI through the public CLI, loopback HTTP and the local relay socket."""

from __future__ import annotations

import base64
import http.client
import json
import re
import signal
import socket
import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from mz_relay.ids import new_id
from mz_relay.managed.archive_data import ARCHIVE_LIMIT
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.driver import wire_object
from mz_relay.managed.records import ManagedRecords
from mz_relay.roster import USER_NAME, Harness
from mz_relay.ui_server import MAX_BODY_BYTES
from relay_rig import BIN, PROC_WAIT_S, running_daemon
from test_managed_archive import destination as destination
from test_managed_archive import isolated_fixture_git as isolated_fixture_git
from test_managed_control import OPERATOR, ManagedFiles, human, rows, worker_specs
from test_managed_control import managed_files as managed_files
from test_managed_daemon import OfflineRuntime
from test_relayd_lifecycle import Home, lock_is_free, run_cli
from test_ui_server import read_event

MANAGED = "/api/managed"
CREATE = {"slug": "team", "title": "UI fixture", "repo_alias": "local", "operation_id": "create"}
NOTE = {"project": "team", "title": "Decision", "body": "Keep the relay local"}
URL_PATTERN = re.compile(r"http://127\.0\.0\.1:[0-9]+/\?token=[\w-]+")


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
        host = f"127.0.0.1:{self.port}"
        sent = {"Host": host, "Cookie": self.cookie}
        if payload is not None:
            sent.update({"Content-Type": "application/json", "Origin": f"http://{host}"})
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as conn:
            if payload is None:
                conn.request("GET", path, headers={**sent, **(headers or {})})
            else:
                conn.request("POST", path, json.dumps(payload), headers={**sent, **(headers or {})})
            with conn.getresponse() as response:
                yield response

    def ok(self, path: str, payload: Mapping[str, object] | None = None) -> dict[str, object]:
        with self.request(path, payload) as response:
            raw = response.read()
            assert OPERATOR.encode() not in raw
            assert response.status == 200, (path, response.status, raw[:300])
            return wire_object(json.loads(raw))

    def expect(
        self,
        status: int,
        path: str,
        payload: Mapping[str, object] | None = None,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        with self.request(path, payload, headers=headers) as response:
            assert OPERATOR.encode() not in response.read()
            assert response.status == status


@dataclass(frozen=True)
class DaemonUi:
    browser: Browser
    process: subprocess.Popen[bytes]
    stdout: Path
    stderr: Path
    token: str

    def sign_in(self) -> None:
        with self.browser.request(f"/?token={self.token}") as response:
            cookie = response.getheader("Set-Cookie") or ""
            assert response.status == 200
            assert "HttpOnly" in cookie
            assert "SameSite=Strict" in cookie
            assert OPERATOR not in cookie
            assert b'content="0;url=/"' in response.read()
        self.browser.cookie = cookie.split(";", 1)[0]


def home_for(files: ManagedFiles, env: Mapping[str, str]) -> Home:
    files.paths.roster.write_text(files.roster, encoding="utf-8")
    return Home(
        files.paths.config_dir,
        files.paths,
        {**env, "MZ_RELAY_HOME": str(files.paths.config_dir), "BROWSER": "/bin/true"},
    )


def ready_url(process: subprocess.Popen[bytes], stdout: Path, stderr: Path) -> str:
    deadline = time.monotonic() + PROC_WAIT_S
    while time.monotonic() < deadline:
        found = URL_PATTERN.search(stdout.read_text())
        if found:
            return found.group()
        if process.poll() is not None:
            break
        time.sleep(0.02)
    pytest.fail(
        f"daemon UI did not announce a sign-in URL (exit={process.poll()}): {stderr.read_text()}"
    )


@contextmanager
def launch_ui(home: Home, *args: str) -> Iterator[DaemonUi]:
    stdout, stderr = home.path / "ui.stdout", home.path / "ui.stderr"
    with stdout.open("wb") as out, stderr.open("wb") as err:
        process = subprocess.Popen(
            [str(BIN), "daemon", "--ui", *args],
            env=home.env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
        )
    try:
        url = urlsplit(ready_url(process, stdout, stderr))
        assert url.port is not None
        with closing(home.connect(process)) as relay:
            assert relay.call("status", {})["pid"] == process.pid
        yield DaemonUi(Browser(url.port), process, stdout, stderr, url.query.removeprefix("token="))
    finally:
        try:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=PROC_WAIT_S)
        finally:
            home.procs.append(process)
            home.cleanup()


@pytest.fixture
def managed_home(managed_files: ManagedFiles, relay_env: dict[str, str]) -> Home:
    return home_for(managed_files, relay_env)


@pytest.fixture
def signed_in_ui(managed_home: Home) -> Iterator[DaemonUi]:
    with launch_ui(managed_home) as ui:
        ui.sign_in()
        yield ui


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


@pytest.mark.parametrize("port_kind", ["default", "ephemeral", "fixed"])
def test_daemon_ui_and_relay_share_the_foreground_lifecycle(
    managed_home: Home, port_kind: str
) -> None:
    port = 0
    if port_kind == "fixed":
        with socket.socket() as candidate:
            candidate.bind(("127.0.0.1", 0))
            port = int(candidate.getsockname()[1])
    args = () if port_kind == "default" else ("--ui-port", str(port))
    with launch_ui(managed_home, *args) as ui:
        assert ui.browser.port == port if port else ui.browser.port > 0
        ui.sign_in()
        with ui.browser.request("/") as page:
            assert page.status == 200
            assert b"mz-relay" in page.read()
        assert ui.browser.ok("/api/state")["status"]
        ui.process.send_signal(signal.SIGTERM)
        assert ui.process.wait(timeout=PROC_WAIT_S) == 0
        assert not managed_home.paths.socket.exists()
        assert lock_is_free(managed_home.paths.lock)
        with closing(socket.socket()) as connection:
            assert connection.connect_ex(("127.0.0.1", ui.browser.port)) != 0
        assert OPERATOR not in ui.stdout.read_text() + ui.stderr.read_text()
        assert ui.token not in ui.stderr.read_text()


def test_ui_port_collision_leaves_no_relay_listener(managed_home: Home) -> None:
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        port = str(occupied.getsockname()[1])
        result = run_cli(managed_home, "daemon", "--ui", "--ui-port", port)
    assert result.returncode != 0
    assert "127.0.0.1" in result.stderr
    assert not managed_home.paths.socket.exists()
    assert lock_is_free(managed_home.paths.lock)


def test_managed_routes_use_the_existing_browser_sign_in_and_origin(signed_in_ui: DaemonUi) -> None:
    browser = signed_in_ui.browser
    browser.expect(401, MANAGED, headers={"Cookie": ""})
    browser.expect(401, f"{MANAGED}/create", CREATE, headers={"Cookie": ""})
    browser.expect(403, MANAGED, headers={"Host": f"other.example:{browser.port}"})
    browser.expect(403, f"{MANAGED}/create", CREATE, headers={"Origin": "http://other.example"})
    assert browser.ok(MANAGED)["projects"] == []
    assert browser.ok(f"{MANAGED}/create", CREATE)["project_id"] == "team"
    browser.expect(404, f"{MANAGED}/unlisted", {})
    assert OPERATOR not in signed_in_ui.stderr.read_text()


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
            "operation_id": "team",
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
    assert rows(first, "workers")[0]["worker_id"] != rows(second, "workers")[0]["worker_id"]
    message = {"id": new_id(), "to": "bob", "kind": "request", "body": "stream fixture"}
    with managed_files.client() as local:
        local.call("send_as_user", message)
    with browser.request("/api/events", headers={"Last-Event-ID": str(first["watch_seq"])}) as sse:
        assert read_event(sse)["id"] == str(first["watch_seq"])
        event = read_event(sse)
        assert event["event"] == "message"
        assert wire_object(json.loads(event["data"]))["id"] == message["id"]
        assert int(event["id"]) > int(str(first["watch_seq"]))
    # A browser can carry a cursor from a relay database with a higher event head.
    resume = str(int(event["id"]) + 100)
    with browser.request("/api/events", headers={"Last-Event-ID": resume}) as sse:
        assert read_event(sse)["event"] == "hello"
        reset = read_event(sse)
        assert reset["event"] == "reset"
    fresh = browser.ok(f"{MANAGED}?project=team&limit=1")
    assert fresh["revision"] == first["revision"]
    assert int(str(fresh["watch_seq"])) >= int(reset["id"])
    started = browser.ok(
        f"{MANAGED}/start", {"project": "team", "expected_revision": 1, "operation_id": "start"}
    )
    jobs = started["jobs"]
    assert isinstance(jobs, list)
    assert len(set(jobs)) == 2


def test_restart_requires_exact_fresh_confirmation(
    managed_home: Home, managed_files: ManagedFiles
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
            operation_id="team",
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
    with launch_ui(managed_home) as ui:
        ui.sign_in()
        browser = ui.browser
        browser.expect(400, f"{MANAGED}/restart", args)
        confirmed = {**args, "approval_id": new_id()}
        with browser.request(f"{MANAGED}/restart", {**confirmed, "expected_revision": 0}) as stale:
            assert 400 <= stale.status < 500
        restarted = browser.ok(f"{MANAGED}/restart", confirmed)
        (current,) = rows(browser.ok(f"{MANAGED}?project=team"), "attempts")
        assert current["attempt_id"] != old.attempt_id
        assert current["job_id"] == restarted["job_id"]
        with browser.request(f"{MANAGED}/restart", confirmed) as replay:
            assert 400 <= replay.status < 500


def test_managed_notes_use_operator_routes_and_legacy_inbox_still_works(
    signed_in_ui: DaemonUi, managed_files: ManagedFiles
) -> None:
    browser = signed_in_ui.browser
    browser.ok(f"{MANAGED}/create", CREATE)
    browser.expect(403, "/api/ext/notes/add", NOTE)
    assert browser.ok(f"{MANAGED}/notes_list", {"project": "team"})["notes"] == []
    added = browser.ok(f"{MANAGED}/notes_add", NOTE)
    (note,) = rows(browser.ok(f"{MANAGED}/notes_list", {"project": "team"}), "notes")
    assert (note["id"], note["title"], note["body"]) == (added["id"], NOTE["title"], NOTE["body"])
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
    signed_in_ui: DaemonUi, destination: OfflineRuntime, relay_env: dict[str, str]
) -> None:
    source = signed_in_ui.browser
    source.ok(f"{MANAGED}/create", CREATE)
    for index in range(8):
        source.ok(f"{MANAGED}/notes_add", {**NOTE, "title": f"Note {index}", "body": "n" * 7900})
    checkpoint = source.ok(f"{MANAGED}/save", {"project": "team", "operation_id": "save"})
    assert checkpoint["checkpoint_id"]
    export = source.ok(f"{MANAGED}/export", {"project": "team", "operation_id": "export"})
    identifier = {"export_id": export["export_id"]}
    source.expect(401, f"{MANAGED}/download", identifier, headers={"Cookie": ""})
    archive = source.ok(f"{MANAGED}/download", identifier)["archive"]
    assert isinstance(archive, str)
    assert len(archive) > MAX_BODY_BYTES
    decoded = base64.b64decode(archive, validate=True)
    assert 0 < len(decoded) <= ARCHIVE_LIMIT
    assert OPERATOR.encode() not in decoded
    with launch_ui(home_for(destination.files, relay_env)) as restore:
        restore.sign_in()
        target = restore.browser
        payload = {"archive": archive, "operation_id": "restore"}
        target.expect(401, f"{MANAGED}/restore", payload, headers={"Cookie": ""})
        oversized = "A" * (4 * ((ARCHIVE_LIMIT + 2) // 3) + MAX_BODY_BYTES)
        target.expect(413, f"{MANAGED}/restore", {**payload, "archive": oversized})
        target.expect(413, f"{MANAGED}/notes_add", {**NOTE, "body": "n" * MAX_BODY_BYTES})
        assert target.ok(MANAGED)["projects"] == []
        assert target.ok(f"{MANAGED}/restore", payload)["project_id"] == "team"
        restored = rows(target.ok(f"{MANAGED}/notes_list", {"project": "team"}), "notes")
        assert {note["title"] for note in restored} == {f"Note {index}" for index in range(8)}
        assert target.ok(f"{MANAGED}?project=team")["attempts"] == []
