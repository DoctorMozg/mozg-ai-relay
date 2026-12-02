"""Signed-in daemon UI release checks, with offline keepers and a real Chrome."""

from __future__ import annotations

import base64
import json
import os
import pty
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest
from cdp_pipe import HeadlessChrome
from mz_relay import cli, relayd
from mz_relay.clock import Clock
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.driver import ProbeState, wire_items, wire_object, wire_text
from mz_relay.managed.keeper_client import KeeperPhase, KeeperStatus
from mz_relay.paths import Paths
from mz_relay.relayd import DaemonConfig
from mz_relay.roster import Harness
from relay_rig import SRC, daemon_pid, paths_in, wait_until
from test_managed_control import ATTEMPT_ENV, ManagedFiles, catalog, post, worker_specs
from test_managed_control import managed_files as managed_files
from test_managed_daemon import OfflineKeeper, dispatch

pytestmark = pytest.mark.live_ui
WAIT_S = 25.0
REQUIRED = {
    "test_signed_in_team_activity_and_recovery[desktop]",
    "test_signed_in_team_activity_and_recovery[narrow]",
    "test_signed_in_backend_authorizes_aliases_and_replays_writes",
    "test_checkpoint_export_and_restore_have_distinct_outcomes",
}


# The CLI, startup, auth, HTTP, event stream and stores are real. Only native keepers are offline.
def run_daemon_with_offline_workers(home: Path) -> int:
    keepers: dict[AttemptRef, OfflineKeeper] = {}

    class Keeper(OfflineKeeper):
        def snapshot(self) -> KeeperStatus:
            state = super().snapshot()
            marker = home / "exited-attempt"
            if marker.is_file() and marker.read_text() == self.attempt.attempt_id:
                return replace(state, phase=KeeperPhase.EXITED)
            return state

        def probe(self) -> ProbeState:
            pending = super().probe()
            # A successful native probe still needs the worker's real MCP attestation.
            self.state = replace(self.state, probe=ProbeState.SUCCEEDED)
            return pending

    def keeper(root: Path, ref: AttemptRef) -> OfflineKeeper:
        if ref not in keepers:
            keepers[ref] = Keeper(root, ref)
        return keepers[ref]

    def config(paths: Paths, clock: Clock, idle_exit_s: float, ui_port: int | None) -> DaemonConfig:
        return DaemonConfig(paths, clock, idle_exit_s, keeper_factory=keeper, ui_port=ui_port)

    with patch.object(relayd, "DaemonConfig", new=config):
        return cli.main(["daemon", "--ui"])


class HttpResult(TypedDict):
    status: int
    body: dict[str, object]


