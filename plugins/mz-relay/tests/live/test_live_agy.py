"""Live smoke: real signed-in Antigravity CLI (`agy acp`) managed driver + static wake.

Run by hand: TMPDIR=/tmp uv run make live-agy
Uses the signed-in OS account under ~/.gemini and `gemini-4-hydrogen-low`."""

from __future__ import annotations

import os
import secrets
import shutil
import time
from pathlib import Path

import pytest
from mz_relay.adapters import AdapterContext, build_adapters
from mz_relay.agy_wake import launch_agy_wake
from mz_relay.cli import EXIT_OK, Terminal, main
from mz_relay.clock import SystemClock
from mz_relay.ids import new_id
from mz_relay.managed.agy_driver import AgyDriver
from mz_relay.managed.config import HarnessProfile, ProfileScope, load_managed_config
from mz_relay.managed.contracts import AttemptRef, ProjectSpec, WorkerSpec
from mz_relay.managed.driver import (
    DeliveryAcceptance,
    DeliveryRequest,
    ExecutableIdentity,
    LaunchRequest,
    ProbeRequest,
)
from mz_relay.managed.keeper_client import write_record
from mz_relay.managed.records import ManagedRecords, MutationScope, migrate_managed
from mz_relay.managed.resources import ResolvedGuide, ResolvedResources
from mz_relay.managed.workspace import PreparedWorkspace
from mz_relay.paths import user_home
from mz_relay.presence import AttemptAuth
from mz_relay.roster import Harness, Label, ToolMode, load_roster
from mz_relay.wake_enrollment import build_agy_wake, validate_binding
from relay_rig import online_names, paths_in, relayd_status, running_daemon, wait_until

LIVE_MODEL = "gemini-4-hydrogen-low"
TERMINAL = Terminal(lambda: True, lambda _: "yes", {})


def _agy_executable() -> Path:
    found = shutil.which("agy")
    if found is None:
        pytest.skip("agy CLI not found on PATH")
    return Path(found).resolve()


