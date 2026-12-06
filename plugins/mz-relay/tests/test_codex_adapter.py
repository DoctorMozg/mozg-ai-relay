"""Codex delivery: `codex queue` by thread id, confirmed by the message id in its rollout."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import statistics
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import Protocol

import pytest
from codex_rig import (
    FAKE_CODEX,
    FAKE_ROLLOUT_DAY,
    FAST_PATH,
    MSG,
    FakeCall,
    Mode,
    append_rollout,
    codex_agent,
    codex_job,
    codex_spec,
    fake_calls,
    index_line,
    job_text,
    queued_line,
    rollout_path,
    user_line,
    write_index,
    write_rollout,
)
from mz_relay.adapters.codex import QUEUED_RE, CodexAdapter
from mz_relay.client import RelayClient
from mz_relay.delivery import (
    CODEX_NATIVE_CLAIM,
    UNKNOWN_INTERRUPTED,
    DeliveryJob,
    DeliveryResult,
    HarnessAdapter,
    Outcome,
)
from mz_relay.envelope import Status
from mz_relay.errors import RelayError
from mz_relay.ids import new_id
from mz_relay.roster import AgentSpec, Harness
from mz_relay.store import CodexCutover, StatusChange
from relay_rig import (
    BOB_SOCKET,
    DAVE_PI,
    PROC_WAIT_S,
    EngineRig,
    FakeAdapter,
    FakeClock,
    InThread,
    McpProc,
    mid,
    paths_in,
    pull_roster,
    running_daemon,
    wait_until,
)

RENAME_HINT = "run /rename reviewer in the Codex TUI"
# Variables a Claude session would leak into relayd; none may reach codex.
CLAUDE_ENV = {
    "CLAUDECODE": "1",
    "CLAUDE_CONFIG_DIR": "/tmp/mzr-claude-cfg",
    "CLAUDE_CODE_SESSION_ID": "s-1",
}
# A message body that must never show up in a log record or an outcome detail.
SECRET_BODY = "body-7f3a-never-logged"
NATIVE_ID = "019a7c2e-5b1d-7f00-8c3a-2d4e6f8a0b1d"
OTHER_NATIVE_ID = "019a7c2e-5b1d-7f00-8c3a-2d4e6f8a0b1e"
NO_THREAD = f"thread/queue/add failed: thread not found: {NATIVE_ID} (code -32600)"


def completed(code: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["codex"], code, stdout=stdout, stderr=stderr)


class ScriptedRunner:
    """Stands in for running codex: records each call and returns or raises the scripted result."""

    def __init__(self, result: subprocess.CompletedProcess[str] | Exception) -> None:
        self.result = result
        self.calls: list[tuple[list[str], dict[str, str], float]] = []

    def __call__(
        self, argv: Sequence[str], env: Mapping[str, str], timeout_s: float
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), dict(env), timeout_s))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class CodexRig:
    """A Codex home with thread "reviewer", and CodexAdapters aimed at the fake codex."""

    def __init__(self, home: Path) -> None:
        self.pw_home = home
        self.codex_home = home / "codex"
        self.log = home / "fake-codex.log"
        self.spawn_dir = home / "fake-codex-spawn"
        self.rollout = rollout_path(self.codex_home, FAKE_ROLLOUT_DAY, NATIVE_ID)
        self.index(index_line("t-other", "other"), index_line(NATIVE_ID, "reviewer"))

    def index(self, *lines: str) -> None:
        write_index(self.codex_home, *lines)

    def base_env(self, mode: Mode, *, path: str | None = None) -> dict[str, str]:
        """relayd's environment: wrong HOME and CODEX_HOME, Claude leftovers, the fake's knobs."""
        return {
            "PATH": path or FAST_PATH,
            "HOME": "/tmp/mzr-wrong-home",
            "CODEX_HOME": "/tmp/mzr-wrong-codex",
            **CLAUDE_ENV,
            "FAKE_CODEX_LOG": str(self.log),
            "FAKE_CODEX_MODE": mode,
            "FAKE_CODEX_MARKER": "m-1",
            "FAKE_CODEX_SPAWN_DIR": str(self.spawn_dir),
        }

    def adapter(
        self,
        mode: Mode = "queue",
        *,
        timeout_s: float = 10.0,
        run: ScriptedRunner | None = None,
        path: str | None = None,
    ) -> CodexAdapter:
        env = self.base_env(mode, path=path)
        built: CodexAdapter
        if run is None:
            built = CodexAdapter(pw_home=self.pw_home, base_env=env, timeout_s=timeout_s)
        else:
            built = CodexAdapter(pw_home=self.pw_home, base_env=env, timeout_s=timeout_s, run=run)
        return built

    def spec(self, codex_bin: str = str(FAKE_CODEX)) -> AgentSpec:
        return codex_spec(self.codex_home, self.pw_home, codex_bin=codex_bin)

    def job(
        self, adapter: HarnessAdapter, status: Status | None = None, *, msg_id: str = MSG
    ) -> DeliveryJob:
        return codex_job(adapter, self.spec(), status, msg_id=msg_id)

    def deliver(
        self, mode: Mode = "queue", *, codex_bin: str = str(FAKE_CODEX), timeout_s: float = 10.0
    ) -> DeliveryResult:
        adapter = self.adapter(mode, timeout_s=timeout_s)
        return adapter.deliver(codex_job(adapter, self.spec(codex_bin)))

    def calls(self) -> list[FakeCall]:
        return fake_calls(self.log)


@pytest.fixture
def codex(relay_home: Path) -> CodexRig:
    return CodexRig(relay_home)


class TestFakeCodex:
    def test_deliver_mode_writes_where_the_rig_layout_puts_the_rollout(
        self, codex: CodexRig
    ) -> None:
        env = {**os.environ, "PATH": FAST_PATH, "CODEX_HOME": str(codex.codex_home)}
        env["FAKE_CODEX_MODE"] = "deliver"
        argv = [str(FAKE_CODEX), "queue", "--thread", NATIVE_ID, "--message", "hello"]

        subprocess.run(argv, env=env, capture_output=True, timeout=PROC_WAIT_S, check=True)

        assert rollout_path(codex.codex_home, FAKE_ROLLOUT_DAY, NATIVE_ID).is_file()


class TestIdentity:
    def test_via_is_codex(self, codex: CodexRig) -> None:
        assert codex.adapter().via == "codex"

    def test_exhausted_rows_become_undeliverable(self, codex: CodexRig) -> None:
        assert codex.adapter().exhausted_status is Status.UNDELIVERABLE

    def test_the_queued_line_is_recognised_on_any_line(self) -> None:
        output = f"warning: update available\nQueued message q-7 for thread {NATIVE_ID}\n"

        match = QUEUED_RE.search(output)

        assert match is not None
        assert match.groups() == ("q-7", NATIVE_ID)


class TestBinding:
    def test_the_binding_comes_from_the_roster(self, codex: CodexRig) -> None:
        spec = codex.spec()

        binding = codex.adapter().validate_binding(spec, None)

        assert binding is not None
        assert binding.mode == "codex"
        assert Path(str(binding.data["codex_home"])) == codex.codex_home
        assert binding.data["codex_thread"] == "reviewer"
        assert binding.data["codex_bin"] == str(FAKE_CODEX)

    def test_a_client_binding_is_ignored(self, codex: CodexRig) -> None:
        adapter, spec = codex.adapter(), codex.spec()

        from_client = adapter.validate_binding(spec, {"socket": "/tmp/mzr-x.sock", "pid": 7})

        assert from_client == adapter.validate_binding(spec, None)


class TestInvocation:
    def test_codex_queue_gets_the_thread_id_and_the_text_as_one_argument(
        self, codex: CodexRig
    ) -> None:
        codex.deliver()

        argv = codex.calls()[0]["argv"]
        assert argv == [
            str(FAKE_CODEX),
            "queue",
            "--thread",
            NATIVE_ID,
            "--message",
            job_text(),
        ]
        assert "-c" not in argv

    def test_codex_runs_in_the_agents_codex_home_and_the_passwd_home(self, codex: CodexRig) -> None:
        codex.deliver()

        env = codex.calls()[0]["env"]
        assert env["CODEX_HOME"] == str(codex.codex_home)
        assert env["HOME"] == str(codex.pw_home)

    def test_no_claude_variable_reaches_codex(self, codex: CodexRig) -> None:
        codex.deliver()

        assert [key for key in codex.calls()[0]["env"] if key.startswith("CLAUDE")] == []

    def test_other_base_env_variables_reach_codex(self, codex: CodexRig) -> None:
        codex.deliver()

        assert codex.calls()[0]["env"]["FAKE_CODEX_MARKER"] == "m-1"

    def test_a_codex_bin_on_path_is_found_through_the_base_env_path(self, codex: CodexRig) -> None:
        fakes = FAKE_CODEX.parent
        adapter = codex.adapter(path=f"{fakes}{os.pathsep}{FAST_PATH}")

        result = adapter.deliver(codex_job(adapter, codex.spec(codex_bin="codex")))

        assert result.outcome is Outcome.HANDED_OFF
        assert [Path(call["argv"][0]).name for call in codex.calls()] == ["codex"]

    def test_the_runner_gets_the_configured_timeout(self, codex: CodexRig) -> None:
        runner = ScriptedRunner(completed(0, queued_line(NATIVE_ID) + "\n"))
        adapter = codex.adapter(run=runner, timeout_s=7.5)

        adapter.deliver(codex.job(adapter))

        assert [timeout for _, _, timeout in runner.calls] == [7.5]

    def test_deliver_leaves_the_base_env_it_was_given_unchanged(self, codex: CodexRig) -> None:
        env = codex.base_env("queue")
        before = dict(env)
        adapter = CodexAdapter(pw_home=codex.pw_home, base_env=env)

        adapter.deliver(codex.job(adapter))

        assert env == before

    def test_each_agent_gets_its_own_codex_home(self, codex: CodexRig) -> None:
        second_home = codex.pw_home / "codex-2"
        write_index(second_home, index_line(OTHER_NATIVE_ID, "reviewer"))
        adapter = codex.adapter()

        adapter.deliver(codex_job(adapter, codex.spec()))
        adapter.deliver(codex_job(adapter, codex_spec(second_home, codex.pw_home)))

        homes = [call["env"]["CODEX_HOME"] for call in codex.calls()]
        assert homes == [str(codex.codex_home), str(second_home)]


class TestDeliver:
    def test_a_queued_message_is_handed_off(self, codex: CodexRig) -> None:
        assert codex.deliver("queue").outcome is Outcome.HANDED_OFF

    def test_the_queued_line_real_codex_prints_is_handed_off(self, codex: CodexRig) -> None:
        adapter = codex.adapter(run=ScriptedRunner(completed(0, queued_line(NATIVE_ID) + "\n")))

        result = adapter.deliver(codex.job(adapter))

        assert result.outcome is Outcome.HANDED_OFF

    def test_a_queued_line_after_other_output_is_handed_off(self, codex: CodexRig) -> None:
        output = f"warning: update available\nQueued message q-9 for thread {NATIVE_ID}\n"
        adapter = codex.adapter(run=ScriptedRunner(completed(0, output)))

        result = adapter.deliver(codex.job(adapter))

        assert result.outcome is Outcome.HANDED_OFF

    def test_a_missing_thread_parks_for_inbox_with_the_rename_hint(self, codex: CodexRig) -> None:
        codex.index(index_line("t-other", "other"))

        result = codex.deliver()

        assert result.outcome is Outcome.PULL_ONLY
        assert RENAME_HINT in result.detail
        assert codex.calls() == []

    def test_a_missing_codex_bin_parks_for_inbox(self, codex: CodexRig) -> None:
        result = codex.deliver(codex_bin="/nope")

        assert (result.outcome, result.detail) == (Outcome.PULL_ONLY, "codex not found: /nope")

    @pytest.mark.parametrize(
        "entries",
        [
            (index_line(NATIVE_ID, "reviewer"), index_line(NATIVE_ID, "renamed")),
            (index_line(NATIVE_ID, "reviewer"), index_line(OTHER_NATIVE_ID, "reviewer")),
            (index_line("other-active-session", "reviewer"),),
        ],
        ids=["obsolete-name", "ambiguous-name", "invalid-id"],
    )
    def test_unverified_index_entries_never_reach_codex(
        self, codex: CodexRig, entries: tuple[str, ...]
    ) -> None:
        codex.index(*entries)

        assert codex.deliver().outcome is Outcome.PULL_ONLY
        assert codex.calls() == []

    def test_a_codex_that_hangs_is_cut_off_at_the_timeout(self, codex: CodexRig) -> None:
        started = time.monotonic()

        result = codex.deliver("sleep", timeout_s=0.5)

        assert result.outcome is Outcome.HANDED_OFF
        assert result.detail == "codex queue timed out after 0.5 s"
        assert time.monotonic() - started < 3.0

    def test_a_timeout_also_kills_what_codex_started(self, codex: CodexRig) -> None:
        # The fake starts a child that writes its marker 1 s after it is alive, then hangs.
        result = codex.deliver("spawn", timeout_s=1.0)

        assert result.detail == "codex queue timed out after 1 s"
        assert (codex.spawn_dir / "alive").exists(), "the fake's child never started"
        assert not wait_until((codex.spawn_dir / "marker").exists, 2.0)

    def test_a_text_with_a_nul_byte_parks_without_running_codex(self, codex: CodexRig) -> None:
        adapter = codex.adapter()
        job = dataclasses.replace(codex.job(adapter), text=job_text() + "\x00")

        result = adapter.deliver(job)

        assert result.outcome is Outcome.PULL_ONLY
        assert "NUL" in result.detail
        assert codex.calls() == []

    def test_exit_0_without_a_receipt_stays_handed_off(self, codex: CodexRig) -> None:
        result = codex.deliver("garbage")

        assert result.outcome is Outcome.HANDED_OFF
        assert "unexpected codex output" in result.detail

    def test_an_unknown_nonzero_exit_stays_handed_off(self, codex: CodexRig) -> None:
        result = codex.deliver("fail")

        assert result.outcome is Outcome.HANDED_OFF
        assert result.detail == "codex exited with 1"

    def test_stderr_from_an_unknown_error_is_kept_out_of_the_reason(self, codex: CodexRig) -> None:
        stderr = "x" * 300 + "TAIL-MARK\n"
        adapter = codex.adapter(run=ScriptedRunner(completed(1, "", stderr)))

        result = adapter.deliver(codex.job(adapter))

        assert result.outcome is Outcome.HANDED_OFF
        assert result.detail == "codex exited with 1"

    def test_a_failure_with_empty_stderr_still_says_something(self, codex: CodexRig) -> None:
        adapter = codex.adapter(run=ScriptedRunner(completed(3, "", "")))

        result = adapter.deliver(codex.job(adapter))

        assert result.outcome is Outcome.HANDED_OFF
        assert result.detail.strip()


class TestNeverLogged:
    @pytest.mark.parametrize(
        ("mode", "codex_bin", "timeout_s"),
        [
            ("queue", str(FAKE_CODEX), 10.0),
            ("fail", str(FAKE_CODEX), 10.0),
            ("sleep", str(FAKE_CODEX), 0.5),
            ("queue", "/nope", 10.0),
        ],
        ids=["handed-off", "codex-fails", "timeout", "missing-bin"],
    )
    def test_the_message_body_is_in_no_log_record_and_no_detail(
        self,
        codex: CodexRig,
        caplog: pytest.LogCaptureFixture,
        mode: Mode,
        codex_bin: str,
        timeout_s: float,
    ) -> None:
        adapter = codex.adapter(mode, timeout_s=timeout_s)
        job = codex_job(adapter, codex.spec(codex_bin))
        job = dataclasses.replace(job, text=f"{job.text}\n  {SECRET_BODY}")

        with caplog.at_level(logging.DEBUG):
            result = adapter.deliver(job)

        assert SECRET_BODY not in caplog.text
        assert [r for r in caplog.records if SECRET_BODY in r.getMessage()] == []
        assert SECRET_BODY not in result.detail


class TestConfirm:
    def test_the_message_id_in_the_rollout_is_confirmed(self, codex: CodexRig) -> None:
        adapter = codex.adapter("deliver")
        assert adapter.deliver(codex.job(adapter)).outcome is Outcome.HANDED_OFF

        result = adapter.confirm(codex.job(adapter, Status.HANDED_OFF))

        assert result.outcome is Outcome.CONFIRMED

    def test_no_rollout_line_yet_stays_handed_off(self, codex: CodexRig) -> None:
        adapter = codex.adapter("queue")
        adapter.deliver(codex.job(adapter))

        result = adapter.confirm(codex.job(adapter, Status.HANDED_OFF))

        assert result.outcome is Outcome.HANDED_OFF

    def test_a_rollout_of_other_messages_stays_handed_off(self, codex: CodexRig) -> None:
        other = json.dumps({"type": "response_item", "payload": {"text": f"id: {mid(9002)}"}})
        write_rollout(codex.codex_home, FAKE_ROLLOUT_DAY, NATIVE_ID, text=other + "\n")
        adapter = codex.adapter()

        result = adapter.confirm(codex.job(adapter, Status.HANDED_OFF))

        assert result.outcome is Outcome.HANDED_OFF

    def test_a_thread_that_no_longer_resolves_stays_handed_off(self, codex: CodexRig) -> None:
        adapter = codex.adapter()
        job = codex.job(adapter, Status.HANDED_OFF)
        codex.index(index_line("t-other", "other"))

        assert adapter.confirm(job).outcome is Outcome.HANDED_OFF


class TestIncrementalConfirm:
    """Confirm reads only what the rollout gained since deliver, never the history before it."""

    def test_only_rollout_lines_written_after_deliver_count(self, codex: CodexRig) -> None:
        append_rollout(codex.rollout, user_line(job_text()))
        adapter = codex.adapter("queue")
        adapter.deliver(codex.job(adapter))
        handed_off = codex.job(adapter, Status.HANDED_OFF)

        assert adapter.confirm(handed_off).outcome is Outcome.HANDED_OFF
        append_rollout(codex.rollout, user_line(job_text()))
        assert adapter.confirm(handed_off).outcome is Outcome.CONFIRMED

    def test_a_confirm_with_no_deliver_before_it_reads_the_whole_rollout(
        self, codex: CodexRig
    ) -> None:
        # After a relayd restart the adapter has no offset for the row.
        append_rollout(codex.rollout, user_line(job_text()))
        adapter = codex.adapter()

        result = adapter.confirm(codex.job(adapter, Status.HANDED_OFF))

        assert result.outcome is Outcome.CONFIRMED

    def test_a_new_rollout_of_the_thread_is_read_from_its_start(self, codex: CodexRig) -> None:
        old = write_rollout(
            codex.codex_home, FAKE_ROLLOUT_DAY, NATIVE_ID, text=user_line("x" * 4096), mtime=1.0
        )
        adapter = codex.adapter("queue")
        adapter.deliver(codex.job(adapter))
        new = write_rollout(codex.codex_home, "2026/11/14", NATIVE_ID, text=user_line(job_text()))

        result = adapter.confirm(codex.job(adapter, Status.HANDED_OFF))

        assert new.stat().st_size < old.stat().st_size
        assert result.outcome is Outcome.CONFIRMED

    def test_a_line_still_being_written_is_read_again_once_complete(self, codex: CodexRig) -> None:
        adapter = codex.adapter("queue")
        adapter.deliver(codex.job(adapter))
        handed_off = codex.job(adapter, Status.HANDED_OFF)
        line = user_line(job_text())
        cut = line.index("kind: request") + len("kind")

        append_rollout(codex.rollout, line[:cut])
        assert adapter.confirm(handed_off).outcome is Outcome.HANDED_OFF
        append_rollout(codex.rollout, line[cut:])
        assert adapter.confirm(handed_off).outcome is Outcome.CONFIRMED

    def test_confirm_passes_do_not_reread_the_rollout_before_deliver(self, codex: CodexRig) -> None:
        # A full re-read per pass costs PASSES full scans; the bound allows a quarter of that,
        # while a pass reading nothing new costs well under a tenth of one scan of 32 MB.
        passes = 20
        append_rollout(codex.rollout, user_line("x" * 1000) * 32_000)
        full_scan = statistics.median(seconds(scan_whole_rollout, codex.rollout) for _ in range(3))
        adapter = codex.adapter("queue")
        adapter.deliver(codex.job(adapter))
        handed_off = codex.job(adapter, Status.HANDED_OFF)

        started = time.perf_counter()
        outcomes = {adapter.confirm(handed_off).outcome for _ in range(passes)}
        elapsed = time.perf_counter() - started

        assert outcomes == {Outcome.HANDED_OFF}
        assert elapsed < passes * full_scan / 4
        append_rollout(codex.rollout, user_line(job_text()))
        assert adapter.confirm(handed_off).outcome is Outcome.CONFIRMED


def scan_whole_rollout(path: Path, nonce: str) -> bool:
    needle = nonce.encode("utf-8")
    with path.open("rb") as handle:
        return any(needle in line for line in handle)


def seconds(scan: Callable[[Path, str], bool], path: Path) -> float:
    started = time.perf_counter()
    scan(path, "absent-nonce")
    return time.perf_counter() - started


class TestNonce:
    """The nonce is the delivered text's `id: <id>  kind: <kind>`, not the bare id."""

    ID = "response"

    def handed_off(self, codex: CodexRig) -> tuple[CodexAdapter, DeliveryJob]:
        adapter = codex.adapter("queue")
        adapter.deliver(codex.job(adapter, msg_id=self.ID))
        return adapter, codex.job(adapter, Status.HANDED_OFF, msg_id=self.ID)

    def test_rollout_lines_holding_a_word_like_id_do_not_confirm_it(self, codex: CodexRig) -> None:
        adapter, job = self.handed_off(codex)
        tool_output = {"type": "response_item", "payload": {"type": "function_call_output"}}
        append_rollout(codex.rollout, json.dumps(tool_output) + "\n")
        append_rollout(codex.rollout, user_line(f"the response looks fine; see id: {self.ID}"))

        assert adapter.confirm(job).outcome is Outcome.HANDED_OFF

    def test_the_delivered_id_line_confirms_a_word_like_id(self, codex: CodexRig) -> None:
        adapter, job = self.handed_off(codex)
        append_rollout(codex.rollout, user_line(job.text))

        assert adapter.confirm(job).outcome is Outcome.CONFIRMED


