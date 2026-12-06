"""Exercise operator setup and the static wake fence with local harness fixtures."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

import pytest
from mz_relay import wake_enrollment
from mz_relay.cli import Terminal, main
from mz_relay.envelope import Status
from mz_relay.ids import new_id
from mz_relay.managed.keeper_client import ProcessIdentity
from mz_relay.message_wake import BoardWakePage, MessageWake
from mz_relay.paths import Paths
from mz_relay.roster import AgentSpec, Harness, load_roster
from mz_relay.store import CodexCutover, Registration, Store
from relay_rig import FakeClock, InThread, envelope

SESSION = "1673b245-d783-4c21-8f52-ab192a80f514"
NAME = "build-agent"
TERMINAL = Terminal(lambda: True, lambda _: "yes", {})
FIXTURE_PROOF = "operator-fixture-key"
OTHER_SESSION = "9cc9ff38-de96-4ed6-b6b3-4ea935c71f42"


@dataclass(frozen=True)
class Local:
    paths: Paths
    harness: Harness
    executable: Path
    workspace: Path
    account: Path
    session_file: Path

    @property
    def config(self) -> Path:
        return self.paths.config_dir / "managed.toml"

    @property
    def wake(self) -> Path:
        return self.paths.config_dir / "wake.toml"

    def enroll(self) -> int:
        return main(
            [
                "wake",
                "enroll",
                NAME,
                "--repository",
                "main",
                "--profile",
                "native",
                "--session",
                SESSION,
            ],
            terminal=TERMINAL,
        )

    def fixture_cli(self, *, version: str | None = None, signed_in: bool = True) -> None:
        if version is None:
            version = (
                "codex-cli 0.173.0" if self.harness is Harness.CODEX else "2.1.332 (Claude Code)"
            )
        self.executable.write_text(
            "#!/bin/sh\n"
            'if [ -n "${ANTHROPIC_API_KEY:-}${OPENAI_API_KEY:-}" ] || '
            '[ -n "${MZ_RELAY_ORCHESTRATOR_AUTH_FILE:-}" ]; then exit 9; fi\n'
            f"if [ \"$1\" = --version ]; then printf '%s\\n' '{version}'; exit 0; fi\n"
            'account="${CODEX_HOME:-${CLAUDE_CONFIG_DIR:-}}"\n'
            f"if [ \"$account\" != '{self.account}' ]; then exit 8; fi\n"
            'if [ "$1 $2" = "login status" ] || [ "$1 $2" = "auth status" ]; then\n'
            f"  printf '%s\\n' '{{\"loggedIn\": {str(signed_in).lower()}}}'\n"
            f"  exit {0 if signed_in else 1}\n"
            "fi\nexit 7\n"
        )
        self.executable.chmod(0o700)

    def native_session(self, cwd: Path) -> None:
        data = (
            {"type": "session_meta", "payload": {"id": SESSION, "cwd": str(cwd)}}
            if self.harness is Harness.CODEX
            else {"type": "user", "sessionId": SESSION, "cwd": str(cwd)}
        )
        self.session_file.write_text(json.dumps(data) + "\n")


@pytest.fixture(params=[Harness.CODEX, Harness.CLAUDE])
def local(
    relay_paths: Paths, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Local:
    harness = Harness(request.param)
    root = relay_paths.config_dir
    workspace, account = root / "work", root / "account"
    workspace.mkdir()
    account.mkdir()
    launcher = root / "fixture-cli"
    assert root == relay_paths.runtime_dir.parent
    monkeypatch.setenv("MZ_RELAY_HOME", str(root))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ignored-fixture-env")
    monkeypatch.setenv("OPENAI_API_KEY", "ignored-fixture-env")
    monkeypatch.setenv("MZ_RELAY_ORCHESTRATOR_AUTH_FILE", "/fake/protected")
    harness_fields = (
        f'codex_home = "{account}"\ncodex_thread = "unused-rename"'
        if harness is Harness.CODEX
        else f'claude_config_dir = "{account}"'
    )
    relay_paths.roster.write_text(f"""version = 1
[agents.{NAME}]
harness = "{harness}"
label = "personal"
zone = "personal"
role = "builder"
description = "Tests the exact static wake identity."
cwd = "{workspace}"
{harness_fields}
""")
    for key, proof in (("operator.key", FIXTURE_PROOF), ("orc.key", "orchestrator-fixture-key")):
        file = root / key
        file.write_text(proof + "\n")
        file.chmod(0o600)
    config = root / "managed.toml"
    config.write_text(f"""operator_capability = "operator.key"