class Session:
    def __init__(self, chrome: HeadlessChrome) -> None:
        self.chrome = chrome

    def await_js(self, expression: str) -> object:
        reply = self.chrome.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
            self.chrome._session,
        )
        assert "exceptionDetails" not in reply, reply.get("exceptionDetails")
        return wire_object(reply["result"]).get("value")

    def request(
        self, path: str, body: Mapping[str, object] | None = None, *, signed_in: bool = True
    ) -> HttpResult:
        options: dict[str, object] = {"credentials": "same-origin" if signed_in else "omit"}
        if body is not None:
            options.update(
                method="POST", headers={"Content-Type": "application/json"}, body=json.dumps(body)
            )
        result = wire_object(
            self.await_js(
                f"fetch({json.dumps(path)}, {json.dumps(options)}).then(async r => "
                "({status: r.status, body: await r.json()}))"
            )
        )
        status = result["status"]
        assert isinstance(status, int)
        return {"status": status, "body": wire_object(result["body"])}

    def action(self, name: str, **body: object) -> dict[str, object]:
        result = self.request(f"/api/managed/{name}", body)
        assert result["status"] == 200, (name, result)
        return result["body"]

    def status(self, project: str = "team") -> dict[str, object]:
        result = self.request(f"/api/managed?project={project}")
        assert result["status"] == 200, result
        return result["body"]

    def until(self, expression: str) -> None:
        assert wait_until(lambda: self.chrome.evaluate(expression) is True, WAIT_S, 0.1), (
            expression,
            self.chrome.evaluate("document.body.innerText"),
        )

    def text(self, *patterns: str, within: str = "main:not([hidden])") -> None:
        self.until(
            f"{json.dumps(patterns)}.every(pattern => new RegExp(pattern, 'i').test("
            f"document.querySelector({json.dumps(within)})?.innerText ?? ''))"
        )

    def click(self, label: str, *, within: str = "body", keyboard: bool = False) -> None:
        lookup = (
            f"Array.from(document.querySelector({json.dumps(within)})"
            "?.querySelectorAll('button') ?? []).find(button => "
            "button.getClientRects().length && !button.disabled && "
            f"new RegExp({json.dumps(label)}, 'i').test("
            "(button.getAttribute('aria-label') || button.textContent).trim()))"
        )
        self.until(f"Boolean({lookup})")
        if keyboard:
            assert (
                self.chrome.evaluate(
                    f"(() => {{ const button = {lookup}; button.focus(); "
                    "return document.activeElement === button; })()"
                )
                is True
            )
            for event in ("keyDown", "keyUp"):
                self.chrome.call(
                    "Input.dispatchKeyEvent",
                    {"type": event, "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13},
                    self.chrome._session,
                )
        else:
            self.chrome.evaluate(f"({lookup})?.click()")

    def fill(self, label: str, value: str, *, within: str) -> None:
        lookup = (
            f"Array.from(document.querySelector({json.dumps(within)})"
            "?.querySelectorAll('select, input, textarea') ?? []).find(field => "
            f"(field.getAttribute('aria-label') || field.labels?.[0]?.textContent.trim()) "
            f"=== {json.dumps(label)})"
        )
        self.until(f"Boolean({lookup})")
        self.chrome.evaluate(
            f"(() => {{ const field = {lookup}; field.value = {json.dumps(value)}; "
            "field.dispatchEvent(new Event(field.tagName === 'SELECT' ? 'change' : 'input', "
            "{bubbles: true})); })()"
        )

    def upload(self, archive: Path) -> None:
        self.until("Boolean(document.querySelector('input[type=file]'))")
        root = self.chrome.call("DOM.getDocument", session=self.chrome._session)
        node = self.chrome.call(
            "DOM.querySelector",
            {"nodeId": wire_object(root["root"])["nodeId"], "selector": "input[type=file]"},
            self.chrome._session,
        )
        self.chrome.call(
            "DOM.setFileInputFiles",
            {"nodeId": node["nodeId"], "files": [str(archive)]},
            self.chrome._session,
        )

    def capture(self, name: str) -> None:
        folder = os.environ.get("MZ_RELAY_UI_EVIDENCE_DIR")
        if folder:
            result = self.chrome.call("Page.captureScreenshot", session=self.chrome._session)
            (Path(folder) / f"{name}.png").write_bytes(base64.b64decode(wire_text(result["data"])))


class ManagedRelease:
    def __init__(self) -> None:
        self.expected: set[str] = set()
        self.passed: set[str] = set()
        self.skipped: set[str] = set()

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        items = [item for item in session.items if item.path == Path(__file__).resolve()]
        if {item.name for item in items} != REQUIRED:
            raise pytest.UsageError(f"Managed UI release requires {sorted(REQUIRED)}")
        self.expected = {item.nodeid for item in items}
        for item in items:
            if any(list(item.iter_markers(name)) for name in ("skip", "skipif", "xfail")):
                raise pytest.UsageError(f"Managed UI release cannot skip or xfail {item.nodeid}")

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.nodeid in self.expected:
            if report.skipped or hasattr(report, "wasxfail"):
                self.skipped.add(report.nodeid)
            if report.when == "call" and report.passed:
                self.passed.add(report.nodeid)

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        if exitstatus or session.config.option.collectonly:
            return
        missing = (self.expected - self.passed) | self.skipped
        if missing:
            terminal = session.config.pluginmanager.get_plugin("terminalreporter")
            if terminal is not None:
                terminal.write_line(
                    f"Managed UI release did not pass: {', '.join(sorted(missing))}"
                )
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    # Install the strict gate for the dedicated file invocation. Ordinary suites deselect live UI.
    config = metafunc.config
    dedicated = any(
        Path(arg.split("::", 1)[0]).resolve() == Path(__file__).resolve() for arg in config.args
    )
    if dedicated and not config.pluginmanager.has_plugin("managed-ui-release"):
        config.pluginmanager.register(ManagedRelease(), "managed-ui-release")


@pytest.fixture(scope="module")
def browser_binary() -> str:
    supplied = os.environ.get("MZ_RELAY_LIVE_CHROME")
    for name in (supplied,) if supplied else ("google-chrome", "chromium", "chromium-browser"):
        if binary := shutil.which(name):
            return binary
    pytest.fail("Managed UI release requires Chrome or Chromium. Set MZ_RELAY_LIVE_CHROME.")


@contextmanager
def signed_in(files: ManagedFiles, env: Mapping[str, str], binary: str) -> Iterator[Session]:
    home = files.paths.config_dir
    files.paths.roster.write_text(files.roster, encoding="utf-8")
    handoff = home / "browser-url"
    recorder = home / "browser-handoff"
    recorder.write_text(f'#!/bin/sh\nprintf "%s" "$1" > {shlex.quote(str(handoff))}\n')
    recorder.chmod(0o700)
    master, tty = pty.openpty()
    try:
        with (
            (home / "daemon.log").open("wb") as log,
            subprocess.Popen(
                [sys.executable, __file__, str(home)],
                stdin=tty,
                stdout=subprocess.DEVNULL,
                stderr=log,
                env={
                    **env,
                    "BROWSER": str(recorder),
                    "MZ_RELAY_HOME": str(home),
                    "PYTHONPATH": os.pathsep.join(map(str, (SRC, SRC.parent.parent / "tests"))),
                },
            ) as process,
        ):
            try:
                assert wait_until(
                    lambda: (
                        process.poll() is not None
                        or (handoff.is_file() and handoff.stat().st_size > 0)
                    ),
                    WAIT_S,
                ), f"no daemon --ui browser handoff; see {log.name}"
                assert process.poll() is None, f"daemon exited at startup; see {log.name}"
                assert daemon_pid(files.paths.socket) == process.pid
                launch = urlsplit(handoff.read_text())
                assert launch.scheme == "file"
                assert not launch.query
                chrome = HeadlessChrome(binary, home / "chrome", home / "chrome.log")
                with closing(chrome):
                    chrome.navigate(launch.geturl())
                    session = Session(chrome)
                    session.until("document.querySelector('.stream')?.textContent === 'live'")
                    assert all("?token=" not in str(item["url"]) for item in chrome.history())
                    yield session
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGTERM)
                    try:
                        process.wait(timeout=WAIT_S)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                        pytest.fail("daemon --ui did not shut down")
    finally:
        os.close(tty)
        os.close(master)