class TestWatchedRows:
    """The adapter keeps a rollout offset per handed-off row and forgets it once the row ends."""

    def test_a_handed_off_row_is_watched_until_it_is_confirmed(self, codex: CodexRig) -> None:
        adapter = codex.adapter("deliver")
        adapter.deliver(codex.job(adapter))
        assert adapter.watched_rows == 1

        adapter.confirm(codex.job(adapter, Status.HANDED_OFF))

        assert adapter.watched_rows == 0

    def test_a_row_delivered_again_is_watched_once(self, codex: CodexRig) -> None:
        adapter = codex.adapter("queue")

        adapter.deliver(codex.job(adapter))
        adapter.deliver(codex.job(adapter))
        adapter.deliver(codex.job(adapter, msg_id=mid(9002)))

        assert adapter.watched_rows == 2

    def test_a_definite_failure_leaves_nothing_watched(self, codex: CodexRig) -> None:
        adapter = codex.adapter()
        codex.index()

        adapter.deliver(codex.job(adapter))

        assert adapter.watched_rows == 0


class MakeEngine(Protocol):
    def __call__(
        self, mode: Mode = "deliver", *, codex_bin: str = ..., timeout_s: float = ...
    ) -> EngineRig: ...


@pytest.fixture
def make_engine(relay_home: Path, codex: CodexRig) -> Iterator[MakeEngine]:
    """An engine whose codex worker uses a real CodexAdapter; dave (pi) has a FakeAdapter."""
    rigs: list[EngineRig] = []

    def make(
        mode: Mode = "deliver", *, codex_bin: str = str(FAKE_CODEX), timeout_s: float = 10.0
    ) -> EngineRig:
        adapters: dict[Harness, HarnessAdapter] = {
            Harness.CODEX: codex.adapter(mode, timeout_s=timeout_s),
            Harness.PI: FakeAdapter(),
        }
        agents = codex_agent(codex.codex_home, codex_bin=codex_bin) + DAVE_PI
        built = EngineRig(relay_home, adapters, agents)
        rigs.append(built)
        return built

    yield make
    for built in rigs:
        built.store.close()