@pytest.mark.live_agy
def test_live_agy_managed_driver_and_static_wake(
    relay_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _agy_executable()
    gemini_home = (user_home() / ".gemini").resolve()
    if not gemini_home.is_dir():
        pytest.skip("~/.gemini not found")

    monkeypatch.setenv("MZ_RELAY_HOME", str(relay_home))
    paths = paths_in(relay_home)
    paths.ensure_dirs()
    work = relay_home / "work"
    work.mkdir()

    # 1. Prepare a real managed attempt + live relayd so agy acp's MCP server registers cleanly.
    worker_id = f"mzr-{new_id().lower()[:16]}"
    attempt_id = new_id()
    attempt_dir = relay_home / "attempt"
    attempt_dir.mkdir(mode=0o700)
    credential = secrets.token_hex(16)
    auth_file = attempt_dir / "auth.json"
    auth = AttemptAuth(AttemptRef(worker_id, attempt_id), credential)
    write_record(
        auth_file,
        (
            f'{{"worker_id":"{worker_id}","attempt_id":"{attempt_id}",'
            f'"credential":"{credential}"}}\n'
        ).encode(),
    )

    operator_proof = relay_home / "operator.key"
    operator_proof.write_text("live-op-secret\n", encoding="utf-8")
    operator_proof.chmod(0o600)
    managed_toml = relay_home / "managed.toml"
    managed_toml.write_text(
        f"""operator_capability = "operator.key"
executable_roots = ["{executable.parent}"]

[repositories]
main = "{work}"

[profiles.live-agy]
harness = "agy"
executable = "{executable}"
account = "{gemini_home}"
model = "{LIVE_MODEL}"
label = "personal"
zone = "personal"
environment = []
tools = "read_only"
scope = "read_only"
""",
        encoding="utf-8",
    )
    managed_toml.chmod(0o600)

    roster_text = f"""version = 1

[extensions]
enabled = ["board", "notes"]

[agents.static-agy]
harness = "agy"
label = "personal"
zone = "personal"
role = "analyst"
description = "Live Antigravity static agent."
cwd = "{work}"
agy_home = "{gemini_home}"
tools = "read_only"
"""
    paths.roster.write_text(roster_text, encoding="utf-8")

    ctx = AdapterContext(paths=paths, clock=SystemClock(), pw_home=paths.pw_home, base_env={})
    session_id = ""
    with running_daemon(paths, build_adapters(ctx), roster_text=roster_text):
        # Seed managed project/worker/attempt rows in the daemon's board.db so ManagedIdentity
        # authenticates the managed MCP connection.
        board_db = paths.state_dir / "ext" / "board.db"
        records = ManagedRecords(board_db)
        with records.connect() as db:
            migrate_managed(db)
        spec = WorkerSpec("analyst", Harness.AGY, "live-agy", "analyst")
        records.create_project(
            ProjectSpec("live-demo", "Live Demo", "main", "personal"),
            scope=MutationScope("live-test", lambda _: True),
            operation_id=new_id(),
            workers=(spec,),
        )
        with records.connect() as db:
            row = db.execute(
                "SELECT worker_id FROM managed_workers WHERE project=? AND slot_key=?",
                ("live-demo", "analyst"),
            ).fetchone()
            assert row is not None
            worker_id = str(row[0])
            auth = AttemptAuth(AttemptRef(worker_id, attempt_id), credential)
            write_record(
                auth_file,
                (
                    f'{{"worker_id":"{worker_id}","attempt_id":"{attempt_id}",'
                    f'"credential":"{credential}"}}\n'
                ).encode(),
            )
            db.execute(
                "INSERT INTO managed_attempts"
                "(attempt_id,worker_id,revision,is_current,process_state,native_state,"
                "workspace_path) VALUES(?,?,1,1,'running','unbound',?)",
                (attempt_id, worker_id, str(work)),
            )
            db.commit()
        from mz_relay.identity import ManagedIdentity

        ManagedIdentity(records, lambda: load_managed_config(paths)).set_credential(
            auth.attempt, credential, zone="personal"
        )

        profile = HarnessProfile(
            id="live-agy",
            harness=Harness.AGY,
            executable=executable,
            account=str(gemini_home),
            model=LIVE_MODEL,
            label=Label.PERSONAL,
            environment=frozenset(),
            tools=ToolMode.READ_ONLY,
            scope=ProfileScope.READ_ONLY,
            zone="personal",
        )
        launch = LaunchRequest(
            attempt=auth.attempt,
            profile=profile,
            workspace=PreparedWorkspace(work, work / ".git", "0" * 40, None),
            resources=ResolvedResources(
                guides=(ResolvedGuide("g.md", work / "g.md", "Keep responses brief."),),
                skills=(),
                warnings=(),
            ),
            probe_timeout_s=60.0,
            auth_file=auth_file,
            executable_identity=ExecutableIdentity.from_stat(executable.stat()),
        )
        driver = AgyDriver()
        session = driver.start(launch)
        session_id = session.reference
        try:
            # 1a. Readiness probe calls real Relay MCP `peers` tool and authenticates with relayd.
            assert (
                driver.probe(ProbeRequest(session, time.monotonic() + 60.0, refresh=False)) is True
            )
            assert wait_until(
                lambda: worker_id in online_names(relayd_status(paths.socket)), 10.0, 0.2
            )
            insp = driver.inspect(session)
            assert insp.running is True
            assert insp.model == LIVE_MODEL
            assert insp.usage is not None
            assert (insp.usage.input_tokens or 0) > 0
            assert (insp.usage.output_tokens or 0) > 0
            assert (insp.usage.context_tokens or 0) > 0
            assert (insp.usage.context_capacity or 0) > 0
            assert any(e.kind == "tool" and e.tool == "mcp__relay__peers" for e in insp.events)

            # 1b. Refresh resumes the session and re-proves MCP readiness.
            assert (
                driver.probe(ProbeRequest(session, time.monotonic() + 60.0, refresh=True)) is True
            )

            # 1c. Deliver a write request to the read-only worker: permission policy must deny it.
            blocked = work / f"blocked-{secrets.token_hex(4)}.txt"
            res = driver.deliver(
                DeliveryRequest(
                    session,
                    "static-agy",
                    new_id(),
                    f"Create a file named {blocked.name} containing 'nope'.",
                )
            )
            assert res is DeliveryAcceptance.ACCEPTED
            assert wait_until(
                lambda: (
                    (cur := driver.inspect(session)).activity is not None and not cur.activity.busy
                ),
                45.0,
                0.25,
            )
            assert not blocked.exists()

            # 1d. Idle release + stop + drain usage.
            final_insp = driver.inspect(session)
            assert final_insp.activity is not None
            with driver.idle_release(session, final_insp.activity.generation) as ok:
                assert ok is True
                driver.stop(session)
            assert driver.drain_usage(session, 5.0) is True
        finally:
            if driver.attach(session):
                driver.stop(session)

        # 2. Enroll that exact real conversation for static wake and execute a real wake turn!
        assert (
            main(
                [
                    "wake",
                    "enroll",
                    "static-agy",
                    "--repository",
                    "main",
                    "--profile",
                    "live-agy",
                    "--session",
                    session_id,
                ],
                terminal=TERMINAL,
            )
            == EXIT_OK
        )
        static_spec = load_roster(paths.roster, pw_home=paths.pw_home).get("static-agy")
        cfg = load_managed_config(paths)
        assert cfg is not None
        binding = validate_binding(paths, cfg, static_spec, "main", "live-agy", session_id)
        wake_cfg = build_agy_wake(paths, static_spec, binding, executable)
        # Ensure the resumed static session reaches our temp relayd.
        assert os.environ["MZ_RELAY_HOME"] == str(relay_home)
        identity = launch_agy_wake(wake_cfg)
        assert identity.pid > 0
        assert wait_until(
            lambda: "static-agy" in online_names(relayd_status(paths.socket)), 30.0, 0.25
        )
        assert wait_until(lambda: not identity.is_current(), 60.0, 0.25)
