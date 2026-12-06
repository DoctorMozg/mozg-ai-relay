"""Live: `mz-relay ui` opens its launch page, headless Chrome signs in, and the stream survives
a relayd restart. Run by hand: uv run make live-ui"""

from __future__ import annotations

import contextlib
import os
import pty
import secrets
import signal
import subprocess
import time
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

import pytest
from cdp_pipe import HeadlessChrome
from mz_relay.client import RelayClient
from mz_relay.errors import RelayError
from mz_relay.human_decisions import DecisionAnswer, DecisionRequest
from mz_relay.ids import new_id
from mz_relay.store import Store
from relay_rig import BIN, daemon_pid, paths_in, pull_roster, stop_daemon, wait_until
from test_ui_server import Ui, configure_project_operator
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
    roster = pull_roster(relay_home) + '\n[extensions]\nenabled = ["board", "notes"]\n'
    paths.roster.write_text(roster, encoding="utf-8")
    configure_project_operator(paths)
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
        decision_reads = (
            "performance.getEntriesByName(location.origin + '/api/managed/decision_list').length"
        )
        assert wait_until(lambda: chrome.evaluate(f"{decision_reads} > 0") is True, START_S)
        prior_decision_reads = chrome.evaluate(decision_reads)
        assert isinstance(prior_decision_reads, int)

        before = daemon_pid(paths.socket)
        stop_daemon(paths.socket)
        assert wait_until(lambda: chrome.evaluate(STREAM) == "reconnecting", START_S, POLL_S)
        # The server starts a new relayd when the browser's EventSource comes back, and the
        # page says "live" only after that relayd has answered.
        assert wait_until(lambda: chrome.evaluate(STREAM) == "live", START_S, POLL_S)
        assert wait_until(lambda: chrome.evaluate(work_reads) == 2, START_S, POLL_S)
        assert wait_until(
            lambda: chrome.evaluate(f"{decision_reads} > {prior_decision_reads}") is True, START_S
        )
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


