"""Real daemon composition with a deterministic, offline keeper boundary."""

from __future__ import annotations

import socketserver
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from threading import Event

import pytest
from mz_relay.client import RelayClient
from mz_relay.clock import SystemClock
from mz_relay.errors import RelayError
from mz_relay.ids import new_id
from mz_relay.managed.config import ProfileScope
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.driver import (
    DeliveryAcceptance,
    DriverEvent,
    NativeSession,
    ProbeState,
    wire_items,
)
from mz_relay.managed.keeper_client import KeeperPhase
from mz_relay.relayd import EXIT_CONFIG, EXIT_OK, DaemonConfig, RelayDaemon
from mz_relay.roster import Harness
from mz_relay.service import ProjectDispatch, RelayService
from relay_rig import (
    BOB_SOCKET,
    PROC_WAIT_S,
    WAIT_S,
    FakeAdapter,
    FakeClock,
    InThread,
    MakeRig,
    McpProc,
    socket_accepts,
    wait_until,
)
from test_managed_control import (
    ATTEMPT_ENV,
    CONTROL_TOOLS,
    OPERATOR,
    ManagedFiles,
    call,
    catalog,
    create,
    human,
    post,
    rows,
    start,
    team,
)
from test_managed_control import managed_files as managed_files
from test_managed_recovery import FakeKeeper


class OfflineKeeper(FakeKeeper):
    def __init__(self, root: Path, ref: AttemptRef) -> None:
        super().__init__(root, ref)
        self.harness: Harness | None = None
        self.deliveries: list[tuple[str, str, str]] = []

    def start(self) -> bool:
        profile = self.read_launch(self.directory).profile
        self.harness = profile.harness
        if self.harness is Harness.CODEX:
            assert profile.scope is ProfileScope.READ_ONLY
        started = super().start()
        self.state = replace(
            self.state,
            native=NativeSession(f"fixture-{self.attempt.attempt_id}"),
            probe=ProbeState.SUCCEEDED,
            events=(DriverEvent("tool", "peers"),),
        )
        return started

    def deliver(self, message_id: str, body: str, *, source: str) -> DeliveryAcceptance:
        self.deliveries.append((source, message_id, body))
        return DeliveryAcceptance.ACCEPTED


class OfflineRuntime:
    def __init__(self, files: ManagedFiles) -> None:
        self.files = files
        self.clock = FakeClock()
        self.root: Path | None = None
        self.keepers: dict[AttemptRef, OfflineKeeper] = {}

    def keeper(self, root: Path, ref: AttemptRef) -> OfflineKeeper:
        assert root == root.resolve()
        if self.root is None:
            self.root = root
        assert root == self.root
        if ref not in self.keepers:
            self.keepers[ref] = OfflineKeeper(root, ref)
        return self.keepers[ref]

    @contextmanager
    def daemon(self) -> Iterator[None]:
        paths = self.files.paths
        paths.roster.write_text(self.files.roster)
        cfg = DaemonConfig(paths, self.clock, keeper_factory=self.keeper)
        daemon = RelayDaemon(cfg, {})
        runner = InThread(daemon.serve_forever)
        try:
            assert wait_until(lambda: runner.done() or socket_accepts(paths.socket), PROC_WAIT_S)
            assert not runner.done(), "daemon returned before accepting"
            yield
        finally:
            daemon.request_stop()
            assert runner.result(PROC_WAIT_S) == EXIT_OK


@pytest.fixture
def runtime(managed_files: ManagedFiles) -> OfflineRuntime:
    return OfflineRuntime(managed_files)


