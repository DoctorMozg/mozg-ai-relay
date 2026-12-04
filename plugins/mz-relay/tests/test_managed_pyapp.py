"""Exercise the release tooling with local artifacts and no Rust build or provider."""

from __future__ import annotations

import ast
import base64
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import cast
from urllib.parse import unquote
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


# Upstream downloads and the compiler are doubles. The build verifies the bytes itself.
BUILD_TOOLS = r"""
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import urlsplit

program = Path(__file__).resolve()
in_toolchain = program.parents[2].name == "toolchains" if len(program.parents) > 2 else False
root = program.parents[4] if in_toolchain else program.parents[1]
fixture = json.loads((root / "fixture.json").read_text())
tool = Path(sys.argv[0]).name
args = sys.argv[1:]
events = root / "tools.jsonl"

def record(**event):
    with events.open("a") as out:
        print(json.dumps({"tool": tool, **event}), file=out)

if tool == "uname":
    choices = {"-s": fixture["os"], "-m": fixture["arch"]}
    flags = "".join(arg[1:] for arg in args if arg.startswith("-"))
    print(" ".join(choices["-" + flag] for flag in "sm" if flag in flags) or choices["-s"])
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
        destination = Path(os.readlink("/proc/self/fd/1"))
        assert destination.is_absolute(), "fixture download needs an output file"
        output = None
    data = (root / (asset + ".tgz")).read_bytes()
    if output is None:
        sys.stdout.buffer.write(data)
        output = destination
    else:
        output.write_bytes(data)
    record(asset=asset, url=url, file=str(output.resolve()))
elif tool in ("cargo", "rustc", "rustdoc"):
    pins = [arg[1:] for arg in args if arg.startswith("+")]
    pin = program.parents[1].name.split("-")[0] if in_toolchain else (
        pins[0] if pins else os.environ.get("RUSTUP_TOOLCHAIN", "")
    )
    if "--version" in args or "-V" in args:
        print(tool + " " + pin)
        raise SystemExit(0)
    assert tool == "cargo"
    assert re.fullmatch(r"\d+\.\d+\.\d+", pin), pin
    if "fetch" in args:
        record(tool="cargo-fetch", pin=pin, locked="--locked" in args, executable=str(program))
        if key := fixture.get("change_after_fetch"):
            path = Path(os.environ[key])
            path.chmod(0o600)
            path.write_bytes(b"unexpected bytes after dependency fetch")
        raise SystemExit(0)
    assert "build" in args and "--release" in args, args
    assert "--locked" in args or "--frozen" in args, args
    record(
        tool="cargo-boundary",
        executable=str(program),
        pin=pin,
        frozen="--frozen" in args,
        cargo_home=os.environ.get("CARGO_HOME"),
        cargo_config=any(Path(name).exists() for name in (".cargo/config", ".cargo/config.toml")),
        overrides_absent=all(
            "caller-poison" not in os.environ.get(name, "")
            for name in ("CC", "LD", "LDFLAGS", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS",
                         "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER", "RUSTC_WRAPPER", "RUSTC")
        ),
        configured_linker=os.environ.get("CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER"),
        rustc=os.environ.get("RUSTC"),
    )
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
    target = os.environ.get("CARGO_BUILD_TARGET", "")
    if "--target" in args:
        target = args[args.index("--target") + 1]
    target = next((arg.split("=", 1)[1] for arg in args if arg.startswith("--target=")), target)
    effective_target = target or "x86_64-unknown-linux-gnu"
    assert effective_target == "x86_64-unknown-linux-gnu", effective_target
    output = Path(os.environ.get("CARGO_TARGET_DIR", "target")) / target / "release" / "pyapp"
    output.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(root / "fake-elf", output)
    record(pin=pin, target=effective_target, **paths)
elif tool == "rustup":
    record(args=args)
    if args[:1] == ["run"]:
        _, pin, program, *rest = args
        assert program == "cargo", program
        os.environ["RUSTUP_TOOLCHAIN"] = pin
        os.execvp(program, [program, *rest])
else:
    raise AssertionError(f"unexpected external tool: {tool}")
"""


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!{Path(sys.executable).resolve()} -I\n{body}", encoding="utf-8")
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
    archive_digests: Mapping[str, str]

    @property
    def output(self) -> Path:
        return self.root / "artifact with spaces" / "mz-relay"

    @property
    def witness(self) -> Path:
        return self.root / "tools.jsonl"

    def invoke(
        self,
        *,
        wheel: Path | None = None,
        digest: str | None = None,
        upstream_asset: str | None = None,
        change_after_fetch: str | None = None,
        **overrides: str,
    ) -> subprocess.CompletedProcess[str]:
        self.output.parent.mkdir(exist_ok=True)
        (self.root / "fixture.json").write_text(
            json.dumps(
                {
                    "os": overrides.pop("FIXTURE_OS", "Linux"),
                    "arch": overrides.pop("FIXTURE_ARCH", "x86_64"),
                    "change_after_fetch": change_after_fetch,
                }
            )
        )
        archives: list[str] = []
        # Use a valid local archive for the other input so its checksum
        # cannot mask the release-default check for the selected download.
        for name, expected in self.archive_digests.items():
            if name != upstream_asset:
                archives.extend(
                    (
                        f"--{name}-archive",
                        str(self.root / f"{name}.tgz"),
                        f"--{name}-sha256",
                        expected,
                    )
                )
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
                *archives,
            ],
            self.root,
            {
                **SHARED_ENV,
                "PATH": f"{self.root / 'bin'}:{os.defpath}",
                "HOME": str(self.root),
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
    for tool in ("uname", "curl", "rustup", "cargo", "wget", "rustc"):
        executable(bin_dir / tool, BUILD_TOOLS)
    rust_bin = fixture_toolchain_bin(tmp_path)
    rust_bin.mkdir(parents=True)
    for tool in ("cargo", "rustc", "rustdoc"):
        executable(rust_bin / tool, BUILD_TOOLS)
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
    pins = {name: sha256(tmp_path / f"{name}.tgz") for name in ("source", "distribution")}
    return BuildRig(tmp_path, release_wheel, pins)


def assert_build_provenance(
    build_rig: BuildRig, result: subprocess.CompletedProcess[str]
) -> dict[str, object]:
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert os.access(build_rig.output, os.X_OK)
    events = [json_object(line) for line in build_rig.witness.read_text().splitlines()]
    (cargo,) = [item for item in events if item["tool"] == "cargo"]
    assert cargo["PYAPP_PROJECT_PATH"] == sha256(build_rig.wheel)
    assert cargo["PYAPP_DISTRIBUTION_PATH"] == sha256(build_rig.root / "distribution.tgz")
    assert build_rig.output.read_bytes() == (build_rig.root / "fake-elf").read_bytes()

    provenance = (
        result.stdout
        + result.stderr
        + "\n".join(
            path.read_text(errors="replace")
            for path in build_rig.output.parent.iterdir()
            if path.is_file() and path != build_rig.output
        )
    )
    for value in (sha256(build_rig.wheel), sha256(build_rig.output), cargo["pin"], cargo["target"]):
        assert str(value) in provenance
    for digest in build_rig.archive_digests.values():
        assert digest in provenance
    assert not any(item["tool"] == "curl" for item in events), "local archive build downloaded data"
    return cargo


def fixture_toolchain_bin(root: Path) -> Path:
    return root / ".rustup" / "toolchains" / "1.97.1-x86_64-unknown-linux-gnu" / "bin"


def build_trial(build_rig: BuildRig, name: str) -> BuildRig:
    root = build_rig.root / name
    root.mkdir()
    shutil.copytree(build_rig.root / "bin", root / "bin")
    shutil.copytree(build_rig.root / ".rustup", root / ".rustup")
    for item in ("source.tgz", "distribution.tgz", "fake-elf"):
        shutil.copy2(build_rig.root / item, root / item)
    return BuildRig(root, build_rig.wheel, build_rig.archive_digests)


def test_build_uses_same_pins_and_target_under_caller_overrides(build_rig: BuildRig) -> None:
    baseline = build_trial(build_rig, "control")
    expected = assert_build_provenance(baseline, baseline.invoke())
    poisoned = build_rig.invoke(
        CARGO_BUILD_TARGET="aarch64-unknown-linux-gnu",
        RUSTUP_TOOLCHAIN="9.8.7",
        PYAPP_VERSION="99.99.99",
        PYAPP_SOURCE_SHA256=BAD_SHA,
        PYAPP_PYTHON_VERSION="3.13",
        PYAPP_DISTRIBUTION_SHA256=BAD_SHA,
    )
    actual = assert_build_provenance(build_rig, poisoned)
    assert actual == expected


def use_test_source(build_rig: BuildRig, extra: Mapping[str, bytes]) -> BuildRig:
    source = build_rig.root / "source.tgz"
    make_tar(
        source,
        {
            "fixture/Cargo.toml": b'[package]\nname="pyapp"\nversion="0.0.0"\n',
            "fixture/Cargo.lock": b"version = 4\n",
            **extra,
        },
    )
    return BuildRig(
        build_rig.root, build_rig.wheel, {**build_rig.archive_digests, "source": sha256(source)}
    )


def test_source_archive_cannot_replace_the_verified_wheel(build_rig: BuildRig) -> None:
    rig = use_test_source(build_rig, {f"fixture/project/{build_rig.wheel.name}": b"impostor"})
    assert_build_provenance(rig, rig.invoke())


@pytest.mark.parametrize("entry", ["/unsafe", "fixture/../../unsafe"])
def test_build_rejects_unsafe_source_archive_paths(build_rig: BuildRig, entry: str) -> None:
    rig = use_test_source(build_rig, {entry: b"outside the crate"})
    result = rig.invoke()
    assert result.returncode != 0
    assert re.search(r"unsafe.*archive|archive.*path", result.stderr, re.IGNORECASE)
    assert not rig.witness.exists()
    assert not list(rig.output.parent.iterdir())


@pytest.mark.parametrize("variable", ["PYAPP_PROJECT_PATH", "PYAPP_DISTRIBUTION_PATH"])
def test_build_rechecks_staged_inputs_after_dependency_fetch(
    build_rig: BuildRig, variable: str
) -> None:
    result = build_rig.invoke(change_after_fetch=variable)
    assert_archive_rejected(build_rig, result)
    events = [json_object(line) for line in build_rig.witness.read_text().splitlines()]
    assert any(event["tool"] == "cargo-fetch" for event in events)


def test_build_uses_clean_cargo_config_and_frozen_pinned_toolchain(build_rig: BuildRig) -> None:
    rig = use_test_source(
        build_rig,
        {
            "fixture/.cargo/config.toml": b'[build]\nrustc-wrapper = "caller-poison"\n',
        },
    )
    caller_cargo = rig.root / "caller-cargo"
    caller_cargo.mkdir()
    (caller_cargo / "config.toml").write_text('[build]\nrustc-wrapper = "caller-poison"\n')
    executable(rig.root / "bin" / "cargo", "raise SystemExit('unexpected PATH Cargo')\n")
    result = rig.invoke(
        CARGO_HOME=str(caller_cargo),
        RUSTFLAGS="caller-poison",
        LD="caller-poison",
        CC="caller-poison",
        LDFLAGS="caller-poison",
        RUSTC_WRAPPER="caller-poison",
        RUSTC="caller-poison",
        CARGO_ENCODED_RUSTFLAGS="caller-poison",
        CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER="caller-poison",
    )
    built = assert_build_provenance(rig, result)
    events = [json_object(line) for line in rig.witness.read_text().splitlines()]
    fetch, compile_boundary = [row for row in events if row["tool"] != "cargo"]
    assert fetch["tool"] == "cargo-fetch"
    assert fetch["locked"] is True
    assert compile_boundary["tool"] == "cargo-boundary"
    assert compile_boundary["frozen"] is True
    assert compile_boundary["pin"] == fetch["pin"] == built["pin"] == "1.97.1"
    assert compile_boundary["cargo_home"] != str(caller_cargo)
    assert Path(str(compile_boundary["cargo_home"])).is_absolute()
    assert Path(str(compile_boundary["rustc"])).parts[-3:] == (
        "1.97.1-x86_64-unknown-linux-gnu",
        "bin",
        "rustc",
    )
    assert compile_boundary["cargo_config"] is False
    assert compile_boundary["overrides_absent"] is True
    receipt = json_object(rig.output.with_name(rig.output.name + ".json").read_text())
    cargo_path = fixture_toolchain_bin(rig.root) / "cargo"
    assert fetch["executable"] == compile_boundary["executable"] == str(cargo_path)
    cargo_receipt = as_object(receipt["cargo"])
    assert cargo_receipt["executable"] == str(cargo_path)
    assert cargo_receipt["executable_sha256"] == sha256(cargo_path)
    linker = as_object(receipt["host_linker"])
    assert linker["driver"] == compile_boundary["configured_linker"]
    for name in ("driver", "linker"):
        tool = Path(str(linker[name]))
        assert tool.is_absolute()
        assert linker[f"{name}_sha256"] == sha256(tool)


def assert_archive_rejected(build_rig: BuildRig, result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode != 0
    assert re.search(
        r"check(s|sum)|sha.256|digest", result.stdout + result.stderr, re.IGNORECASE
    ), (result.stdout, result.stderr)
    if build_rig.witness.is_file():
        events = [json_object(line) for line in build_rig.witness.read_text().splitlines()]
        assert not any(item["tool"] == "cargo" for item in events)
    assert not list(build_rig.output.parent.iterdir())


@pytest.mark.parametrize("asset", ["source", "distribution"])
def test_build_rejects_corrupt_local_archive_before_cargo(build_rig: BuildRig, asset: str) -> None:
    archive = build_rig.root / f"{asset}.tgz"
    with archive.open("ab") as stream:
        stream.write(b"changed by fixture")
    assert sha256(archive) != build_rig.archive_digests[asset]
    assert_archive_rejected(build_rig, build_rig.invoke())


@pytest.mark.parametrize("asset", ["source", "distribution"])
def test_release_defaults_reject_substituted_upstream_bytes(
    build_rig: BuildRig, asset: str
) -> None:
    digest = build_rig.archive_digests[asset]
    if asset == "source":
        result = build_rig.invoke(upstream_asset=asset, PYAPP_SOURCE_SHA256=digest)
    else:
        result = build_rig.invoke(upstream_asset=asset, PYAPP_DISTRIBUTION_SHA256=digest)
    assert_archive_rejected(build_rig, result)
    events = [json_object(line) for line in build_rig.witness.read_text().splitlines()]
    assert [item["asset"] for item in events if item["tool"] == "curl"] == [asset]


@pytest.mark.parametrize(
    ("scenario", "diagnostic"),
    [
        ("missing", "wheel"),
        ("not-wheel", r"suffix|extension|\.whl|wheel file"),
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
            if scenario == "not-wheel":
                shutil.copyfile(build_rig.wheel, invalid)
                assert sha256(invalid) == sha256(build_rig.wheel)
            else:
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
    assert not list(build_rig.output.parent.iterdir())


# Host state is outside the fixture mount and PID/network namespaces. The supervisor runs
# outside the traced tree, so its cleanup cannot turn an escaped daemon into a passing run.
SUPERVISOR = r"""
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

root, strace, limit, *command = sys.argv[1:]
root = Path(root)
private_root = None
if command[:1] == ["--observe-settings"]:
    private_root = Path(command[1]).resolve()
    command = command[2:]
cancel_signal = None
if command[:1] == ["--cancel-signal"]:
    cancel_signal = int(command[1])
    command = command[2:]
trace = root / "syscall"
tracer = Path(strace).resolve()


def is_fixture_tracer(entry, argv):
    return os.fsencode(trace) in argv and os.readlink(entry / "exe") == str(tracer)


def survivors(*, tracers=False):
    children = {}
    for entry in Path("/proc").glob("[0-9]*"):
        pid = int(entry.name)
        if pid in (1, os.getpid()):
            continue
        try:
            state, *_ = (entry / "stat").read_text().rsplit(") ", 1)[1].split()
            if state == "Z":
                continue
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            if is_fixture_tracer(entry, argv) != tracers:
                continue
            fd = os.pidfd_open(pid)
        except (FileNotFoundError, ProcessLookupError):
            continue
        children[pid] = fd
    return children

def child_settings(entry, private_root):
    # Only fixture-owned processes in this PID namespace reach this check.
    # Persist the conclusions, never the environment or any selected value.
    private_keys = {
        b"HOME", b"XDG_CACHE_HOME", b"XDG_CONFIG_HOME", b"XDG_DATA_HOME",
        b"XDG_STATE_HOME", b"XDG_RUNTIME_DIR", b"MZ_RELAY_HOME",
    }
    wanted = private_keys | {b"OPENAI_API_KEY"}
    selected = {}
    for item in (entry / "environ").read_bytes().split(b"\0"):
        key, _, value = item.partition(b"=")
        if key in wanted:
            selected[key] = value
    paths = [Path(os.fsdecode(selected.get(key, b""))) for key in private_keys]
    return {
        "private_paths": all(
            path.is_absolute() and path.resolve().is_relative_to(private_root) for path in paths
        ),
        "provider_cleared": not bool(selected.get(b"OPENAI_API_KEY")),
    }


def observe_children(private_root, observed):
    for entry in Path("/proc").glob("[0-9]*"):
        if int(entry.name) in (1, os.getpid()):
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            if is_fixture_tracer(entry, argv):
                continue
            if b"daemon" in argv[1:] or b"ui" in argv[1:]:
                observed[entry.name] = child_settings(entry, private_root)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue


with (root / "stdout").open("wb") as out, (root / "stderr").open("wb") as err:
    process = subprocess.Popen(
        [strace, "-D", "-ff", "-ttt", "-yy", "-x", "-s", "65536",
         "-e", "trace=execve,openat,chdir,connect,bind,listen,sendto,read,write",
         "-o", str(trace), *command],
        stdin=subprocess.DEVNULL, stdout=out, stderr=err,
    )
    settings = {}
    timeout = int(limit)
    if private_root is not None:
        deadline = time.monotonic() + timeout
        while process.poll() is None and time.monotonic() < deadline:
            observe_children(private_root, settings)
            run_dir = private_root / "source" / "run"
            if (
                cancel_signal and (run_dir / "relayd.sock").exists()
                and any(run_dir.glob("ui-*.html"))
            ):
                process.send_signal(cancel_signal)
                cancel_signal = None
            time.sleep(0.01)
        timeout = max(0, deadline - time.monotonic())
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        code = 124
    if private_root is not None:
        (root / "settings.json").write_text(json.dumps(settings))
    leaked = set()
    for sig in (signal.SIGTERM, signal.SIGKILL):
        children = survivors()
        leaked.update(children)
        poller = select.poll()
        pending = set()
        for fd in children.values():
            try:
                signal.pidfd_send_signal(fd, sig)
                poller.register(fd, select.POLLIN)
                pending.add(fd)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 2
        while pending and time.monotonic() < deadline:
            for fd, _ in poller.poll(50):
                poller.unregister(fd)
                pending.remove(fd)
        for fd in children.values():
            os.close(fd)
    remaining = survivors()
    for fd in remaining.values():
        os.close(fd)
    if process.poll() is None:
        process.wait(timeout=2)
    deadline = time.monotonic() + 2
    while True:
        tracing = survivors(tracers=True)
        for fd in tracing.values():
            os.close(fd)
        if not tracing or time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    if code < 0:
        code = 128 - code
    (root / "outcome.json").write_text(json.dumps({
        "code": code, "leaked": sorted(leaked), "remaining": sorted(remaining),
        "tracers": sorted(tracing),
    }))
raise SystemExit(code)
"""

PYAPP_LAUNCHER = r"""
import os
import sys
from pathlib import Path
from urllib.parse import unquote
from zipfile import ZipFile

root = Path(os.environ["XDG_CACHE_HOME"]) / "fixture-site"
if not root.exists():
    with ZipFile(WHEEL) as archive:
        for item in archive.infolist():
            output = Path(archive.extract(item, root))
            mode = (item.external_attr >> 16) & 0o777
            if mode:
                output.chmod(mode)
if sys.argv[1:2] == [FAULT]:
    print("GET /?token=" + TOKEN, file=sys.stderr)
    print("Cookie: relay_session=" + COOKIE, file=sys.stderr)
    print("fixture runtime failure", file=sys.stderr)
    raise SystemExit(71)
os.environ["PYAPP"] = str(Path(sys.argv[0]).resolve())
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
PROVIDER_SENTINEL = "u19-fixture-provider-key"
CANDIDATE_SMOKE = "/u19-entry/smoke_package.py"
SANDBOX_PATH = "/u19-tools:/usr/bin:/bin"
QUOTED = r'"(?:[^"\\]|\\.)*"'
TRANSFER = re.compile(
    rf"(?P<time>[\d.]+) (?P<call>sendto|write|read)\((?P<fd>\d+)<(?P<channel>.+?)>, "
    rf"(?P<data>{QUOTED})(?P<truncated>\.\.\.)?, .*\) = (?P<size>\d+)$"
)
OPEN = re.compile(rf"\bopenat\([^,]*, (?P<path>{QUOTED}), .*\) = \d+")
CONNECT = re.compile(
    r"\bconnect\([^,]*, \{sa_family=AF_INET6?,.*(?:inet_addr\(|inet_pton\(AF_INET6, )"
    rf"(?P<address>{QUOTED})"
)
UNIX = re.compile(r'UNIX-STREAM:\[(?P<sender>\d+)->(?P<receiver>\d+)(?:,"(?P<path>[^"]+)")?\]')
TCP = re.compile(r"TCP:\[127\.0\.0\.1:(?P<sender>\d+)->127\.0\.0\.1:(?P<receiver>\d+)\]")


@dataclass(frozen=True)
class Invocation:
    executable: Path
    args: list[str]

    def command(self, name: str) -> bool:
        return name in self.args[1:]


@dataclass(frozen=True)
class Wire:
    pid: int
    time: float
    channel: str
    fd: int
    data: bytes
    reading: bool


@dataclass(frozen=True)
class Trace:
    lines: dict[int, list[str]]

    @classmethod
    def load(cls, root: Path) -> Trace:
        return cls(
            {
                int(path.suffix[1:]): path.read_text().splitlines()
                for path in root.glob("syscall.[0-9]*")
            }
        )

    def invocations(self, pid: int) -> list[Invocation]:
        result = []
        for line in self.lines[pid]:
            if " execve(" not in line or not line.endswith(") = 0"):
                continue
            expression = line.split(" execve(", 1)[1].removesuffix(") = 0")
            argv = expression.rsplit(", ", 1)[0]
            executable_name, args = ast.literal_eval(f"({argv})")
            result.append(Invocation(Path(executable_name), args))
        return result

    def opened(self, pid: int) -> set[Path]:
        return {
            Path(ast.literal_eval(match["path"]))
            for line in self.lines[pid]
            if (match := OPEN.search(line)) is not None
        }

    def transfers(self) -> list[Wire]:
        result = []
        for pid, lines in self.lines.items():
            for line in lines:
                match = TRANSFER.match(line)
                if match is None or match["truncated"] is not None:
                    continue
                channel = match["channel"]
                fd = int(match["fd"])
                reading = match["call"] == "read"
                if (reading and fd != 0) or int(match["size"]) == 0:
                    continue
                if (
                    not reading
                    and fd not in (1, 2)
                    and not channel.startswith(("UNIX-STREAM:", "TCP:", "/"))
                ):
                    continue
                data = cast(bytes, ast.literal_eval("b" + match["data"]))
                result.append(
                    Wire(
                        pid,
                        float(match["time"]),
                        channel,
                        fd,
                        data[: int(match["size"])],
                        reading,
                    )
                )
        return sorted(result, key=lambda item: item.time)

    def assert_offline(self) -> None:
        for line in chain.from_iterable(self.lines.values()):
            if match := CONNECT.search(line):
                assert ast.literal_eval(match["address"]) in ("127.0.0.1", "::1"), line

    def daemon_pids(self) -> set[int]:
        return {
            pid
            for pid, lines in self.lines.items()
            if any(
                " listen(" in line and "relayd.sock" in line and line.endswith(" = 0")
                for line in lines
            )
        }

    def assert_daemons_exited(self, *, expected: bool) -> None:
        pids = self.daemon_pids()
        assert bool(pids) is expected, pids
        for pid in pids:
            assert "+++ exited with 0 +++" in self.lines[pid][-1], pid


@dataclass(frozen=True)
class SmokeRig:
    root: Path
    wheel: Path

    @property
    def work_dir(self) -> Path:
        return self.root / "cold"

    @property
    def report(self) -> Path:
        return self.root / "report.json"

    def pyapp(self, fault: str = "") -> Path:
        launcher = self.root / "fixture pyapp"
        values = {"WHEEL": str(self.wheel), "TOKEN": TOKEN, "COOKIE": COOKIE, "FAULT": fault}
        executable(
            launcher,
            "".join(f"{name} = {value!r}\n" for name, value in values.items()) + PYAPP_LAUNCHER,
        )
        return launcher

    def sandbox(self, entry_point: Path = SMOKE) -> list[str]:
        bwrap, uv = (shutil.which(name) for name in ("bwrap", "uv"))
        assert bwrap is not None, "packaged fixture needs bubblewrap"
        assert uv is not None, "packaged fixture needs uv"
        passwd_home = self.passwd_home
        passwd_home.mkdir(mode=0o700, exist_ok=True)
        passwd = self.root / "passwd"
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::{passwd_home}:/bin/sh\n")
        command = [
            bwrap,
            "--die-with-parent",
            "--unshare-pid",
            "--unshare-net",
            "--unshare-ipc",
            "--new-session",
            "--ro-bind",
            "/usr",
            "/usr",
            "--ro-bind",
            "/etc",
            "/etc",
            "--ro-bind",
            str(passwd),
            "/etc/passwd",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--dir",
            "/run",
            "--bind",
            str(self.root),
            str(self.root),
            "--ro-bind",
            str(entry_point),
            CANDIDATE_SMOKE,
            "--ro-bind",
            sys.base_prefix,
            sys.base_prefix,
            "--ro-bind",
            str(Path(uv).resolve()),
            "/u19-tools/uv",
        ]
        for name in ("/bin", "/sbin", "/lib", "/lib64"):
            path = Path(name)
            if path.is_symlink():
                command.extend(("--symlink", os.readlink(path), name))
            elif path.is_dir():
                command.extend(("--ro-bind", name, name))
        # xdg-open and browser names may still be present under /usr. They cannot contact a
        # host display and masking the entry points also prevents a fixture browser from opening.
        for target in sorted(
            {
                str(Path(found).resolve())
                for name in (
                    "xdg-open",
                    "gio",
                    "sensible-browser",
                    "x-www-browser",
                    "firefox",
                    "chromium",
                    "chromium-browser",
                    "google-chrome",
                    "www-browser",
                    "w3m",
                    "lynx",
                    "links",
                )
                if (found := shutil.which(name, path="/usr/bin:/bin")) is not None
                and Path(found).resolve().is_relative_to("/usr")
            }
        ):
            command.extend(("--ro-bind", "/usr/bin/false", target))
        return command

    @property
    def passwd_home(self) -> Path:
        return self.root / "sandbox-passwd-home"

    def invoke(
        self, kind: str, artifact: Path, *, cancel: signal.Signals | None = None
    ) -> tuple[int, Trace, str]:
        assert SMOKE.is_file(), "missing packaged smoke entry point"
        interpreter = str(Path(sys.executable).resolve())
        caller = self.root / "caller"
        caller.mkdir(mode=0o700)
        result = self.supervised(
            [
                "--observe-settings",
                str(self.work_dir),
                *(["--cancel-signal", str(cancel.value)] if cancel is not None else []),
                interpreter,
                "-I",
                CANDIDATE_SMOKE,
                kind,
                str(artifact),
                "--work-dir",
                str(self.work_dir),
                "--report",
                str(self.report),
                "--offline",
            ],
            caller,
            self.root / "observer",
            {
                **SHARED_ENV,
                "PATH": SANDBOX_PATH,
                "BROWSER": "/usr/bin/false",
                **dict.fromkeys(PRIVATE_ENV, str(caller)),
                "PYTHONPATH": "/nonexistent/foreign-package",
                "MZ_RELAY_PYTHON": "/nonexistent/foreign-interpreter",
                "PYAPP": "/nonexistent/foreign-pyapp",
                "OPENAI_API_KEY": PROVIDER_SENTINEL,
            },
        )
        assert not list(self.passwd_home.iterdir()), "packaged commands used the passwd home"
        assert not list(self.work_dir.rglob("relayd.sock")), "relay socket survived shutdown"
        assert not list(self.work_dir.rglob("ui-*.html")), "login page survived shutdown"
        assert not list(self.work_dir.rglob("operator.key")), "fixture retained an operator key"
        trace = Trace.load(self.root / "observer")
        trace.assert_offline()
        settings = json_object((self.root / "observer" / "settings.json").read_text())
        for pid in trace.daemon_pids():
            observed = settings.get(str(pid))
            assert observed == {"private_paths": True, "provider_cleared": True}, (
                f"serving child {pid} lacks private configuration or retained caller credentials"
            )
        headless_pids = {
            pid
            for pid in trace.lines
            if any(
                launch.command("ui") and "--no-open" in launch.args
                for launch in trace.invocations(pid)
            )
        }
        credentials = ui_credentials(trace.transfers(), headless_pids)
        return result.returncode, trace, self.diagnostics(result, artifact, credentials)

    def supervised(
        self,
        command: list[str],
        cwd: Path,
        observer: Path,
        env: Mapping[str, str],
        *,
        limit: int = 70,
    ) -> subprocess.CompletedProcess[str]:
        observer.mkdir(mode=0o700)
        supervisor = observer / "supervise.py"
        supervisor.write_text(SUPERVISOR)
        strace = shutil.which("strace")
        assert strace is not None, "packaged fixture needs strace"
        result = run(
            [
                *self.sandbox(),
                "--chdir",
                str(cwd),
                "--",
                str(Path(sys.executable).resolve()),
                "-I",
                str(supervisor),
                str(observer),
                strace,
                str(limit),
                *command,
            ],
            cwd,
            env,
            timeout=limit + 15,
        )
        outcome = observer / "outcome.json"
        assert outcome.is_file(), f"packaged fixture sandbox unavailable: {result.stderr}"
        status = json_object(outcome.read_text())
        assert status["code"] == result.returncode
        assert not status["leaked"], f"candidate left live namespace PIDs: {status['leaked']}"
        assert not status["remaining"], f"fixture could not terminate PIDs: {status['remaining']}"
        assert not status["tracers"], f"tracer failed to exit: {status['tracers']}"
        return result

    def diagnostics(
        self,
        outer: subprocess.CompletedProcess[str],
        artifact: Path,
        discovered: set[str],
    ) -> str:
        observer = self.root / "observer"
        captured = [observer / "stdout", observer / "stderr", self.report]
        credentials = {TOKEN, COOKIE, PROVIDER_SENTINEL, *discovered}
        secrets = {value.encode() for value in credentials}
        assert not any(secret in (outer.stdout + outer.stderr).encode() for secret in secrets)
        retained = []
        artifact_digest = sha256(artifact)
        candidates = (path for path in self.root.rglob("*") if not path.is_relative_to(observer))
        for path in chain(captured, candidates):
            if not path.is_file() or path.is_symlink():
                continue
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() == artifact_digest:
                # A copied fixture launcher contains its own injected sentinel literals.
                continue
            assert not any(secret in raw for secret in secrets), (
                "a retained smoke diagnostic contains a credential"
            )
            if path in captured or b"fixture runtime failure" in raw:
                retained.append(raw.decode(errors="replace"))
        return "\n".join(retained)


@pytest.fixture
def smoke_rig(release_wheel: Path) -> Iterator[SmokeRig]:
    # A short pathname is necessary for the daemon's Unix socket. Each sandbox has loopback only.
    with tempfile.TemporaryDirectory(prefix="u19-", dir="/tmp") as folder:
        root = Path(folder)
        wheel = root / release_wheel.name
        shutil.copyfile(release_wheel, wheel)
        assert sha256(wheel) == sha256(release_wheel)
        yield SmokeRig(root, wheel)


def json_frames(data: bytes) -> Iterator[dict[str, object]]:
    for line in data.splitlines():
        if line.startswith(b"{"):
            try:
                frame: object = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(frame, dict):
                yield cast(dict[str, object], frame)


@dataclass(frozen=True)
class Rpc:
    sender: Wire
    receiver: Wire
    socket: Path
    request: dict[str, object]
    result: dict[str, object]

    @property
    def action(self) -> str:
        return str(as_object(self.request["args"]).get("action", self.request.get("op")))

    @property
    def args(self) -> dict[str, object]:
        outer = as_object(self.request["args"])
        return as_object(outer["args"]) if self.request["op"] == "managed_human" else outer


def as_object(value: object) -> dict[str, object]:
    assert isinstance(value, dict), f"expected an object, got {type(value).__name__}"
    return cast(dict[str, object], value)


def successful_rpc(wires: list[Wire]) -> list[Rpc]:
    pending: dict[tuple[str, str, int], tuple[Wire, dict[str, object]]] = {}
    exchanges = []
    buffers: dict[tuple[str, str], bytes] = {}
    for wire in wires:
        if wire.reading:
            continue
        endpoint = UNIX.fullmatch(wire.channel)
        if endpoint is None:
            continue
        source, dest, sock = endpoint["sender"], endpoint["receiver"], endpoint["path"]
        complete, separator, tail = (buffers.get((source, dest), b"") + wire.data).rpartition(b"\n")
        buffers[source, dest] = tail
        if not separator:
            continue
        for frame in json_frames(complete):
            if not isinstance(rid := frame.get("rid"), int):
                continue
            if "op" in frame:
                pending[source, dest, rid] = wire, frame
            elif frame.get("ok") is True and sock and (dest, source, rid) in pending:
                request_wire, request = pending.pop((dest, source, rid))
                exchanges.append(
                    Rpc(request_wire, wire, Path(sock), request, as_object(frame["result"]))
                )
    return exchanges


def tcp_streams(wires: list[Wire]) -> dict[tuple[str, str], bytes]:
    streams: dict[tuple[str, str], bytearray] = {}
    for item in wires:
        if not item.reading and (endpoints := TCP.fullmatch(item.channel)):
            key = endpoints["sender"], endpoints["receiver"]
            streams.setdefault(key, bytearray()).extend(item.data)
    return {key: bytes(data) for key, data in streams.items()}


def ui_credentials(wires: list[Wire], headless_pids: set[int]) -> set[str]:
    # Headless stdout and launch pages can disclose a login URL before any HTTP request.
    pages: dict[str, bytearray] = {}
    headless: dict[int, bytearray] = {}
    for item in wires:
        if item.reading:
            continue
        if re.search(r"/ui-[0-9]+\.html$", item.channel):
            pages.setdefault(item.channel, bytearray()).extend(item.data)
        if item.pid in headless_pids and item.fd == 1:
            headless.setdefault(item.pid, bytearray()).extend(item.data)
    payloads = chain(tcp_streams(wires).values(), pages.values(), headless.values())
    encoded = {
        match[1].decode("ascii")
        for payload in payloads
        for match in re.finditer(rb"[?&]token=([0-9A-Za-z_%-]+)", bytes(payload))
    }
    tokens = encoded | {unquote(token) for token in encoded}
    tokens.update(cookie.split("=", 1)[1] for cookie in ui_cookies(wires))
    return tokens


def ui_cookies(wires: list[Wire]) -> set[str]:
    cookies = set()
    streams = tcp_streams(wires)
    for (client, server), request in streams.items():
        if not request.startswith((b"GET / HTTP/", b"GET /?token=")):
            continue
        response = streams.get((server, client), b"")
        if response.startswith((b"HTTP/1.0 200 ", b"HTTP/1.1 200 ")):
            cookie = re.search(rb"(?im)^set-cookie: ([^;\r\n]+)", response)
            if cookie:
                cookies.add(cookie[1].decode())
    return cookies


def assert_authenticated_ui(wires: list[Wire]) -> None:
    cookies = ui_cookies(wires)
    assert cookies, "no successful UI sign-in response"
    streams = tcp_streams(wires)
    for (client, server), request in streams.items():
        if not request.startswith((b"GET /api/state ", b"GET /api/managed")):
            continue
        cookie = re.search(rb"(?im)^cookie: ([^\r\n]+)", request)
        if cookie is None or cookie[1].decode() not in cookies:
            continue
        response = streams.get((server, client), b"")
        headers, _, body = response.partition(b"\r\n\r\n")
        if not headers.startswith((b"HTTP/1.0 200 ", b"HTTP/1.1 200 ")):
            continue
        state = as_object(json.loads(body))
        if {"status", "peers"} <= state.keys() or isinstance(state.get("projects"), list):
            return
    pytest.fail("no authenticated UI request with a successful state response")


def assert_registered_mcp(
    trace: Trace, wires: list[Wire], rpc: list[Rpc], version: str
) -> set[int]:
    observed = set()
    for exchange in rpc:
        if exchange.request["op"] != "register":
            continue
        pid = exchange.sender.pid
        agent = as_object(exchange.result["agent"])
        if not any(item.command("mcp") for item in trace.invocations(pid)):
            continue
        stdin = b"".join(
            item.data for item in wires if item.pid == pid and item.fd == 0 and item.reading
        )
        stdout = b"".join(
            item.data for item in wires if item.pid == pid and item.fd == 1 and not item.reading
        )
        requests = {str(frame.get("method")): frame for frame in json_frames(stdin)}
        if not {"initialize", "tools/list", "tools/call"} <= requests.keys():
            continue
        responses = {str(frame.get("id")): frame for frame in json_frames(stdout)}
        replies: dict[str, dict[str, object]] = {}
        for method in ("initialize", "tools/list", "tools/call"):
            request = requests[method]
            reply = responses.get(str(request["id"]))
            assert reply is not None, f"MCP {method} produced no correlated reply"
            assert reply.get("jsonrpc") == "2.0"
            assert "error" not in reply, f"MCP {method} returned an error"
            replies[method] = as_object(reply["result"])
        initialized = replies["initialize"]
        assert as_object(initialized["serverInfo"])["version"] == version
        assert f'You are "{agent["name"]}"' in str(initialized["instructions"])
        tools = replies["tools/list"]["tools"]
        assert isinstance(tools, list)
        assert {"peers", "send", "inbox", "ack"} <= {as_object(row)["name"] for row in tools}
        assert as_object(requests["tools/call"]["params"])["name"] == "peers"
        called = replies["tools/call"]
        assert called.get("isError", False) is False
        peers = called["content"]
        assert isinstance(peers, list)
        assert peers
        text = as_object(peers[0])["text"]
        assert isinstance(text, str)
        assert any(
            row.request["op"] == "peers"
            and row.socket == exchange.socket
            and row.sender.pid == pid
            and any(
                isinstance(name := peer.get("name"), str) and name != agent["name"] and name in text
                for peer in peer_rows(row.result)
            )
            for row in rpc
        ), "no other relay peer in the correlated successful MCP tool result"
        observed.add(pid)
    assert observed, "no registered MCP session with initialize/list/call replies"
    return observed


def peer_rows(result: dict[str, object]) -> Iterator[dict[str, object]]:
    agents = result.get("agents", [])
    assert isinstance(agents, list)
    for item in agents:
        yield as_object(item)


def note_identity(note: dict[str, object]) -> tuple[str, str, str, str]:
    author, kind, title, body = (note[key] for key in ("author", "kind", "title", "body"))
    assert isinstance(author, str)
    assert isinstance(kind, str)
    assert isinstance(title, str)
    assert isinstance(body, str)
    return author, kind, title, body


def note_identities(notes: object) -> set[tuple[str, str, str, str]]:
    assert isinstance(notes, list)
    return {note_identity(as_object(note)) for note in notes}


def assert_archive_round_trip(rpc: list[Rpc], work_dir: Path) -> None:
    exports = {row.result["export_id"]: row for row in rpc if row.action == "export"}
    downloads = [row for row in rpc if row.action == "download"]
    restores = [row for row in rpc if row.action == "restore"]
    serving = {row.socket: row.result["daemon_pid"] for row in rpc if row.action == "hello"}
    assert downloads, "no successful download of an exported archive"
    assert restores, "no successful archive restore"
    for target in restores:
        for download in downloads:
            archive = download.result["archive"]
            if not isinstance(archive, str) or target.args["archive"] != archive:
                continue
            source = exports[download.result["export_id"]]
            assert source.socket == download.socket
            assert download.receiver.time < target.sender.time
            assert target.socket != source.socket
            assert source.socket.parent.parent != target.socket.parent.parent
            assert serving[source.socket] != serving[target.socket]
            assert source.socket.is_relative_to(work_dir)
            assert target.socket.is_relative_to(work_dir)
            raw = base64.b64decode(archive, validate=True)
            assert hashlib.sha256(raw).hexdigest() == download.result["archive_sha256"]
            payload = as_object(json.loads(raw))
            identities = note_identities(payload["notes"])
            assert identities, "archive lacks demo notes"
            project = target.result["project_id"]
            assert project == source.result["project_id"] == as_object(payload["project"])["slug"]
            assert target.result["revision"] == source.result["revision"]
            assert not any(
                row.action == "create"
                and row.socket == target.socket
                and row.result.get("project_id") == project
                for row in rpc
            ), "restore target was seeded independently"
            assert any(
                row.action == "notes_list"
                and row.socket == target.socket
                and row.receiver.time > target.receiver.time
                and row.args.get("project") == project
                and bool(identities & note_identities(row.result["notes"]))
                for row in rpc
            ), "target did not return any exact seeded archive note"
            return
    pytest.fail("no verified restore of the exact exported bytes into an independent daemon")


def assert_packaged_processes(rig: SmokeRig, trace: Trace, pids: set[int], kind: str) -> None:
    base_python = Path(sys.executable).resolve()
    with ZipFile(rig.wheel) as wheel:
        for pid in pids:
            entries = trace.invocations(pid)
            assert entries, f"no interpreter invocation for PID {pid}"
            mounts = trace.opened(pid)
            origins = {path for path in mounts if path.name == "pyvenv.cfg"}
            packaged = [path for path in mounts if "mz_relay" in path.parts]
            assert packaged, f"PID {pid} did not import the relay package"
            for path in packaged:
                assert path.is_relative_to(rig.work_dir), f"PID {pid} opened {path}"
            (package_dir,) = {
                parent for path in packaged for parent in path.parents if parent.name == "mz_relay"
            }
            runtime = package_dir / "runtime_assets.py"
            assert runtime.read_bytes() == wheel.read("mz_relay/runtime_assets.py")
            if kind == "wheel":
                assert any(path.is_relative_to(rig.work_dir) for path in origins), pid
                assert any(entry.executable.is_relative_to(rig.work_dir) for entry in entries), (
                    f"wheel PID {pid} did not start from its private install"
                )
            else:
                assert any(
                    entry.executable.is_file()
                    and entry.executable.read_bytes().startswith(f"#!{base_python} -I\n".encode())
                    for entry in entries
                ), f"fixture PyApp PID {pid} did not enter the expected embedded interpreter"
            assert not any(
                path.is_relative_to(rig.passwd_home) or path.is_relative_to(rig.root / "caller")
                for path in mounts
            ), f"PID {pid} used a caller or passwd-home path"
            assert not any(" chdir(" in line and str(REPO) in line for line in trace.lines[pid]), (
                f"packaged PID {pid} used checkout as working directory"
            )


def assert_native_assets(rig: SmokeRig, artifact: Path, kind: str, version: str) -> None:
    root = rig.work_dir
    records = [
        row
        for path in root.rglob("install.json")
        if isinstance((row := json_object(path.read_text())).get("bin"), str)
    ]
    assert records, "no native install record"
    commands: dict[Path, dict[str, str]] = {}
    for record in records:
        launcher = Path(str(record["bin"]))
        assert launcher.is_absolute()
        assert os.access(launcher, os.X_OK)
        if kind == "wheel":
            assert launcher.is_relative_to(root)
        else:
            assert sha256(launcher) == sha256(artifact)
        commands[launcher] = {}
    with ZipFile(rig.wheel) as wheel:
        for harness in ("pi", "opencode"):
            expected = wheel.read(f"mz_relay/native/adapters/{harness}/mz_relay.ts")
            assert any(
                "site-packages" not in item.parts
                and "fixture-site" not in item.parts
                and item.read_bytes() == expected
                for item in root.rglob("*.ts")
            ), f"{harness} adapter was not installed"
        for manifest in root.rglob(".mcp.json"):
            native = manifest.parent
            assets = (".claude-plugin/plugin.json", ".mcp.json", "hooks/hooks.json")
            if not all((native / path).is_file() for path in assets):
                continue
            for path in assets:
                assert (native / path).read_bytes() == wheel.read(f"mz_relay/native/{path}")
            server = as_object(
                as_object(json_object(manifest.read_text())["mcpServers"])["mz-relay"]
            )
            assert server["args"] == ["mcp", "--harness", "claude"]
            launcher = Path(str(server["command"]).replace("${CLAUDE_PLUGIN_ROOT}", str(native)))
            assert launcher.is_relative_to(root)
            assert os.access(launcher, os.X_OK)
            commands[launcher] = {"CLAUDE_PLUGIN_ROOT": str(native)}
            break
        else:
            pytest.fail("no bundled Claude plugin, MCP configuration and hooks")
    native_home = root / "native-probe"
    native_home.mkdir(mode=0o700)
    native_path = f"{Path(sys.executable).resolve().parent}:{SANDBOX_PATH}"
    for index, (launcher, env) in enumerate(commands.items()):
        observer = rig.root / f"native-observer-{index}"
        result = rig.supervised(
            [str(launcher), "version"],
            native_home,
            observer,
            {
                **SHARED_ENV,
                **dict.fromkeys(PRIVATE_ENV, str(native_home)),
                "PATH": native_path,
                **env,
            },
            limit=10,
        )
        assert result.returncode == 0
        assert (observer / "stdout").read_text().strip() == f"mz-relay {version}"


@pytest.mark.parametrize("kind", ["wheel", "pyapp"])
def test_packaged_smoke_runs_full_cold_contract(smoke_rig: SmokeRig, kind: str) -> None:
    artifact = smoke_rig.wheel if kind == "wheel" else smoke_rig.pyapp()
    code, trace, diagnostics = smoke_rig.invoke(kind, artifact)
    assert code == 0, diagnostics
    assert smoke_rig.report.is_file()
    assert sha256(artifact) in smoke_rig.report.read_text()
    version = smoke_rig.wheel.name.split("-")[1]
    wires = trace.transfers()
    rpc = successful_rpc(wires)
    assert_authenticated_ui(wires)
    mcp = assert_registered_mcp(trace, wires, rpc, version)
    assert_archive_round_trip(rpc, smoke_rig.work_dir)
    trace.assert_daemons_exited(expected=True)
    cli = {
        pid
        for pid in trace.lines
        if any(item.command("version") for item in trace.invocations(pid))
        and any("mz_relay" in path.parts for path in trace.opened(pid))
    }
    assert cli, "packaged CLI never ran"
    assert any(
        f"mz-relay {version}".encode()
        in b"".join(
            item.data for item in wires if item.pid == pid and item.fd == 1 and not item.reading
        ).splitlines()
        for pid in cli
    ), "expected version output did not come from the packaged CLI"
    assert_packaged_processes(smoke_rig, trace, cli | mcp | trace.daemon_pids(), kind)
    assert_native_assets(smoke_rig, artifact, kind, version)


@pytest.mark.parametrize("fault", ["version", "mcp"])
def test_packaged_smoke_redacts_failures_and_cleans_up(smoke_rig: SmokeRig, fault: str) -> None:
    code, trace, diagnostics = smoke_rig.invoke("pyapp", smoke_rig.pyapp(fault))
    assert code != 0
    assert "fixture runtime failure" in diagnostics
    failed = {
        pid
        for pid in trace.lines
        if any(item.command(fault) for item in trace.invocations(pid))
        and "+++ exited with 71 +++" in trace.lines[pid][-1]
    }
    assert failed, "harness failed before hitting the injected runtime error"
    trace.assert_daemons_exited(expected=fault == "mcp")
    if fault == "mcp":
        ready = [
            row
            for row in successful_rpc(trace.transfers())
            if row.request["op"] == "hello" and row.result.get("daemon_pid") in trace.daemon_pids()
        ]
        first_fault = min(float(trace.lines[pid][-1].split(" ", 1)[0]) for pid in failed)
        assert any(row.receiver.time < first_fault for row in ready), (
            "the daemon never answered before MCP failed"
        )


@pytest.mark.parametrize("cancel", [signal.SIGTERM, signal.SIGINT])
def test_packaged_smoke_cancellation_stops_serving_daemon(
    smoke_rig: SmokeRig, cancel: signal.Signals
) -> None:
    code, trace, _ = smoke_rig.invoke("pyapp", smoke_rig.pyapp(), cancel=cancel)
    assert code == 128 + cancel
    trace.assert_daemons_exited(expected=True)
    assert smoke_rig.report.is_file()
