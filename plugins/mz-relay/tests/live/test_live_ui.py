"""Live: `mz-relay ui` opens its launch page, headless Chrome signs in, and the stream survives
a relayd restart. Run by hand: uv run make live-ui"""

from __future__ import annotations

import contextlib
import os
import pty
import secrets
import signal
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

import pytest
from cdp_pipe import HeadlessChrome
from mz_relay.client import RelayClient
from mz_relay.errors import RelayError
from mz_relay.ids import new_id
from relay_rig import BIN, daemon_pid, paths_in, pull_roster, stop_daemon, wait_until
from test_ui_server import Ui
from test_ui_server import work_ui as work_ui

START_S = 30.0
POLL_S = 0.1
STREAM = "document.querySelector('span.stream')?.textContent ?? ''"
BOARD_READS = "performance.getEntriesByName(location.origin + '/api/ext/board/overview').length"


def shows(chrome: HeadlessChrome, text: str, selector: str = "body") -> bool:
    expression = f"document.querySelector({selector!r})?.textContent.includes({text!r})"
    return chrome.evaluate(expression) is True


def show_tab(chrome: HeadlessChrome, name: str) -> None:
    chrome.evaluate(
        "[...document.querySelectorAll('.tabs button')]"
        f".find(button => button.textContent === {name!r}).click()"
    )


def send_as_user(socket: Path, body: str) -> None:
    relay = RelayClient(socket)
    relay.connect(client="cli")
    try:
        relay.call("send_as_user", {"id": new_id(), "to": "alice", "kind": "inform", "body": body})
    finally:
        relay.close()


@contextlib.contextmanager
def ui_under_a_tty(env: dict[str, str], err: Path) -> Iterator[subprocess.Popen[bytes]]:
    """`mz-relay ui` with a pty as stdin, which its user-command check requires."""
    leader, follower = pty.openpty()
    with err.open("wb") as sink:
        proc = subprocess.Popen(
            [str(BIN), "ui"], stdin=follower, stdout=subprocess.DEVNULL, stderr=sink, env=env
        )
    os.close(follower)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=START_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        os.close(leader)


@pytest.mark.live_ui
def test_the_ui_opens_signs_in_and_reconnects_after_a_relayd_restart(
    chrome_bin: str, relay_home: Path, relay_env: dict[str, str]
) -> None:
    nonce = secrets.token_hex(4)
    paths = paths_in(relay_home)
    roster = pull_roster(relay_home) + '\n[extensions]\nenabled = ["board"]\n'
    paths.roster.write_text(roster, encoding="utf-8")
    opened = relay_home / "opened.txt"
    # webbrowser runs $BROWSER with the address as its one argument.
    recorder = relay_home / "browser.sh"
    recorder.write_text(f'#!/bin/sh\nprintf %s "$1" > {opened}\n', encoding="utf-8")
    recorder.chmod(0o700)
    env = {**relay_env, "BROWSER": str(recorder)}

    with contextlib.ExitStack() as stack:
        stack.callback(stop_daemon, paths.socket)
        err = relay_home / "ui.err"
        ui = stack.enter_context(ui_under_a_tty(env, err))
        assert wait_until(lambda: opened.is_file() and opened.stat().st_size > 0, START_S), (
            f"the browser was never opened; ui exit {ui.poll()}: {err.read_text()}"
        )
        launch = urlparse(opened.read_text(encoding="utf-8"))
        assert launch.scheme == "file"
        assert "token" not in launch.geturl(), "the token must stay out of the browser's argv"
        assert Path(launch.path).stat().st_mode & 0o777 == 0o600

        chrome = HeadlessChrome(chrome_bin, relay_home / "profile", relay_home / "chrome.log")
        stack.callback(chrome.close)
        chrome.navigate(launch.geturl())
        assert wait_until(lambda: chrome.evaluate(STREAM) == "live", START_S, POLL_S), (
            chrome.evaluate("document.body.innerText")
        )
        visited = [entry["url"] for entry in chrome.history()]
        assert not [url for url in visited if "token=" in url], visited

        send_as_user(paths.socket, f"FIRST-{nonce}")
        assert wait_until(lambda: shows(chrome, f"FIRST-{nonce}"), START_S, POLL_S)

        work_reads = "performance.getEntriesByName(location.origin + '/api/work').length"
        assert wait_until(lambda: chrome.evaluate(work_reads) == 1, START_S, POLL_S)

        show_tab(chrome, "board")
        assert wait_until(lambda: chrome.evaluate(BOARD_READS) == 1, START_S, POLL_S)

        before = daemon_pid(paths.socket)
        stop_daemon(paths.socket)
        assert wait_until(lambda: chrome.evaluate(STREAM) == "reconnecting", START_S, POLL_S)
        # The server starts a new relayd when the browser's EventSource comes back, and the
        # page says "live" only after that relayd has answered.
        assert wait_until(lambda: chrome.evaluate(STREAM) == "live", START_S, POLL_S)
        assert wait_until(lambda: chrome.evaluate(work_reads) == 2, START_S, POLL_S)
        assert chrome.evaluate(BOARD_READS) == 1
        after = daemon_pid(paths.socket)
        assert after not in (None, before), f"relayd pid {before} -> {after}"

        show_tab(chrome, "relay")
        send_as_user(paths.socket, f"SECOND-{nonce}")
        assert wait_until(lambda: shows(chrome, f"SECOND-{nonce}"), START_S, POLL_S)

        ui.send_signal(signal.SIGINT)
        assert ui.wait(timeout=START_S) == 0
        assert not Path(launch.path).exists(), "the launch page is deleted on exit"


