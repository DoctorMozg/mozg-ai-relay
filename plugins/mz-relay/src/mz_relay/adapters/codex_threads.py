"""Resolve Codex threads by UUID or /rename name and locate their rollout files."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from mz_relay.errors import RelayError

log = logging.getLogger(__name__)

SESSION_INDEX = "session_index.jsonl"
THREAD_ID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# Codex writes nanoseconds, which datetime cuts to microseconds, so the fraction is kept apart.
_UPDATED_AT_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})"
)
_ROLLOUT_STAMP = r"rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-"


def configured_thread_id(selector: str) -> str | None:
    """A UUID-shaped title remains a title unless the roster uses the id: prefix."""
    thread_id = selector.removeprefix("id:")
    return thread_id if thread_id != selector and THREAD_ID_RE.fullmatch(thread_id) else None


class CodexThreadMissing(RelayError):
    CODES: ClassVar[frozenset[str]] = frozenset({"codex_thread_missing"})

    def __init__(self, codex_home: Path, name: str) -> None:
        index = codex_home / SESSION_INDEX
        if thread_id := configured_thread_id(name):
            super().__init__(
                "codex_thread_missing", f"no Codex thread with ID {thread_id} in {index}"
            )
            return
        super().__init__(
            "codex_thread_missing",
            f"no Codex thread named {name} in {index}; run /rename {name} in the Codex TUI",
        )


@dataclass(frozen=True)
class CodexThread:
    id: str
    name: str
    updated_at: str


@dataclass(frozen=True)
class ThreadLookup:
    """The newest thread with a name and how many threads in the index carry that name."""

    thread: CodexThread
    count: int


@dataclass(frozen=True)
class _Candidate:
    thread: CodexThread
    # (whole seconds as an aware datetime, nanoseconds), so tuples order as instants.
    instant: tuple[datetime, int]


def _instant(updated_at: str) -> tuple[datetime, int] | None:
    """A sort key that orders updated_at values as instants; None when it is not a zoned time."""
    match = _UPDATED_AT_RE.fullmatch(updated_at)
    if match is None:
        return None
    stamp, fraction, zone = match.groups()
    try:
        whole = datetime.fromisoformat(stamp + zone)
    except ValueError:
        return None
    return whole, int((fraction or "").ljust(9, "0"))


def _candidate(line: str) -> _Candidate | None:
    try:
        raw = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(raw, dict):
        return None
    name = raw.get("thread_name")
    thread_id, updated_at = raw.get("id"), raw.get("updated_at")
    if not (
        isinstance(name, str)
        and name
        and isinstance(thread_id, str)
        and thread_id
        and isinstance(updated_at, str)
    ):
        return None
    instant = _instant(updated_at)
    if instant is None:
        return None
    return _Candidate(CodexThread(id=thread_id, name=name, updated_at=updated_at), instant)


def resolve_thread(codex_home: Path, name: str) -> CodexThread:
    """Resolve an exact UUID or the newest thread carrying the requested name."""
    found = lookup_thread(codex_home, name)
    if found.count > 1:
        log.warning("%d Codex threads named %s; using %s", found.count, name, found.thread.id)
    return found.thread


def lookup_thread(codex_home: Path, name: str) -> ThreadLookup:
    """Resolve a thread and report duplicate names so callers can require a unique route."""
    if not isinstance(name, str) or not name:
        raise ValueError(f"name must be a non-empty string, got {name!r}")
    index = codex_home / SESSION_INDEX
    try:
        text = index.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        log.info("no Codex session index at %s", index)
        raise CodexThreadMissing(codex_home, name) from None
    latest: dict[str, tuple[int, _Candidate]] = {}
    for position, line in enumerate(text.splitlines()):
        candidate = _candidate(line)
        if candidate is None:
            continue
        previous = latest.get(candidate.thread.id)
        if previous is None or candidate.instant >= previous[1].instant:
            latest[candidate.thread.id] = (position, candidate)
    if thread_id := configured_thread_id(name):
        if thread_id not in latest:
            raise CodexThreadMissing(codex_home, name)
        return ThreadLookup(latest[thread_id][1].thread, 1)
    # Codex appends renames. An obsolete name must not resolve to a different session.
    matches = [entry for entry in latest.values() if entry[1].thread.name == name]
    if not matches:
        raise CodexThreadMissing(codex_home, name)
    # Codex appends to the index, so of equal instants the later line is the later write.
    _, newest = max(matches, key=lambda pair: (pair[1].instant, pair[0]))
    return ThreadLookup(newest.thread, len(matches))


def find_rollout(codex_home: Path, thread_id: str) -> Path | None:
    """The newest sessions/<yyyy>/<mm>/<dd>/rollout-<stamp>-<thread_id>.jsonl, or None."""
    if not isinstance(thread_id, str) or not thread_id or "/" in thread_id:
        raise ValueError(f"thread_id must be a non-empty string without /, got {thread_id!r}")
    # The full name is matched, so thread t-new does not pick up a rollout of x-t-new.
    name_re = re.compile(_ROLLOUT_STAMP + re.escape(thread_id) + r"\.jsonl")
    newest: tuple[float, Path] | None = None
    for path in (codex_home / "sessions").glob("*/*/*/rollout-*.jsonl"):
        if name_re.fullmatch(path.name) is None:
            continue
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            continue
        if newest is None or mtime > newest[0]:
            newest = (mtime, path)
    return None if newest is None else newest[1]


@dataclass(frozen=True)
class RolloutScan:
    found: bool
    # Where the next scan starts: past the last complete line read.
    offset: int


def scan_rollout(path: Path, nonce: str, offset: int) -> RolloutScan:
    """Whether a complete line after `offset` holds `nonce`, and the offset past the lines read.
    A partial last line waits for the next scan; a rollout shorter than `offset` is read anew."""
    if not isinstance(nonce, str) or not nonce or "\n" in nonce:
        raise ValueError(f"nonce must be a non-empty single-line string, got {nonce!r}")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError(f"offset must be a non-negative integer, got {offset!r}")
    needle = nonce.encode("utf-8")
    try:
        with path.open("rb") as handle:
            if offset > os.fstat(handle.fileno()).st_size:
                log.info("Codex rollout %s shrank below offset %d; reading it anew", path, offset)
                offset = 0
            handle.seek(offset)
            for line in handle:
                if not line.endswith(b"\n"):
                    break
                offset += len(line)
                if needle in line:
                    return RolloutScan(found=True, offset=offset)
    except FileNotFoundError:
        return RolloutScan(found=False, offset=0)
    return RolloutScan(found=False, offset=offset)
