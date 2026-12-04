"""Signed-in daemon UI release checks, with offline keepers and a real Chrome."""

from __future__ import annotations

import base64
import json
import os
import pty
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

import pytest
from cdp_pipe import HeadlessChrome
from mz_relay import cli, relayd
from mz_relay.client import RelayClient
from mz_relay.delivery import HarnessAdapter
from mz_relay.errors import DaemonUnavailable
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.driver import ProbeState, wire_items, wire_object, wire_text
from mz_relay.managed.keeper_client import KeeperClient, KeeperPhase, KeeperStatus
from mz_relay.relayd import DaemonConfig
from mz_relay.roster import Harness
from relay_rig import SRC, daemon_pid, paths_in, wait_until
from test_managed_control import (
    ATTEMPT_ENV,
    OPERATOR,
    ManagedFiles,
    call,
    catalog,
    post,
    worker_specs,
)
from test_managed_control import managed_files as managed_files
from test_managed_daemon import OfflineKeeper, dispatch

pytestmark = pytest.mark.live_ui
WAIT_S = 25.0
EDITOR = '[aria-label="Team setup"]'
EDITOR_PROJECT = "demo-editor"
EDITOR_SAVED_REVISION = 6
START = "^Start(?: team)?$"
SAVE = "^Save team$"
EDIT = "^(Edit team|Team setup)$"
RELOAD = r"^(Retry(?: loading team)?|Reload(?: saved)? team|Refresh team)$"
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
            if marker.is_file() and self.attempt.attempt_id in marker.read_text().splitlines():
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

    class OfflineDaemon(relayd.RelayDaemon):
        def __init__(self, cfg: DaemonConfig, adapters: Mapping[Harness, HarnessAdapter]) -> None:
            super().__init__(replace(cfg, keeper_factory=keeper), adapters)

    relay_call = RelayClient.call

    def call_with_outage(
        client: RelayClient, op: str, args: Mapping[str, object], *, timeout_s: float | None = None
    ) -> dict[str, object]:
        unavailable = home / "team-save-unavailable"
        if op == "managed_human" and args.get("action") == "team_save" and unavailable.is_file():
            unavailable.unlink()
            raise DaemonUnavailable("The relay is temporarily unavailable")
        result = relay_call(client, op, args, timeout_s=timeout_s)
        lost_reply = home / "start-lost-reply"
        if op == "managed_human" and args.get("action") == "start" and lost_reply.is_file():
            lost_reply.unlink()
            # Lose the reply after the durable write so the UI must replay the committed operation.
            raise DaemonUnavailable("The relay is temporarily unavailable")
        return result

    with (
        patch.object(relayd, "RelayDaemon", new=OfflineDaemon),
        patch.object(RelayClient, "call", new=call_with_outage),
    ):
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
                f"(window.relayTest?.fetch ?? fetch)({json.dumps(path)}, {json.dumps(options)})"
                ".then(async r => "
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

    def observe_managed_requests(self) -> None:
        self.chrome.evaluate("""
            (() => {
                const trace = window.relayTest = { fetch: fetch.bind(window), requests: [] };
                window.fetch = async (input, init) => {
                    const url = new URL(input, location.href);
                    if (!url.pathname.startsWith('/api/managed')
                        && !url.pathname.startsWith('/api/ext/notes/')) {
                        return trace.fetch(input, init);
                    }
                    const definitions = url.pathname === '/api/managed'
                        && url.searchParams.get('definitions') === '1';
                    const row = {
                        path: url.pathname, query: Object.fromEntries(url.searchParams),
                        method: init?.method ?? 'GET',
                        body: init?.body ? JSON.parse(init.body) : null,
                    };
                    trace.requests.push(row);
                    // Enforce two real backend pages even with a two-worker fixture.
                    if (definitions && trace.splitDefinitions) url.searchParams.set('limit', '1');
                    const key = definitions && row.query.after ? 'definition-page' : url.pathname;
                    if (trace.holdNext === key) {
                        trace.holdNext = null;
                        const reject = await new Promise(resolve => trace.release = resolve);
                        trace.release = null;
                        if (reject) throw new TypeError('Failed to fetch');
                    }
                    if (url.pathname === '/api/managed/team_save' && trace.invalidProfile) {
                        trace.invalidProfile = false;
                        const body = structuredClone(row.body);
                        body.workers[0].profile_id = 'unlisted';
                        init = { ...init, body: JSON.stringify(body) };
                    }
                    const response = await trace.fetch(url, init);
                    row.status = response.status;
                    row.result = await response.clone().json();
                    if (response.ok && url.pathname === '/api/managed/team_save'
                        && trace.holdSnapshotAfterSave) {
                        trace.holdSnapshotAfterSave = false;
                        trace.holdNext = '/api/managed';
                    }
                    if (definitions && row.query.after && trace.mismatchDefinition && response.ok) {
                        trace.mismatchDefinition = false;
                        row.result.revision += 1;
                        return Response.json(row.result);
                    }
                    return response;
                };
            })()
        """)

    def requests(self, path: str) -> list[dict[str, object]]:
        return list(
            map(
                wire_object,
                wire_items(
                    self.chrome.evaluate(
                        f"window.relayTest.requests.filter(row => row.path === {json.dumps(path)})"
                    )
                ),
            )
        )

    def hold_next(self, key: str) -> None:
        self.chrome.evaluate(f"window.relayTest.holdNext = {json.dumps(key)}")

    def await_held(self) -> None:
        self.until("typeof window.relayTest.release === 'function'")

    def release(self, *, fail: bool = False) -> None:
        self.chrome.evaluate(f"window.relayTest.release({json.dumps(fail)})")

    @staticmethod
    def button(label: str, within: str, *, index: int = 0) -> str:
        return (
            f"Array.from(document.querySelector({json.dumps(within)})"
            "?.querySelectorAll('button') ?? []).filter(button => "
            "button.getClientRects().length && "
            f"new RegExp({json.dumps(label)}, 'i').test("
            f"(button.getAttribute('aria-label') || button.textContent).trim()))[{index}]"
        )

    def button_disabled(
        self, label: str, *, within: str = ".managed", allow_absent: bool = False
    ) -> None:
        lookup = self.button(label, within)
        absent = "!button || " if allow_absent else ""
        self.until(
            f"(() => {{ const button = {lookup}; return Boolean({absent}button?.disabled || "
            "button?.getAttribute('aria-disabled') === 'true'); })()"
        )

    def click(
        self, label: str, *, within: str = "body", keyboard: bool = False, index: int = 0
    ) -> None:
        lookup = self.button(label, within, index=index)
        self.until(f"Boolean(({lookup}) && !({lookup}).disabled)")
        if keyboard:
            assert (
                self.chrome.evaluate(
                    f"(() => {{ const button = {lookup}; button.focus(); "
                    "return document.activeElement === button; })()"
                )
                is True
            )
            self.key("Enter", "Enter", 13)
        else:
            self.chrome.evaluate(f"({lookup})?.click()")

    @staticmethod
    def field(label: str, within: str, slot: str | None = None) -> str:
        match_slot = (
            ""
            if slot is None
            else (
                " && Array.from(field.closest('fieldset')?.querySelectorAll('input') ?? [])"
                f".some(input => input.value === {json.dumps(slot)})"
            )
        )
        return (
            f"Array.from(document.querySelector({json.dumps(within)})"
            "?.querySelectorAll('select, input, textarea') ?? []).find(field => "
            "(field.getAttribute('aria-label') || (field.labels?.[0] && "
            "Array.from(field.labels[0].childNodes).filter(node => node !== field)"
            ".map(node => node.textContent).join('').trim())) "
            f"=== {json.dumps(label)}{match_slot})"
        )

    def field_value(self, label: str, value: str, *, slot: str) -> None:
        lookup = self.field(label, EDITOR, slot)
        self.until(self.editor_field_ready(lookup, f"field.value === {json.dumps(value)}"))

    @staticmethod
    def editor_field_ready(lookup: str, condition: str = "true") -> str:
        return (
            f"(() => {{ const field = {lookup}; const rect = field?.getBoundingClientRect(); "
            "return Boolean(rect && rect.width > 0 && rect.height > 0 && "
            "field.checkVisibility({opacityProperty: true, "
            "visibilityProperty: true, contentVisibilityAuto: true}) && "
            "!field.matches(':disabled, [readonly]') && "
            "!field.closest('[inert], [aria-hidden=true], [aria-disabled=true]') && "
            f"({condition})); }})()"
        )

    def focus_editor_field(self, lookup: str) -> None:
        self.until(self.editor_field_ready(lookup))
        self.chrome.evaluate(f"({lookup}).focus()")
        self.until(f"document.activeElement === ({lookup})")

    def key(self, key: str, code: str, virtual_key: int, *, modifiers: int = 0) -> None:
        params = {
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": virtual_key,
            "modifiers": modifiers,
        }
        down = {**params, "type": "rawKeyDown"}
        if key == "Enter":
            # Chrome uses the Enter text event to activate focused buttons.
            down.update(type="keyDown", text="\r", unmodifiedText="\r")
        self.chrome.call("Input.dispatchKeyEvent", down, self.chrome._session)
        self.chrome.call(
            "Input.dispatchKeyEvent", {**params, "type": "keyUp"}, self.chrome._session
        )

    def fill_editor(self, label: str, value: str, *, slot: str | None = None) -> None:
        lookup = self.field(label, EDITOR, slot)
        self.until(
            self.editor_field_ready(
                lookup,
                "field.tagName !== 'SELECT' || Array.from(field.options).some(option => "
                f"option.value === {json.dumps(value)} && !option.hidden && "
                "!option.matches(':disabled'))",
            )
        )
        self.focus_editor_field(lookup)
        if self.chrome.evaluate(f"({lookup}).tagName === 'SELECT'") is True:
            offset = self.chrome.evaluate(
                f"Array.from(({lookup}).options)"
                ".filter(option => !option.hidden && !option.matches(':disabled'))"
                f".findIndex(option => option.value === {json.dumps(value)})"
            )
            assert isinstance(offset, int)
            assert offset >= 0
            self.key("Home", "Home", 36)
            for _ in range(offset):
                self.key("ArrowDown", "ArrowDown", 40)
        else:
            self.key("a", "KeyA", 65, modifiers=2)
            self.chrome.call("Input.insertText", {"text": value}, self.chrome._session)
        self.until(self.editor_field_ready(lookup, f"field.value === {json.dumps(value)}"))

    def fill(self, label: str, value: str, *, within: str, slot: str | None = None) -> None:
        lookup = self.field(label, within, slot)
        self.until(
            f"(() => {{ const field = {lookup}; return Boolean(field && "
            "(field.tagName !== 'SELECT' || Array.from(field.options).some(option => "
            f"option.value === {json.dumps(value)}))); }})()"
        )
        self.chrome.evaluate(
            f"(() => {{ const field = {lookup}; field.value = {json.dumps(value)}; "
            "field.dispatchEvent(new Event(field.tagName === 'SELECT' ? 'change' : 'input', "
            "{bubbles: true})); })()"
        )

    def check(self, label: str) -> None:
        lookup = self.field(label, EDITOR)
        self.until(self.editor_field_ready(lookup, "field.type === 'checkbox'"))
        self.focus_editor_field(lookup)
        if self.chrome.evaluate(f"({lookup}).checked") is True:
            self.key(" ", "Space", 32)
            self.until(self.editor_field_ready(lookup, "!field.checked"))
            self.focus_editor_field(lookup)
        self.key(" ", "Space", 32)
        self.until(self.editor_field_ready(lookup, "field.checked"))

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

    def capture(self, name: str, *, at_top: bool = False) -> None:
        folder = os.environ.get("MZ_RELAY_UI_EVIDENCE_DIR")
        if folder:
            if at_top:
                self.chrome.evaluate("window.scrollTo(0, 0)")
                self.until("window.scrollY === 0")
            result = self.chrome.call("Page.captureScreenshot", session=self.chrome._session)
            (Path(folder) / f"{name}.png").write_bytes(base64.b64decode(wire_text(result["data"])))


