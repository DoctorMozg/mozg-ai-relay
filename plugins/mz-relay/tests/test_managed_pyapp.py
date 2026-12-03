"""Exercise the release tooling with local artifacts and no Rust build or provider."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from zipfile import ZipFile

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
REPO = PLUGIN.parents[1]
BUILD = PLUGIN / "scripts" / "build_pyapp.sh"
SMOKE = PLUGIN / "scripts" / "smoke_package.py"
U18_SHA = "284707a8237074233c770f6bebf6ae24c84a9ded6e19e7e319d1352bf9c50a1d"
BAD_SHA = "0" * 64
SHARED_ENV = {
    "PATH": os.defpath,
    "LC_ALL": "C",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
}
TOKEN = "u19-fixture-token-76305"
COOKIE = "u19-fixture-cookie-98403"
CHECKS = {
    "isolation",
    "offline",
    "cli",
    "daemon",
    "ui_login",
    "stdio_mcp",
    "seeded_restore",
    "native_assets",
    "shutdown",
}


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def json_object(data: str) -> dict[str, object]:
    value: object = json.loads(data)
    assert isinstance(value, dict), value
    return cast(dict[str, object], value)


def run(
    args: list[str], cwd: Path, env: Mapping[str, str], *, timeout: int = 45
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout, check=False
    )


@pytest.fixture(scope="module")
def release_wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # The approved phase uses the controller's exact artifact. Ordinary CI can use its own
    # checkout's wheel while asserting identity at each boundary in exactly the same way.
    if supplied := os.environ.get("MZ_RELAY_U19_WHEEL"):
        wheel = Path(supplied).resolve(strict=True)
        assert sha256(wheel) == U18_SHA
        return wheel
    root = tmp_path_factory.mktemp("local-wheel")
    uv = shutil.which("uv")
    assert uv is not None, "uv is required for the local wheel fixture"
    result = run(
        [
            uv,
            "--offline",
            "--no-config",
            "--no-python-downloads",
            "build",
            "--wheel",
            "--python",
            sys.executable,
            "--out-dir",
            str(root),
            str(PLUGIN),
        ],
        root,
        {**SHARED_ENV, "HOME": str(root), "UV_CACHE_DIR": str(root / "cache")},
    )
    assert result.returncode == 0, result.stderr
    (wheel,) = root.glob("*.whl")
    return wheel


# These doubles stand in only for upstream tools. Archive checks still run GNU sha256sum
# against fixture digests after recording the production pins. A byte change fails that check.
BUILD_TOOLS = r"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

root = Path(os.environ["FIXTURE_ROOT"])
tool = Path(sys.argv[0]).name
args = sys.argv[1:]
events = root / "tools.jsonl"

def record(**event):
    with events.open("a") as out:
        print(json.dumps({"tool": tool, **event}), file=out)

if tool == "uname":
    choices = {"-s": os.environ["FIXTURE_OS"], "-m": os.environ["FIXTURE_ARCH"]}
    print(" ".join(choices[arg] for arg in args if arg in choices) or choices["-s"])
elif tool == "curl":
    (url,) = (arg for arg in args if arg.startswith("https://"))
    parsed = urlsplit(url)
    if re.fullmatch(r"/ofek/pyapp/releases/download/v[0-9.]+/source.tar.gz", parsed.path):
        asset = "source"
    else:
        assert "/astral-sh/python-build-standalone/releases/download/" in parsed.path, url
        assert re.search(r"cpython-3\.12\.\d+.*x86_64.*linux.*install_only", parsed.path), url
        asset = "distribution"
    assert parsed.netloc == "github.com", url
    if "-o" in args or "--output" in args:
        flag = "-o" if "-o" in args else "--output"
        output = Path(args[args.index(flag) + 1])
    else:
        raise AssertionError(args)
    data = (root / (asset + ".tgz")).read_bytes()
    if os.environ["FIXTURE_CORRUPT"] == asset:
        data += b"changed by fixture"
    output.write_bytes(data)
    record(asset=asset, url=url, file=str(output.resolve()))
elif tool == "sha256sum":
    if not any(arg in ("-c", "--check") for arg in args):
        os.execv("/usr/bin/sha256sum", ["sha256sum", *args])
    assert args[-1] == "-", args
    line = sys.stdin.read().rstrip("\n")
    match = re.fullmatch(r"([0-9a-f]{64}) ([ *])(.+)", line)
    assert match, line
    digest, kind, name = match.groups()
    path = Path(name).resolve()
    if events.exists():
        for event in map(json.loads, events.read_text().splitlines()):
            if event["tool"] == "curl" and Path(event["file"]) == path:
                record(asset=event["asset"], expected=digest)
                digest = hashlib.sha256((root / (event["asset"] + ".tgz")).read_bytes()).hexdigest()
                break
    result = subprocess.run(
        ["/usr/bin/sha256sum", *args], input=f"{digest} {kind}{name}\n", text=True
    )
    raise SystemExit(result.returncode)
elif tool == "cargo":
    pins = [arg[1:] for arg in args if arg.startswith("+")]
    pin = pins[0] if pins else os.environ.get("RUSTUP_TOOLCHAIN", "")
    assert re.fullmatch(r"\d+\.\d+\.\d+", pin), pin
    assert "build" in args and "--locked" in args and "--release" in args, args
    assert Path("Cargo.lock").is_file()
    paths = {}
    for name in ("PYAPP_PROJECT_PATH", "PYAPP_DISTRIBUTION_PATH"):
        path = Path(os.environ[name])
        assert not path.is_absolute() and path.resolve().is_relative_to(Path.cwd()), path
        assert path.is_file(), path
        paths[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    assert os.environ["PYAPP_EXEC_SPEC"] == "mz_relay.runtime_assets:pyapp_main"
    assert os.environ["PYAPP_PASS_LOCATION"] == "1"
    assert os.environ.get("PYAPP_DISTRIBUTION_ID", "3.12") == "3.12"
    assert os.environ.get("PYAPP_DISTRIBUTION_PATH_PREFIX") == "python"
    assert not os.environ.get("PYAPP_DISTRIBUTION_SOURCE")
    assert {"--no-index", "--no-deps"} <= set(os.environ["PYAPP_PIP_EXTRA_ARGS"].split())
    for option in ("PYAPP_UV_ENABLED", "PYAPP_PIP_EXTERNAL", "PYAPP_UPGRADE_VIRTUALENV"):
        assert os.environ.get(option, "").lower() in ("", "0", "false"), option
    target = args[args.index("--target") + 1] if "--target" in args else ""
    assert target in ("", "x86_64-unknown-linux-gnu"), target
    output = Path(os.environ.get("CARGO_TARGET_DIR", "target")) / target / "release" / "pyapp"
    output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "fake-elf", output)
    record(pin=pin, **paths)
elif tool == "rustup":
    record(args=args)
else:
    raise AssertionError(f"unexpected external tool: {tool}")
"""


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!{sys.executable} -I\n{body}", encoding="utf-8")
    path.chmod(0o700)


