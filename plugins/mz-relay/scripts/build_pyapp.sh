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
getconf GNU_LIBC_VERSION >/dev/null || fail 'the target requires glibc'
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
trap 'rm -rf -- "$workspace"' EXIT
wheel_name=${wheel##*/}
mkdir -p "$workspace/src/project"
cp -- "$wheel" "$workspace/src/project/$wheel_name"
verify_digest "$workspace/src/project/$wheel_name" "$wheel_sha" wheel
python3 -I - "$workspace/src/project/$wheel_name" <<'PY'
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
PY

stage_archive "$source_archive" "$source_sha" "$source_url" "$source_pin" "$workspace/source.tgz" PyApp-source
stage_archive "$dist_archive" "$dist_sha" "$dist_url" "$dist_pin" "$workspace/distribution.tar.gz" Python-distribution
tar --extract --gzip --file "$workspace/source.tgz" --directory "$workspace/src" --strip-components=1 \
  --no-same-owner --no-same-permissions
mv -- "$workspace/distribution.tar.gz" "$workspace/src/distribution.tar.gz"

# These settings control embedded bytes and runtime network behavior. Ignore inherited overrides.
while read -r name; do
  case "$name" in
    PYAPP* | CARGO_* | RUSTUP_TOOLCHAIN | RUSTFLAGS | RUSTC*)
      case "$name" in CARGO_HOME) continue ;; esac
      unset "$name"
      ;;
  esac
done < <(compgen -e)
(
  cd "$workspace/src"
  export PYAPP_PROJECT_PATH="project/$wheel_name"
  export PYAPP_EXEC_SPEC=mz_relay.runtime_assets:pyapp_main PYAPP_PASS_LOCATION=1
  export PYAPP_DISTRIBUTION_PATH=distribution.tar.gz PYAPP_DISTRIBUTION_PATH_PREFIX=python
  export PYAPP_DISTRIBUTION_PYTHON_PATH=bin/python3 PYAPP_DISTRIBUTION_PIP_AVAILABLE=1
  export PYAPP_DISTRIBUTION_ID=3.12 PYAPP_PYTHON_VERSION=3.12 PYAPP_UV_ENABLED=0
  export PYAPP_PIP_EXTRA_ARGS='--no-index --no-deps --disable-pip-version-check'
  cargo "+$rust_version" build --locked --release --target "$target"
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
  "${source_archive:-$source_url}" "${source_sha:-$source_pin}" "${dist_archive:-$dist_url}" "${dist_sha:-$dist_pin}" <<'PY'
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

output, binary = map(Path, sys.argv[1:3])
target, rust, pyapp, wheel, wheel_sha, source, source_sha, dist, dist_sha = sys.argv[3:]
with binary.open("rb") as stream:
    digest = hashlib.file_digest(stream, "sha256").hexdigest()
report = {
    "target": target, "rust_toolchain": rust, "pyapp_version": pyapp,
    "wheel": wheel, "wheel_sha256": wheel_sha, "binary_sha256": digest,
    "pyapp_source": source, "pyapp_source_sha256": source_sha.lower(),
    "python_distribution": dist, "python_distribution_sha256": dist_sha.lower(),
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