class ManagedRelease:
    def __init__(self) -> None:
        self.expected: set[str] = set()
        self.passed: dict[str, int] = {}
        self.skipped: set[str] = set()

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        items = [item for item in session.items if item.path == Path(__file__).resolve()]
        if len(items) != len(REQUIRED) or {item.name for item in items} != REQUIRED:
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
                self.passed[report.nodeid] = self.passed.get(report.nodeid, 0) + 1

    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        if exitstatus or session.config.option.collectonly:
            return
        missing = {node for node in self.expected if self.passed.get(node) != 1} | self.skipped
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
                    "PYTHONPATH": os.pathsep.join(map(str, (SRC, SRC.parent / "tests"))),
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


def worker_definitions(ui: Session, project: str, *, revision: int) -> dict[str, dict[str, object]]:
    query = {"project": project, "definitions": "1", "limit": "1"}
    definitions: dict[str, dict[str, object]] = {}
    while True:
        result = ui.request(f"/api/managed?{urlencode(query)}")
        assert result["status"] == 200
        page = result["body"]
        assert page.keys() == {"project_id", "revision", "workers", "next_cursor"}
        assert page["project_id"] == project
        assert page["revision"] == revision
        for row in rows(page, "workers"):
            definition = wire_object(row["definition"])
            slot = wire_text(definition["slot_key"])
            assert slot not in definitions
            definitions[slot] = definition
        cursor = page["next_cursor"]
        if cursor is None:
            return definitions
        assert cursor != query.get("after")
        query["after"] = wire_text(cursor)