def make_tar(path: Path, files: Mapping[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.mode = 0o755
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))


@dataclass(frozen=True)
class BuildRig:
    root: Path
    wheel: Path

    @property
    def output(self) -> Path:
        return self.root / "artifact with spaces" / "mz-relay"

    @property
    def witness(self) -> Path:
        return self.root / "tools.jsonl"

    def invoke(
        self, *, wheel: Path | None = None, digest: str | None = None, **overrides: str
    ) -> subprocess.CompletedProcess[str]:
        self.output.parent.mkdir(exist_ok=True)
        return run(
            [
                "/bin/bash",
                str(BUILD),
                "--wheel",
                str(wheel or self.wheel),
                "--wheel-sha256",
                sha256(self.wheel) if digest is None else digest,
                "--output",
                str(self.output),
            ],
            self.root,
            {
                **SHARED_ENV,
                "PATH": f"{self.root / 'bin'}:{os.defpath}",
                "HOME": str(self.root),
                "FIXTURE_ROOT": str(self.root),
                "FIXTURE_OS": "Linux",
                "FIXTURE_ARCH": "x86_64",
                "FIXTURE_CORRUPT": "",
                "RUSTUP_TOOLCHAIN": "stable",
                "PYAPP_PROJECT_PATH": "/wrong.whl",
                "PYAPP_EXEC_SPEC": "foreign.module:main",
                "PYAPP_PASS_LOCATION": "0",
                "PYAPP_UV_ENABLED": "1",
                "PYAPP_DISTRIBUTION_SOURCE": "https://wrong.invalid/distribution",
                **overrides,
            },
        )