class TestEngine:
    def test_a_message_is_delivered_via_codex_once_the_rollout_shows_it(
        self, make_engine: MakeEngine
    ) -> None:
        rig = make_engine("deliver")
        msg_id = rig.queue("reviewer")

        rig.engine.run_once(Harness.CODEX)
        assert rig.row(msg_id).status is Status.HANDED_OFF
        rig.at(1)
        rig.engine.run_once(Harness.CODEX)

        row = rig.row(msg_id)
        assert (row.status, row.via) == (Status.DELIVERED, "codex")

    def test_a_missing_codex_bin_parks_with_the_reason(self, make_engine: MakeEngine) -> None:
        rig = make_engine(codex_bin="/nope")
        msg_id = rig.queue("reviewer")

        rig.engine.run_once(Harness.CODEX)

        row = rig.row(msg_id)
        assert (row.status, row.next_attempt_at) == (Status.QUEUED, None)
        assert row.reason is not None
        assert "codex not found: /nope" in row.reason

    def test_a_missing_thread_parks_with_the_rename_hint(
        self, make_engine: MakeEngine, codex: CodexRig
    ) -> None:
        codex.index(index_line("t-other", "other"))
        rig = make_engine()
        msg_id = rig.queue("reviewer")

        rig.engine.run_once(Harness.CODEX)

        row = rig.row(msg_id)
        assert (row.status, row.next_attempt_at) == (Status.QUEUED, None)
        assert row.reason is not None
        assert RENAME_HINT in row.reason

    def test_restart_retains_an_interrupted_native_claim(
        self, make_engine: MakeEngine, codex: CodexRig
    ) -> None:
        rig = make_engine()
        msg_id = rig.queue("reviewer")
        assert rig.store.update(
            "alice",
            msg_id,
            StatusChange(Status.DELIVERING, reason=CODEX_NATIVE_CLAIM, lease_until=rig.t0 + 120),
            rig.t0,
            expected=Status.QUEUED,
        )

        rig.engine.recover()
        rig.engine.run_once(Harness.CODEX)

        assert rig.row(msg_id).status is Status.HANDED_OFF
        assert rig.store.pull_for("reviewer", 1, rig.t0) == []
        assert codex.calls() == []

    @pytest.mark.parametrize("unique_thread", [True, False])
    def test_restart_retains_a_legacy_native_claim(
        self, make_engine: MakeEngine, codex: CodexRig, unique_thread: bool
    ) -> None:
        rig = make_engine()
        msg_id = rig.queue("reviewer")
        assert rig.store.update(
            "alice",
            msg_id,
            StatusChange(Status.DELIVERING, lease_until=rig.t0 + 120),
            rig.t0,
            expected=Status.QUEUED,
        )
        append_rollout(codex.rollout, user_line(job_text(msg_id)))
        if not unique_thread:
            codex.index(index_line(NATIVE_ID, "reviewer"), index_line(OTHER_NATIVE_ID, "reviewer"))

        assert rig.engine.recover() == 0
        row = rig.row(msg_id)
        assert (row.status, row.reason) == (Status.HANDED_OFF, UNKNOWN_INTERRUPTED)
        assert rig.store.pull_for("reviewer", 1, rig.t0) == []
        rig.engine.run_once(Harness.CODEX)

        if unique_thread:
            row = rig.row(msg_id)
            assert (row.status, row.via) == (Status.DELIVERED, "codex")
        else:
            assert rig.row(msg_id).status is Status.HANDED_OFF
            rig.at(row.envelope.ttl_s + 1)
            assert rig.engine.sweep() == 1
            assert rig.row(msg_id).status is Status.EXPIRED
        assert codex.calls() == []

    @pytest.mark.parametrize(
        ("source", "reason"),
        [
            ("reviewer", "Codex identity retired by operator"),
            ("source", "Codex UUID is bound to another identity"),
        ],
    )
    def test_cutover_suppresses_old_and_alias_wakeups(
        self, make_engine: MakeEngine, codex: CodexRig, source: str, reason: str
    ) -> None:
        rig = make_engine()
        msg_id = rig.queue("reviewer")
        assert rig.store.cutover_codex(
            CodexCutover(source, "destination", NATIVE_ID, b"fixture"), rig.t0
        )

        rig.engine.run_once(Harness.CODEX)

        row = rig.row(msg_id)
        assert row.status is Status.QUEUED
        assert row.reason is not None
        assert reason in row.reason
        assert row.next_attempt_at is None
        assert codex.calls() == []

    def test_cutover_delivers_to_the_persisted_uuid(
        self, make_engine: MakeEngine, codex: CodexRig
    ) -> None:
        codex.index(index_line(OTHER_NATIVE_ID, "reviewer"))
        rig = make_engine("deliver")
        assert rig.store.cutover_codex(
            CodexCutover("source", "reviewer", NATIVE_ID, b"fixture"), rig.t0
        )
        msg_id = rig.queue("reviewer")
        rig.engine.run_once(Harness.CODEX)
        assert codex.calls() == []

        rig.register("reviewer", {}, mode="codex")
        rig.store.wake_recipient("reviewer", rig.clock.now())
        rig.engine.run_once(Harness.CODEX)
        rig.at(1)
        rig.engine.run_once(Harness.CODEX)

        assert rig.row(msg_id).status is Status.DELIVERED
        [call] = codex.calls()
        assert call["argv"][:4] == [str(FAKE_CODEX), "queue", "--thread", NATIVE_ID]

    def test_a_slow_codex_does_not_hold_up_a_pi_delivery(self, make_engine: MakeEngine) -> None:
        # The fake sleeps 5 s; codex is cut at 3 s, so the pi pass has 2 s of margin.
        rig = make_engine("sleep", timeout_s=3.0)
        rig.register("dave", BOB_SOCKET)
        codex_row, pi_row = rig.queue("reviewer"), rig.queue("dave")

        codex_pass = InThread(lambda: rig.engine.run_once(Harness.CODEX))
        in_flight = wait_until(lambda: rig.row(codex_row).status is Status.DELIVERING, PROC_WAIT_S)
        assert in_flight, "the codex row was never claimed"
        InThread(lambda: rig.engine.run_once(Harness.PI)).result(2.0)

        assert rig.row(pi_row).status is Status.DELIVERED
        assert not codex_pass.done()
        codex_pass.result(PROC_WAIT_S)