executable_roots = ["{root}"]
[repositories]
main = "{workspace}"
[profiles.native]
harness = "{harness}"
label = "personal"
zone = "personal"
account = "{account}"
executable = "{launcher}"
model = "fixture-model"
tools = "full"
scope = "workspace"
""")
    config.chmod(0o600)
    if harness is Harness.CODEX:
        session_file = (
            account / "sessions/2026/12/04" / f"rollout-2026-12-04T00-00-00-{SESSION}.jsonl"
        )
    else:
        session_file = account / "projects/fixture" / f"{SESSION}.jsonl"
    session_file.parent.mkdir(parents=True)
    fixture = Local(relay_paths, harness, launcher, workspace, account, session_file)
    fixture.fixture_cli()
    fixture.native_session(workspace)
    return fixture


@pytest.mark.parametrize("board_only", [False, True])
def test_enrollment_resumes_exact_session_through_shared_fence(
    local: Local, board_only: bool
) -> None:
    assert local.enroll() == 0
    assert stat.S_IMODE(local.wake.stat().st_mode) == 0o600
    assert "command" not in local.wake.read_text()
    assert FIXTURE_PROOF not in local.wake.read_text()
    assert main(["wake", "stop", NAME], terminal=TERMINAL) == 0
    assert local.enroll() == 0
    assert "stopped = true" in local.wake.read_text()

    paths = local.paths
    calls: list[tuple[str, tuple[str, ...]]] = []
    clock = FakeClock()
    record = ProcessIdentity.capture(os.getpid())
    assert record is not None

    def launch(spec: AgentSpec, argv: tuple[str, ...]) -> ProcessIdentity:
        calls.append((spec.name, argv))
        return record

    with closing(Store(paths.db)) as store:
        work = new_id()
        if not board_only:
            store.insert_message(
                envelope(work, source="user", label="local", to=NAME, at=clock.now()),
                Status.QUEUED,
                clock.now(),
                next_attempt_at=None,
            )
        roster = load_roster(paths.roster, pw_home=paths.pw_home)
        wake = MessageWake(
            paths,
            store.wakes,
            clock,
            launch,
            board_work=(lambda _spec, _after: BoardWakePage((work,))) if board_only else None,
            board_admission=lambda spec, operation: nullcontext(
                spec.name == NAME and operation == work
            ),
        )
        wake.run_once(roster, lambda: False)
        assert not calls
        assert main(["wake", "enable", NAME], terminal=TERMINAL) == 0
        local.fixture_cli(version="0.0.1")
        wake.run_once(roster, lambda: False)
        assert not calls
        local.fixture_cli()
        assert local.enroll() == 0
        wake.run_once(roster, lambda: False)
        wake.run_once(roster, lambda: False)
        assert len(calls) == 1
    name, argv = calls[0]
    assert name == NAME
    assert argv[0] == str(local.executable)
    assert SESSION in argv
    assert "unused-rename" not in argv
    assert all(FIXTURE_PROOF not in value and work not in value for value in argv)
    if local.harness is Harness.CODEX:
        assert argv[1:3] == ("exec", "resume")
        assert f'MZ_RELAY_NAME = "{NAME}"' in " ".join(argv)
        overrides = [value for flag, value in pairwise(argv) if flag == "-c"]
        prefix = "mcp_servers.mz-relay.tools."
        assert [value for value in overrides if "approval_mode" in value] == [
            f'{prefix}{tool}.approval_mode="approve"'
            for tool in ("board_reservation", "board_get", "board_claim", "inbox", "ack")
        ]
        assert [value for value in overrides if value.startswith("approval_policy=")] == [
            'approval_policy="never"'
        ]
    else:
        assert argv[argv.index("--resume") + 1] == SESSION
        mcp = json.loads(argv[argv.index("--mcp-config") + 1])
        assert mcp["mcpServers"]["relay"]["env"]["MZ_RELAY_NAME"] == NAME


def test_another_identity_cannot_enroll_the_same_native_session(
    local: Local, capsys: pytest.CaptureFixture[str]
) -> None:
    assert local.enroll() == 0
    roster = local.paths.roster.read_text()
    local.paths.roster.write_text(roster.replace(f"[agents.{NAME}]", "[agents.other]"))
    before = local.wake.read_bytes()
    assert (
        main(
            [
                "wake",
                "enroll",
                "other",
                "--repository",
                "main",
                "--profile",
                "native",
                "--session",
                SESSION,
            ],
            terminal=TERMINAL,
        )
        == 1
    )
    assert "native session belongs to another enrollment" in capsys.readouterr().err
    assert local.wake.read_bytes() == before


@pytest.mark.parametrize(
    ("invalid", "diagnostic"),
    [
        ("version", "wake_version_unsupported"),
        ("account", "wake_account_unavailable"),
        ("workspace", "wake_session_unverified"),
        ("operator", "operator capability"),
        ("protected", "unprotected static"),
    ],
)
def test_enrollment_rejects_distinct_binding_failures(
    local: Local, invalid: str, diagnostic: str, capsys: pytest.CaptureFixture[str]
) -> None:
    if invalid == "version":
        local.fixture_cli(version="0.0.1")
    elif invalid == "account":
        local.fixture_cli(signed_in=False)
    elif invalid == "workspace":
        local.native_session(local.account)
    elif invalid == "operator":
        (local.paths.config_dir / "operator.key").unlink()
    else:
        with local.config.open("a") as file:
            file.write(f"""