def create_project(ui: Session, project: str = "team", title: str = "Team") -> None:
    ui.action(
        "create", slug=project, title=title, repo_alias="local", operation_id=f"create-{project}"
    )


def save_worker(ui: Session, *, revision: int = 0) -> dict[str, object]:
    return ui.action(
        "team_save",
        project="team",
        expected_revision=revision,
        operation_id=f"save-team-{revision}",
        workers=worker_specs((Harness.OPENCODE,)),
    )


def rows(state: Mapping[str, object], name: str) -> list[dict[str, object]]:
    return list(map(wire_object, wire_items(state[name])))


def attempt(ui: Session) -> dict[str, object]:
    (row,) = rows(ui.status(), "attempts")
    return row


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "narrow"])
def test_signed_in_team_activity_and_recovery(
    managed_files: ManagedFiles, relay_env: dict[str, str], browser_binary: str, width: int
) -> None:
    files = managed_files
    with signed_in(files, relay_env, browser_binary) as ui:
        ui.chrome.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": 900, "deviceScaleFactor": 1, "mobile": False},
            ui.chrome._session,
        )
        create_project(ui, "other", "Other project")
        create_project(ui)
        assert save_worker(ui)["revision"] == 1
        ui.action("notes_add", project="team", title="Team only note", body="Keep this scoped")
        ticket = post(files)

        ui.click("^dashboard$")
        ui.fill("Project", "team", within=".managed")
        ui.text("Recent activity", "Team status", "Board context", "Implement")
        ui.click("^Start(?: team)?$", within=".managed", keyboard=True)
        ui.text(
            r"Process\s+Running", r"Presence\s+Offline", r"Job\s+Running", within=".managed-team"
        )
        current = attempt(ui)
        worker_id = wire_text(current["worker_id"])
        old_id = wire_text(current["attempt_id"])
        auth_files = list(files.paths.state_dir.rglob("attempt.auth"))
        assert len(auth_files) == 1

        with (
            files.mcp(
                relay_env, name=worker_id, harness="opencode", **{ATTEMPT_ENV: str(auth_files[0])}
            ) as worker,
            files.mcp(files.orchestrator(relay_env)) as controller,
        ):
            assert {"board_claim", "board_update"} <= catalog(worker)
            worker.tool("peers")
            ui.text(r"Presence\s+Online", r"Job\s+Succeeded", within=".managed-team")
            sent = dispatch(controller, worker_id, ticket)
            ui.text("Delivered", "Awaiting acknowledgement", within=".managed-activity")
            worker.tool("ack", id=wire_text(sent["message_id"]))
            ui.text(r"\bAcked\b", r"\bAcknowledged\b", within=".managed-activity")
            worker.tool("board_claim", id=ticket)
            ui.text("In progress", within=".managed-board")
            worker.tool("board_update", id=ticket, state="review", note="Offline worker report")
            ui.text("Offline worker report", within=".managed-activity")
            ui.text("Review", within=".managed-board")

        ui.click("^Implement$", within=".managed-board")
        ui.text("Offline worker report", within=f'[aria-label="Task {ticket}"]')
        ui.until("document.querySelector('.board select[aria-label=Project]')?.value === 'team'")
        ui.click("^dashboard$")
        ui.fill("Project", "other", within=".managed")
        ui.text("No tickets in this project", within=".managed-board")
        assert (
            ui.chrome.evaluate("document.querySelector('.managed').innerText.includes('Implement')")
            is False
        )

        ui.click("^notes?$", within=".managed")
        ui.fill("Note title", "Other project note", within="main:not([hidden])")
        ui.fill("Note body", "Only the selected project sees this", within="main:not([hidden])")
        ui.click("^Add note$", within="main:not([hidden])")
        ui.text("Other project note")
        assert ui.chrome.evaluate("document.body.innerText.includes('Team only note')") is False
        other_notes = rows(ui.action("notes_list", project="other"), "notes")
        assert [note["title"] for note in other_notes] == ["Other project note"]
        ui.click("^Delete(?: note)?$", within="main:not([hidden])")
        ui.until("!document.body.innerText.includes('Other project note')")
        assert not rows(ui.action("notes_list", project="other"), "notes")
        assert (
            rows(ui.action("notes_list", project="team"), "notes")[0]["title"] == "Team only note"
        )
        ui.click("^notes$", within="nav[aria-label=Views]")
        ui.text("Team only note")

        ui.click("^dashboard$")
        ui.fill("Project", "team", within=".managed")
        (files.paths.config_dir / "exited-attempt").write_text(old_id)
        ui.text(r"Process\s+Exited", within=".managed-team")
        ui.click("^Restart(?: worker)?$", within=".managed", keyboard=True)
        dialog = 'dialog[open], [role="dialog"], [role="alertdialog"]'
        ui.text(old_id, r"revision\s+1\b", within=dialog)
        assert attempt(ui)["attempt_id"] == old_id
        ui.until("document.documentElement.scrollWidth <= window.innerWidth")
        ui.capture(f"managed-restart-{width}")
        ui.click("^Cancel$", within=dialog, keyboard=True)
        assert attempt(ui)["attempt_id"] == old_id
        ui.until("/restart/i.test(document.activeElement?.textContent ?? '')")
        ui.click("^Restart(?: worker)?$", within=".managed", keyboard=True)
        ui.text(old_id, r"revision\s+1\b", within=dialog)
        ui.click("^(Confirm restart|Restart worker|Restart)$", within=dialog, keyboard=True)
        assert wait_until(lambda: attempt(ui)["attempt_id"] != old_id, WAIT_S)
        assert attempt(ui)["revision"] == 1
        ui.capture(f"managed-dashboard-{width}")