@pytest.fixture
def build_rig(tmp_path: Path, release_wheel: Path) -> BuildRig:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("uname", "curl", "sha256sum", "rustup", "cargo", "wget", "rustc"):
        executable(bin_dir / tool, BUILD_TOOLS)
    make_tar(
        tmp_path / "source.tgz",
        {
            "pyapp-source/Cargo.toml": b'[package]\nname="pyapp"\nversion="0.0.0"\n',
            "pyapp-source/Cargo.lock": b"version = 4\n",
        },
    )
    make_tar(
        tmp_path / "distribution.tgz",
        {
            "python/bin/python3": b"fixture interpreter",
            "python/lib/python3.12/site-packages/pip/__init__.py": b"",
        },
    )
    # Minimal x86_64 ELF header used only as a byte witness. It is never executed.
    elf = tmp_path / "fake-elf"
    elf.write_bytes(
        bytes.fromhex(
            "7f454c4602010100000000000000000002003e0001000000"
            "000000000000000000000000000000000000000000000000"
            "00000000400038000000400000000000"
        )
    )
    elf.chmod(0o755)
    return BuildRig(tmp_path, release_wheel)


def test_build_embeds_exact_wheel_and_records_pinned_inputs(build_rig: BuildRig) -> None:
    result = build_rig.invoke()
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert os.access(build_rig.output, os.X_OK)
    events = [json_object(line) for line in build_rig.witness.read_text().splitlines()]
    (cargo,) = [item for item in events if item["tool"] == "cargo"]
    assert cargo["PYAPP_PROJECT_PATH"] == sha256(build_rig.wheel)
    assert cargo["PYAPP_DISTRIBUTION_PATH"] == sha256(build_rig.root / "distribution.tgz")
    assert build_rig.output.read_bytes() == (build_rig.root / "fake-elf").read_bytes()

    report = json_object(build_rig.output.with_suffix(".json").read_text())
    assert report["wheel_sha256"] == sha256(build_rig.wheel)
    assert report["binary_sha256"] == sha256(build_rig.output)
    assert report["rust_toolchain"] == cargo["pin"]
    assert report["target"] == "x86_64-unknown-linux-gnu"
    for asset in ("source", "distribution"):
        (download,) = [
            item for item in events if item.get("asset") == asset and item["tool"] == "curl"
        ]
        (check,) = [
            item for item in events if item.get("asset") == asset and item["tool"] == "sha256sum"
        ]
        assert events.index(download) < events.index(check) < events.index(cargo)
        assert report[f"{asset}_url"] == download["url"]
        assert report[f"{asset}_sha256"] == check["expected"]
        assert report[f"{asset}_sha256"] != BAD_SHA


@pytest.mark.parametrize("asset", ["source", "distribution"])
def test_build_rejects_corrupt_download_before_cargo(build_rig: BuildRig, asset: str) -> None:
    result = build_rig.invoke(FIXTURE_CORRUPT=asset)
    assert result.returncode != 0
    assert re.search(r"check(s|sum)|sha.256|digest", result.stderr, re.IGNORECASE), result.stderr
    events = [json_object(line) for line in build_rig.witness.read_text().splitlines()]
    assert any(item["tool"] == "sha256sum" and item.get("asset") == asset for item in events)
    assert not any(item["tool"] == "cargo" for item in events)
    assert not build_rig.output.exists()
    assert not build_rig.output.with_suffix(".json").exists()


