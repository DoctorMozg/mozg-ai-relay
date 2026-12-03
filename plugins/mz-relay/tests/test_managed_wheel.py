"""Smoke the built wheel through a clean Python environment outside the checkout."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from http.client import HTTPConnection
from pathlib import Path
from typing import NotRequired, TypedDict
from urllib.parse import urlsplit
from zipfile import ZipFile

import pytest
from relay_rig import BIN, PLUGIN, SRC, paths_in, pull_roster, wait_until

REPO = PLUGIN.parents[1].resolve()
UI = SRC / "mz_relay" / "ui"
TIMEOUT = 15
SIGN_IN_URL = re.compile(r"http://127\.0\.0\.1:[0-9]+/\?token=[\w-]+")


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


def run(
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    stdin: str | None = None,
    timeout: int = TIMEOUT,
) -> str:
    result = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    assert result.returncode == 0, (args, result.returncode, result.stdout, result.stderr)
    return result.stdout


@pytest.fixture(scope="module")
def installed_wheel(tmp_path_factory: pytest.TempPathFactory) -> InstalledWheel:
    root = tmp_path_factory.mktemp("relay-wheel")
    assert not root.resolve().is_relative_to(REPO)
    home = root / "home"
    home.mkdir()
    cwd = root / "empty"
    cwd.mkdir()
    env = {"PATH": os.defpath, "HOME": str(home), "LC_ALL": "C.UTF-8"}
    uv = shutil.which("uv")
    assert uv is not None, "uv is required to build and install the wheel"
    dist = root / "dist"
    run(
        [
            uv,
            "build",
            "--wheel",
            "--no-python-downloads",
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
    (wheel,) = dist.glob("*.whl")

    venv = root / "venv"
    run([sys.executable, "-m", "venv", "--without-pip", str(venv)], cwd=cwd, env=env)
    installed = InstalledWheel(wheel, venv, cwd, env)
    run(
        [
            uv,
            "pip",
            "install",
            "--offline",
            "--no-index",
            "--no-deps",
            "--python",
            str(installed.python),
            str(wheel),
        ],
        cwd=cwd,
        env=env,
    )
    return installed


def repository_version() -> str:
    version = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
    assert isinstance(version, str)
    return version


def assert_runnable(path: Path, installed: InstalledWheel) -> None:
    assert path.is_absolute(), path
    assert not path.resolve().is_relative_to(REPO), path
    assert path.is_file(), path
    assert os.access(path, os.X_OK), path
    assert run([str(path), "version"], cwd=installed.cwd, env=installed.env) == (
        f"mz-relay {repository_version()}\n"
    )


def test_clean_wheel_has_no_runtime_dependencies_and_launches_in_both_modes(
    installed_wheel: InstalledWheel,
) -> None:
    installed = installed_wheel
    assert_runnable(installed.cli, installed)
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
        run([str(installed.python), "-c", probe], cwd=installed.cwd, env=installed.env)
    )
    expected = repository_version()
    assert metadata_version == module_version == expected
    assert Path(command[0]).is_absolute()
    for arg in command:
        path = Path(arg)
        if path.is_absolute():
            assert not path.resolve().is_relative_to(REPO), path
    assert run(command, cwd=installed.cwd, env=installed.env) == f"mz-relay {expected}\n"
    source_env = {**installed.env, "MZ_RELAY_PYTHON": str(installed.python)}
    assert run([str(BIN), "version"], cwd=installed.cwd, env=source_env) == f"mz-relay {expected}\n"


def test_wheel_ships_relay_and_ui_licenses(installed_wheel: InstalledWheel) -> None:
    with ZipFile(installed_wheel.wheel) as wheel:
        licenses = [
            wheel.read(name)
            for name in wheel.namelist()
            if Path(name).name in {"LICENSE", "LICENSE.txt"}
        ]
        (ui_license,) = [
            name for name in wheel.namelist() if name.endswith("/ui/THIRD_PARTY_LICENSES.txt")
        ]
        assert wheel.read(ui_license) == (UI / "THIRD_PARTY_LICENSES.txt").read_bytes()
    assert (REPO / "LICENSE").read_bytes() in licenses


@pytest.mark.parametrize("harness", ["pi", "opencode"])
def test_wheel_installs_native_adapter_with_working_command(
    installed_wheel: InstalledWheel, relay_home: Path, harness: str
) -> None:
    installed = installed_wheel
    paths = paths_in(relay_home)
    dest = relay_home / "native adapter" / "index.ts"
    env = {**installed.env, "MZ_RELAY_HOME": str(relay_home)}
    run(
        [str(installed.cli), "install", harness, "--dest", str(dest)],
        cwd=installed.cwd,
        env=env,
    )
    assert dest.read_bytes() == (PLUGIN / "adapters" / harness / "mz_relay.ts").read_bytes()
    record = json.loads(paths.install_record.read_text())
    assert record["version"] == repository_version()
    assert_runnable(Path(record["bin"]), installed)


def test_wheel_installs_claude_plugin_with_runnable_manifest_commands(
    installed_wheel: InstalledWheel,
) -> None:
    installed = installed_wheel
    (manifest,) = installed.venv.glob("lib/python*/site-packages/**/.claude-plugin/plugin.json")
    plugin = manifest.parents[1]
    metadata = json.loads(manifest.read_text())
    assert metadata["name"] == "mz-relay"
    assert metadata["version"] == repository_version()
    mcp = json.loads((plugin / ".mcp.json").read_text())["mcpServers"]["mz-relay"]
    assert mcp["args"] == ["mcp", "--harness", "claude"]
    assert (plugin / "bin" / "_mz_relay_run.py").is_file()
    commands = {mcp["command"]}
    hooks = json.loads((plugin / "hooks" / "hooks.json").read_text())["hooks"]
    for event in ("SessionStart", "Stop", "PreToolUse"):
        (registration,) = hooks[event]
        (hook,) = registration["hooks"]
        assert hook["type"] == "command"
        executable, subcommand, *_ = shlex.split(hook["command"])
        assert subcommand == "hook"
        commands.add(executable)
    for command in commands:
        path = Path(command.replace("${CLAUDE_PLUGIN_ROOT}", str(plugin)))
        assert_runnable(path, installed)


@pytest.fixture
def wheel_daemon(
    installed_wheel: InstalledWheel, relay_home: Path
) -> Iterator[tuple[str, dict[str, str]]]:
    installed = installed_wheel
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
                assert wait_until(
                    lambda: (
                        (handoff.is_file() and paths.socket.exists()) or process.poll() is not None
                    ),
                    TIMEOUT,
                ), stderr.read_text()
                assert process.poll() is None, stderr.read_text()
                match = SIGN_IN_URL.search(handoff.read_text())
                assert match is not None, "daemon did not publish a loopback sign-in URL"
                yield match.group(), env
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
    installed_wheel: InstalledWheel, wheel_daemon: tuple[str, dict[str, str]]
) -> None:
    installed = installed_wheel
    address, env = wheel_daemon
    url = urlsplit(address)
    assert url.hostname == "127.0.0.1"
    assert url.port is not None
    connection = HTTPConnection(url.hostname, url.port, timeout=TIMEOUT)
    try:
        connection.request("GET", f"/?{url.query}")
        response = connection.getresponse()
        assert response.status == 200
        cookie = response.getheader("Set-Cookie")
        assert cookie is not None
        response.read()
        headers = {"Cookie": cookie.split(";", 1)[0]}
        for page, asset in (
            ("/", "index.html"),
            ("/static/app.js", "app.js"),
            ("/static/managed.css", "managed.css"),
            ("/static/managed_controls.js", "managed_controls.js"),
        ):
            connection.request("GET", page, headers=headers)
            response = connection.getresponse()
            assert response.status == 200, page
            assert response.read() == (UI / asset).read_bytes(), page
    finally:
        connection.close()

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
    output = run(
        [str(installed.cli), "mcp", "--harness", "opencode"],
        stdin="".join(json.dumps({"jsonrpc": "2.0", **message}) + "\n" for message in messages),
        cwd=installed.cwd,
        env={**env, "MZ_RELAY_NAME": "alice"},
    )
    initialized, listed, peers = [json.loads(line) for line in output.splitlines()]
    assert [reply["id"] for reply in (initialized, listed, peers)] == [1, 2, 3]
    assert initialized["result"]["protocolVersion"] == "2025-11-25"
    assert initialized["result"]["serverInfo"]["version"] == repository_version()
    assert 'You are "alice"' in initialized["result"]["instructions"]
    assert {"send", "inbox", "ack", "peers"} <= {tool["name"] for tool in listed["result"]["tools"]}
    assert peers["result"].get("isError", False) is False
    assert "bob" in peers["result"]["content"][0]["text"]