@pytest.mark.live_ui
def test_held_decision_appears_in_browser_after_requester_disconnects(
    chrome_bin: str, work_ui: Ui, tmp_path: Path
) -> None:
    with contextlib.closing(
        work_ui.post("/api/ext/board/create_project", {"name": "team", "zone": "personal"})
    ) as created:
        assert created.status == 200
    requester, token = work_ui.agent("alice")
    requester.call(
        "ext_call",
        {
            "token": token,
            "tool": "board_post",
            "args": {
                "project": "team",
                "title": "Release candidate",
                "body": "Review the candidate",
                "acceptance": "Record the release decision.",
            },
        },
    )
    requester.close()
    legacy_hold = work_ui.agent_send("carol", "alice")
    work_ui.clients[-1].close()

    approval: Mapping[str, object] = {
        "operation_id": "release",
        "kind": "approval",
        "question": "Deploy this revision?",
    }
    requests: list[Mapping[str, object]] = [
        approval,
        {
            "operation_id": "color",
            "kind": "choice",
            "question": "Which color?",
            "choices": ["Staging blue", "Production green"],
        },
        {"operation_id": "when", "kind": "clarification", "question": "When should we retry?"},
        {**approval, "operation_id": "separate-release", "question": "Deploy to staging?"},
    ]
    page_cursors: list[int] = []
    answers: list[int] = []
    lookups: list[int] = []
    chrome = HeadlessChrome(chrome_bin, tmp_path / "profile", tmp_path / "chrome.log")
    with contextlib.closing(Store(work_ui.paths.db)) as store, contextlib.closing(chrome):

        def managed(action: str, args: Mapping[str, object]) -> dict[str, object]:
            if action == "decision_list":
                after = args.get("after", 0)
                assert isinstance(after, int)
                page_cursors.append(after)
                page = store.decisions.pending(after, 1)
                rows = page["decisions"]
                assert isinstance(rows, list)
                # Exercise the projected wire fields independently of dispatch authorization.
                for row in rows:
                    if row["operation_id"] == "release":
                        row["dispatch"] = {
                            "action": "project_dispatch",
                            "worker_id": "mz-reviewer",
                            "attempt_id": "attempt-7",
                        }
                    elif row["operation_id"] == "separate-release":
                        row["dispatch"] = {"action": "project_dispatch", "worker_id": "mz-staging"}
                return page
            if action in {"decision_answer", "decision_result"}:
                decision_id = args["id"]
                assert isinstance(decision_id, int)
                if action == "decision_result":
                    lookups.append(decision_id)
                    return store.decisions.result_by_id(decision_id)
                answers.append(decision_id)
                answer = DecisionAnswer.parse(
                    str(args["status"]), args.get("answer"), args.get("reason")
                )
                return store.decisions.answer(decision_id, answer, time.time(), operator="user")
            raise AssertionError(f"unexpected managed action: {action}")

        work_ui.server.cfg = replace(work_ui.server.cfg, managed=managed)
        resize_browser(chrome, 1280)
        chrome.navigate(work_ui.server.url())
        assert wait_until(lambda: chrome.evaluate(STREAM) == "live", 5)
        show_tab(chrome, "board")
        assert wait_until(lambda: chrome.evaluate(BOARD_READS) == 1, 5)
        decisions = [
            store.decisions.submit(
                "alice",
                DecisionRequest.parse(
                    {
                        "ticket": "team-1",
                        "context": "Checks passed on the candidate.",
                        **request,
                    }
                ),
                time.time(),
            )
            for request in requests
        ]
        assert wait_until(lambda: shows(chrome, "Deploy this revision?", ".decision-request"), 5)
        assert wait_until(lambda: decisions[-2]["id"] in page_cursors, 5)
        assert chrome.evaluate(BOARD_READS) == 1
        show_tab(chrome, "relay")
        assert shows(chrome, "alice", ".decision-request")
        assert shows(chrome, "Checks passed on the candidate.", ".decision-request")
        dispatch = ".decision-request .decision-dispatch"
        dispatch_count = f"document.querySelectorAll({dispatch!r}).length"
        assert wait_until(lambda: chrome.evaluate(dispatch_count) == 2, 5)
        for value in ("project_dispatch", "team", "mz-reviewer", "attempt-7", "release"):
            assert shows(chrome, value, dispatch)
        staging = f"{decision_row('Deploy to staging?')}.querySelector('.decision-dispatch')"
        assert chrome.evaluate(f"{staging}.textContent.includes('mz-staging')") is True
        assert chrome.evaluate(f"{staging}.textContent.includes('Attempt')") is False
        click_decision_button(chrome, "Deploy this revision?", "team-1")
        assert wait_until(
            lambda: shows(chrome, "Release candidate", 'aside[aria-label="Task team-1"]'), 5
        )
        show_tab(chrome, "relay")

        resize_browser(chrome, 390)
        assert chrome.evaluate("innerWidth") == 390
        assert chrome.evaluate("document.documentElement.scrollWidth <= innerWidth") is True
        assert chrome.evaluate("document.querySelectorAll('.decision-request').length") == 4
        assert (
            chrome.evaluate("""(() => {
            const fetchResponse = window.fetch;
            window.fetch = async (...args) => {
                const response = await fetchResponse(...args);
                if (args[0] === '/api/managed/decision_answer' && !window.lostAnswer) {
                    window.lostAnswer = true;
                    throw new TypeError('Fixture dropped the committed response');
                }
                return response;
            };
            return true;
        })()""")
            is True
        )
        click_decision_button(chrome, "Deploy this revision?", "Deny…")
        change_decision_input(chrome, "Deploy this revision?", "textarea", "Wait for review.")
        click_decision_button(chrome, "Deploy this revision?", "Deny")
        assert wait_until(lambda: shows(chrome, "Denied", ".decision-receipt"), 5)
        assert shows(chrome, "Wait for review.", ".decision-receipt")
        assert answers == [decisions[0]["id"]]
        assert lookups == [decisions[0]["id"]]

        change_decision_input(chrome, "Which color?", "select", "Production green")
        click_decision_button(chrome, "Which color?", "Submit answer")
        change_decision_input(chrome, "When should we retry?", "textarea", "After review.")
        click_decision_button(chrome, "When should we retry?", "Submit answer")
        click_decision_button(chrome, "Deploy to staging?", "Approve")
        count = "document.querySelectorAll('.decision-request').length"
        assert wait_until(lambda: chrome.evaluate(count) == 0, 5)
        color = store.decisions.result("alice", "team", "color")
        when = store.decisions.result("alice", "team", "when")
        release = store.decisions.result("alice", "team", "separate-release")
        assert (color["status"], color["answer"]) == ("answered", "Production green")
        assert (when["status"], when["answer"]) == ("answered", "After review.")
        assert release["status"] == "approved"
        assert work_ui.query("message", {"source": "carol", "id": legacy_hold})["status"] == "held"


def resize_browser(chrome: HeadlessChrome, width: int) -> None:
    targets = chrome.call("Target.getTargets")["targetInfos"]
    page = next(target for target in targets if target["type"] == "page")
    session = chrome.call("Target.attachToTarget", {"targetId": page["targetId"], "flatten": True})
    chrome.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": width, "height": 850, "deviceScaleFactor": 1, "mobile": False},
        str(session["sessionId"]),
    )


def decision_row(question: str) -> str:
    return (
        "[...document.querySelectorAll('.decision-request')]"
        f".find(row => row.innerText.includes({question!r}))"
    )


def click_decision_button(chrome: HeadlessChrome, question: str, label: str) -> None:
    assert (
        chrome.evaluate(f"""(() => {{
        const button = [...{decision_row(question)}.querySelectorAll('button')]
            .find(button => button.textContent.trim() === {label!r});
        if (!button || button.disabled) return false;
        button.click();
        return true;
    }})()""")
        is True
    )


def change_decision_input(chrome: HeadlessChrome, question: str, selector: str, value: str) -> None:
    assert (
        chrome.evaluate(f"""(() => {{
        const field = {decision_row(question)}.querySelector({selector!r});
        field.value = {value!r};
        const event = field.matches('select') ? 'change' : 'input';
        field.dispatchEvent(new Event(event, {{ bubbles: true }}));
        return field.value === {value!r};
    }})()""")
        is True
    )
