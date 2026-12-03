#!/usr/bin/env bash
# Upstream asset digests come from the versioned GitHub release metadata.
set -euo pipefail
umask 077

readonly pyapp_version=0.31.0 rust_version=1.97.1
readonly source_url="https://github.com/ofek/pyapp/releases/download/v$pyapp_version/source.tar.gz"
readonly dist_url='https://github.com/astral-sh/python-build-standalone/releases/download/20261026/cpython-3.12.16%2B20261026-x86_64-unknown-linux-gnu-install_only.tar.gz'
readonly source_pin=16bc883dd936584eef8d0d838feef3e839c340f201f36cc05eb810f29df92c22
readonly dist_pin=6a79e922e50006b601f29e688407659da1c2b86ebcd4e9c7254cf234be8b89de
readonly target=x86_64-unknown-linux-gnu

fail() {
  printf 'build_pyapp: %s\n' "$*" >&2
  exit 1
}

usage() {
  cat <<'EOF'
Usage: build_pyapp.sh --wheel PATH --wheel-sha256 SHA256 --output PATH
       [--source-archive PATH --source-sha256 SHA256]
       [--distribution-archive PATH --distribution-sha256 SHA256]

Build a native Linux x86-64 GNU PyApp and record provenance in PATH.json.
Explicit local archives use their supplied checksums and are marked in provenance.
The default release inputs use the embedded upstream pins.
EOF
}

wheel='' wheel_sha='' output='' source_archive='' source_sha='' dist_archive='' dist_sha=''
while (($#)); do
  case "$1" in
    --help | -h) usage; exit 0 ;;
    --wheel | --wheel-sha256 | --output | --source-archive | --source-sha256 | --distribution-archive | --distribution-sha256)
      if (($# < 2)) || [[ -z $2 || $2 == --* ]]; then
        fail "$1 requires a value"
      fi
      case "$1" in
        --wheel) wheel=$2 ;;
        --wheel-sha256) wheel_sha=$2 ;;
        --output) output=$2 ;;
        --source-archive) source_archive=$2 ;;
        --source-sha256) source_sha=$2 ;;
        --distribution-archive) dist_archive=$2 ;;
        --distribution-sha256) dist_sha=$2 ;;
      esac
      shift 2
      ;;
    *) fail "unknown argument: $1" ;;
  esac
done

[[ $(uname -s) == Linux ]] || fail 'supported platform is Linux'
[[ $(uname -m) == x86_64 ]] || fail 'unsupported architecture; expected x86_64'
glibc=$(getconf GNU_LIBC_VERSION) || fail 'the target requires glibc'
[[ $wheel == *.whl ]] || fail 'wheel must have a .whl suffix'
[[ -f $wheel ]] || fail 'wheel file is missing'
[[ -n $output ]] || fail '--output is required'
[[ ! -e $output && ! -L $output && ! -e $output.json && ! -L $output.json ]] ||
  fail 'output or its provenance already exists'

verify_digest() {
  local file=$1 expected=$2 label=$3 actual
  [[ $expected =~ ^[0-9a-fA-F]{64}$ ]] || fail "$label requires a SHA-256 digest"
  actual=$(sha256sum <"$file") || fail "cannot hash $label"
  [[ ${actual%% *} == "${expected,,}" ]] || fail "$label SHA-256 checksum mismatch"
}

stage_archive() {
  local local_path=$1 expected=$2 url=$3 pin=$4 destination=$5 label=$6
  if [[ -n $local_path || -n $expected ]]; then
    [[ -f $local_path && -n $expected ]] || fail "$label requires a local archive and its digest"
    cp -- "$local_path" "$destination"
  else
    expected=$pin
    curl -q --fail --silent --show-error --location --proto '=https' --retry 2 \
      --connect-timeout 15 --max-time 150 --output "$destination" "$url"
  fi
  verify_digest "$destination" "$expected" "$label"
}