@pytest.mark.parametrize(
    ("scenario", "diagnostic"),
    [
        ("missing", "wheel"),
        ("not-wheel", "wheel"),
        ("invalid-archive", "wheel|zip"),
        ("wrong-digest", "sha|checksum|digest"),
        ("invalid-digest", "sha|checksum|digest"),
        ("unsupported-os", "linux|platform"),
        ("unsupported-arch", "architecture|target|riscv64"),
    ],
)
def test_build_rejects_inputs_without_network_or_cargo(
    build_rig: BuildRig, scenario: str, diagnostic: str
) -> None:
    match scenario:
        case "missing":
            result = build_rig.invoke(wheel=build_rig.root / "absent.whl")
        case "not-wheel" | "invalid-archive":
            invalid = build_rig.root / (
                "relay.txt" if scenario == "not-wheel" else build_rig.wheel.name
            )
            invalid.write_bytes(b"not a zip file")
            result = build_rig.invoke(wheel=invalid, digest=sha256(invalid))
        case "wrong-digest" | "invalid-digest":
            result = build_rig.invoke(digest=BAD_SHA if scenario == "wrong-digest" else "123")
        case "unsupported-os":
            result = build_rig.invoke(FIXTURE_OS="Darwin")
        case "unsupported-arch":
            result = build_rig.invoke(FIXTURE_ARCH="riscv64")
        case _:
            pytest.fail(f"unrecognized scenario {scenario}")
    assert result.returncode != 0
    assert re.search(diagnostic, result.stderr, re.IGNORECASE), (result.stdout, result.stderr)
    assert not build_rig.witness.exists()
    assert not build_rig.output.exists()
    assert not build_rig.output.with_suffix(".json").exists()


# Simulate PyApp's executable-location handoff, extracting the exact wheel on first launch.
# The relay CLI, daemon, MCP bridge and native assets all come from the real U18 wheel.
PYAPP_LAUNCHER = r"""
import json
import os
import re
import sys
from pathlib import Path
from zipfile import ZipFile

entry = Path(sys.argv[0]).resolve()
argv = sys.argv[1:]
env = {key: os.environ.get(key) for key in WATCH_ENV}

def record(path, value):
    with path.open("a") as witness:
        print(json.dumps(value), file=witness)

def loopback_only(event, args):
    if event == "socket.connect":
        address = args[1]
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1"):
            raise AssertionError("fixture attempted a non-loopback connection")

class McpInput:
    def __iter__(self):
        for line in sys.__stdin__:
            request = json.loads(line)
            record(MCP_WITNESS, [request["method"], request.get("params", {}).get("name")])
            yield line

record(WITNESS, {"args": argv, "cwd": os.getcwd(), "env": env})
sys.addaudithook(loopback_only)
if argv[:1] == ["stop"]:
    for page in (Path(os.environ["MZ_RELAY_HOME"]) / "run").glob("ui-*.html"):
        match = re.search(r"\?token=([\w-]+)", page.read_text())
        if match:
            record(UI_WITNESS, [match[1], page.stat().st_mode & 0o777])
root = Path(os.environ["XDG_CACHE_HOME"]) / "fixture-site"
if not root.exists():
    with ZipFile(WHEEL) as archive:
        archive.extractall(root)
if argv and argv[0] == FAULT:
    print("GET /?token=" + TOKEN, file=sys.stderr)
    print("Cookie: relay_session=" + COOKIE, file=sys.stderr)
    print("fixture runtime failure", file=sys.stderr)
    raise SystemExit(71)
if argv[:1] == ["mcp"]:
    sys.stdin = McpInput()
os.environ["PYAPP"] = str(entry)
sys.path.insert(0, str(root))
from mz_relay.runtime_assets import pyapp_main
raise SystemExit(pyapp_main())
"""

PRIVATE_ENV = (
    "HOME",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_RUNTIME_DIR",
    "MZ_RELAY_HOME",
)
FOREIGN_ENV = ("PYTHONPATH", "MZ_RELAY_PYTHON", "OPENAI_API_KEY", "PYAPP")


