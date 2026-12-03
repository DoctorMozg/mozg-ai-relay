"""Resolve native assets and child commands from the running relay installation."""

from __future__ import annotations

import logging
import os
import sys
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

log = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).resolve().parent
BUNDLED_PLUGIN = PACKAGE_DIR / "native"
SOURCE_PLUGIN = PACKAGE_DIR.parent.parent
SOURCE_RUNNER = SOURCE_PLUGIN / "bin" / "_mz_relay_run.py"
IS_SOURCE = PACKAGE_DIR.parent.name == "src" and SOURCE_RUNNER.is_file()
PLUGIN_DIR = SOURCE_PLUGIN if IS_SOURCE else BUNDLED_PLUGIN
_PYAPP_EXECUTABLE: Path | None = None


def pyapp_main() -> int:
    """Entry point for PYAPP_EXEC_SPEC when PYAPP_PASS_LOCATION is enabled."""
    from mz_relay.cli import main

    global _PYAPP_EXECUTABLE
    # The wheel's console entry point never consumes an inherited PyApp path.
    path = Path(os.environ.get("PYAPP", ""))
    _PYAPP_EXECUTABLE = (
        path if path.is_absolute() and path.is_file() and os.access(path, os.X_OK) else None
    )
    return main()


def relay_command(*args: str) -> list[str]:
    if not IS_SOURCE and (executable := _PYAPP_EXECUTABLE) is not None:
        log.debug("launching relay through PyApp at %s", executable)
        return [str(executable), *args]
    runner = PLUGIN_DIR / "bin" / "_mz_relay_run.py"
    return [sys.executable, "-I", "-B", str(runner), *args]


def native_launcher(plugin_root: Path) -> Path:
    if plugin_root == BUNDLED_PLUGIN:
        if (executable := _PYAPP_EXECUTABLE) is not None:
            return executable
        if (script := _installed_console_script()) is not None:
            return script
    return plugin_root / "bin" / "mz-relay"


def _installed_console_script() -> Path | None:
    try:
        installed = distribution("mz-relay")
    except PackageNotFoundError:
        return None
    if Path(str(installed.locate_file("mz_relay"))).resolve() != PACKAGE_DIR:
        return None
    # Wheel installers add the generated console script to RECORD with the
    # interpreter bound in its shebang, including for user-site installs.
    for entry in installed.files or ():
        if entry.name != "mz-relay" or entry.parent.name != "bin":
            continue
        path = Path(str(entry.locate())).resolve()
        if not path.is_relative_to(BUNDLED_PLUGIN) and path.is_file() and os.access(path, os.X_OK):
            return path
    return None
