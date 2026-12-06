"""Smoke the built wheel through a clean Python environment outside the checkout."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from http.client import HTTPConnection
from pathlib import Path
from typing import NotRequired, TypedDict
from urllib.parse import urlsplit
from zipfile import ZipFile

import pytest
from fakes_claude import claude_roster
from mz_relay.errors import PathError
from mz_relay.install import Installer
from relay_rig import (
    BIN,
    PLUGIN,
    SRC,
    RawConn,
    daemon_pid,
    paths_in,
    pull_roster,
    relayd_call,
    wait_until,
)

REPO = PLUGIN.parents[1].resolve()
UI = SRC / "mz_relay" / "ui"
TIMEOUT = 15
SIGN_IN_URL = re.compile(r"http://127\.0\.0\.1:[0-9]+/")


class McpRequest(TypedDict):
    method: str
    id: NotRequired[int]
    params: NotRequired[Mapping[str, object]]


@dataclass(frozen=True)
class InstalledWheel:
    wheel: Path
    venv: Path
    cwd: Path
    env: dict[str, str]

    @property
    def python(self) -> Path:
        return self.venv / "bin" / "python"

    @property
    def cli(self) -> Path:
        return self.venv / "bin" / "mz-relay"

    def assert_python(self, pid: int) -> None:
        witness = self.venv / "python-witness" / str(pid)
        assert witness.is_file(), f"launcher PID {pid} did not enter fixture Python"
        executable, prefix = json.loads(witness.read_text(encoding="utf-8"))
        assert Path(prefix).resolve() == self.venv.resolve(), (pid, executable, prefix)
        assert Path(executable).parent == self.python.parent, (pid, executable)
        assert Path(executable).samefile(self.python), (pid, executable)


def run(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin: str | None = None,
    timeout: int = TIMEOUT,
    installed: InstalledWheel | None = None,
) -> subprocess.CompletedProcess[str]:
    with subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            raise
        assert process.returncode == 0, (args, process.returncode, stdout, stderr)
        if installed is not None:
            installed.assert_python(process.pid)
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)


def install_python_witness(venv: Path) -> None:
    # Isolated Python (-I) still loads venv .pth files. PID keys distinguish the
    # final exec from a shim's interpreter preflight subprocess.
    directory = venv / "python-witness"
    directory.mkdir()
    (site_packages,) = venv.glob("lib/python*/site-packages")
    (site_packages / "_mz_relay_test_witness.py").write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(directory)!r}, str(os.getpid())).write_text(\n"
        "    json.dumps([sys.executable, sys.prefix]), encoding='utf-8'\n"
        ")\n",
        encoding="utf-8",
    )
    (site_packages / "_mz_relay_test_witness.pth").write_text(
        "import _mz_relay_test_witness\n", encoding="utf-8"
    )


@pytest.fixture(scope="module")
def installed_wheel(tmp_path_factory: pytest.TempPathFactory) -> InstalledWheel:
    manifest = PLUGIN / "pyproject.toml"
    assert manifest.is_file(), f"missing wheel project manifest: {manifest}"
    root = tmp_path_factory.mktemp("relay-wheel")
    assert not root.resolve().is_relative_to(REPO)
    home = root / "home"
    home.mkdir()
    cwd = root / "empty"
    cwd.mkdir()
    env = {"PATH": os.defpath, "HOME": str(home), "LC_ALL": "C.UTF-8"}
    uv_path = shutil.which("uv")
    assert uv_path is not None, "uv is required to build and install the wheel"
    uv = str(Path(uv_path).resolve())
    uv_options = ["--no-config", "--no-python-downloads"]
    env["UV_CACHE_DIR"] = str(root / "uv-cache")
    dist = root / "dist"
    run(
        [
            uv,
            "build",
            *uv_options,
            "--wheel",
            "--python",
            sys.executable,
            "--out-dir",
            str(dist),
            str(PLUGIN),
        ],
        cwd=cwd,
        env=env,
        timeout=120,
    )
    wheels = sorted(dist.glob("*.whl"))
    assert len(wheels) == 1, f"expected one wheel from {manifest}, got {wheels}"

    venv = root / "venv"
    run([sys.executable, "-I", "-m", "venv", "--without-pip", str(venv)], cwd=cwd, env=env)
    installed = InstalledWheel(
        wheels[0],
        venv,
        cwd,
        {
            **env,
            "PATH": os.pathsep.join((str(venv / "bin"), os.defpath)),
            "MZ_RELAY_PYTHON": str(venv / "bin" / "python"),
        },
    )
    run(
        [
            uv,
            "pip",
            "install",
            *uv_options,
            "--offline",
            "--no-index",
            "--no-deps",
            "--python",
            str(installed.python),
            str(installed.wheel),
        ],
        cwd=cwd,
        env=env,
    )
    install_python_witness(venv)
    return installed


def repository_version() -> str:
    version = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
    assert isinstance(version, str)
    return version


def assert_fixture_path(path: Path, *roots: Path) -> None:
    assert path.is_absolute(), path
    assert any(path.resolve().is_relative_to(root.resolve()) for root in roots), path


def assert_installed_executable(
    path: Path, installed: InstalledWheel, *private_roots: Path
) -> None:
    # Venv Python may itself be a symlink to the selected base interpreter.
    if path != installed.python:
        assert_fixture_path(path, installed.venv, Path(installed.env["HOME"]), *private_roots)
    assert path.is_file(), path
    assert os.access(path, os.X_OK), path


def test_clean_wheel_has_no_runtime_dependencies_and_launches(
    installed_wheel: InstalledWheel, private_relay_home: Path
) -> None:
    installed = installed_wheel
    env = {
        **installed.env,
        "MZ_RELAY_HOME": str(private_relay_home),
        "PYAPP": str(installed.python),
    }
    assert_installed_executable(installed.cli, installed)
    probe = """