[orchestrators.{NAME}]
capability = "orc.key"
projects = ["delivery"]
profiles = ["native"]
repositories = ["main"]
actions = ["dispatch"]
""")
    assert local.enroll() == 1
    assert diagnostic in capsys.readouterr().err
    assert not local.wake.exists()


def test_unindexed_session_requires_an_unambiguous_roster_identity(local: Local) -> None:
    roster = local.paths.roster.read_text()
    with local.paths.roster.open("a") as out:
        out.write(
            "\n" + roster[roster.index("[agents.") :].replace(f"[agents.{NAME}]", "[agents.other]")
        )
    assert local.enroll() == 1
    assert not local.wake.exists()


def test_codex_roster_binding_cannot_be_replaced_by_enrollment(local: Local) -> None:
    if local.harness is not Harness.CODEX:
        pytest.skip("Codex thread names are roster-bound")
    (local.account / "session_index.jsonl").write_text(
        json.dumps(
            {
                "id": OTHER_SESSION,
                "thread_name": "unused-rename",
                "updated_at": "2026-12-04T00:00:00Z",
            }
        )
        + "\n"
    )
    assert local.enroll() == 1
    assert not local.wake.exists()


@pytest.mark.parametrize("online", [False, True])
def test_manual_binding_under_another_name_blocks_enrollment(local: Local, online: bool) -> None:
    binding: dict[str, object]
    if local.harness is Harness.CODEX:
        (local.account / "session_index.jsonl").write_text(
            json.dumps(
                {
                    "id": SESSION,
                    "thread_name": "manual-thread",
                    "updated_at": "2026-12-04T00:00:00Z",
                }
            )
            + "\n"
        )
        binding = {"codex_home": str(local.account), "codex_thread": "manual-thread"}
    else:
        binding = {"config_dir": str(local.account), "session_id": SESSION}
    with closing(Store(local.paths.db)) as store:
        store.upsert_registration(
            Registration(
                "existing-token",
                "other",
                local.harness,
                "mcp",
                "fixture",
                binding,
                os.getpid(),
                1.0,
                1.0,
                online,
            )
        )
    assert local.enroll() == 1
    assert not local.wake.exists()


@pytest.mark.parametrize("local", [Harness.CODEX], indirect=True)
@pytest.mark.parametrize(
    "source", ["own roster", "foreign roster", "own saved", "foreign saved", "own saved explicit"]
)
def test_uuid_shaped_codex_name_uses_indexed_owner(local: Local, source: str) -> None:
    own = source.startswith("own")
    thread, indexed_id = (SESSION, OTHER_SESSION) if own else (OTHER_SESSION, SESSION)
    (local.account / "session_index.jsonl").write_text(
        json.dumps({"thread_name": thread, "id": indexed_id, "updated_at": "2026-12-04T00:00:00Z"})
        + "\n"
    )
    if source == "own roster":
        roster = local.paths.roster.read_text()
        local.paths.roster.write_text(roster.replace("unused-rename", thread))
    elif source == "foreign roster":
        roster = local.paths.roster.read_text()
        other = roster[roster.index("[agents.") :].replace(f"[agents.{NAME}]", "[agents.other]")
        other = other.replace(f'cwd = "{local.workspace}"', f'cwd = "{local.account}"')
        with local.paths.roster.open("a") as out:
            out.write("\n" + other.replace("unused-rename", thread))
    else:
        binding: dict[str, object] = {"codex_home": str(local.account), "codex_thread": thread}
        if source == "own saved explicit":
            binding["native_id"] = SESSION
        with closing(Store(local.paths.db)) as store:
            store.upsert_registration(
                Registration(
                    "indexed-token",
                    NAME if own else "other",
                    Harness.CODEX,
                    "mcp",
                    "fixture",
                    binding,
                    os.getpid(),
                    1.0,
                    1.0,
                    own,
                )
            )
    allowed = source == "own saved explicit"
    assert local.enroll() == (0 if allowed else 1)
    assert local.wake.exists() == allowed


@pytest.mark.parametrize("route", ["source", "destination", "uuid"])
def test_persisted_codex_cutover_blocks_enrollment(local: Local, route: str) -> None:
    if local.harness is not Harness.CODEX:
        pytest.skip("Cutover applies to Codex")
    with closing(Store(local.paths.db)) as store:
        assert store.cutover_codex(
            CodexCutover(
                NAME if route == "source" else "old",
                NAME if route == "destination" else "new",
                SESSION if route == "uuid" else OTHER_SESSION,
                b"fixture-cutover-digest",
            ),
            1.0,
        )
    assert local.enroll() == 1
    assert not local.wake.exists()


@pytest.mark.parametrize(
    "mutation", ["profile", "binary", "protected", "roster", "manual", "offline", "unresolved"]
)
def test_native_authority_is_rechecked_inside_board_admission(local: Local, mutation: str) -> None:
    assert local.enroll() == 0
    paths = local.paths
    clock = FakeClock()
    launches: list[str] = []
    record = ProcessIdentity.capture(os.getpid())
    assert record is not None
    waiting = threading.Event()
    entered = threading.Event()

    def launch(spec: AgentSpec, argv: tuple[str, ...]) -> ProcessIdentity:
        launches.append(spec.name)
        return record

    with closing(Store(paths.db)) as store:

        @contextmanager
        def admit(_spec: AgentSpec, _operation: str) -> Iterator[bool]:
            waiting.set()
            assert entered.wait(3)
            yield True

        def mutate_authority() -> None:
            if mutation == "profile":
                config = local.config.read_text()
                local.config.write_text(config.replace("fixture-model", "changed-model"))
            elif mutation == "binary":
                local.fixture_cli(version="0.0.1")
            elif mutation == "protected":
                with local.config.open("a") as out:
                    out.write(f"""
