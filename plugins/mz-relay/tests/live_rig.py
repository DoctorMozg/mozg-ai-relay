"""Shared pieces of the live Pi, OpenCode and Codex smokes: a TUI in a private tmux server,
a tools-only peer, and one Store reader for the rows the tests wait on."""

from __future__ import annotations

import json
import os
import secrets
import shlex
import subprocess
import time
import uuid
import warnings
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import TracebackType

from mz_relay.client import RelayClient
from mz_relay.envelope import Status
from mz_relay.ids import new_id
from mz_relay.paths import Paths
from mz_relay.store import Store, StoredMessage
from relay_rig import project_operator, wait_until

START_S = 120.0
TURN_S = 240.0
# A peer turn that would touch a file has done so well within this window.
SETTLE_S = 60.0
POLL_S = 0.5
BOARD_EXTENSION = '\n[extensions]\nenabled = ["board"]\n'
BOARD_PROJECT = "live"
# The task's marker is reachable only through the board tool, so a reply with it proves the call.
# Small local models sent the task id for "title"; Codex refused to forward raw tool output.
BOARD_ASK = (
    f"Use the mz-relay board_list tool on project {BOARD_PROJECT}, then send architect "
    "the exact title of the task there (the words after p0, not the id), with kind inform."
)
ARRIVED = frozenset({Status.DELIVERED, Status.ACKED})
TMUX_TIMEOUT_S = 30.0
DELETE_TIMEOUT_S = 60.0
# A pane started from inside tmux would otherwise talk to the user's own server.
TMUX_VARIABLES = ("TMUX", "TMUX_PANE")