def editor_workers() -> dict[str, dict[str, object]]:
    return {
        "builder": {
            "slot_key": "builder",
            "harness": "opencode",
            "profile_id": "local-builder",
            "role": "Build the feature",
            "grants": {
                "board_read": True,
                "board_write": True,
                "actions": ["claim", "update"],
                "send_peers": ["alice"],
            },
            "workspace": {"mode": "worktree", "base_ref": "HEAD"},
            "guides": ["build-guide.md"],
            "skills": [{"skill_id": "build", "mode": "request", "required": True}],
            "initial_prompt": "Run the build checks.",
        },
        "reviewer": {
            "slot_key": "reviewer",
            "harness": "codex",
            "profile_id": "codex",
            "role": "Review the feature",
            "grants": {
                "board_read": True,
                "board_write": True,
                "actions": ["review"],
                "send_peers": [],
            },
            "workspace": {"mode": "current", "base_ref": None},
            "guides": ["review-guide.md"],
            "skills": [{"skill_id": "review", "mode": "preload", "required": True}],
            "initial_prompt": "Read the acceptance criteria first.",
        },
    }


def configure_editor_workers(files: ManagedFiles) -> None:
    home = files.paths.config_dir
    worktrees = files.paths.state_dir / "worktrees"
    worktrees.mkdir(mode=0o700)
    info = worktrees.stat()
    assert info.st_uid == os.getuid()
    assert stat.S_IMODE(info.st_mode) == 0o700
    resources = home / "resources"
    for skill in ("build", "review"):
        folder = resources / skill
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(f"# Offline {skill} skill\n")
        (resources / f"{skill}-guide.md").write_text(f"# Offline {skill} guide\n")
    roots = json.dumps([str(resources)])
    files.edit_config(
        "[repositories]", f"guide_roots = {roots}\nskill_roots = {roots}\n[repositories]"
    )
    config = files.config.read_text()
    profile = config.split("[profiles.opencode]\n", 1)[1].split("\n[", 1)[0]
    files.config.write_text(f"{config}\n[profiles.local-builder]\n{profile}\n")