class CodexMcpRig:
    def __init__(self, client: RelayClient, mcp: McpProc, clock: FakeClock) -> None:
        self.client = client
        self.mcp = mcp
        self.clock = clock

    def send(self, body: str) -> str:
        msg_id = new_id()
        self.client.call(
            "send_as_user", {"id": msg_id, "to": "orchestrator", "kind": "request", "body": body}
        )
        return msg_id

    def row(self, msg_id: str) -> dict[str, object]:
        rows = self.client.call("log", {})["messages"]
        assert isinstance(rows, list)
        row: dict[str, object] = next(row for row in rows if row["id"] == msg_id)
        return row


@pytest.fixture
def codex_mcp(
    codex: CodexRig, relay_env: dict[str, str], request: pytest.FixtureRequest
) -> Iterator[CodexMcpRig]:
    route = getattr(request, "param", "missing")
    paths = paths_in(codex.pw_home)
    codex.index(index_line(NATIVE_ID, "unrelated"))
    mode: Mode = "deliver"
    executable = str(FAKE_CODEX)
    if route in {"rejected", "uncertain"}:
        codex.index(index_line(NATIVE_ID, "orchestrator"))
        if route == "rejected":
            reject = codex.pw_home / "codex-reject"
            reject.write_text(
                f"#!/bin/sh\nprintf 'Error: failed to queue session message: "
                f"{NO_THREAD}\\n' >&2\nexit 1\n",
                encoding="utf-8",
            )
            reject.chmod(0o700)
            executable = str(reject)
        else:
            mode = "garbage"
    roster = pull_roster(codex.pw_home).replace(
        'may_send_to = ["alice"]', 'may_send_to = ["alice", "orchestrator"]'
    )
    roster += codex_agent(codex.codex_home, codex_bin=executable).replace(
        "reviewer", "orchestrator"
    )
    adapters = {Harness.CODEX: codex.adapter(mode)}
    clock = FakeClock()
    with (
        running_daemon(paths, adapters, roster_text=roster, clock=clock),
        closing(RelayClient(paths.socket)) as client,
        closing(
            McpProc(
                "orchestrator",
                relay_env,
                cwd=codex.pw_home,
                log=codex.pw_home / "orchestrator.log",
                harness="codex",
            )
        ) as mcp,
    ):
        client.connect(client="cli")
        mcp.initialize()
        yield CodexMcpRig(client, mcp, clock)