@pytest.mark.live_ui
def test_work_report_reaches_both_agent_views_and_managed_rows(
    chrome_bin: str, work_ui: Ui, tmp_path: Path
) -> None:
    managed_ready = False

    def managed(action: str, args: Mapping[str, object]) -> dict[str, object]:
        if not managed_ready:
            raise RelayError("managed_setup_required", "Managed mode is disabled")
        if action == "list":
            return {"projects": [{"project_id": "demo", "title": "Demo"}], "watch_seq": 0}
        assert action == "status"
        assert args["project"] == "demo"
        return {
            "project_id": "demo",
            "title": "Demo",
            "revision": 1,
            "watch_seq": 0,
            "workers": [{"worker_id": "carol", "slot_key": "reader", "harness": "opencode"}],
            "attempts": [],
            "tickets": [],
            "reports": [],
            "dispatches": [],
        }

    work_ui.server.cfg = replace(work_ui.server.cfg, managed=managed)
    agent, token = work_ui.agent("carol")
    report = agent.call(
        "work_report", {"token": token, "summary": "Inspecting the diff", "reference": "job-1"}
    )["report"]
    assert isinstance(report, dict)
    chrome = HeadlessChrome(chrome_bin, tmp_path / "profile", tmp_path / "chrome.log")
    with contextlib.closing(chrome):
        chrome.navigate(work_ui.server.url())
        assert wait_until(lambda: shows(chrome, "Inspecting the diff"), 5)
        assert shows(chrome, "alice")
        assert shows(chrome, "job-1")
        updated_at = chrome.evaluate("document.querySelector('.agents time').dateTime")
        assert updated_at == report["updated_at"]

        show_tab(chrome, "dashboard")
        assert wait_until(lambda: shows(chrome, "Check setup", ".dashboard-setup"), 5)
        assert shows(chrome, "Inspecting the diff", "main:not([hidden]) .agents")

        show_tab(chrome, "board")
        assert wait_until(lambda: chrome.evaluate(BOARD_READS) == 1, 5)
        chrome.evaluate("Date.now = () => +new Date() + 61 * 60 * 1000")
        agent.call("work_report", {"token": token, "summary": "Review ready", "reference": "job-2"})
        assert wait_until(lambda: shows(chrome, "Review ready", ".agents .work-report"), 5)
        assert wait_until(lambda: shows(chrome, "Stale", ".agents .work-report"), 5)
        assert chrome.evaluate(BOARD_READS) == 1

        show_tab(chrome, "dashboard")
        managed_ready = True
        chrome.evaluate("document.querySelector('.dashboard-setup button').click()")
        row_report = ".managed-agent-graph .work-report"
        assert wait_until(lambda: shows(chrome, "Review ready", row_report), 5)
        assert shows(chrome, "job-2", row_report)
        assert not shows(chrome, "Offline", row_report)
        agent.close()
        assert wait_until(lambda: shows(chrome, "Offline", row_report), 5)