[orchestrators.{NAME}]
capability = "orc.key"
projects = []
profiles = []
repositories = []
actions = []
""")
            elif mutation in {"manual", "offline", "unresolved"}:
                native: dict[str, object] = {"native_id": SESSION, "session_id": SESSION}
                store.upsert_registration(
                    Registration(
                        "existing-token",
                        "other",
                        local.harness,
                        "mcp",
                        "fixture",
                        None if mutation == "unresolved" else native,
                        os.getpid(),
                        1.0,
                        1.0,
                        mutation != "offline",
                    )
                )
            else:
                original = paths.roster.read_text()
                paths.roster.write_text(original.replace('role = "builder"', 'role = "other"'))

        roster = load_roster(paths.roster, pw_home=paths.pw_home)
        wake = MessageWake(
            paths,
            store.wakes,
            clock,
            launch,
            board_work=lambda _spec, _after: BoardWakePage(("operation",)),
            board_admission=admit,
        )
        runner = InThread(lambda: wake.run_once(roster, lambda: False))
        try:
            assert waiting.wait(3)
            mutate_authority()
        finally:
            entered.set()
            runner.result()
        assert not launches
        failed = store.wakes.get(NAME)
        assert failed is not None
        assert failed.state == "failed"


def test_legacy_launch_holds_operator_stop_fence(local: Local) -> None:
    local.wake.write_text(f'[agents.{NAME}]\ncommand = ["/fixture/resume"]\n')
    local.wake.chmod(0o600)
    observed: list[bool] = []
    process = ProcessIdentity.capture(os.getpid())
    assert process is not None

    def launch(_spec: AgentSpec, _argv: tuple[str, ...]) -> ProcessIdentity:
        fd = os.open(local.paths.config_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                observed.append(True)
            else:
                observed.append(False)
        finally:
            os.close(fd)
        return process

    with closing(Store(local.paths.db)) as store:
        wake = MessageWake(
            local.paths,
            store.wakes,
            FakeClock(),
            launch,
            board_work=lambda _spec, _after: BoardWakePage(("operation",)),
            board_admission=lambda _spec, _operation: nullcontext(True),
        )
        wake.run_once(load_roster(local.paths.roster, pw_home=local.paths.pw_home), lambda: False)
    assert observed == [True]


@pytest.mark.parametrize("explicit_account", [False, True])
def test_unresolved_online_same_account_registration_blocks_enrollment(
    local: Local, explicit_account: bool
) -> None:
    roster = local.paths.roster.read_text()
    other = roster[roster.index("[agents.") :].replace(f"[agents.{NAME}]", "[agents.other]")
    other = other.replace(f'cwd = "{local.workspace}"', f'cwd = "{local.account}"')
    other = other.replace("unused-rename", "other-unindexed-name")
    with local.paths.roster.open("a") as out:
        out.write("\n" + other)
    binding: dict[str, object] | None = None
    if explicit_account:
        if local.harness is Harness.CODEX:
            binding = {"codex_home": str(local.account), "codex_thread": "other-unindexed-name"}
        else:
            binding = {"config_dir": str(local.account)}
    with closing(Store(local.paths.db)) as store:
        store.upsert_registration(
            Registration(
                "existing-token",
                "other",
                local.harness,
                "mcp",
                "fixture",
                binding,
                os.getpid(),
                1.0,
                1.0,
                True,
            )
        )
    assert local.enroll() == 1
    assert not local.wake.exists()


def test_distinct_verified_online_session_does_not_block_enrollment(local: Local) -> None:
    binding: dict[str, object] = (
        {"codex_home": str(local.account), "native_id": OTHER_SESSION}
        if local.harness is Harness.CODEX
        else {"config_dir": str(local.account), "session_id": OTHER_SESSION}
    )
    with closing(Store(local.paths.db)) as store:
        store.upsert_registration(
            Registration(
                "existing-token",
                "other",
                local.harness,
                "mcp",
                "fixture",
                binding,
                os.getpid(),
                1.0,
                1.0,
                True,
            )
        )
    assert local.enroll() == 0


def test_binary_replaced_after_final_owner_lookup_never_launches(
    local: Local, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert local.enroll() == 0
    check = wake_enrollment._require_session_owner
    checked: list[str] = []
    launches: list[str] = []

    def replace_after_lookup(paths: Paths, spec: AgentSpec, account: Path, session: str) -> None:
        check(paths, spec, account, session)
        checked.append(session)
        original = local.executable
        moved = original.with_name("original-fixture-bin")
        original.rename(moved)
        local.fixture_cli(version="0.0.1")

    def launch(spec: AgentSpec, _argv: tuple[str, ...]) -> ProcessIdentity:
        launches.append(spec.name)
        process = ProcessIdentity.capture(os.getpid())
        assert process is not None
        return process

    monkeypatch.setattr(wake_enrollment, "_require_session_owner", replace_after_lookup)
    with closing(Store(local.paths.db)) as store:
        wake = MessageWake(
            local.paths,
            store.wakes,
            FakeClock(),
            launch,
            board_work=lambda _spec, _after: BoardWakePage(("operation",)),
            board_admission=lambda _spec, _operation: nullcontext(True),
        )
        wake.run_once(load_roster(local.paths.roster, pw_home=local.paths.pw_home), lambda: False)
        assert checked == [SESSION]
        assert not launches
        state = store.wakes.get(NAME)
        assert state is not None
        assert state.state == "failed"


def test_native_wake_uses_project_registration_board_order(local: Local) -> None:
    assert local.enroll() == 0
    order: list[str] = []

    def launch(_spec: AgentSpec, _argv: tuple[str, ...]) -> ProcessIdentity:
        order.append("spawn")
        process = ProcessIdentity.capture(os.getpid())
        assert process is not None
        return process

    with closing(Store(local.paths.db)) as store:

        def registration_is_held() -> bool:
            if not store.registration_lock.acquire(blocking=False):
                return True
            store.registration_lock.release()
            return False

        @contextmanager
        def project() -> Iterator[None]:
            assert not InThread(registration_is_held).result()
            order.append("project")
            yield
            order.append("project release")

        @contextmanager
        def admit(_spec: AgentSpec, _operation: str) -> Iterator[bool]:
            assert InThread(registration_is_held).result()
            order.append("board")
            yield True
            order.append("board release")

        wake = MessageWake(
            local.paths,
            store.wakes,
            FakeClock(),
            launch,
            board_work=lambda _spec, _after: BoardWakePage(("operation",)),
            board_admission=admit,
            project_lock=project,
        )
        wake.run_once(load_roster(local.paths.roster, pw_home=local.paths.pw_home), lambda: False)
    assert order == ["project", "board", "spawn", "board release", "project release"]