def assert_mcp_status(rig: CodexMcpRig, msg_id: str, status: Status, reason: str = "") -> None:
    def found() -> bool:
        row = rig.row(msg_id)
        return row["status"] == status and reason in str(row["reason"])

    assert wait_until(found, PROC_WAIT_S), (rig.row(msg_id)["status"], rig.row(msg_id)["reason"])


@pytest.mark.parametrize("codex_mcp", ["missing", "rejected"], indirect=True)
def test_static_codex_inbox_round_trip(codex_mcp: CodexMcpRig) -> None:
    rig = codex_mcp
    msg_id = rig.send("Please review the local patch.")

    assert_mcp_status(rig, msg_id, Status.QUEUED, "pull-only:")
    with pytest.raises(RelayError, match="unknown token"):
        rig.client.call("inbox", {"token": "invalid"})
    assert rig.mcp.tool_result("ack", id=msg_id)["isError"]
    assert "Please review the local patch." in rig.mcp.tool("inbox")
    assert "Please review the local patch." not in rig.mcp.tool("inbox")
    assert rig.mcp.tool("ack", id=msg_id) == f"acked {msg_id}"
    assert_mcp_status(rig, msg_id, Status.ACKED)

    rig.mcp.tool("send", to="user", kind="reply", in_reply_to=msg_id, body="Reviewed.")
    replies = rig.client.call("user_inbox", {})["messages"]
    assert isinstance(replies, list)
    [reply] = replies
    assert (reply["body"], reply["in_reply_to"], reply["context_id"]) == (
        "Reviewed.",
        msg_id,
        msg_id,
    )
    rig.client.call("user_ack", {"id": reply["id"]})