def delete_codex_thread(codex_bin: str, thread_id: str, env: Mapping[str, str]) -> None:
    """`codex delete --force <id>` (--force takes only a UUID). Only warns: an exception in
    cleanup would hide the test's own failure."""
    argv = [codex_bin, "delete", "--force", thread_id]
    try:
        done = subprocess.run(
            argv,
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=DELETE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        warnings.warn(f"codex delete {thread_id} timed out; delete it by hand", stacklevel=2)
        return
    if done.returncode != 0:
        warnings.warn(f"codex delete {thread_id} failed: {done.stderr.strip()}", stacklevel=2)


def codex_threads_in(codex_home: Path, cwd: Path, since: float) -> list[str]:
    """Ids of the threads whose rollout started in `cwd` and changed after `since` (epoch s),
    including the approval-review threads Codex starts on its own."""
    found: list[str] = []
    for path in (codex_home / "sessions").glob("*/*/*/rollout-*.jsonl"):
        try:
            if path.stat().st_mtime < since:
                continue
            with path.open(encoding="utf-8") as rollout:
                first = rollout.readline()
        except FileNotFoundError:
            continue  # deleted by Codex between the glob and the read
        try:
            meta = json.loads(first)
        except json.JSONDecodeError:
            continue  # a first line still being written
        payload = meta.get("payload") if isinstance(meta, dict) else None
        if isinstance(payload, dict) and payload.get("cwd") == str(cwd):
            thread_id = payload.get("id")
            if isinstance(thread_id, str):
                found.append(thread_id)
    return found


class TmuxPane:
    """Runs argv in a fresh tmux server; env goes to the server, so no secret shows up in a
    command line. The pane stays after its process exits, so its output can be read."""

    def __init__(
        self, tmux: str, argv: Sequence[str], *, cwd: Path, env: Mapping[str, str]
    ) -> None:
        self._tmux = tmux
        self._server = f"mzr-{uuid.uuid4().hex[:8]}"
        self._env = {key: value for key, value in env.items() if key not in TMUX_VARIABLES}
        # One invocation: remain-on-exit is set before the pane's process can exit.
        setup = ["start-server", ";", "set-option", "-g", "remain-on-exit", "on", ";"]
        session = ["new-session", "-d", "-s", "main", "-x", "200", "-y", "50", "-c", str(cwd)]
        self._run(*setup, *session, shlex.join(argv))
        self._socket: Path | None = None
        try:
            self._socket = Path(self._run("display-message", "-p", "#{socket_path}").strip())
        except BaseException:
            self.close()
            raise

    def _run(self, *args: str) -> str:
        try:
            done = subprocess.run(
                [self._tmux, "-L", self._server, *args],
                env=self._env,
                capture_output=True,
                text=True,
                timeout=TMUX_TIMEOUT_S,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            raise AssertionError(f"tmux {args[0]} failed: {exc.stderr.strip()}") from exc
        return done.stdout

    def send_line(self, text: str, *, pause_s: float = 0.0) -> None:
        """Types text literally, waits pause_s, then presses Enter."""
        self._run("send-keys", "-t", "main", "-l", "--", text)
        # A TUI may still be completing a slash command when Enter arrives too soon.
        if pause_s > 0:
            time.sleep(pause_s)
        self._run("send-keys", "-t", "main", "Enter")

    def send_key(self, key: str) -> None:
        """Presses one named key, such as Escape, without typing text."""
        self._run("send-keys", "-t", "main", key)

    def screen(self) -> str:
        """The pane with its whole scrollback, wrapped lines joined."""
        return self._run("capture-pane", "-p", "-J", "-S", "-", "-t", "main")

    def _check_alive(self) -> None:
        dead = self._run("display-message", "-p", "-t", "main", "#{pane_dead}").strip()
        if dead == "1":
            output = self.screen().rstrip()
            raise AssertionError(f"the pane's process exited; its output:\n{output}")

    def wait_for(self, needle: str, timeout_s: float) -> bool:
        """True once needle is on screen; raises with the output when the process exited."""

        def shown() -> bool:
            if needle in self.screen():
                return True
            self._check_alive()
            return False

        return wait_until(shown, timeout_s, POLL_S)

    def wait_quiet(self, quiet_s: float, timeout_s: float) -> bool:
        """True once the screen has shown something and stayed unchanged for quiet_s."""
        deadline = time.monotonic() + timeout_s
        last, since = "", time.monotonic()
        while time.monotonic() < deadline:
            self._check_alive()
            now_screen = self.screen()
            if now_screen != last:
                last, since = now_screen, time.monotonic()
            elif last.strip() and time.monotonic() - since >= quiet_s:
                return True
            time.sleep(POLL_S)
        return False

    def close(self) -> None:
        subprocess.run(
            [self._tmux, "-L", self._server, "kill-server"],
            env=self._env,
            capture_output=True,
            timeout=TMUX_TIMEOUT_S,
            check=False,
        )
        # kill-server leaves the socket file behind.
        if self._socket is not None:
            self._socket.unlink(missing_ok=True)

    def __enter__(self) -> TmuxPane:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


class Architect:
    """A tools-only agent: a RelayClient registered without a wake-up channel, sending to one
    target. `harness` must be one with no session in the test, so replies stay pull-only."""

    def __init__(self, paths: Paths, cwd: Path, *, harness: str, target: str) -> None:
        self._paths = paths
        self._target = target
        self._client = RelayClient(paths.socket)
        self._client.connect(client="cli")
        args = {"name": "architect", "harness": harness, "cwd": str(cwd), "pid": os.getpid()}
        self._token = str(self._client.call("register", args)["token"])

    def send(self, body: str, *, kind: str = "request") -> str:
        msg_id = new_id()
        args = {"token": self._token, "id": msg_id, "to": self._target, "kind": kind, "body": body}
        self._client.call("send", args)
        return msg_id

    def seed_board(self) -> str:
        """Creates a same-zone project and posts one task; returns the fresh marker
        in its title, which a weak model may quote without the rest of the title."""
        marker = secrets.token_hex(4)
        title = f"Live task {marker}"
        self._client.call(
            "ext_human",
            {
                "ext": "board",
                "action": "create_project",
                "args": {"name": BOARD_PROJECT, "zone": "personal"},
                "operator_credential": project_operator(self._paths),
            },
        )
        task = {"project": BOARD_PROJECT, "title": title, "body": "-", "acceptance": "-"}
        self._client.call("ext_call", {"token": self._token, "tool": "board_post", "args": task})
        return marker

    def __enter__(self) -> Architect:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._client.close()


class RelayRows:
    """One Store kept open on relayd's database while a test polls it."""

    def __init__(self, db: Path) -> None:
        self._store = Store(db)

    def row(self, source: str, msg_id: str) -> StoredMessage | None:
        return self._store.get(source, msg_id)

    def arrived_via(self, source: str, msg_id: str, via: str) -> bool:
        row = self.row(source, msg_id)
        return row is not None and row.status in ARRIVED and row.via == via

    def sent_with(self, source: str, needle: str) -> bool:
        return any(needle in row.envelope.body for row in self._store.sent_by(source))

    def __enter__(self) -> RelayRows:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._store.close()