def editor_create(ui: Session, files: ManagedFiles, project: str) -> None:
    ui.click(EDIT, within=".managed", keyboard=True)
    ui.focus_editor_field(ui.button("^Add worker$", EDITOR))
    ui.key("Enter", "Enter", 13)
    ui.fill_editor("Slot", "builder")
    ui.fill_editor("Harness", "opencode")
    ui.fill_editor("Profile", "local-builder")
    ui.fill_editor("Role", "Initial builder")
    for grant in ("Board read", "Board write", "Claim", "Update"):
        ui.check(grant)
    ui.fill_editor("Send peers", "alice")
    ui.fill_editor("Workspace mode", "worktree")
    ui.fill_editor("Base ref", "HEAD")
    ui.fill_editor("Guides", "build-guide.md")
    ui.focus_editor_field(ui.button("^Add skill$", EDITOR))
    ui.key("Enter", "Enter", 13)
    ui.fill_editor("Skill ID", "build")
    ui.fill_editor("Skill mode", "request")
    ui.check("Required")
    ui.fill_editor("Initial prompt", "Run the build checks.")
    ui.button_disabled(START)

    path = "/api/managed/team_save"
    ui.chrome.evaluate("window.relayTest.invalidProfile = true")
    ui.click(SAVE, within=EDITOR)
    ui.text("unknown local harness profile", within='[role="alert"]')
    (denied,) = ui.requests(path)
    assert denied["status"] == 403
    assert wire_object(denied["result"])["error"] == {
        "code": "managed_config_invalid",
        "message": "unknown local harness profile",
    }
    assert ui.status(project)["revision"] == 0
    assert worker_definitions(ui, project, revision=0) == {}

    (files.paths.config_dir / "team-save-unavailable").touch()
    ui.click(SAVE, within=EDITOR)
    ui.text(r"temporarily unavailable|outcome unknown", within='[role="alert"]')
    unavailable = ui.requests(path)[1]
    assert unavailable["status"] == 503
    assert wire_object(wire_object(unavailable["result"])["error"])["code"] == "daemon_unavailable"
    ui.hold_next(path)
    ui.click("^Retry(?: save)?$", within=".managed")
    ui.await_held()
    assert ui.requests(path)[2]["body"] == unavailable["body"]
    ui.text(r"saving|save in progress", within=".managed")
    ui.button_disabled(START)
    assert not ui.requests("/api/managed/start")
    ui.fill("Project", "other", within=".managed")
    ui.fill("Project", project, within=".managed")
    ui.click(EDIT, within=".managed")
    ui.until(ui.editor_field_ready(ui.button("^Add worker$", EDITOR)))
    ui.release(fail=True)
    ui.text(r"network|fetch|could not|unknown", within='[role="alert"]')
    ui.click("^Retry(?: save)?$", within=".managed")
    assert wait_until(lambda: ui.status(project)["revision"] == 1, WAIT_S)
    attempts = ui.requests(path)
    assert len(attempts) == 4
    assert attempts[3]["body"] == unavailable["body"]
    saved = worker_definitions(ui, project, revision=1)
    expected = {**editor_workers()["builder"], "role": "Initial builder"}
    assert saved == {"builder": expected}
    assert wire_object(attempts[3]["body"])["workers"] == [expected]
    ui.text("Team saved at revision 1", within=".managed")
    ui.text(r"saved team changed", within=EDITOR)
    ui.button_disabled(START)
    assert not ui.requests("/api/managed/start")
    ui.click(RELOAD, within=EDITOR)
    ui.field_value("Role", "Initial builder", slot="builder")