@pytest.mark.parametrize("codex_mcp", ["uncertain"], indirect=True)
def test_uncertain_native_submission_is_never_pulled(codex_mcp: CodexMcpRig) -> None:
    msg_id = codex_mcp.send("May already be queued in Codex.")

    assert_mcp_status(codex_mcp, msg_id, Status.HANDED_OFF, "unexpected codex output")
    assert "May already be queued in Codex." not in codex_mcp.mcp.tool("inbox")
    codex_mcp.clock.advance(3601)
    assert_mcp_status(codex_mcp, msg_id, Status.EXPIRED)


def test_worker_ack_reply_and_finish_reach_the_codex_orchestrator(
    codex_mcp: CodexMcpRig, codex: CodexRig, relay_env: dict[str, str]
) -> None:
    orchestrator = codex_mcp.mcp
    with closing(
        McpProc("bob", relay_env, cwd=codex.pw_home, log=codex.pw_home / "worker.log")
    ) as worker:
        worker.initialize()
        _, request_id, *_ = orchestrator.tool("send", to="bob", body="Check the patch.").split()
        assert "Check the patch." in worker.tool("inbox")
        assert worker.tool("ack", id=request_id) == f"acked {request_id}"
        assert_mcp_status(codex_mcp, request_id, Status.ACKED)
        _, reply_id, *_ = worker.tool(
            "send", to="orchestrator", kind="reply", in_reply_to=request_id, body="Patch checked."
        ).split()
        assert worker.tool("ack", id=request_id, finished=True) == f"finished {request_id}"
        assert_mcp_status(codex_mcp, reply_id, Status.QUEUED, "pull-only:")

    inbox = orchestrator.tool("inbox")
    assert f"- {request_id} → bob: finished" in inbox
    assert f"This answers {request_id}." in inbox
    assert "Patch checked." in inbox


