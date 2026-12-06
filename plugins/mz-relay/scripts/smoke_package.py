#!/usr/bin/env python3
"""Cold smoke for a wheel or PyApp without importing relay code into this driver.

Run with Python 3.12+, Git and uv (wheel mode). Use fresh, short work paths
because the relay uses pathname Unix sockets. Supply a network namespace with
loopback only when certifying offline startup of a release artifact.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import http.client
import json
import os
import pty
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

TIMEOUT = 15
LOGIN_URL = re.compile(r"http://127\.0\.0\.1:[0-9]+/")
CREDENTIAL = re.compile(r"(?i)((?:[?&]|\b)token=)[\w%.-]+|((?:set-)?cookie:\s*)[^\r\n]+")
VERSION = re.compile(r"mz-relay ([0-9][\w.+-]*)")
PROJECT = "package-smoke"
NOTE_TITLE = "Portable smoke note"
NOTE_BODY = "This note must survive the archive round trip."


class SmokeError(Exception):
    """A packaged behavior failed."""


def require(condition: object, message: str) -> None:
    if not condition:
        raise SmokeError(message)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def object_value(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SmokeError("expected a JSON object")
    return dict(value)


def safe_diagnostic(data: str, private_values: set[str]) -> str:
    for value in sorted(private_values, key=len, reverse=True):
        if value:
            data = data.replace(value, "[redacted]")
    return CREDENTIAL.sub(lambda match: (match[1] or match[2]) + "[redacted]", data)


@dataclass
class Smoke:
    root: Path
    offline: bool
    checks: dict[str, str] = field(default_factory=dict)
    private_values: set[str] = field(default_factory=set)
    diagnostic: str = ""
    cancellation: int | None = None
    operator_keys: set[Path] = field(default_factory=set)

    def request_cancellation(self, signum: int, _frame: object) -> None:
        # Setting a flag keeps signal delivery out of spawn and cleanup critical sections.
        if self.cancellation is None:
            self.cancellation = signum

    def check_cancellation(self) -> None:
        if self.cancellation is not None:
            raise SmokeError(f"cancelled by {signal.Signals(self.cancellation).name}")

    @contextmanager
    def check(self, name: str) -> Iterator[None]:
        self.checks[name] = "fail"
        if name != "shutdown":
            self.check_cancellation()
        yield
        if name != "shutdown":
            self.check_cancellation()
        self.checks[name] = "pass"

    def environment(self, relay: Path) -> dict[str, str]:
        home = self.root / "home"
        values = {
            "HOME": home,
            "XDG_CACHE_HOME": self.root / "cache",
            "XDG_CONFIG_HOME": self.root / "config",
            "XDG_DATA_HOME": self.root / "data",
            "XDG_RUNTIME_DIR": self.root / "run",
            "XDG_STATE_HOME": self.root / "state",
            "MZ_RELAY_HOME": relay,
            "TMPDIR": self.root / "tmp",
        }
        for directory in values.values():
            directory.mkdir(mode=0o700, exist_ok=True)
        # Use the selected tool path, while keeping provider and Python overrides
        # out of the fixture's application and browser-launch environments.
        path = os.environ.get("PATH", os.defpath)
        env = {
            "PATH": path,
            "LC_ALL": "C.UTF-8",
            "BROWSER": "/bin/true",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PYAPP_HIDE_PIP_STDOUT": "1",
        }
        env.update({key: str(value) for key, value in values.items()})
        if self.offline:
            env.update(UV_OFFLINE="1", PIP_NO_INDEX="1")
        return env

    def run(
        self, args: Sequence[str], env: Mapping[str, str], *, input_text: str | None = None
    ) -> str:
        result = subprocess.run(
            args,
            env=env,
            cwd=self.root,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
            check=False,
        )
        if result.returncode:
            error = safe_diagnostic(result.stderr + result.stdout, self.private_values)
            raise SmokeError(f"{Path(args[0]).name} exited {result.returncode}: {error[:3000]}")
        return result.stdout

    def prepare(self, kind: str, artifact: Path, env: Mapping[str, str]) -> Path:
        if kind == "pyapp":
            require(os.access(artifact, os.X_OK), "PyApp artifact is not executable")
            target = self.root / "mz-relay"
            shutil.copy2(artifact, target)
            require(digest(artifact) == digest(target), "PyApp copy differs from supplied artifact")
            return target
        require(artifact.suffix == ".whl", "wheel artifact must have a .whl suffix")
        uv = shutil.which("uv", path=env["PATH"])
        if uv is None:
            raise SmokeError("wheel smoke requires uv")
        venv = self.root / "venv"
        self.run(
            [
                uv,
                "--no-config",
                "--no-python-downloads",
                "venv",
                "--python",
                sys.executable,
                str(venv),
            ],
            env,
        )
        install = [uv, "--no-config", "pip", "install", "--no-index", "--no-deps"]
        if self.offline:
            install.append("--offline")
        self.run([*install, "--python", str(venv / "bin" / "python"), str(artifact)], env)
        return venv / "bin" / "mz-relay"

    def seed_config(self, relay: Path, env: Mapping[str, str]) -> None:
        repo = relay / "repo"
        self.run(["git", "init", "-q", str(repo)], env)
        self.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=Smoke",
                "-c",
                "user.email=smoke@example.invalid",
                "commit",
                "--allow-empty",
                "-qm",
                "Smoke baseline",
            ],
            env,
        )
        capability = secrets.token_hex(32)
        self.private_values.add(capability)
        key = relay / "operator.key"
        self.operator_keys.add(key)
        key.write_text(capability + "\n", encoding="utf-8")
        (relay / "managed.toml").write_text(
            'operator_capability = "operator.key"\n[repositories]\n'
            f"local = {json.dumps(str(repo))}\n",
            encoding="utf-8",
        )
        (relay / "roster.toml").write_text(
            """version = 1