@dataclass(frozen=True)
class SmokeRig:
    root: Path
    wheel: Path

    @property
    def work_dir(self) -> Path:
        return self.root / "cold"

    @property
    def witness(self) -> Path:
        return self.root / "launcher.jsonl"

    @property
    def mcp_witness(self) -> Path:
        return self.root / "mcp.jsonl"

    @property
    def ui_witness(self) -> Path:
        return self.root / "ui.jsonl"

    @property
    def report(self) -> Path:
        return self.root / "report.json"

    def pyapp(self, fault: str = "") -> Path:
        launcher = self.root / "fixture pyapp"
        constants = {
            "WHEEL": str(self.wheel),
            "TOKEN": TOKEN,
            "COOKIE": COOKIE,
            "FAULT": fault,
            "WATCH_ENV": PRIVATE_ENV + FOREIGN_ENV,
        }
        body = "".join(f"{name} = {value!r}\n" for name, value in constants.items())
        executable(
            launcher,
            f"from pathlib import Path\nWITNESS = Path({str(self.witness)!r})\n"
            f"MCP_WITNESS = Path({str(self.mcp_witness)!r})\n"
            f"UI_WITNESS = Path({str(self.ui_witness)!r})\n{body}{PYAPP_LAUNCHER}",
        )
        return launcher

    def invoke(self, kind: str, artifact: Path) -> subprocess.CompletedProcess[str]:
        caller = self.root / "caller"
        caller.mkdir()
        uv = shutil.which("uv")
        assert uv is not None
        return run(
            [
                sys.executable,
                "-I",
                str(SMOKE),
                kind,
                str(artifact),
                "--work-dir",
                str(self.work_dir),
                "--report",
                str(self.report),
                "--offline",
            ],
            caller,
            {
                **SHARED_ENV,
                "PATH": f"{Path(uv).parent}:{os.defpath}",
                **{key: str(caller) for key in PRIVATE_ENV},
                "PYTHONPATH": str(PLUGIN / "src"),
                "MZ_RELAY_PYTHON": "/nonexistent/foreign-interpreter",
                "PYAPP": "/nonexistent/foreign-pyapp",
                "OPENAI_API_KEY": "u19-fixture-provider-key",
            },
            timeout=90,
        )

    def live_pids(self) -> list[int]:
        pids = []
        for environ in Path("/proc").glob("[0-9]*/environ"):
            with suppress(OSError):
                for entry in environ.read_bytes().split(b"\0"):
                    if entry.startswith(b"MZ_RELAY_HOME=" + os.fsencode(self.work_dir) + b"/"):
                        pids.append(int(environ.parent.name))
                        break
        return pids


@pytest.fixture
def smoke_rig(release_wheel: Path) -> Iterator[SmokeRig]:
    # The real daemon uses pathname Unix sockets and the fixture may nest two relay roots.
    with tempfile.TemporaryDirectory(prefix="u19-", dir="/tmp") as root:
        rig = SmokeRig(Path(root), release_wheel)
        try:
            yield rig
        finally:
            for pid in rig.live_pids():
                with suppress(ProcessLookupError):
                    fd = os.pidfd_open(pid)
                    try:
                        if pid in rig.live_pids():
                            signal.pidfd_send_signal(fd, signal.SIGKILL)
                    finally:
                        os.close(fd)


def assert_seed_restored(work_dir: Path) -> None:
    copies: list[list[tuple[str, str, str]]] = []
    for database in work_dir.rglob("notes.db"):
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
            notes = db.execute(
                "SELECT project, title, body FROM notes WHERE project='demo' ORDER BY id"
            ).fetchall()
        if notes:
            copies.append(notes)
    assert len(copies) >= 2, "expected seeded demo notes in independent source and restore homes"
    assert all(notes == copies[0] for notes in copies[1:])