def test_registration_rearms_a_parked_request_for_native_delivery(
    codex_mcp: CodexMcpRig, codex: CodexRig, relay_env: dict[str, str]
) -> None:
    msg_id = codex_mcp.send("Send this to the native thread.")
    assert_mcp_status(codex_mcp, msg_id, Status.QUEUED, "pull-only:")
    assert codex.calls() == []
    codex.index(index_line(NATIVE_ID, "orchestrator"))

    with closing(
        McpProc(
            "orchestrator",
            relay_env,
            cwd=codex.pw_home,
            log=codex.pw_home / "registered.log",
            harness="codex",
        )
    ) as registered:
        registered.initialize()
        assert_mcp_status(codex_mcp, msg_id, Status.HANDED_OFF)
        codex_mcp.clock.advance(1)
        assert_mcp_status(codex_mcp, msg_id, Status.DELIVERED)
        assert "Send this to the native thread." not in registered.tool("inbox")
        assert registered.tool("ack", id=msg_id) == f"acked {msg_id}"
    [call] = codex.calls()
    assert call["argv"][3] == NATIVE_ID


def test_static_codex_inbox_honors_hold_and_expiry(
    codex_mcp: CodexMcpRig, codex: CodexRig, relay_env: dict[str, str]
) -> None:
    with closing(
        McpProc("carol", relay_env, cwd=codex.pw_home, log=codex.pw_home / "carol.log")
    ) as corporate:
        corporate.initialize()
        held = corporate.tool("send", to="orchestrator", body="Corporate details.")
        _, msg_id, *_ = held.split()
        assert_mcp_status(codex_mcp, msg_id, Status.HELD)
        assert "Corporate details." not in codex_mcp.mcp.tool("inbox")
        codex_mcp.client.call("decide", {"id": msg_id, "source": "carol", "decision": "approve"})

        assert_mcp_status(codex_mcp, msg_id, Status.QUEUED, "pull-only:")
        codex_mcp.clock.advance(3601)
        assert "Corporate details." not in codex_mcp.mcp.tool("inbox")
        assert_mcp_status(codex_mcp, msg_id, Status.EXPIRED)