workspace=$(mktemp -d)
workspace=$(realpath -- "$workspace")
trap 'rm -rf -- "$workspace"' EXIT
wheel_name=${wheel##*/}
cp -- "$wheel" "$workspace/$wheel_name"
verify_digest "$workspace/$wheel_name" "$wheel_sha" wheel
python3 -I - "$workspace/$wheel_name" <<'PYCODE'
import sys
from zipfile import BadZipFile, ZipFile

try:
    with ZipFile(sys.argv[1]) as wheel:
        names = wheel.namelist()
        if (
            wheel.testzip() is not None
            or "mz_relay/runtime_assets.py" not in names
            or not any(name.startswith("mz_relay-") and name.endswith(".dist-info/WHEEL") for name in names)
        ):
            raise SystemExit("invalid mz-relay wheel")
except BadZipFile:
    raise SystemExit("wheel is not a valid ZIP archive") from None
PYCODE

stage_archive "$source_archive" "$source_sha" "$source_url" "$source_pin" "$workspace/source.tgz" PyApp-source
stage_archive "$dist_archive" "$dist_sha" "$dist_url" "$dist_pin" "$workspace/distribution.tar.gz" Python-distribution
mkdir "$workspace/src"
# Accept only the regular files and directories of a single crate root.
# Cargo settings from the archive are outside the release build policy.
python3 -I - "$workspace/source.tgz" "$workspace/src" <<'PYCODE'
import sys
import tarfile
from pathlib import PurePosixPath

with tarfile.open(sys.argv[1], "r:gz") as archive:
    members = []
    roots = set()
    seen = set()
    for member in archive.getmembers():
        path = PurePosixPath(member.name)
        if path.is_absolute() or not path.parts or ".." in path.parts or not (
            member.isfile() or member.isdir()
        ):
            raise SystemExit("unsafe source archive path or file type")
        root, *parts = path.parts
        roots.add(root)
        if not parts:
            if not member.isdir():
                raise SystemExit("unsafe source archive root")
            continue
        if parts[0] == ".cargo":
            continue
        name = "/".join(parts)
        if name in seen:
            raise SystemExit("unsafe duplicate source archive path")
        seen.add(name)
        members.append(member.replace(name=name))
    if len(roots) != 1 or not {"Cargo.toml", "Cargo.lock"} <= seen:
        raise SystemExit("source archive must contain one locked Cargo project")
    archive.extractall(sys.argv[2], members=members, filter="data")
PYCODE

embedded=$(mktemp -d "$workspace/src/.relay-inputs.XXXXXX")
wheel_input="$embedded/$wheel_name"
dist_input="$embedded/distribution.tar.gz"
mv -- "$workspace/$wheel_name" "$wheel_input"
mv -- "$workspace/distribution.tar.gz" "$dist_input"
chmod 400 -- "$wheel_input" "$dist_input"

# Cargo searches the crate and each ancestor, even with a private CARGO_HOME.
directory="$workspace/src"
while :; do
  for config in "$directory/.cargo/config" "$directory/.cargo/config.toml"; do
    [[ ! -e $config && ! -L $config ]] || fail 'unexpected Cargo config above build directory'
  done
  [[ $directory != / ]] || break
  directory=$(dirname -- "$directory")
done

rustup_home=$(realpath -- "${HOME:?HOME is required for the pinned Rust toolchain}/.rustup")
rust_bin=$(realpath -e -- "$rustup_home/toolchains/$rust_version-$target/bin") ||
  fail "install Rust $rust_version for $target before building"
cargo_exec="$rust_bin/cargo"
for tool in "$cargo_exec" "$rust_bin/rustc" "$rust_bin/rustdoc"; do
  [[ -f $tool && -x $tool && $(realpath -e -- "$tool") == "$tool" ]] ||
    fail "expected a toolchain executable: $tool"
done
cargo_version=$(env -i PATH=/usr/bin:/bin LC_ALL=C "$cargo_exec" --version)
rustc_version=$(env -i PATH=/usr/bin:/bin LC_ALL=C "$rust_bin/rustc" --version)
[[ "$cargo_version " == "cargo $rust_version "* && "$rustc_version " == "rustc $rust_version "* ]] ||
  fail "Cargo and rustc must match Rust $rust_version"
cargo_hash=$(sha256sum <"$cargo_exec")
driver=$(realpath -e /usr/bin/gcc) || fail 'the GNU compiler driver is required'
linker=$(realpath -e /usr/bin/ld.bfd) || fail 'the GNU BFD linker is required'
[[ -x $driver && -x $linker && $(realpath -e /usr/bin/cc) == "$driver" ]] ||
  fail 'expected the host GNU compiler and BFD linker'
case "$(env -i PATH=/usr/bin:/bin LC_ALL=C "$driver" -dumpmachine)" in
  x86_64-linux-gnu | x86_64-unknown-linux-gnu) ;;
  *) fail "the host compiler must target $target" ;;
