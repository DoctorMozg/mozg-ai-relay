"""Build the relay wheel directly from the marketplace checkout."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import stat
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "src"
NATIVE = "mz_relay/native"
TAG = "py3-none-any"
NATIVE_FILES = (
    ".antigravity-plugin/plugin.json",
    ".claude-plugin/plugin.json",
    ".mcp.json",
    "adapters/opencode/mz_relay.ts",
    "adapters/pi/mz_relay.ts",
    "hooks.json",
    "hooks/hooks.json",
    "mcp_config.json",
)

# Claude's manifest dispatches this file directly. Prefer the owning venv even
# when the harness runs with another Python early on PATH.
NATIVE_LAUNCHER = """#!/bin/sh
self=$(readlink -f -- "$0") || self=$0
here=${self%/*}
if [ -z "${MZ_RELAY_PYTHON:-}" ]; then
    directory=$here
    while [ -n "$directory" ]; do
        if [ -f "$directory/pyvenv.cfg" ] && [ -x "$directory/bin/python" ]; then
            export MZ_RELAY_PYTHON="$directory/bin/python"
            break
        fi
        directory=${directory%/*}
    done
fi
exec "$here/_mz_relay_shim" "$@"
"""

# The shared shell shim locates this helper beside itself. Its package lives
# in the wheel's purelib directory, which may be excluded by Python's -I.
NATIVE_RUNNER = """import sys
from pathlib import Path

purelib = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(purelib))
try:
    from mz_relay.cli import main
except (ImportError, SyntaxError) as error:
    sys.stderr.write(f"mz-relay: cannot load the package from {purelib}: {error}\\n")
    raise SystemExit(0 if sys.argv[1:2] == ["hook"] else 2) from None

raise SystemExit(main())
"""


class Wheel:
    def __init__(self, archive: ZipFile) -> None:
        self.archive = archive
        self.records = io.StringIO(newline="")
        self.writer = csv.writer(self.records, lineterminator="\n")

    def add(self, name: str, data: bytes, *, executable: bool = False) -> None:
        member = ZipInfo(name)
        member.compress_type = ZIP_DEFLATED
        member.create_system = 3
        mode = 0o755 if executable else 0o644
        member.external_attr = (stat.S_IFREG | mode) << 16
        self.archive.writestr(member, data)
        digest = (
            base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
        )
        self.writer.writerow((name, f"sha256={digest}", len(data)))

    def finish(self, path: str) -> None:
        self.writer.writerow((path, "", ""))
        self.archive.writestr(path, self.records.getvalue().encode())


def build_wheel(
    wheel_directory: str,
    config_settings: dict[str, str | list[str]] | None = None,
    metadata_directory: str | None = None,
) -> str:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    stem = f"{project['name'].replace('-', '_')}-{project['version']}"
    dist_info = f"{stem}.dist-info"
    name = f"{stem}-{TAG}.whl"
    license_files = ("LICENSE", "LICENSE-MIT")
    license_metadata = "".join(f"License-File: {path}\n" for path in license_files)
    metadata = (
        "Metadata-Version: 2.4\n"
        f"Name: {project['name']}\n"
        f"Version: {project['version']}\n"
        f"Summary: {project['description']}\n"
        f"Requires-Python: {project['requires-python']}\n"
        f"License-Expression: {project['license']}\n"
        f"{license_metadata}\n"
    )
    entry_points = "[console_scripts]\n" + "".join(
        f"{command} = {entry}\n" for command, entry in project["scripts"].items()
    )
    wheel_metadata = f"Wheel-Version: 1.0\nGenerator: mz-relay\nRoot-Is-Purelib: true\nTag: {TAG}\n"
    with ZipFile(Path(wheel_directory) / name, "w") as archive:
        wheel = Wheel(archive)
        for path in sorted((SOURCE / "mz_relay").rglob("*.py")):
            wheel.add(path.relative_to(SOURCE).as_posix(), path.read_bytes())
        for path in sorted((SOURCE / "mz_relay" / "ui").iterdir()):
            if path.is_file():
                wheel.add(path.relative_to(SOURCE).as_posix(), path.read_bytes())
        for path in sorted((SOURCE / "mz_relay" / "crew_templates_data").rglob("*")):
            if path.suffix in {".toml", ".md"} and not path.is_symlink() and path.is_file():
                wheel.add(path.relative_to(SOURCE).as_posix(), path.read_bytes())
        for path_name in NATIVE_FILES:
            wheel.add(f"{NATIVE}/{path_name}", (ROOT / path_name).read_bytes())
        wheel.add(f"{NATIVE}/bin/mz-relay", NATIVE_LAUNCHER.encode(), executable=True)
        wheel.add(f"{NATIVE}/bin/_mz_relay_run.py", NATIVE_RUNNER.encode())
        wheel.add(
            f"{NATIVE}/bin/_mz_relay_shim", (ROOT / "bin/mz-relay").read_bytes(), executable=True
        )
        for path_name in license_files:
            license_path = ROOT.parents[1] / path_name
            wheel.add(f"{dist_info}/licenses/{path_name}", license_path.read_bytes())
        wheel.add(f"{dist_info}/METADATA", metadata.encode())
        wheel.add(f"{dist_info}/entry_points.txt", entry_points.encode())
        wheel.add(f"{dist_info}/WHEEL", wheel_metadata.encode())
        wheel.finish(f"{dist_info}/RECORD")
    return name
