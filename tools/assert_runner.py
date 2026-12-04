"""Check the operating system and architecture behind an Actions runner label."""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys

TARGETS = {
    "linux-x64": ("Linux", "x86_64"),
    "macos15-arm64": ("Darwin", "arm64"),
    "macos15-x64": ("Darwin", "x86_64"),
    "windows-server-x64": ("Windows", "x86_64"),
    "windows11-x64": ("Windows", "x86_64"),
}


def check_runner(target: str, host: tuple[str, str, str, int | None]) -> None:
    system, machine, release, product_type = host
    arch = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine.lower(), machine.lower())
    matches = TARGETS.get(target) == (system, arch)
    if target.startswith("macos15-"):
        matches = matches and release.split(".")[0] == "15"
    elif target == "windows11-x64":
        build = release.split(".")[-1]
        matches = matches and product_type == 1 and build.isdecimal() and int(build) >= 22000
    elif target == "windows-server-x64":
        matches = matches and product_type in (2, 3) and release == "10.0.26100"
    if not matches:
        raise ValueError(f"{target} does not match {system} {machine} {release} ({product_type})")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=TARGETS)
    args = parser.parse_args()
    system = platform.system()
    machine = platform.machine()
    release = platform.mac_ver()[0] if system == "Darwin" else platform.release()
    product_type = None
    if sys.platform == "win32":
        version = sys.getwindowsversion()
        product_type = version.product_type
        release = ".".join(str(part) for part in version.platform_version)
        machine = os.environ.get("PROCESSOR_ARCHITEW6432") or machine

    print(
        json.dumps(
            {
                "target": args.target,
                "system": system,
                "machine": machine,
                "release": release,
                "product_type": product_type,
                "image": os.environ.get("ImageOS"),  # noqa: SIM112
                "image_version": os.environ.get("ImageVersion"),  # noqa: SIM112
                "python": platform.python_version(),
            }
        ),
        flush=True,
    )
    try:
        check_runner(args.target, (system, machine, release, product_type))
    except ValueError as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