def test_signed_in_backend_authorizes_aliases_and_replays_writes(
    managed_files: ManagedFiles, relay_env: dict[str, str], browser_binary: str
) -> None:
    with signed_in(managed_files, relay_env, browser_binary) as ui:
        create = {
            "slug": "team",
            "title": "Team",
            "repo_alias": "local",
            "operation_id": "create-team",
        }
        assert ui.request("/api/managed", signed_in=False)["status"] == 401
        assert ui.request("/api/managed/create", create, signed_in=False)["status"] == 401
        assert (
            ui.request("/api/managed/create", {**create, "operator_credential": "fixture"})[
                "status"
            ]
            == 400
        )
        assert not rows(ui.request("/api/managed")["body"], "projects")
        assert {r["alias"] for r in rows(ui.action("repositories"), "repositories")} == {"local"}
        assert {p["id"] for p in rows(ui.action("profiles"), "profiles")} == {
            harness.value for harness in Harness
        }

        for alias in ("unlisted", str(managed_files.repo)):
            denied = ui.request("/api/managed/create", {**create, "repo_alias": alias})
            assert denied["status"] == 400
        receipt = ui.action("create", **create)
        assert ui.action("create", **create) == receipt
        assert ui.request("/api/managed/create", {**create, "title": "Changed"})["status"] == 409

        workers = worker_specs((Harness.OPENCODE,))
        save = {"project": "team", "expected_revision": 0, "operation_id": "save-team-0"}
        for profile in ("unlisted", "codex"):
            invalid_workers = [{**workers[0], "profile_id": profile}]
            denied = ui.request("/api/managed/team_save", {**save, "workers": invalid_workers})
            assert denied["status"] == 400
        assert ui.status()["revision"] == 0
        saved = ui.action("team_save", **save, workers=workers)
        assert ui.action("team_save", **save, workers=workers) == saved
        assert (
            ui.request(
                "/api/managed/team_save",
                {**save, "operation_id": "another-save", "workers": workers},
            )["status"]
            == 409
        )

        start = {"project": "team", "expected_revision": 1, "operation_id": "start-team"}
        started = ui.action("start", **start)
        assert ui.action("start", **start) == started
        old = attempt(ui)
        worker_id, old_id = wire_text(old["worker_id"]), wire_text(old["attempt_id"])
        approval = {"project": "team", "worker_id": worker_id, "approval_id": "approve-restart"}
        assert wait_until(lambda: attempt(ui)["process_state"] == "running", WAIT_S)
        live = {**approval, "attempt_id": old_id, "expected_revision": 1}
        assert ui.request("/api/managed/restart", live)["status"] == 409
        (managed_files.paths.config_dir / "exited-attempt").write_text(old_id)
        assert wait_until(lambda: attempt(ui)["process_state"] == "exited", WAIT_S)
        assert ui.request("/api/managed/restart", {**live, "expected_revision": 0})["status"] == 409
        assert (
            ui.request("/api/managed/restart", {**live, "attempt_id": "different-id"})["status"]
            == 409
        )
        restarted = ui.action("restart", **live)
        assert attempt(ui)["job_id"] == restarted["job_id"]
        assert attempt(ui)["attempt_id"] != old_id
        assert ui.request("/api/managed/restart", live)["status"] == 409

        ui.click("^dashboard$")
        ui.click("^(New|Create) project$", within=".managed")
        ui.until(
            "Array.from(document.querySelectorAll('.managed select')).some(select => "
            "JSON.stringify(Array.from(select.options).map(option => option.value).filter(Boolean))"
            " === '[\"local\"]')"
        )
        ui.fill("Project name", "from-ui", within=".managed")
        ui.fill("Project title", "Created from browser", within=".managed")
        ui.fill("Repository", "local", within=".managed")
        ui.click("^Create project$", within=".managed")
        ui.until(
            "document.querySelector('.managed select[aria-label=Project]')?.value === 'from-ui'"
        )
        assert ui.status("from-ui")["repo_alias"] == "local"


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            *args,
        ],
        check=True,
        capture_output=True,
        timeout=10,
    )