def editor_round_trip(ui: Session, files: ManagedFiles) -> None:
    project = EDITOR_PROJECT
    create_project(ui, project, "Editor project")
    ui.fill("Project", project, within=".managed")
    editor_create(ui, files, project)

    seeded = editor_workers()
    seeded["reviewer"]["guides"] = ["review-guide.md", "review-guide.md"]
    ui.action(
        "team_save",
        project=project,
        expected_revision=1,
        operation_id="seed-editor-team",
        workers=list(seeded.values()),
    )
    assert worker_definitions(ui, project, revision=2) == seeded
    ui.button_disabled(START)
    ui.text(r"saved team changed", within=EDITOR)
    assert all("definition" not in row for row in rows(ui.status(project), "workers"))
    ui.click("^relay$", within="nav[aria-label=Views]")
    ui.click("^dashboard$", within="nav[aria-label=Views]")
    ui.fill("Project", project, within=".managed")
    ui.chrome.evaluate("window.relayTest.splitDefinitions = true")
    ui.hold_next("definition-page")
    ui.click(EDIT, within=".managed")
    ui.await_held()
    ui.button_disabled(SAVE, within=EDITOR, allow_absent=True)
    ui.release(fail=True)
    ui.text(r"network|fetch|could not|failed", within='[role="alert"]')
    ui.button_disabled(SAVE, within=EDITOR, allow_absent=True)
    assert len(ui.requests("/api/managed/team_save")) == 4
    ui.chrome.evaluate("window.relayTest.mismatchDefinition = true")
    ui.click(RELOAD, within=".managed")
    ui.until("window.relayTest.mismatchDefinition === false")
    ui.text(r"revision|changed|incomplete", within='[role="alert"]')
    ui.button_disabled(SAVE, within=EDITOR, allow_absent=True)
    ui.hold_next("definition-page")
    ui.click(RELOAD, within=".managed")
    ui.await_held()
    ui.button_disabled(SAVE, within=EDITOR, allow_absent=True)
    stale_page = [
        row
        for row in ui.requests("/api/managed")
        if wire_object(row["query"]).get("definitions") == "1"
        and wire_object(row["query"]).get("after")
        and "status" not in row
    ][-1]
    stale_cursor = wire_text(wire_object(stale_page["query"])["after"])
    assert stale_cursor.startswith("2:")
    cursor_prompt = "Check the latest acceptance criteria before review."
    after_cursor_change = {
        **seeded,
        "reviewer": {
            **seeded["reviewer"],
            "role": "Review the current plan",
            "initial_prompt": cursor_prompt,
        },
    }
    ui.action(
        "team_save",
        project=project,
        expected_revision=2,
        operation_id="peer-cursor-update",
        workers=list(after_cursor_change.values()),
    )
    ui.release()
    ui.text(r"conflict|revision.*changed|changed.*revision", within='[role="alert"]')
    (refused_page,) = [
        row
        for row in ui.requests("/api/managed")
        if wire_object(row["query"]).get("after") == stale_cursor and row.get("status") == 409
    ]
    assert wire_object(wire_object(refused_page["result"])["error"])["code"] == "conflict"
    ui.button_disabled(SAVE, within=EDITOR, allow_absent=True)
    assert len(ui.requests("/api/managed/team_save")) == 4
    ui.hold_next("definition-page")
    ui.click(RELOAD, within=".managed")
    ui.await_held()
    ui.button_disabled(SAVE, within=EDITOR, allow_absent=True)
    ui.release()
    for slot, definition in after_cursor_change.items():
        ui.field_value("Role", wire_text(definition["role"]), slot=slot)
    ui.field_value("Initial prompt", cursor_prompt, slot="reviewer")
    pages = [
        row
        for row in ui.requests("/api/managed")
        if wire_object(row["query"]).get("project") == project
        and wire_object(row["query"]).get("definitions") == "1"
        and row.get("status") == 200
    ]
    first, later = pages[-2:]
    assert first["method"] == later["method"] == "GET"
    assert wire_object(later["query"])["after"] == wire_object(first["result"])["next_cursor"]
    assert wire_object(first["result"])["revision"] == wire_object(later["result"])["revision"] == 3

    ui.fill_editor("Role", "Build and verify", slot="builder")
    ui.button_disabled(START)
    path = "/api/managed/team_save"
    ui.hold_next(path)
    ui.click(SAVE, within=EDITOR)
    ui.await_held()
    ui.text(r"saving|save in progress", within=".managed")
    ui.button_disabled(SAVE, within=EDITOR)
    outgoing = wire_object(ui.requests(path)[-1]["body"])
    assert outgoing["expected_revision"] == 3
    submitted = {worker["slot_key"]: worker for worker in rows(outgoing, "workers")}
    assert submitted["reviewer"]["initial_prompt"] == cursor_prompt
    peer = {
        **after_cursor_change,
        "reviewer": {**after_cursor_change["reviewer"], "initial_prompt": "Peer update"},
    }
    ui.action(
        "team_save",
        project=project,
        expected_revision=3,
        operation_id="peer-editor-update",
        workers=list(peer.values()),
    )
    ui.release()
    ui.text(r"conflict|revision.*changed|changed.*revision", within='[role="alert"]')
    stale = ui.requests(path)[-1]
    assert stale["status"] == 409
    assert wire_object(stale["body"])["expected_revision"] == 3
    assert worker_definitions(ui, project, revision=4) == peer

    ui.click(RELOAD, within=".managed")
    ui.field_value("Role", "Build the feature", slot="builder")
    ui.fill_editor("Role", "Build and verify", slot="builder")
    ui.chrome.evaluate("window.relayTest.holdSnapshotAfterSave = true")
    ui.click(SAVE, within=EDITOR)
    ui.await_held()
    final = wire_object(ui.requests(path)[-1]["body"])
    assert final["expected_revision"] == 4
    assert final["operation_id"] != wire_object(stale["body"])["operation_id"]
    saved = {**peer, "builder": {**peer["builder"], "role": "Build and verify"}}
    assert worker_definitions(ui, project, revision=5) == saved
    ui.fill_editor("Role", "Build, verify, and report", slot="builder")
    ui.release()
    ui.click(SAVE, within=EDITOR)
    ui.text(f"Team saved at revision {EDITOR_SAVED_REVISION}", within=".managed")
    subsequent = wire_object(ui.requests(path)[-1]["body"])
    assert subsequent["expected_revision"] == 5
    assert subsequent["operation_id"] != final["operation_id"]
    expected = {**peer, "builder": {**peer["builder"], "role": "Build, verify, and report"}}
    assert worker_definitions(ui, project, revision=EDITOR_SAVED_REVISION) == expected