@pytest.mark.parametrize("kind", ["wheel", "pyapp"])
def test_packaged_smoke_runs_full_cold_contract(smoke_rig: SmokeRig, kind: str) -> None:
    artifact = smoke_rig.wheel if kind == "wheel" else smoke_rig.pyapp()
    result = smoke_rig.invoke(kind, artifact)
    assert result.returncode == 0, (result.stdout, result.stderr)
    report = json_object(smoke_rig.report.read_text())
    assert report["artifact_sha256"] == sha256(artifact)
    assert report["kind"] == kind
    assert isinstance(checks := report["checks"], dict)
    assert {name for name, status in checks.items() if status == "pass"} >= CHECKS
    assert_seed_restored(smoke_rig.work_dir)

    with ZipFile(smoke_rig.wheel) as wheel:
        records = list(smoke_rig.work_dir.rglob("install.json"))
        assert records, "native installation did not create a binding"
        for record in records:
            bin_path = json_object(record.read_text())["bin"]
            assert isinstance(bin_path, str)
            launcher = Path(bin_path)
            assert launcher.is_absolute()
            assert os.access(launcher, os.X_OK)
            assert not launcher.resolve().is_relative_to(REPO)
            if kind == "wheel":
                assert launcher.resolve().is_relative_to(smoke_rig.work_dir)
            else:
                assert sha256(launcher) == sha256(artifact)
                if not launcher.samefile(artifact):
                    assert launcher.resolve().is_relative_to(smoke_rig.work_dir)
        for harness in ("pi", "opencode"):
            expected = wheel.read(f"mz_relay/native/adapters/{harness}/mz_relay.ts")
            matches = [
                file
                for file in smoke_rig.work_dir.rglob("*.ts")
                if file.read_bytes() == expected
                and "site-packages" not in file.parts
                and "fixture-site" not in file.parts
            ]
            assert matches, f"{harness} adapter was not installed"

    if kind == "pyapp":
        invocations = [json_object(line) for line in smoke_rig.witness.read_text().splitlines()]
        commands = [row["args"] for row in invocations]
        assert ["version"] in commands
        for command in ("mcp", "stop"):
            assert any(isinstance(args, list) and args[:1] == [command] for args in commands)
        assert any(
            isinstance(args, list) and args[:1] == ["daemon"] and "--ui" in args
            for args in commands
        )
        mcp = [json.loads(line) for line in smoke_rig.mcp_witness.read_text().splitlines()]
        assert ["initialize", None] in mcp
        assert ["tools/list", None] in mcp
        assert ["tools/call", "peers"] in mcp
        assert mcp.index(["initialize", None]) < mcp.index(["tools/call", "peers"])
        for line in smoke_rig.ui_witness.read_text().splitlines():
            token, mode = json.loads(line)
            assert mode == 0o600
            assert token not in (result.stdout + result.stderr + smoke_rig.report.read_text())
        for row in invocations:
            assert isinstance(cwd := row["cwd"], str)
            assert Path(cwd).is_relative_to(smoke_rig.work_dir)
            assert isinstance(env := row["env"], dict)
            for key in PRIVATE_ENV:
                assert isinstance(value := env[key], str), key
                assert Path(value).resolve().is_relative_to(smoke_rig.work_dir), key
                assert Path(value).stat().st_mode & 0o077 == 0, key
            for key in FOREIGN_ENV[:-1]:
                assert env[key] is None, key
            assert env["PYAPP"] != "/nonexistent/foreign-pyapp"

    assert not list(smoke_rig.work_dir.rglob("relayd.sock"))
    assert not smoke_rig.live_pids()


@pytest.mark.parametrize(("fault", "phase"), [("version", "cli"), ("mcp", "stdio_mcp")])
def test_packaged_smoke_redacts_failures_and_cleans_up(
    smoke_rig: SmokeRig, fault: str, phase: str
) -> None:
    result = smoke_rig.invoke("pyapp", smoke_rig.pyapp(fault))
    assert result.returncode != 0
    report_text = smoke_rig.report.read_text()
    report = json_object(report_text)
    assert isinstance(checks := report["checks"], dict)
    assert checks[phase] == "fail"
    diagnostics = result.stdout + result.stderr + report_text
    assert "fixture runtime failure" in diagnostics
    for secret in (TOKEN, COOKIE, "u19-fixture-provider-key"):
        assert secret not in diagnostics
    invocations = [json_object(line)["args"] for line in smoke_rig.witness.read_text().splitlines()]
    if fault == "mcp":
        assert any(isinstance(args, list) and args[:1] == ["daemon"] for args in invocations)
        assert checks["shutdown"] == "pass"
    assert not list(smoke_rig.work_dir.rglob("relayd.sock"))
    assert not smoke_rig.live_pids()