@pytest.mark.parametrize("extensions", [(), ("board",), ("notes",)])
def test_misconfigured_managed_mode_refuses_to_listen(
    managed_files: ManagedFiles,
    extensions: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    bound: list[object] = []
    original = socketserver.UnixStreamServer.server_bind

    def observe_bind(server: socketserver.UnixStreamServer) -> None:
        bound.append(server.server_address)
        original(server)

    monkeypatch.setattr(socketserver.UnixStreamServer, "server_bind", observe_bind)
    roster = managed_files.roster.replace('"board", "notes"', ", ".join(map(repr, extensions)))
    paths = managed_files.paths
    paths.roster.write_text(roster)
    daemon = RelayDaemon(DaemonConfig(paths, SystemClock(), idle_exit_s=0.1), {})
    assert daemon.serve_forever() == EXIT_CONFIG
    assert bound == []
    assert not paths.socket.exists()
    assert all(name in caplog.text.lower() for name in {"board", "notes"} - set(extensions))


def test_no_config_keeps_peer_messaging_available(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    files.config.unlink()
    files.paths.roster.write_text(files.roster)
    daemon = RelayDaemon(DaemonConfig(files.paths, SystemClock()), {})
    runner = InThread(daemon.serve_forever)
    try:
        assert wait_until(lambda: socket_accepts(files.paths.socket), PROC_WAIT_S)
        with files.mcp(files.orchestrator(relay_env)) as mcp:
            assert "peers" in catalog(mcp)
            assert not (catalog(mcp) & CONTROL_TOOLS)
        with files.client() as cli:
            with pytest.raises(RelayError, match="operator capability"):
                cli.call(
                    "ext_human",
                    {
                        "ext": "board",
                        "action": "create_project",
                        "args": {"name": "team", "zone": "personal"},
                    },
                )
            with pytest.raises(RelayError, match=r"unavailable|disabled"):
                human(cli, "list")
    finally:
        daemon.request_stop()
        assert runner.result(PROC_WAIT_S) == EXIT_OK


def test_production_registry_has_distinct_driver_factories() -> None:
    from mz_relay.managed.agy_driver import AgyDriver
    from mz_relay.managed.claude_driver import ClaudeDriver
    from mz_relay.managed.codex_driver import CodexDriver
    from mz_relay.managed.compose import keeper_drivers
    from mz_relay.managed.opencode_driver import OpenCodeDriver
    from mz_relay.managed.pi_driver import PiDriver

    assert keeper_drivers() == {
        Harness.CLAUDE: ClaudeDriver,
        Harness.CODEX: CodexDriver,
        Harness.PI: PiDriver,
        Harness.OPENCODE: OpenCodeDriver,
        Harness.AGY: AgyDriver,
    }


def boot_team(runtime: OfflineRuntime, env: dict[str, str], profiles: tuple[Harness, ...]) -> None:
    with runtime.files.mcp(runtime.files.orchestrator(env)) as mcp:
        catalog(mcp)
        create(mcp)
        team(mcp, profiles=profiles)
        response = start(mcp)
        assert response == start(mcp)
        assert len(wire_items(response["jobs"])) == len(profiles)
    assert wait_until(
        lambda: set(profiles) == {k.harness for k in runtime.keepers.values()}, PROC_WAIT_S
    )


def test_large_stored_role_keeps_registration_and_peers_usable(
    runtime: OfflineRuntime, relay_env: dict[str, str]
) -> None:
    from test_managed_control import worker_specs

    files = runtime.files
    with runtime.daemon(), files.mcp(files.orchestrator(relay_env)) as planner:
        catalog(planner)
        create(planner)
        workers = worker_specs((Harness.OPENCODE,))
        workers[0]["role"] = "reviewer " + "r" * 1_030_000
        call(
            planner,
            "project_team_save",
            project="team",
            workers=workers,
            expected_revision=0,
            operation_id=new_id(),
        )
        start(planner)
        assert wait_until(lambda: len(runtime.keepers) == 1, PROC_WAIT_S)
        (ref, keeper) = next(iter(runtime.keepers.items()))
        assert ref.worker_id in planner.tool("peers")
        with files.mcp(
            relay_env, name=ref.worker_id, **{ATTEMPT_ENV: str(keeper.auth_file)}
        ) as worker:
            catalog(worker)
            assert "alice" in worker.tool("peers")


def test_peer_pages_and_registration_brief_keep_large_team_discoverable(
    runtime: OfflineRuntime, relay_env: dict[str, str]
) -> None:
    from mz_relay.client import peer_cards
    from test_managed_control import worker_specs

    files = runtime.files
    spec = worker_specs((Harness.OPENCODE,))[0]
    workers = [spec, *(dict(spec, slot_key=f"worker-{n}", role="🚀" * 256) for n in range(68))]
    with runtime.daemon():
        boot_team(runtime, relay_env, (Harness.OPENCODE,))
        (ref, keeper) = next(iter(runtime.keepers.items()))
        assert wait_until(lambda: keeper.state.native is not None, PROC_WAIT_S)
        with files.mcp(files.orchestrator(relay_env)) as setup:
            catalog(setup)
            call(
                setup,
                "project_team_save",
                project="team",
                workers=workers,
                expected_revision=1,
                operation_id=new_id(),
            )
        with files.client() as cli:
            unpaged_names = {str(row["name"]) for row in rows(cli.call("status", {}), "agents")}
            first = cli.call("peers", {})
            after = first["next_cursor"]
            assert isinstance(after, str)
            second = cli.call("peers", {"after": after})
            assert {str(row["name"]) for row in peer_cards(cli.call)} == unpaged_names
        assert second.get("next_cursor") is None
        first_names = [str(row["name"]) for row in rows(first, "agents")]
        later_names = [str(row["name"]) for row in rows(second, "agents")]
        assert after == first_names[-1]
        assert first_names + later_names == sorted(unpaged_names)
        with files.mcp(files.orchestrator(relay_env)) as mcp:
            assert b"More peers are available" in mcp.seen[0]
            assert b"Rules:" in mcp.seen[0]
            assert later_names[-1].encode() not in mcp.seen[0]
            catalog(mcp)
            assert f"next_cursor: {after}" in mcp.tool("peers")
            last = mcp.tool("peers", after=after)
            assert later_names[-1] in last
            assert after not in last
            assert "next_cursor:" not in last
        with (
            files.mcp(
                relay_env, name=ref.worker_id, **{ATTEMPT_ENV: str(keeper.auth_file)}
            ) as worker,
            files.client() as cli,
        ):
            catalog(worker)
            assert f"next_cursor: {after}" in worker.tool("peers")
            other = next(name for name in later_names if name != ref.worker_id)
            assert other in worker.tool("peers", after=after)
            assert wait_until(partial(is_ready, cli, ref), PROC_WAIT_S)


def test_status_pages_without_loading_entire_team(
    runtime: OfflineRuntime, relay_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from mz_relay.managed import control
    from mz_relay.managed.records import ManagedRecords
    from mz_relay.protocol import Response, encode

    def reject_unpaged(_records: ManagedRecords, _project: str) -> object:
        raise AssertionError("status loaded the whole team")

    files = runtime.files
    with runtime.daemon(), files.mcp(files.orchestrator(relay_env)) as mcp:
        catalog(mcp)
        create(mcp)
        # Keep attempt cards and watch state fixed while measuring the response sizes.
        team(mcp, profiles=(Harness.OPENCODE, Harness.PI))
        monkeypatch.setattr(ManagedRecords, "team", reject_unpaged)
        full = call(mcp, "project_status", project="team", limit=2)
        page = call(mcp, "project_status", project="team", limit=1)
        cursor = page["next_cursor"]
        assert isinstance(cursor, str)
        last = call(mcp, "project_status", project="team", limit=1, after=cursor)
        (first_worker,) = rows(page, "workers")
        (last_worker,) = rows(last, "workers")
        assert {first_worker["slot_key"], last_worker["slot_key"]} == {"opencode", "pi"}
        assert rows(full, "workers") == [first_worker, last_worker]
        assert full["next_cursor"] is None
        assert last["next_cursor"] is None
        assert all(entry["attempts"] == [] for entry in (full, page, last))

        one_row_budget = max(len(encode(Response(0, True, result=entry))) for entry in (page, last))
        assert one_row_budget < len(encode(Response(0, True, result=full)))
        monkeypatch.setattr(control, "_STATUS_PAGE_BYTES", one_row_budget)
        assert call(mcp, "project_status", project="team", limit=2) == page
        assert call(mcp, "project_status", project="team", limit=2, after=cursor) == last


def dispatch(mcp: McpProc, worker: str, ticket: str) -> dict[str, object]:
    assert "project_dispatch" in catalog(mcp)
    return call(
        mcp,
        "project_dispatch",
        project="team",
        worker_id=worker,
        ticket_id=ticket,
        operation_id=f"send-{ticket}",
    )


def attempt_status(cli: RelayClient, ref: AttemptRef) -> dict[str, object]:
    return next(
        row
        for row in rows(human(cli, "status", project="team"), "attempts")
        if row["attempt_id"] == ref.attempt_id
    )


def is_ready(cli: RelayClient, ref: AttemptRef) -> bool:
    return attempt_status(cli, ref)["ready"] is True


def is_delivered(cli: RelayClient, message_id: str) -> bool:
    return cli.call("message", {"id": message_id, "source": "alice"})["status"] == "delivered"


def test_four_provider_routes_ack_and_reconnect(
    runtime: OfflineRuntime, relay_env: dict[str, str]
) -> None:
    files = runtime.files
    before: dict[AttemptRef, dict[str, object]] = {}
    with runtime.daemon(), files.client() as cli:
        boot_team(runtime, relay_env, tuple(Harness))
        with files.mcp(files.orchestrator(relay_env)) as mcp:
            for ref, keeper in runtime.keepers.items():
                assert keeper.harness is not None
                with files.mcp(
                    relay_env,
                    name=ref.worker_id,
                    harness=keeper.harness.value,
                    **{ATTEMPT_ENV: str(keeper.auth_file)},
                ) as worker:
                    tools = catalog(worker)
                    assert {"board_list", "notes_search"} <= tools
                    assert not tools & CONTROL_TOOLS
                    worker.tool("peers")
                    reply = worker.request(
                        "tools/call", {"name": "project_start", "arguments": {"project": "team"}}
                    )
                    assert "error" in reply or reply["result"]["isError"]
                    if keeper.harness is Harness.CODEX:
                        assert "board_review" in tools
                        assert "board_post" not in tools
                    assert wait_until(partial(is_ready, cli, ref), PROC_WAIT_S)
                    before[ref] = attempt_status(cli, ref)
                    native = keeper.state.native
                    assert native is not None
                    assert before[ref]["native_session_id"] == native.reference
                    assert before[ref]["workspace_path"] == str(files.repo)
                    assert before[ref]["job"] == "succeeded"
                    assert before[ref]["job_id"]
                    assert any(event["tool"] == "peers" for event in rows(before[ref], "activity"))
                    sent = mcp.tool("send", to=ref.worker_id, kind="request", body="fixture work")
                    assert wait_until(partial(bool, keeper.deliveries), WAIT_S)
                    source, msg_id, body = keeper.deliveries[0]
                    assert (source, msg_id in sent, "fixture work" in body) == ("alice", True, True)
                    message = {"id": msg_id, "source": "alice"}
                    assert wait_until(
                        partial(is_delivered, cli, msg_id),
                        WAIT_S,
                    )
                    worker.tool("ack", id=msg_id)
                    assert cli.call("message", message)["status"] == "acked"
    # Use different attempts to prove each half independently.
    probe_first, attestation_first, *_ = runtime.keepers
    refs = (probe_first, attestation_first)
    first, second = (runtime.keepers[ref] for ref in refs)
    first_refreshes, second_refreshes = first.refreshes, second.refreshes
    with runtime.daemon(), files.client() as cli:
        assert wait_until(
            lambda: first.refreshes > first_refreshes and second.refreshes > second_refreshes,
            PROC_WAIT_S,
        )
        first.state = replace(first.state, probe=ProbeState.SUCCEEDED)
        assert wait_until(
            lambda: attempt_status(cli, probe_first)["probe"] == "succeeded", PROC_WAIT_S
        )
        assert attempt_status(cli, probe_first)["ready"] is False

        for ref in refs:
            keeper = runtime.keepers[ref]
            assert keeper.harness is not None
            with files.mcp(
                relay_env,
                name=ref.worker_id,
                harness=keeper.harness.value,
                **{ATTEMPT_ENV: str(keeper.auth_file)},
            ) as worker:
                catalog(worker)
                worker.tool("peers")
                if ref == attestation_first:
                    assert attempt_status(cli, ref)["presence"] == "online"
                    assert attempt_status(cli, ref)["probe"] == "pending"
                    assert attempt_status(cli, ref)["ready"] is False
                    keeper.state = replace(keeper.state, probe=ProbeState.SUCCEEDED)
                assert wait_until(partial(is_ready, cli, ref), PROC_WAIT_S)
                current = attempt_status(cli, ref)
                for field in ("attempt_id", "native_session_id", "job_id"):
                    assert current[field] == before[ref][field]
        assert all(keeper.starts == 1 for keeper in runtime.keepers.values())


def test_disconnect_refreshes_live_keeper_without_daemon_restart(
    runtime: OfflineRuntime, relay_env: dict[str, str]
) -> None:
    files = runtime.files
    with runtime.daemon(), files.client() as cli:
        boot_team(runtime, relay_env, (Harness.OPENCODE,))
        (ref, keeper) = next(iter(runtime.keepers.items()))
        attempt_env = {ATTEMPT_ENV: str(keeper.auth_file)}
        with files.mcp(relay_env, name=ref.worker_id, **attempt_env) as worker:
            catalog(worker)
            worker.tool("peers")
            assert wait_until(partial(is_ready, cli, ref), PROC_WAIT_S)
            before = attempt_status(cli, ref)
            refreshes = keeper.refreshes
        assert wait_until(lambda: keeper.refreshes > refreshes, PROC_WAIT_S)
        assert not is_ready(cli, ref)
        with files.mcp(relay_env, name=ref.worker_id, **attempt_env) as worker:
            catalog(worker)
            worker.tool("peers")
            keeper.state = replace(keeper.state, probe=ProbeState.SUCCEEDED)
            assert wait_until(partial(is_ready, cli, ref), PROC_WAIT_S)
        assert attempt_status(cli, ref)["native_session_id"] == before["native_session_id"]
        assert keeper.starts == 1


def test_superseded_mcp_cannot_attest_or_route_for_replacement(
    runtime: OfflineRuntime, relay_env: dict[str, str]
) -> None:
    files = runtime.files
    with runtime.daemon(), files.client() as cli:
        boot_team(runtime, relay_env, (Harness.OPENCODE,))
        (old_ref, old) = next(iter(runtime.keepers.items()))
        with files.mcp(
            relay_env, name=old_ref.worker_id, **{ATTEMPT_ENV: str(old.auth_file)}
        ) as old_mcp:
            catalog(old_mcp)
            old_mcp.tool("peers")
            assert wait_until(partial(is_ready, cli, old_ref), PROC_WAIT_S)
            old.state = replace(old.state, phase=KeeperPhase.EXITED)
            assert wait_until(
                lambda: attempt_status(cli, old_ref)["process_state"] == "exited", PROC_WAIT_S
            )
            restart = human(
                cli,
                "restart",
                project="team",
                worker_id=old_ref.worker_id,
                attempt_id=old_ref.attempt_id,
                expected_revision=1,
                approval_id=new_id(),
            )
            assert wait_until(lambda: len(runtime.keepers) == 2, PROC_WAIT_S)
            ref = next(item for item in runtime.keepers if item != old_ref)
            replacement = runtime.keepers[ref]
            assert ref.worker_id == old_ref.worker_id
            assert wait_until(lambda: attempt_status(cli, ref)["probe"] == "succeeded", PROC_WAIT_S)
            assert attempt_status(cli, ref)["job_id"] == restart["job_id"]
            assert attempt_status(cli, ref)["ready"] is False
            assert old_mcp.request("ping", {})["result"] == {}
            assert old_mcp.tool_result("peers")["isError"]
            with files.mcp(files.orchestrator(relay_env)) as planner:
                sent = planner.tool("send", to=ref.worker_id, kind="request", body="replacement")
            with files.mcp(
                relay_env, name=ref.worker_id, **{ATTEMPT_ENV: str(replacement.auth_file)}
            ) as fresh:
                catalog(fresh)
                fresh.tool("peers")
                assert wait_until(partial(is_ready, cli, ref), PROC_WAIT_S)
                assert wait_until(partial(bool, replacement.deliveries), PROC_WAIT_S)
                ((source, message_id, body),) = replacement.deliveries
                assert source == "alice"
                assert message_id in sent
                assert "replacement" in body
                assert old.deliveries == []
                assert old_mcp.tool_result("ack", id=message_id)["isError"]
                fresh.tool("ack", id=message_id)
                assert (
                    cli.call("message", {"id": message_id, "source": source})["status"] == "acked"
                )


def test_ack_before_keeper_reply_keeps_both_delivery_facts(
    runtime: OfflineRuntime, relay_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = Event(), Event()
    normal_deliver = OfflineKeeper.deliver

    def delayed(
        keeper: OfflineKeeper, message_id: str, body: str, *, source: str
    ) -> DeliveryAcceptance:
        entered.set()
        if not release.wait(PROC_WAIT_S):
            raise TimeoutError("fixture did not release keeper")
        return normal_deliver(keeper, message_id, body, source=source)

    monkeypatch.setattr(OfflineKeeper, "deliver", delayed)
    files = runtime.files
    with runtime.daemon(), files.client() as cli:
        boot_team(runtime, relay_env, (Harness.OPENCODE,))
        (ref, keeper) = next(iter(runtime.keepers.items()))
        ticket = post(files)
        with (
            files.mcp(files.orchestrator(relay_env)) as planner,
            files.mcp(
                relay_env, name=ref.worker_id, **{ATTEMPT_ENV: str(keeper.auth_file)}
            ) as worker,
        ):
            catalog(worker)
            worker.tool("peers")
            message_id = str(dispatch(planner, ref.worker_id, ticket)["message_id"])
            try:
                assert entered.wait(PROC_WAIT_S)
                worker.tool("ack", id=message_id)
                initial = dispatch_status(cli, message_id)
                assert initial["acknowledged"] is True
                assert initial["delivered"] is False
            finally:
                release.set()
            assert wait_until(
                lambda: dispatch_status(cli, message_id)["delivered"] is True, PROC_WAIT_S
            )
            final = dispatch_status(cli, message_id)
            assert final["delivery_status"] == "acked"
            assert final["acknowledged"] is True


def test_legacy_route_keeps_delivery_label_in_managed_mode(make_rig: MakeRig) -> None:
    from mz_relay.managed.compose import _KeeperRoute
    from mz_relay.managed.keeper_client import KeeperClient

    def no_keeper(_ref: AttemptRef) -> KeeperClient:
        raise AssertionError("legacy delivery selected a keeper")

    rig = make_rig(_KeeperRoute(FakeAdapter(via="legacy-native"), no_keeper))
    rig.register("bob", BOB_SOCKET)
    message_id = rig.queue()

    assert rig.engine.run_once(Harness.OPENCODE) == 1
    assert rig.row(message_id).via == "legacy-native"


def ticket_designation(files: ManagedFiles, ticket: str) -> tuple[object, object]:
    path = files.paths.state_dir / "ext" / "board.db"
    with closing(sqlite3.connect(path)) as db:
        row = db.execute(
            "SELECT designated_worker, version FROM tasks WHERE id=?", (ticket,)
        ).fetchone()
        assert row is not None
        return row[0], row[1]


def persisted_dispatch(files: ManagedFiles, message_id: str, state: str) -> bool:
    board = files.paths.state_dir / "ext" / "board.db"
    with closing(sqlite3.connect(board)) as db:
        return (
            db.execute(
                "SELECT 1 FROM managed_dispatch_outbox WHERE message_id=? AND state=?",
                (message_id, state),
            ).fetchone()
            is not None
        )


@pytest.mark.parametrize(
    "trigger_sql",
    [
        pytest.param(
            """
            CREATE TRIGGER fixture_reject_dispatch BEFORE INSERT ON managed_dispatch_outbox
            BEGIN SELECT RAISE(ABORT, 'fixture intent persistence unavailable'); END
            """,
            id="outbox-insert",
        ),
        pytest.param(
            """
            CREATE TRIGGER fixture_reject_dispatch BEFORE UPDATE OF designated_worker ON tasks
            WHEN OLD.designated_worker IS NULL AND NEW.designated_worker IS NOT NULL
            BEGIN SELECT RAISE(ABORT, 'fixture designation persistence unavailable'); END
            """,
            id="designation-update",
        ),
    ],
)
def test_dispatch_rolls_back_if_either_board_write_fails(
    runtime: OfflineRuntime, relay_env: dict[str, str], trigger_sql: str
) -> None:
    files = runtime.files
    board = files.paths.state_dir / "ext" / "board.db"
    with runtime.daemon(), files.mcp(files.orchestrator(relay_env)) as mcp:
        boot_team(runtime, relay_env, (Harness.OPENCODE,))
        (ref,) = runtime.keepers
        ticket = post(files)
        before = ticket_designation(files, ticket)
        assert before[0] is None
        with closing(sqlite3.connect(board)) as db, db:
            db.execute(trigger_sql)
        args = {
            "project": "team",
            "worker_id": ref.worker_id,
            "ticket_id": ticket,
            "operation_id": f"send-{ticket}",
        }
        assert "project_dispatch" in catalog(mcp)
        assert mcp.tool_result("project_dispatch", **args)["isError"]
        assert ticket_designation(files, ticket) == before
        assert logical_dispatches(files) == []
        with closing(sqlite3.connect(board)) as db, db:
            assert db.execute("SELECT count(*) FROM managed_dispatch_outbox").fetchone() == (0,)
            db.execute("DROP TRIGGER fixture_reject_dispatch")
        sent = call(mcp, "project_dispatch", **args)
        message_id = str(sent["message_id"])
        assert dispatch(mcp, ref.worker_id, ticket)["message_id"] == message_id
        designated = ticket_designation(files, ticket)
        assert designated[0] == ref.worker_id
        with closing(sqlite3.connect(board)) as db:
            assert db.execute("SELECT message_id FROM managed_dispatch_outbox").fetchall() == [
                (message_id,)
            ]


def dispatch_status(cli: RelayClient, message_id: str) -> dict[str, object]:
    return next(
        row
        for row in rows(human(cli, "status", project="team"), "dispatches")
        if row["message_id"] == message_id
    )


def persisted_retry(
    runtime: OfflineRuntime, cli: RelayClient, message_id: str
) -> dict[str, object]:
    board = runtime.files.paths.state_dir / "ext" / "board.db"

    def scheduled() -> bool:
        with closing(sqlite3.connect(board)) as db:
            return (
                db.execute(
                    "SELECT 1 FROM managed_dispatch_outbox "
                    "WHERE message_id=? AND state='pending' AND retry_at>?",
                    (message_id, runtime.clock.now()),
                ).fetchone()
                is not None
            )

    assert wait_until(scheduled, PROC_WAIT_S)
    state = dispatch_status(cli, message_id)
    assert state["state"] == "pending"
    assert state["reason"]
    return state


def advance_to_retry(runtime: OfflineRuntime, state: dict[str, object]) -> None:
    when = state["retry_at"]
    assert isinstance(when, int | float)
    assert when > runtime.clock.now()
    runtime.clock.advance(when - runtime.clock.now())


def logical_dispatches(files: ManagedFiles) -> list[tuple[str, str, str, str]]:
    with closing(sqlite3.connect(files.paths.db)) as db:
        return [
            (str(msg_id), str(recipient), str(kind), str(body))
            for msg_id, recipient, kind, body in db.execute(
                "SELECT id, recipient, kind, body FROM messages WHERE source = ? ORDER BY id",
                ("alice",),
            )
        ]


@pytest.mark.parametrize(
    "interrupt", ["same-daemon", "before-insert", "after-insert", "after-insert-revoked"]
)
def test_dispatch_drains_without_caller_and_recovers_both_boundaries(
    runtime: OfflineRuntime,
    relay_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    interrupt: str,
) -> None:
    files = runtime.files
    attempted: list[ProjectDispatch] = []
    original = RelayService.dispatch_to_worker
    retry = Event()
    retried = Event()

    def interrupted(service: RelayService, request: ProjectDispatch) -> dict[str, object]:
        attempted.append(request)
        if retry.is_set():
            retried.set()
            if interrupt == "after-insert-revoked":
                raise RelayError("not_allowed", "fixture scope changed during replay")
            return original(service, request)
        if interrupt.startswith("after-insert"):
            original(service, request)
        raise OSError("fixture interrupts dispatch before durable completion")

    def assert_completed(cli: RelayClient, message_id: str, worker: str, ticket: str) -> None:
        assert retried.wait(PROC_WAIT_S)
        assert wait_until(partial(persisted_dispatch, files, message_id, "processed"), PROC_WAIT_S)
        assert dispatch_status(cli, message_id)["state"] == "processed"
        assert [(intent.message_id, intent.worker) for intent in attempted] == [
            (message_id, worker),
            (message_id, worker),
        ]
        (message,) = logical_dispatches(files)
        assert message[:3] == (message_id, worker, "request")
        assert f"Ticket: {ticket}" in message[3].splitlines()
        status = dispatch_status(cli, message_id)
        assert status["ticket_id"] == ticket
        assert status["worker_id"] == worker
        assert status["delivery_status"] in {"queued", "delivering", "held", "delivered"}
        assert status["acknowledged"] is False

    monkeypatch.setattr(RelayService, "dispatch_to_worker", interrupted)
    with runtime.daemon(), files.client() as cli:
        boot_team(runtime, relay_env, (Harness.OPENCODE,))
        ref = next(iter(runtime.keepers))
        ticket = post(files)
        with files.mcp(files.orchestrator(relay_env)) as mcp:
            first = dispatch(mcp, ref.worker_id, ticket)
            message_id = str(first["message_id"])
        waiting = persisted_retry(runtime, cli, message_id)
        assert len(attempted) == 1
        designated = ticket_designation(files, ticket)
        assert designated[0] == ref.worker_id
        assert [message[0] for message in logical_dispatches(files)] == (
            [message_id] if interrupt.startswith("after-insert") else []
        )
        if interrupt == "same-daemon":
            retry.set()
            advance_to_retry(runtime, waiting)
            assert_completed(cli, message_id, ref.worker_id, ticket)
            keeper = runtime.keepers[ref]
            with files.mcp(
                relay_env, name=ref.worker_id, **{ATTEMPT_ENV: str(keeper.auth_file)}
            ) as worker:
                catalog(worker)
                worker.tool("peers")
                assert wait_until(
                    lambda: dispatch_status(cli, message_id)["delivery_status"] == "delivered",
                    PROC_WAIT_S,
                )
                assert dispatch_status(cli, message_id)["acknowledged"] is False
                worker.tool("ack", id=message_id)
                assert dispatch_status(cli, message_id)["acknowledged"] is True
    if interrupt != "same-daemon":
        retry.set()
        with runtime.daemon(), files.client() as cli:
            assert dispatch_status(cli, message_id) == waiting
            assert len(attempted) == 1
            advance_to_retry(runtime, waiting)
            assert_completed(cli, message_id, ref.worker_id, ticket)
            with files.mcp(files.orchestrator(relay_env)) as mcp:
                assert dispatch(mcp, ref.worker_id, ticket)["message_id"] == message_id
            assert ticket_designation(files, ticket) == designated
            assert len(logical_dispatches(files)) == 1


def test_dispatch_retry_does_not_match_an_existing_reply(
    runtime: OfflineRuntime, relay_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from mz_relay.envelope import Status
    from mz_relay.store import Store
    from relay_rig import envelope

    files = runtime.files
    retry = Event()
    original = RelayService.dispatch_to_worker

    def defer(service: RelayService, request: ProjectDispatch) -> dict[str, object]:
        if not retry.is_set():
            raise OSError("fixture defers dispatch")
        return original(service, request)

    monkeypatch.setattr(RelayService, "dispatch_to_worker", defer)
    with runtime.daemon(), files.client() as cli:
        boot_team(runtime, relay_env, (Harness.OPENCODE,))
        (ref,) = runtime.keepers
        ticket = post(files)
        with files.mcp(files.orchestrator(relay_env)) as planner:
            message_id = str(dispatch(planner, ref.worker_id, ticket)["message_id"])
        pending = persisted_retry(runtime, cli, message_id)
        now = runtime.clock.now()
        message = envelope(message_id, to=ref.worker_id, body=f"Ticket: {ticket}", at=now)
        reply = replace(message, context_id=new_id(), in_reply_to=new_id(), hop=1)
        with closing(Store(files.paths.db)) as store:
            store.insert_message(reply, Status.ACKED, now, next_attempt_at=None)
        retry.set()
        advance_to_retry(runtime, pending)
        assert wait_until(partial(persisted_dispatch, files, message_id, "terminal"), PROC_WAIT_S)
        status = dispatch_status(cli, message_id)
        assert status["acknowledged"] is False
        assert status["delivery_status"] is None
        assert ticket_designation(files, ticket)[0] is None
        reply_state = cli.call(
            "message", {"source": "alice", "id": message_id, "operator_credential": OPERATOR}
        )
        assert reply_state["status"] == "acked"


@pytest.mark.parametrize("revocation", ["orchestrator", "recipient", "same-worker-new-version"])
def test_pending_dispatch_rejects_revoked_or_stale_scope(
    runtime: OfflineRuntime,
    relay_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    revocation: str,
) -> None:
    files = runtime.files
    calls: list[str] = []

    def defer(_service: RelayService, request: ProjectDispatch) -> dict[str, object]:
        calls.append(request.message_id)
        raise OSError("fixture defers dispatch")

    monkeypatch.setattr(RelayService, "dispatch_to_worker", defer)
    with runtime.daemon(), files.client() as cli:
        boot_team(runtime, relay_env, (Harness.OPENCODE, Harness.PI, Harness.CODEX))
        by_harness = {keeper.harness: ref for ref, keeper in runtime.keepers.items()}
        designated = by_harness[Harness.OPENCODE]
        other = by_harness[Harness.PI]
        reviewer = by_harness[Harness.CODEX]
        ticket, unassigned = post(files), post(files)
        open_for_claim = post(files)
        with files.mcp(files.orchestrator(relay_env)) as mcp:
            message_id = str(dispatch(mcp, designated.worker_id, ticket)["message_id"])
        waiting = persisted_retry(runtime, cli, message_id)
        with files.mcp(
            relay_env,
            name=other.worker_id,
            harness=Harness.PI.value,
            **{ATTEMPT_ENV: str(runtime.keepers[other].auth_file)},
        ) as worker:
            assert worker.tool_result("board_claim", id=ticket)["isError"]
            assert unassigned in worker.tool("board_claim", project="team")
            assert unassigned in worker.tool(
                "board_update", id=unassigned, state="review", note="Fixture report"
            )
        with files.mcp(
            relay_env,
            name=reviewer.worker_id,
            harness=Harness.CODEX.value,
            **{ATTEMPT_ENV: str(runtime.keepers[reviewer].auth_file)},
        ) as review:
            tools = catalog(review)
            assert "board_review" in tools
            assert "board_claim" not in tools
            assert "approved" in review.tool("board_review", id=unassigned, decision="approve")
            denied = review.request(
                "tools/call", {"name": "board_claim", "arguments": {"id": open_for_claim}}
            )
            assert "error" in denied or denied["result"]["isError"]
        status = human(cli, "status", project="team")
        assert {item["id"]: item["state"] for item in rows(status, "tickets")} == {
            ticket: "open",
            unassigned: "done",
            open_for_claim: "open",
        }
        assert any(
            report["ticket_id"] == unassigned and report["text"] == "Fixture report"
            for report in rows(status, "reports")
        )
        assert calls == [message_id]
    board = files.paths.state_dir / "ext" / "board.db"
    if revocation == "orchestrator":
        files.edit_config(', "dispatch"', "")
    elif revocation == "recipient":
        with closing(sqlite3.connect(board)) as db, db:
            db.execute(
                "UPDATE managed_workers SET limits=json_set(limits,'$.actions',json('[]')) "
                "WHERE project='team' AND worker_id=?",
                (designated.worker_id,),
            )
    else:
        with closing(sqlite3.connect(board)) as db, db:
            db.execute("UPDATE tasks SET version=version+1 WHERE id=?", (ticket,))
    changed = ticket_designation(files, ticket)
    with runtime.daemon(), files.client() as cli:
        assert dispatch_status(cli, message_id) == waiting
        advance_to_retry(runtime, waiting)
        assert wait_until(partial(persisted_dispatch, files, message_id, "terminal"), PROC_WAIT_S)
        end = dispatch_status(cli, message_id)
        assert end["reason"]
        assert end["reason"] != waiting["reason"]
        assert end.get("retry_at") is None
        assert calls == [message_id]
        assert logical_dispatches(files) == []
        if revocation == "same-worker-new-version":
            assert ticket_designation(files, ticket) == changed
        else:
            assert ticket_designation(files, ticket)[0] is None
    with runtime.daemon(), files.client() as cli:
        assert dispatch_status(cli, message_id) == end
        assert calls == [message_id]