def start_saved_editor_team(ui: Session, files: ManagedFiles) -> None:
    path = "/api/managed/start"
    (files.paths.config_dir / "start-lost-reply").touch()
    ui.click(START, within=".managed", keyboard=True)
    ui.text(r"temporarily unavailable|outcome unknown", within='[role="alert"]')
    (original,) = ui.requests(path)
    assert original["status"] == 503
    assert wire_object(wire_object(original["result"])["error"])["code"] == "daemon_unavailable"
    request = wire_object(original["body"])
    operation_id = wire_text(request["operation_id"])
    assert operation_id
    assert request == {
        "project": EDITOR_PROJECT,
        "expected_revision": EDITOR_SAVED_REVISION,
        "operation_id": operation_id,
    }

    committed = rows(ui.status(EDITOR_PROJECT), "attempts")
    assert len(committed) == 2
    ui.click("^Retry(?: start(?: team)?)?$", within=".managed")
    ui.until(
        "window.relayTest.requests.some(row => "
        "row.path.endsWith('/start') && row.status === 200 && row.result)"
    )
    _, replay = ui.requests(path)
    assert original["method"] == replay["method"] == "POST"
    assert replay["body"] == original["body"]
    receipt = wire_object(replay["result"])
    jobs = set(wire_items(receipt["jobs"]))
    assert len(jobs) == 2
    assert jobs == {item["job_id"] for item in committed}
    assert [item["attempt_id"] for item in rows(ui.status(EDITOR_PROJECT), "attempts")] == [
        item["attempt_id"] for item in committed
    ]
    assert all(item["revision"] == EDITOR_SAVED_REVISION for item in committed)


def restart_second_editor_worker(ui: Session, files: ManagedFiles, width: int) -> None:
    assert wait_until(
        lambda: (
            [row["process_state"] for row in rows(ui.status(EDITOR_PROJECT), "attempts")]
            == ["running", "running"]
        ),
        WAIT_S,
    )
    first, second = rows(ui.status(EDITOR_PROJECT), "attempts")
    old_id = wire_text(second["attempt_id"])
    marker = files.paths.config_dir / "exited-attempt"
    marker.write_text("\n".join(wire_text(row["attempt_id"]) for row in (first, second)))
    assert wait_until(
        lambda: (
            [row["process_state"] for row in rows(ui.status(EDITOR_PROJECT), "attempts")]
            == ["exited", "exited"]
        ),
        WAIT_S,
    )
    restart = "^Restart(?: worker)?$"
    dialog = 'dialog[open], [role="dialog"], [role="alertdialog"]'
    path = "/api/managed/restart"
    ui.click(restart, within=".managed", keyboard=True, index=1)
    ui.text(old_id, rf"revision\s+{EDITOR_SAVED_REVISION}\b", within=dialog)
    assert not ui.requests(path)
    ui.until("document.documentElement.scrollWidth <= window.innerWidth")
    ui.capture(f"managed-restart-{width}")
    ui.click("^Cancel$", within=dialog, keyboard=True)
    ui.until("/restart/i.test(document.activeElement?.textContent ?? '')")
    assert not ui.requests(path)
    ui.click(restart, within=".managed", keyboard=True, index=1)
    ui.text(old_id, rf"revision\s+{EDITOR_SAVED_REVISION}\b", within=dialog)
    assert not ui.requests(path)
    ui.click("^(Confirm restart|Restart worker|Restart)$", within=dialog, keyboard=True)
    ui.until("window.relayTest.requests.some(row => row.path.endsWith('/restart') && row.result)")
    (approved,) = ui.requests(path)
    assert approved["method"] == "POST"
    assert approved["status"] == 200
    approval = wire_object(approved["body"])
    assert wire_text(approval.pop("approval_id"))
    assert approval == {
        "project": EDITOR_PROJECT,
        "worker_id": second["worker_id"],
        "attempt_id": old_id,
        "expected_revision": EDITOR_SAVED_REVISION,
    }
    untouched, replacement = rows(ui.status(EDITOR_PROJECT), "attempts")
    for field in ("worker_id", "attempt_id", "job_id"):
        assert untouched[field] == first[field]
    assert untouched["process_state"] == "exited"
    assert replacement["worker_id"] == second["worker_id"]
    assert replacement["attempt_id"] != old_id
    assert replacement["revision"] == EDITOR_SAVED_REVISION
    assert replacement["job_id"] != second["job_id"]
    assert replacement["job_id"] == wire_object(approved["result"])["job_id"]
    ui.capture(f"managed-dashboard-{width}")