[agents.alice]
harness = "opencode"
label = "personal"
zone = "personal"
role = "planner"
description = "Package smoke client."

[agents.bob]
harness = "opencode"
label = "personal"
zone = "personal"
role = "builder"
description = "Package smoke peer."

[extensions]
enabled = ["board", "notes"]
""",
            encoding="utf-8",
        )

    @contextmanager
    def daemon(self, cli: Path, relay: Path, env: Mapping[str, str]) -> Iterator[UI]:
        # The user-facing --ui command requires a TTY. A private PTY satisfies
        # it without attaching the packaged child to the operator's terminal.
        master, slave = pty.openpty()
        try:
            with tempfile.TemporaryFile(mode="w+b", dir=self.root) as log:
                child = subprocess.Popen(
                    [str(cli), "daemon", "--ui"],
                    cwd=self.root,
                    env=env,
                    stdin=slave,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                )
                try:
                    with self.check("daemon"):
                        ui = self.wait_for_ui(child, relay, log)
                    yield ui
                finally:
                    with self.check("shutdown"):
                        if child.poll() is None or self.checks["daemon"] == "pass":
                            self.stop(child, cli, relay, env)
        finally:
            os.close(slave)
            os.close(master)

    def wait_for_ui(self, child: subprocess.Popen[bytes], relay: Path, log: BinaryIO) -> UI:
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline and child.poll() is None:
            self.check_cancellation()
            for page in (relay / "run").glob("ui-*.html"):
                match = LOGIN_URL.search(page.read_text(encoding="utf-8"))
                if match:
                    url = match[0]
                    try:
                        ui = UI.sign_in(url)
                        self.private_values.add(ui.cookie.partition("=")[2])
                        return ui
                    except OSError:
                        continue
            time.sleep(0.05)
        log.seek(0)
        output = log.read(4096).decode(errors="replace")
        raise SmokeError(
            f"daemon UI never became ready: {safe_diagnostic(output, self.private_values)[:1500]}"
        )

    def stop(
        self, child: subprocess.Popen[bytes], cli: Path, relay: Path, env: Mapping[str, str]
    ) -> None:
        try:
            if child.poll() is None:
                self.run([str(cli), "stop"], env)
                child.wait(timeout=5)
            require(child.returncode == 0, "daemon did not shut down cleanly")
            require(not (relay / "run" / "relayd.sock").exists(), "daemon socket survived shutdown")
            require(not any((relay / "run").glob("ui-*.html")), "login page survived shutdown")
        finally:
            if child.poll() is None:
                try:
                    os.killpg(child.pid, signal.SIGTERM)
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=3)
                except ProcessLookupError:
                    child.wait(timeout=3)


@dataclass(frozen=True)
class UI:
    port: int
    cookie: str

    @classmethod
    def sign_in(cls, url: str) -> UI:
        parsed = urlsplit(url)
        if parsed.port is None:
            raise SmokeError("UI URL has no loopback port")
        connection = http.client.HTTPConnection("127.0.0.1", parsed.port, timeout=3)
        try:
            connection.request("GET", parsed.path)
            response = connection.getresponse()
            cookie = response.getheader("Set-Cookie", "").partition(";")[0]
            response.read()
            require(response.status == 200 and cookie, "UI sign-in failed")
            return cls(parsed.port, cookie)
        finally:
            connection.close()

    def request(self, path: str, args: Mapping[str, object] | None = None) -> dict[str, object]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=TIMEOUT)
        headers = {"Cookie": self.cookie}
        try:
            if args is None:
                connection.request("GET", path, headers=headers)
            else:
                headers["Origin"] = f"http://127.0.0.1:{self.port}"
                headers["Content-Type"] = "application/json"
                connection.request("POST", path, json.dumps(dict(args)), headers)
            response = connection.getresponse()
            data = response.read()
            if response.status != 200:
                error = object_value(json.loads(data)).get("error")
                code = error.get("code") if isinstance(error, dict) else None
                raise SmokeError(f"UI operation {path} failed with HTTP {response.status} ({code})")
            return object_value(json.loads(data))
        finally:
            connection.close()

    def managed(self, action: str, **args: object) -> dict[str, object]:
        return self.request(f"/api/managed/{action}", args)


def exercise_mcp(smoke: Smoke, cli: Path, env: Mapping[str, str], version: str) -> None:
    requests = (
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "packaged-smoke", "version": "1"},
            },
        },
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "peers", "arguments": {}}},
    )
    data = "".join(json.dumps({"jsonrpc": "2.0", **frame}) + "\n" for frame in requests)
    output = smoke.run(
        [str(cli), "mcp", "--harness", "opencode"],
        {**env, "MZ_RELAY_NAME": "alice"},
        input_text=data,
    )
    replies = [object_value(json.loads(line)) for line in output.splitlines()]
    require([reply.get("id") for reply in replies] == [1, 2, 3], "MCP response IDs did not match")
    first, second, third = (object_value(reply.get("result")) for reply in replies)
    require(
        object_value(first.get("serverInfo")).get("version") == version
        and 'You are "alice"' in str(first.get("instructions")),
        "MCP registration did not bind alice",
    )
    tools = second.get("tools")
    require(isinstance(tools, list), "MCP tools/list returned no tools")
    if isinstance(tools, list):
        require(
            any(object_value(tool).get("name") == "peers" for tool in tools), "MCP peers missing"
        )
    require(
        not third.get("isError") and "bob" in str(third.get("content")), "MCP peers call failed"
    )


def native_assets(smoke: Smoke, cli: Path, env: Mapping[str, str], version: str) -> None:
    for name in ("pi", "opencode"):
        dest = smoke.root / f"{name}.ts"
        smoke.run([str(cli), "install", name, "--dest", str(dest)], env)
        require(dest.is_file() and dest.stat().st_size > 0, f"missing bundled {name} adapter")
        record = Path(env["MZ_RELAY_HOME"]) / "install.json"
        binding = Path(str(object_value(json.loads(record.read_text(encoding="utf-8")))["bin"]))
        require(
            binding.is_absolute() and binding.resolve().is_relative_to(smoke.root),
            "native adapter command is outside the fixture",
        )
        require(
            smoke.run([str(binding), "version"], env).strip() == f"mz-relay {version}",
            "native adapter command could not launch the packaged version",
        )
    for manifest in smoke.root.rglob(".mcp.json"):
        native = manifest.parent
        if all(
            (native / asset).is_file()
            for asset in (".claude-plugin/plugin.json", "hooks/hooks.json")
        ):
            return
    raise SmokeError("missing bundled Claude MCP, plugin or hooks manifest")


def exercise(smoke: Smoke, kind: str, artifact: Path) -> None:
    source = smoke.root / "source"
    env = smoke.environment(source)
    with smoke.check("install"):
        cli = smoke.prepare(kind, artifact, env)
    with smoke.check("cli"):
        version_output = smoke.run([str(cli), "version"], env).strip()
        match = VERSION.fullmatch(version_output)
        if match is None:
            raise SmokeError("packaged CLI did not produce a relay version")
        version = match[1]
    with smoke.check("native"):
        native_assets(smoke, cli, env, version)
    smoke.seed_config(source, env)
    with smoke.daemon(cli, source, env) as ui:
        with smoke.check("ui"):
            state = ui.request("/api/state")
            require("status" in state and "peers" in state, "signed-in UI state was unavailable")
        with smoke.check("mcp"):
            exercise_mcp(smoke, cli, env, version)
        with smoke.check("archive"):
            ui.managed(
                "create",
                slug=PROJECT,
                title="Package smoke",
                repo_alias="local",
                zone="personal",
                operation_id="smoke-create",
            )
            ui.managed("notes_add", project=PROJECT, title=NOTE_TITLE, body=NOTE_BODY)
            export = ui.managed("export", project=PROJECT, operation_id="smoke-export")
            downloaded = ui.managed("download", export_id=export["export_id"])
            archive = downloaded.get("archive")
            if not isinstance(archive, str):
                raise SmokeError("archive download did not return bytes")
            require(
                hashlib.sha256(base64.b64decode(archive, validate=True)).hexdigest()
                == downloaded.get("archive_sha256"),
                "archive download digest mismatch",
            )

    target = smoke.root / "target"
    target_env = smoke.environment(target)
    smoke.seed_config(target, target_env)
    with smoke.daemon(cli, target, target_env) as ui, smoke.check("restore"):
        restored = ui.managed("restore", archive=archive, operation_id="smoke-restore")
        require(restored.get("project_id") == PROJECT, "restore did not return the demo project")
        status = ui.request(f"/api/managed?project={PROJECT}")
        require(status.get("zone") == "personal", "restore did not preserve the project zone")
        notes = ui.managed("notes_list", project=PROJECT).get("notes")
        require(
            isinstance(notes, list)
            and any(
                object_value(note).get("title") == NOTE_TITLE
                and object_value(note).get("body") == NOTE_BODY
                for note in notes
            ),
            "restored project did not contain the seeded note",
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("wheel", "pyapp"))
    parser.add_argument("artifact", type=Path)
    parser.add_argument("--work-dir", type=Path, required=True, help="fresh private directory")
    parser.add_argument("--report", type=Path, required=True, help="new redacted JSON report")
    parser.add_argument(
        "--offline", action="store_true", help="disable Python installer network use"
    )
    args = parser.parse_args()
    os.umask(0o077)
    artifact = args.artifact.resolve()
    work = args.work_dir.resolve()
    report = args.report.resolve()
    if not artifact.is_file() or work.exists() or report.exists() or report == artifact:
        parser.error("provide an existing artifact and fresh work and report paths")
    work.mkdir(mode=0o700)
    smoke = Smoke(work, args.offline)
    for watched in (signal.SIGINT, signal.SIGTERM):
        signal.signal(watched, smoke.request_cancellation)
    code = 0
    try:
        exercise(smoke, args.kind, artifact)
        smoke.check_cancellation()
    except (
        OSError,
        SmokeError,
        subprocess.TimeoutExpired,
        ValueError,
        KeyError,
        binascii.Error,
    ) as exc:
        smoke.diagnostic = safe_diagnostic(str(exc), smoke.private_values)
        print(f"smoke_package: {smoke.diagnostic}", file=sys.stderr)
        code = 1
    finally:
        for key in smoke.operator_keys:
            try:
                key.unlink(missing_ok=True)
            except OSError as exc:
                detail = safe_diagnostic(str(exc), smoke.private_values)
                smoke.diagnostic = f"{smoke.diagnostic} could not remove fixture key: {detail}"
                print(f"smoke_package: could not remove fixture key: {detail}", file=sys.stderr)
                code = 1
    if smoke.cancellation is not None:
        code = 128 + smoke.cancellation
        if not smoke.diagnostic:
            smoke.diagnostic = f"cancelled by {signal.Signals(smoke.cancellation).name}"
    report.parent.mkdir(parents=True, exist_ok=True)
    with report.open("x", encoding="utf-8") as output:
        json.dump(
            {
                "artifact_sha256": digest(artifact),
                "kind": args.kind,
                "offline": args.offline,
                "checks": smoke.checks,
                "diagnostic": smoke.diagnostic,
            },
            output,
            indent=2,
        )
        output.write("\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