@contextmanager
def restore_target(source: ManagedFiles) -> Iterator[ManagedFiles]:
    with tempfile.TemporaryDirectory(prefix="mzr-restore-", dir="/tmp") as folder:
        path = Path(folder)
        paths = paths_in(path)
        paths.ensure_dirs()
        repo = path / "restore-repository"
        repo.mkdir()
        git(repo, "init", "-q")
        git(repo, "commit", "--allow-empty", "-qm", "Restore host initial commit")
        config = path / source.config.name
        config.write_text(source.config.read_text().replace(str(source.repo), str(repo)))
        config.chmod(0o600)
        for key in ("operator.key", "alice.key"):
            shutil.copy2(source.paths.config_dir / key, path / key)
        yield ManagedFiles(paths, config, repo)


def test_checkpoint_export_and_restore_have_distinct_outcomes(
    managed_files: ManagedFiles, relay_env: dict[str, str], browser_binary: str
) -> None:
    files = managed_files
    tracked = files.repo / "tracked.txt"
    tracked.write_text("original\n")
    git(files.repo, "add", tracked.name)
    git(files.repo, "commit", "-qm", "Archive source commit")
    tracked.write_text("local edits\n")
    (files.repo / "local-only").write_text("untracked data\n")

    download_dir = files.paths.config_dir / "downloads"
    download_dir.mkdir()
    with signed_in(files, relay_env, browser_binary) as ui:
        create_project(ui)
        save_worker(ui)
        ui.action("start", project="team", expected_revision=1, operation_id="start-archive")
        assert wait_until(lambda: attempt(ui)["process_state"] == "running", WAIT_S)
        ui.action(
            "notes_add", project="team", title="Portable note", body="Archive preserves Notes"
        )
        ui.click("^dashboard$")
        ui.text("Team status")
        ui.chrome.call(
            "Browser.setDownloadBehavior",
            {
                "behavior": "allow",
                "downloadPath": str(download_dir),
            },
        )
        ui.click(r"^(Save checkpoint|Save project)$", within=".managed")
        ui.text(r"checkpoint.*(saved|created)|(?:saved|created).*checkpoint")
        archive_store = files.paths.state_dir / "archives"
        assert len(list((archive_store / "checkpoints").glob("*.json"))) == 1
        assert not list((archive_store / "exports").glob("*.json"))
        assert not list(download_dir.iterdir())

        ui.click(r"^Export(?: project| archive)?$", within=".managed")
        ui.text("dirty", "untracked", "excluded|not included")
        assert wait_until(lambda: len(list(download_dir.glob("*.json"))) == 1, WAIT_S)
        (archive,) = download_dir.glob("*.json")
        contents = archive.read_bytes()
        (export,) = (archive_store / "exports").glob("*.json")
        assert contents == export.read_bytes()
        assert b"local edits" not in contents
        assert b"untracked data" not in contents
        assert tracked.read_text() == "local edits\n"
        ui.capture("managed-export")

    with (
        restore_target(files) as destination,
        signed_in(destination, relay_env, browser_binary) as ui,
    ):
        ui.click("^dashboard$")
        invalid = download_dir / "invalid.json"
        invalid.write_text("{}")
        ui.upload(invalid)
        ui.click(r"^Restore(?: project| archive)?$", within=".managed")
        ui.text(r"archive|version", within="[role=alert]")
        assert not rows(ui.request("/api/managed")["body"], "projects")
        ui.capture("managed-invalid-archive")

        ui.upload(archive)
        ui.click(r"^Restore(?: project| archive)?$", within=".managed")
        ui.text("unresolved|missing", r"reconcil|approval", r"refs/heads/")
        restored = ui.status()
        assert restored["revision"] == 1
        assert [row["process_state"] for row in rows(restored, "attempts")] == ["lost"]
        assert not list((destination.paths.state_dir / "keepers").rglob("attempt.auth"))
        assert rows(ui.action("notes_list", project="team"), "notes")[0]["title"] == "Portable note"
        ui.capture("managed-restore")


if __name__ == "__main__":
    raise SystemExit(run_daemon_with_offline_workers(Path(sys.argv[1])))