import importlib.metadata as metadata
import json
import os
import site
import sys
from pathlib import Path

import mz_relay
from mz_relay.launcher import relay_command

dist = metadata.distribution("mz-relay")
assert sys.version_info >= (3, 12)
assert sys.prefix != sys.base_prefix and site.ENABLE_USER_SITE is False
assert "PYTHONPATH" not in os.environ
assert Path(mz_relay.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
assert dist.metadata["Requires-Python"] == ">=3.12"
assert not dist.requires, dist.requires
assert [item.metadata["Name"] for item in metadata.distributions()] == ["mz-relay"]
print(json.dumps([dist.version, mz_relay.__version__, relay_command("version")]))
"""
    metadata_version, module_version, command = json.loads(
        run([str(installed.python), "-c", probe], cwd=installed.cwd, env=env).stdout
    )
    expected = repository_version()
    assert metadata_version == module_version == expected
    assert_installed_executable(Path(command[0]), installed, private_relay_home)
    for arg in command[1:]:
        path = Path(arg)
        if path.is_absolute():
            assert_fixture_path(path, installed.venv, Path(env["HOME"]), private_relay_home)
    for launch in ([str(installed.cli), "version"], command):
        result = run(launch, cwd=installed.cwd, env=env, installed=installed)
        assert result.stdout == f"mz-relay {expected}\n"


def test_pyapp_entrypoint_binds_location_only_for_standalone_launch(
    installed_wheel: InstalledWheel, private_relay_home: Path
) -> None:
    installed = installed_wheel
    executable = private_relay_home / "renamed standalone"
    executable.write_text("#!/bin/sh\nexit 93\n")
    executable.chmod(0o700)
    env = {
        **installed.env,
        "MZ_RELAY_HOME": str(private_relay_home),
        "PYAPP": str(executable),
    }
    probe = """
import os
import sys
from unittest.mock import patch

from mz_relay.runtime_assets import BUNDLED_PLUGIN, native_launcher, pyapp_main, relay_command

owning_executable = os.environ["PYAPP"]
assert relay_command("version")[0] == sys.executable
assert str(native_launcher(BUNDLED_PLUGIN)) != owning_executable

def check_entry():
    commands = (
        ("daemon", "--ui"),
        ("_managed-keeper", "/worker-root", "worker", "attempt"),
        ("mcp", "--harness", "claude"),
    )
    for args in commands:
        assert relay_command(*args) == [owning_executable, *args]
    assert str(native_launcher(BUNDLED_PLUGIN)) == owning_executable
    return 0

with patch("mz_relay.cli.main", check_entry):
    assert pyapp_main() == 0

for invalid in (None, "1", "relative", owning_executable + ".missing"):
    if invalid is None:
        os.environ.pop("PYAPP", None)
    else:
        os.environ["PYAPP"] = invalid
    with patch("mz_relay.cli.main", return_value=0):
        assert pyapp_main() == 0
    assert relay_command("version")[0] == sys.executable
"""
    run([str(installed.python), "-c", probe], cwd=installed.cwd, env=env)
    run(
        [
            str(installed.python),
            "-c",
            "from mz_relay.runtime_assets import pyapp_main; raise SystemExit(pyapp_main())",
            "install",
            "pi",
            "--dest",
            str(private_relay_home / "adapter.ts"),
        ],
        cwd=installed.cwd,
        env=env,
    )
    record = json.loads(paths_in(private_relay_home).install_record.read_text())
    assert record["bin"] == str(executable)


def test_bundled_hook_import_failure(installed_wheel: InstalledWheel, tmp_path: Path) -> None:
    installed = installed_wheel
    with ZipFile(installed.wheel) as wheel:
        runner = Path(wheel.extract("mz_relay/native/bin/_mz_relay_run.py", tmp_path))
    package = tmp_path / "mz_relay"
    (package / "__init__.py").touch()
    (package / "cli.py").write_text("def broken(\n")
    command = [str(installed.python), "-I", "-B", str(runner)]
    hook = run([*command, "hook", "gate"], cwd=installed.cwd, env=installed.env)
    assert hook.stdout == ""
    assert hook.stderr.startswith("mz-relay: cannot load the package from ")
    assert "Traceback" not in hook.stderr
    normal = subprocess.run(
        [*command, "version"],
        cwd=installed.cwd,
        env=installed.env,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        check=False,
    )
    assert normal.returncode == 2
    assert normal.stderr == hook.stderr


def test_source_relay_command_runs_checkout_runner(tmp_path: Path) -> None:
    assert not tmp_path.resolve().is_relative_to(REPO)
    expected = repository_version()
    env = {
        "HOME": str(tmp_path),
        "PATH": os.defpath,
        "MZ_RELAY_PYTHON": sys.executable,
        "PYAPP": sys.executable,
    }
    source_probe = """
import json
import sys

sys.path.insert(0, sys.argv[1])
from mz_relay.launcher import relay_command

print(json.dumps(relay_command("version")))
"""
    command: list[str] = json.loads(
        run([sys.executable, "-I", "-c", source_probe, str(SRC)], cwd=tmp_path, env=env).stdout
    )
    assert command[0] == sys.executable
    assert str(BIN.with_name("_mz_relay_run.py")) in command[1:-1]
    for launch in ([str(BIN), "version"], command):
        assert run(launch, cwd=tmp_path, env=env).stdout == f"mz-relay {expected}\n"


def test_wheel_ships_relay_and_ui_licenses(installed_wheel: InstalledWheel) -> None:
    with ZipFile(installed_wheel.wheel) as wheel:
        names = wheel.namelist()
        (metadata_path,) = [name for name in names if name.endswith(".dist-info/METADATA")]
        metadata = wheel.read(metadata_path).decode().splitlines()
        assert "License-Expression: AGPL-3.0-only" in metadata
        dist_info = Path(metadata_path).parent.as_posix()
        for license_file in ("LICENSE", "LICENSE-MIT"):
            assert f"License-File: {license_file}" in metadata
            expected = (REPO / license_file).read_bytes()
            assert wheel.read(f"{dist_info}/licenses/{license_file}") == expected
        (ui_license,) = [name for name in names if name.endswith("/ui/THIRD_PARTY_LICENSES.txt")]
        assert wheel.read(ui_license) == (UI / "THIRD_PARTY_LICENSES.txt").read_bytes()


def test_wheel_loads_bundled_crew_templates(installed_wheel: InstalledWheel) -> None:
    result = run(
        [
            str(installed_wheel.python),
            "-I",
            "-c",
            "from mz_relay.managed.crew_templates import load_catalog; "
            "catalog = load_catalog(()); "
            "assert not catalog.diagnostics, catalog.diagnostics; "
            "print(*catalog.templates)",
        ],
        cwd=installed_wheel.cwd,
        env=installed_wheel.env,
    )
    assert result.stdout.split() == ["development-crew", "review-panel", "task-crew"]


def is_private_child(process: Path, home: Path) -> bool:
    tag = f"MZ_RELAY_HOME={home}".encode()
    with suppress(FileNotFoundError, PermissionError, ProcessLookupError):
        return tag in (process / "environ").read_bytes().split(b"\0")
    return False


def private_children(home: Path) -> list[int]:
    return [
        int(process.name)
        for process in Path("/proc").iterdir()
        if process.name.isdecimal() and is_private_child(process, home)
    ]


def signal_private_children(home: Path, sig: signal.Signals) -> None:
    for pid in private_children(home):
        with suppress(ProcessLookupError):
            fd = os.pidfd_open(pid)
            try:
                # Check ownership after opening the handle so PID reuse cannot redirect a signal.
                if is_private_child(Path(f"/proc/{pid}"), home):
                    signal.pidfd_send_signal(fd, sig)
            finally:
                os.close(fd)


@pytest.fixture
def private_relay_home(relay_home: Path) -> Iterator[Path]:
    try:
        yield relay_home
    finally:
        try:
            with suppress(OSError, ValueError):
                relayd_call(paths_in(relay_home).socket, "shutdown", {})
                wait_until(lambda: not private_children(relay_home), 1)
        finally:
            # Socket responses never decide which processes receive OS signals.
            signal_private_children(relay_home, signal.SIGTERM)
            wait_until(lambda: not private_children(relay_home), 1)
            signal_private_children(relay_home, signal.SIGKILL)
            assert wait_until(lambda: not private_children(relay_home), TIMEOUT), (
                f"detached processes survived for {relay_home}: {private_children(relay_home)}"
            )


@pytest.mark.parametrize("harness", ["pi", "opencode"])
def test_wheel_installs_native_adapter_with_working_command(
    installed_wheel: InstalledWheel, private_relay_home: Path, harness: str
) -> None:
    installed = installed_wheel
    relay_home = private_relay_home
    paths = paths_in(relay_home)
    dest = relay_home / "native adapter" / "index.ts"
    env = {**installed.env, "MZ_RELAY_HOME": str(relay_home)}
    run(
        [str(installed.cli), "install", harness, "--dest", str(dest)],
        cwd=installed.cwd,
        env=env,
        installed=installed,
    )
    assert dest.read_bytes() == (PLUGIN / "adapters" / harness / "mz_relay.ts").read_bytes()
    record = json.loads(paths.install_record.read_text())
    assert record["version"] == repository_version()
    executable = Path(record["bin"])
    assert_installed_executable(executable, installed, relay_home)
    del env["MZ_RELAY_PYTHON"]
    env["PATH"] = ""
    run([str(executable), "version"], cwd=installed.cwd, env=env, installed=installed)
    roster = pull_roster(relay_home).replace('harness = "opencode"', f'harness = "{harness}"')
    paths.roster.write_text(roster, encoding="utf-8")
    run([str(executable), "daemon", "--ensure"], cwd=installed.cwd, env=env, installed=installed)
    pid = daemon_pid(paths.socket)
    assert pid is not None, "recorded bin did not start relayd"
    installed.assert_python(pid)
    run_mcp(
        [str(executable), "mcp", "--harness", harness],
        installed,
        {**env, "MZ_RELAY_NAME": "alice"},
        agent="alice",
        peer="bob",
    )
    assert daemon_pid(paths.socket) == pid


def test_wheel_adapter_reinstall_ignores_shared_console_script(
    installed_wheel: InstalledWheel, private_relay_home: Path
) -> None:
    installed = installed_wheel
    paths = paths_in(private_relay_home)
    env = {**installed.env, "MZ_RELAY_HOME": str(private_relay_home), "PATH": ""}
    del env["MZ_RELAY_PYTHON"]
    command = [
        str(installed.python),
        "-c",
        "from mz_relay.cli import main; raise SystemExit(main())",
        "install",
        "pi",
        "--dest",
        str(private_relay_home / "adapter.ts"),
    ]
    run(command, cwd=installed.cwd, env=env)
    original = json.loads(paths.install_record.read_text())["bin"]
    console = installed.cli
    saved = console.with_name("mz-relay-original")
    console.rename(saved)
    try:
        for present in (True, False):
            if present:
                console.write_text("#!/bin/sh\nexit 94\n")
                console.chmod(0o700)
            else:
                console.unlink()
            run(command, cwd=installed.cwd, env=env)
            assert json.loads(paths.install_record.read_text())["bin"] == original
            snippet = run(
                [*command[:3], "snippet", "opencode", "--name", "alice"],
                cwd=installed.cwd,
                env=env,
            )
            assert json.loads(snippet.stdout)["mcp"]["mz-relay"]["command"][0] == original
            result = run([original, "version"], cwd=installed.cwd, env=env, installed=installed)
            assert result.stdout == f"mz-relay {repository_version()}\n"
    finally:
        saved.replace(console)


def test_failed_install_record_publication_preserves_previous_record(
    relay_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = paths_in(relay_home)
    dest = relay_home / "adapter" / "index.ts"
    installer = Installer(paths, plugin_root=PLUGIN, env={})
    installer.pi(dest)
    record = paths.install_record
    previous = record.read_bytes()
    original_replace = os.replace

    def replace(source: Path, target: Path) -> None:
        if target == record:
            assert source.parent == record.parent
            assert json.loads(source.read_bytes()) == json.loads(previous)
            assert record.read_bytes() == previous
            raise OSError("fixture record publication failed")
        original_replace(source, target)

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(PathError, match="fixture record publication failed"):
        installer.pi(dest)
    assert record.read_bytes() == previous


def test_wheel_installs_claude_plugin_with_runnable_manifest_commands(
    installed_wheel: InstalledWheel, private_relay_home: Path
) -> None:
    installed = installed_wheel
    manifests = sorted(
        installed.venv.glob("lib/python*/site-packages/**/.claude-plugin/plugin.json")
    )
    assert len(manifests) == 1, f"expected one installed Claude plugin manifest, got {manifests}"
    (manifest,) = manifests
    plugin = manifest.parents[1]
    metadata = json.loads(manifest.read_text())
    assert metadata["name"] == "mz-relay"
    assert metadata["version"] == repository_version()
    mcp = json.loads((plugin / ".mcp.json").read_text())["mcpServers"]["mz-relay"]
    assert (plugin / "bin" / "_mz_relay_run.py").is_file()
    assert mcp["args"] == ["mcp", "--harness", "claude"]
    assert mcp["env"]["CLAUDE_PLUGIN_OPTION_RELAY_NAME"] == "${user_config.relay_name}"
    mcp_bin = Path(mcp["command"].replace("${CLAUDE_PLUGIN_ROOT}", str(plugin)))
    assert_installed_executable(mcp_bin, installed)
    paths = paths_in(private_relay_home)
    cfg = private_relay_home / "claude"
    cfg.mkdir()
    paths.roster.write_text(claude_roster(cfg, tools="read_only"), encoding="utf-8")
    env = {
        **installed.env,
        "MZ_RELAY_HOME": str(private_relay_home),
        "CLAUDE_CONFIG_DIR": str(cfg),
        "CLAUDE_PLUGIN_ROOT": str(plugin),
        **{
            key: value.replace("${user_config.relay_name}", "cc")
            for key, value in mcp["env"].items()
        },
    }
    competing_bin = private_relay_home / "competing-python"
    competing_bin.mkdir()
    competing_python = competing_bin / "python3.14"
    competing_python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    competing_python.chmod(0o700)
    del env["MZ_RELAY_PYTHON"]
    env["PATH"] = os.pathsep.join((str(competing_bin), os.defpath))
    run([str(installed.cli), "daemon", "--ensure"], cwd=installed.cwd, env=env, installed=installed)
    pid = daemon_pid(paths.socket)
    assert pid is not None, "Claude fixture daemon did not start"
    installed.assert_python(pid)
    run_mcp([str(mcp_bin), *mcp["args"]], installed, env, agent="cc", peer="sender")

    hooks = json.loads((plugin / "hooks" / "hooks.json").read_text())["hooks"]
    expected_hooks = {
        "PreToolUse": ("*", ["hook", "gate"]),
        "SessionStart": ("startup|resume|clear|compact", ["hook", "wait", "SessionStart"]),
        "Stop": (None, ["hook", "wait", "Stop"]),
    }
    session_id = "wheel-smoke"
    transcript = cfg / "transcript.jsonl"
    transcript.touch()
    paths.marker_dir.mkdir(exist_ok=True)
    (paths.marker_dir / session_id).write_text("0\n", encoding="utf-8")
    for event, (matcher, expected_args) in expected_hooks.items():
        (registration,) = hooks[event]
        assert registration.get("matcher") == matcher
        (hook,) = registration["hooks"]
        assert hook["type"] == "command"
        executable, *args = shlex.split(hook["command"])
        assert args == expected_args
        command = Path(executable.replace("${CLAUDE_PLUGIN_ROOT}", str(plugin)))
        assert_installed_executable(command, installed)
        payload = {
            "session_id": session_id,
            "cwd": str(installed.cwd),
            "hook_event_name": event,
            "transcript_path": str(transcript),
            "tool_name": "Bash",
        }
        result = run(
            [str(command), *args],
            cwd=installed.cwd,
            env=env,
            stdin=json.dumps(payload),
            installed=installed,
        )
        if event == "PreToolUse":
            assert json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
        else:
            assert hook["asyncRewake"] is True
            assert result.stdout == ""
            assert result.stderr == ""
    assert paths.hooks_log.read_text().count("waiter registered as cc") == 2
    assert daemon_pid(paths.socket) == pid


def foreground_answers(socket: Path, pid: int, deadline: float) -> bool:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    try:
        with RawConn(socket, timeout_s=min(remaining, 0.1)) as relay:
            reply = relay.hello()
    except (OSError, ValueError):
        return False
    result = reply.get("result") if isinstance(reply, dict) else None
    return (
        isinstance(result, dict)
        and result.get("daemon_pid") == pid
        and time.monotonic() <= deadline
    )


@pytest.fixture
def wheel_daemon(
    installed_wheel: InstalledWheel, private_relay_home: Path
) -> Iterator[tuple[str, dict[str, str], int]]:
    installed = installed_wheel
    relay_home = private_relay_home
    paths = paths_in(relay_home)
    paths.roster.write_text(pull_roster(relay_home), encoding="utf-8")
    env = {**installed.env, "MZ_RELAY_HOME": str(relay_home), "BROWSER": "/bin/true"}
    stderr = relay_home / "daemon.stderr"
    master, terminal = os.openpty()
    try:
        with (
            stderr.open("wb") as log,
            subprocess.Popen(
                [str(installed.cli), "daemon", "--ui", "--idle-exit-s", "90"],
                cwd=installed.cwd,
                env=env,
                stdin=terminal,
                stdout=subprocess.DEVNULL,
                stderr=log,
            ) as process,
        ):
            try:
                handoff = paths.runtime_dir / f"ui-{process.pid}.html"
                deadline = time.monotonic() + TIMEOUT
                assert wait_until(
                    lambda: (
                        process.poll() is not None
                        or (
                            handoff.is_file()
                            and foreground_answers(paths.socket, process.pid, deadline)
                        )
                    ),
                    TIMEOUT,
                ), f"foreground daemon PID {process.pid} did not answer: {stderr.read_text()}"
                assert process.poll() is None, (
                    f"daemon exited {process.returncode}: {stderr.read_text()}"
                )
                installed.assert_python(process.pid)
                match = SIGN_IN_URL.search(handoff.read_text())
                assert match is not None, "daemon did not publish a loopback sign-in URL"
                yield match.group(), env, process.pid
                assert process.poll() is None, stderr.read_text()
                assert daemon_pid(paths.socket) == process.pid, "foreground relayd was replaced"
            finally:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=TIMEOUT)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=TIMEOUT)
                    raise
            assert process.returncode == 0, stderr.read_text()
            assert not paths.socket.exists()
    finally:
        os.close(terminal)
        os.close(master)


def test_installed_daemon_serves_ui_and_mcp_from_outside_source(
    installed_wheel: InstalledWheel, wheel_daemon: tuple[str, dict[str, str], int]
) -> None:
    installed = installed_wheel
    address, env, pid = wheel_daemon
    url = urlsplit(address)
    assert url.hostname == "127.0.0.1"
    assert url.port is not None
    connection = HTTPConnection(url.hostname, url.port, timeout=TIMEOUT)
    try:
        connection.request("GET", url.path)
        response = connection.getresponse()
        assert response.status == 200
        cookie = response.getheader("Set-Cookie")
        assert cookie is not None
        response.read()
        headers = {"Cookie": cookie.split(";", 1)[0]}
        # Every browser asset in the source bundle is part of the installed HTTP smoke check.
        assets = sorted(
            path for path in UI.iterdir() if path.suffix in {".html", ".js", ".css", ".svg"}
        )
        assert UI / "index.html" in assets
        for asset in assets:
            page = "/" if asset.name == "index.html" else f"/static/{asset.name}"
            connection.request("GET", page, headers=headers)
            response = connection.getresponse()
            assert response.status == 200, page
            assert response.read() == asset.read_bytes(), page
    finally:
        connection.close()

    socket = paths_in(Path(env["MZ_RELAY_HOME"])).socket
    assert daemon_pid(socket) == pid
    run_mcp(
        [str(installed.cli), "mcp", "--harness", "opencode"],
        installed,
        {**env, "MZ_RELAY_NAME": "alice"},
        agent="alice",
        peer="bob",
    )
    assert daemon_pid(socket) == pid, "MCP connected to a replacement daemon"


def run_mcp(
    command: list[str],
    installed: InstalledWheel,
    env: dict[str, str],
    *,
    agent: str,
    peer: str,
) -> None:
    messages: list[McpRequest] = [
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "wheel-smoke", "version": "1"},
            },
        },
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "peers", "arguments": {}}},
    ]
    result = run(
        command,
        stdin="".join(json.dumps({"jsonrpc": "2.0", **message}) + "\n" for message in messages),
        cwd=installed.cwd,
        env=env,
        installed=installed,
    )
    diagnostics = (command, result.stdout, result.stderr)
    lines = result.stdout.splitlines()
    assert len(lines) == 3, diagnostics
    try:
        initialized, listed, peers = [json.loads(line) for line in lines]
    except json.JSONDecodeError as exc:
        pytest.fail(f"invalid MCP response: {exc}; command/stdout/stderr: {diagnostics!r}")
    for index, reply in enumerate((initialized, listed, peers), start=1):
        assert isinstance(reply, dict), diagnostics
        assert reply.get("jsonrpc") == "2.0", diagnostics
        assert reply.get("id") == index, diagnostics
        assert isinstance(reply.get("result"), dict), diagnostics
    try:
        assert initialized["result"]["protocolVersion"] == "2025-11-25", diagnostics
        assert initialized["result"]["serverInfo"]["version"] == repository_version(), diagnostics
        assert f'You are "{agent}"' in initialized["result"]["instructions"], diagnostics
        tools = {tool["name"] for tool in listed["result"]["tools"]}
        assert {"send", "inbox", "ack", "peers"} <= tools, diagnostics
        assert peers["result"].get("isError", False) is False, diagnostics
        assert peer in peers["result"]["content"][0]["text"], diagnostics
    except (AttributeError, IndexError, KeyError, TypeError) as exc:
        pytest.fail(f"invalid MCP result: {exc}; command/stdout/stderr: {diagnostics!r}")