esac
driver_hash=$(sha256sum <"$driver")
linker_hash=$(sha256sum <"$linker")
lock_hash=$(sha256sum <"$workspace/src/Cargo.lock")
mkdir "$workspace/cargo-home" "$workspace/home" "$workspace/tmp"
cargo_env=(
  PATH=/usr/bin:/bin LC_ALL=C
  "HOME=$workspace/home" "CARGO_HOME=$workspace/cargo-home"
  "RUSTUP_HOME=$rustup_home" "TMPDIR=$workspace/tmp"
  "RUSTC=$rust_bin/rustc" "RUSTDOC=$rust_bin/rustdoc"
  "CC=$driver" AR=/usr/bin/ar
  "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER=$driver"
  'RUSTFLAGS=-C link-arg=-B/usr/bin/ -C link-arg=-fuse-ld=bfd'
)
relative=${embedded##*/}
(
  cd "$workspace/src"
  pyapp_env=(
    "PYAPP_PROJECT_PATH=$relative/$wheel_name"
    PYAPP_EXEC_SPEC=mz_relay.runtime_assets:pyapp_main PYAPP_PASS_LOCATION=1
    "PYAPP_DISTRIBUTION_PATH=$relative/distribution.tar.gz" PYAPP_DISTRIBUTION_PATH_PREFIX=python
    PYAPP_DISTRIBUTION_PYTHON_PATH=bin/python3 PYAPP_DISTRIBUTION_PIP_AVAILABLE=1
    PYAPP_DISTRIBUTION_ID=3.12 PYAPP_PYTHON_VERSION=3.12 PYAPP_UV_ENABLED=0
    'PYAPP_PIP_EXTRA_ARGS=--no-index --no-deps --disable-pip-version-check'
  )
  python3 -I - "$workspace/expected-crates.json" <<'PYCODE'
import json
import re
import sys
import tomllib
from pathlib import Path

with Path("Cargo.lock").open("rb") as lock:
    packages = tomllib.load(lock).get("package", [])
expected = {}
for package in packages:
    if "source" not in package:
        continue
    checksum = package.get("checksum", "")
    if package["source"] != "registry+https://github.com/rust-lang/crates.io-index" or not re.fullmatch(
        r"[0-9a-f]{64}", checksum
    ):
        raise SystemExit("Cargo.lock contains a dependency without a pinned crates.io checksum")
    expected[f"{package['name']}-{package['version']}.crate"] = checksum
Path(sys.argv[1]).write_text(json.dumps(expected, sort_keys=True), encoding="utf-8")
PYCODE
  env -i "${cargo_env[@]}" "${pyapp_env[@]}" "$cargo_exec" fetch --locked --target "$target"
  verify_digest Cargo.lock "${lock_hash%% *}" Cargo.lock
  python3 -I - "$workspace" <<'PYCODE'
import hashlib
import json
import shutil
import sys
from pathlib import Path

workspace = Path(sys.argv[1])
cargo_home = workspace / "cargo-home"
expected = json.loads((workspace / "expected-crates.json").read_text(encoding="utf-8"))
verified = {}
for crate in (cargo_home / "registry" / "cache").glob("*/*.crate"):
    with crate.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    if checksum != expected.get(crate.name):
        raise SystemExit(f"Cargo dependency checksum mismatch: {crate.name}")
    verified[crate.name] = checksum
if expected and not verified:
    raise SystemExit("Cargo fetch produced no checksum-verified dependency archives")
# Force any later extraction to use the verified archives, not a pre-extracted tree.
extracted = cargo_home / "registry" / "src"
if extracted.exists():
    shutil.rmtree(extracted)
(workspace / "dependencies.json").write_text(json.dumps(verified, sort_keys=True), encoding="utf-8")
PYCODE
  verify_digest "$driver" "${driver_hash%% *}" host-compiler-driver
  verify_digest "$linker" "${linker_hash%% *}" host-linker
  verify_digest "$cargo_exec" "${cargo_hash%% *}" Cargo
  verify_digest "$wheel_input" "$wheel_sha" wheel
  verify_digest "$dist_input" "${dist_sha:-$dist_pin}" Python-distribution
  env -i "${cargo_env[@]}" "${pyapp_env[@]}" "$cargo_exec" build --frozen --release --target "$target"
)
binary="$workspace/src/target/$target/release/pyapp"
python3 -I - "$binary" <<'PY'
import sys

with open(sys.argv[1], "rb") as binary:
    header = binary.read(20)
if not header.startswith(b"\x7fELF\x02\x01") or header[18:20] != b"\x3e\x00":
    raise SystemExit("Cargo did not produce an x86-64 Linux ELF")
PY

mkdir -p -- "$(dirname -- "$output")"
python3 -I - "$output" "$binary" "$target" "$rust_version" "$pyapp_version" "$wheel_name" "${wheel_sha,,}" \
  "${source_archive:-$source_url}" "${source_sha:-$source_pin}" "${dist_archive:-$dist_url}" "${dist_sha:-$dist_pin}" \
  "$driver" "${driver_hash%% *}" "$linker" "${linker_hash%% *}" "$glibc" "${lock_hash%% *}" \
  "$workspace/dependencies.json" "$cargo_exec" "${cargo_hash%% *}" "$cargo_version" <<'PY'
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

output, binary = map(Path, sys.argv[1:3])
target, rust, pyapp, wheel, wheel_sha, source, source_sha, dist, dist_sha = sys.argv[3:12]
driver, driver_sha, linker, linker_sha, glibc, lock_sha, dependencies = sys.argv[12:19]
cargo, cargo_sha, cargo_version = sys.argv[19:]
with binary.open("rb") as stream:
    digest = hashlib.file_digest(stream, "sha256").hexdigest()
report = {
    "target": target, "rust_toolchain": rust, "pyapp_version": pyapp,
    "wheel": wheel, "wheel_sha256": wheel_sha, "binary_sha256": digest,
    "pyapp_source": source, "pyapp_source_sha256": source_sha.lower(),
    "python_distribution": dist, "python_distribution_sha256": dist_sha.lower(),
    "host_glibc": glibc, "cargo_lock_sha256": lock_sha,
    "host_linker": {
        "driver": driver, "driver_sha256": driver_sha, "linker": linker, "linker_sha256": linker_sha,
    },
    "cargo": {"fetch": "locked", "build": "frozen",
              "executable": cargo, "executable_sha256": cargo_sha, "version": cargo_version,
              "verified_crates": json.loads(Path(dependencies).read_text(encoding="utf-8"))},
}
with output.open("xb") as destination:
    try:
        with binary.open("rb") as stream:
            shutil.copyfileobj(stream, destination)
        os.fchmod(destination.fileno(), 0o755)
        receipt_path = output.with_name(output.name + ".json")
        with receipt_path.open("x", encoding="utf-8") as receipt:
            try:
                json.dump(report, receipt, indent=2)
                receipt.write("\n")
                receipt.flush()
            except BaseException:
                receipt_path.unlink()
                raise
    except BaseException:
        output.unlink()
        raise
PY