@pytest.mark.parametrize("width", [1280, 390], ids=["desktop", "narrow"])
def test_signed_in_team_activity_and_recovery(
    managed_files: ManagedFiles, relay_env: dict[str, str], browser_binary: str, width: int
) -> None:
    files = managed_files
    configure_editor_workers(files)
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

        ui.until(
            "document.querySelector('main:not([hidden])')?.classList.contains('view-dashboard')"
        )
        ui.click("^Held for you", within=".app-header", keyboard=True)
        ui.until("document.activeElement?.id === 'held-for-you'")
        ui.until("document.documentElement.scrollWidth <= window.innerWidth")
        ui.observe_managed_requests()
        ui.click("^dashboard$", within="nav[aria-label=Views]")
        editor_round_trip(ui, files)
        start_saved_editor_team(ui, files)
        restart_second_editor_worker(ui, files, width)
        ui.fill("Project", "team", within=".managed")
        ui.text("Recent activity", "Team status", "Board context", "Implement")
        ui.click(START, within=".managed", keyboard=True)
        ui.text(
            r"Process\s+Running", r"Presence\s+Offline", r"Job\s+Running", within=".managed-team"
        )
        current = attempt(ui)
        worker_id = wire_text(current["worker_id"])
        ref = AttemptRef(worker_id, wire_text(current["attempt_id"]))
        auth = KeeperClient(files.paths.state_dir / "keepers", ref).auth_file
        assert auth.is_file()

        with (
            files.mcp(
                relay_env, name=worker_id, harness="opencode", **{ATTEMPT_ENV: str(auth)}
            ) as worker,
            files.mcp(files.orchestrator(relay_env)) as controller,
        ):
            assert {"board_claim", "board_update"} <= catalog(worker)
            assert "project_status" in catalog(controller)
            assert all(
                "definition" not in row
                for row in rows(call(controller, "project_status", project="team"), "workers")
            )
            worker.tool("peers")
            ui.text(r"Presence\s+Online", r"Job\s+Succeeded", within=".managed-team")
            sent = dispatch(controller, worker_id, ticket)
            ui.text("Delivered", "Awaiting acknowledgement", within=".managed-activity")
            trace = '[aria-label="Selected handoff"]'
            ui.text("Implement", "opencode", "Delivered", "Awaiting acknowledgement", within=trace)
            ui.until(f"!!document.querySelector('{trace} [title={json.dumps(worker_id)}]')")
            ui.until("document.fonts.check('700 20px Archivo')")
            assert (
                ui.await_js(
                    "fetch('/static/archivo-700-latin.woff2').then(r => "
                    "r.ok && r.headers.get('Content-Type') === 'font/woff2')"
                )
                is True
            )
            ui.until("document.documentElement.scrollWidth <= window.innerWidth")
            ui.capture(f"agent-trace-dashboard-{width}", at_top=True)
            worker.tool("ack", id=wire_text(sent["message_id"]))
            ui.text(r"\bAcked\b", r"\bAcknowledged\b", within=trace)
            worker.tool("board_claim", id=ticket)
            ui.text("In progress", within=".managed-board")
            worker.tool("board_update", id=ticket, state="review", note="Offline worker report")
            ui.text("Offline worker report", within=".managed-activity")
            ui.text("Review", within=".managed-board")

        ui.click("^Implement$", within=".managed-board")
        ui.text("Offline worker report", within=f'[aria-label="Task {ticket}"]')
        ui.until("document.querySelector('.board select[aria-label=Project]')?.value === 'team'")
        ui.until("document.documentElement.scrollWidth <= window.innerWidth")
        ui.capture(f"agent-trace-board-{width}", at_top=True)
        drawer = f'[aria-label="Task {ticket}"]'
        card = f'.board button[data-ticket="{ticket}"]'
        with files.client() as operator:
            operator.call(
                "ext_human",
                {
                    "ext": "board",
                    "action": "approve",
                    "args": {"id": ticket},
                    "operator_credential": OPERATOR,
                },
            )
        ui.click("^Archive task$", within=drawer, keyboard=True)
        ui.until(f"!document.querySelector({json.dumps(card)})")
        ui.click("^Archived$", within=".board", keyboard=True)
        ui.click("Implement", within=".board .columns", keyboard=True)
        ui.text("Offline worker report", within=drawer)
        ui.click("^Restore task$", within=drawer, keyboard=True)
        ui.until(f"!document.querySelector({json.dumps(card)})")
        ui.click("^Archived$", within=".board", keyboard=True)
        ui.click("Implement", within=".board .columns", keyboard=True)
        ui.text("Offline worker report", within=drawer)
        ui.click("^dashboard$", within="nav[aria-label=Views]")
        stats = "#dashboard-statistics"
        ui.fill("Statistics project", "team", within=stats)
        ui.click("^Done", within=stats, keyboard=True)
        ui.text("Offline worker report", within=drawer)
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
        ui.until("window.relayTest.requests.some(row => row.path === '/api/managed/notes_list')")
        lists = ui.requests("/api/managed/notes_list")
        assert lists
        assert all(
            row["method"] == "POST" and wire_object(row["body"])["project"] == "other"
            for row in lists
        )
        ui.click("^Add note$", within="main:not([hidden])")
        ui.text("Other project note")
        (added,) = ui.requests("/api/managed/notes_add")
        assert added["method"] == "POST"
        assert wire_object(added["body"])["project"] == "other"
        assert wire_object(added["body"])["title"] == "Other project note"
        assert ui.chrome.evaluate("document.body.innerText.includes('Team only note')") is False
        other_notes = rows(ui.action("notes_list", project="other"), "notes")
        assert [note["title"] for note in other_notes] == ["Other project note"]
        ui.click("^Delete(?: note)?$", within="main:not([hidden])")
        ui.until("!document.body.innerText.includes('Other project note')")
        (removed,) = ui.requests("/api/managed/notes_delete")
        assert removed["method"] == "POST"
        assert wire_object(removed["body"])["id"] == other_notes[0]["id"]
        assert not rows(ui.action("notes_list", project="other"), "notes")
        assert (
            rows(ui.action("notes_list", project="team"), "notes")[0]["title"] == "Team only note"
        )
        for action in ("list", "add", "delete"):
            assert not ui.requests(f"/api/ext/notes/{action}")
        ui.click("^notes$", within="nav[aria-label=Views]")
        ui.text("Team only note")
        ui.until("document.documentElement.scrollWidth <= window.innerWidth")
        ui.capture(f"agent-trace-notes-{width}", at_top=True)

        ui.click("^relay$", within="nav[aria-label=Views]")
        ui.fill("To", "alice", within=".composer")
        ui.fill("Message", "Please review the latest ticket report.", within=".composer")
        ui.click("^Send$", within=".composer", keyboard=True)
        ui.click(r"you\s*→\s*alice", within=".relay-view .messages", keyboard=True)
        ui.text("Message status", "queued", within=".relay-view .message-trace")
        ui.text(r"alice\s+offline", within=".relay-view .agents")
        ui.until("""
            (() => {
              const form = document.querySelector('.composer');
              const edge = form.getBoundingClientRect().right;
              return Array.from(form.elements).every(
                (control) => control.getBoundingClientRect().right <= edge + 1
              );
            })()
        """)
        ui.until("document.documentElement.scrollWidth <= window.innerWidth")
        ui.capture(f"agent-trace-relay-{width}", at_top=True)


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
        assert (
            ui.request("/api/managed?project=team&definitions=1", signed_in=False)["status"] == 401
        )
        assert ui.request("/api/managed/create", create, signed_in=False)["status"] == 401
        injected = ui.request("/api/managed/create", {**create, "operator_credential": "fixture"})
        assert injected["status"] == 400
        assert injected["body"]["error"] == {
            "code": "refused",
            "message": "invalid managed UI arguments",
        }
        assert not rows(ui.request("/api/managed")["body"], "projects")
        assert {r["alias"] for r in rows(ui.action("repositories"), "repositories")} == {"local"}
        assert {p["id"] for p in rows(ui.action("profiles"), "profiles")} == {
            harness.value for harness in Harness
        }

        for alias, status, code, message in (
            ("unlisted", 403, "managed_config_invalid", "unknown local repository alias"),
            (str(managed_files.repo), 400, "invalid_args", "invalid repository alias"),
        ):
            denied = ui.request("/api/managed/create", {**create, "repo_alias": alias})
            assert denied["status"] == status
            assert denied["body"]["error"] == {"code": code, "message": message}
            assert not rows(ui.request("/api/managed")["body"], "projects")
        receipt = ui.action("create", **create)
        assert ui.action("create", **create) == receipt
        assert ui.request("/api/managed/create", {**create, "title": "Changed"})["status"] == 409

        workers = worker_specs((Harness.OPENCODE,))
        save = {"project": "team", "expected_revision": 0, "operation_id": "save-team-0"}
        for profile, status, code, message in (
            ("unlisted", 403, "managed_config_invalid", "unknown local harness profile"),
            (
                "codex",
                403,
                "managed_config_invalid",
                "profile harness does not match worker harness",
            ),
            ("/bad/profile", 400, "invalid_args", "invalid managed worker specification"),
        ):
            invalid_workers = [{**workers[0], "profile_id": profile}]
            denied = ui.request("/api/managed/team_save", {**save, "workers": invalid_workers})
            assert denied["status"] == status
            assert denied["body"]["error"] == {"code": code, "message": message}
            assert worker_definitions(ui, "team", revision=0) == {}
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
        ui.until("Boolean(document.querySelector('.managed-archive summary'))")
        assert ui.chrome.evaluate("document.querySelector('.managed-archive').open") is False
        ui.chrome.evaluate("document.querySelector('.managed-archive summary').focus()")
        ui.key("Enter", "Enter", 13)
        ui.until("document.querySelector('.managed-archive').open")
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
        ui.until("Boolean(document.querySelector('.managed-archive summary'))")
        ui.chrome.evaluate("document.querySelector('.managed-archive summary').click()")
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
