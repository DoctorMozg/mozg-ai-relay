"""Read usage metadata from a roster-bound native session without retaining its text."""

from __future__ import annotations

import json
import logging
import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from mz_relay.adapters.claude_registry import ClaudeRegistry
from mz_relay.adapters.claude_transcript import TranscriptWatcher
from mz_relay.adapters.codex_threads import CodexThreadMissing, find_rollout, lookup_thread
from mz_relay.dashboard_history import UsageObservation
from mz_relay.managed.driver import safe_identifier, usage_count
from mz_relay.managed.usage_view import UsageCard
from mz_relay.roster import AgentSpec, Harness
from mz_relay.store import Store

log = logging.getLogger(__name__)
_CODEX_TAIL = 4 * 1024 * 1024
_CLAUDE_LIMIT = 32 * 1024 * 1024
_META_LIMIT = 128 * 1024


@dataclass(frozen=True)
class StaticUsage:
    model: str | None = None
    context: int | None = None
    capacity: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None


def _uuid(value: object) -> str | None:
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        return value if str(UUID(value)) == value else None
    except ValueError:
        return None


def _object(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _decode(line: bytes) -> dict[str, object]:
    if not line.endswith(b"\n"):
        return {}
    try:
        return _object(json.loads(line))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {}


def _rows(data: bytes) -> Iterator[dict[str, object]]:
    for line in data.splitlines(keepends=True):
        row = _decode(line)
        if row:
            yield row


def _model(value: object) -> str | None:
    return value if isinstance(value, str) and safe_identifier(value, 128) else None


def _codex_usage(rows: Iterator[dict[str, object]]) -> StaticUsage | None:
    sample = StaticUsage()
    for row in rows:
        payload = _object(row.get("payload"))
        if row.get("type") == "turn_context":
            model = _model(payload.get("model"))
            if model != sample.model:
                sample = replace(sample, model=model, context=None, capacity=None)
        if row.get("type") == "compacted":
            sample = replace(sample, context=None)
        if row.get("type") != "event_msg" or payload.get("type") != "token_count":
            continue
        info = _object(payload.get("info"))
        if not info:
            continue
        total = _object(info.get("total_token_usage"))
        recent = _object(info.get("last_token_usage"))
        sample = replace(
            sample,
            context=usage_count(recent.get("total_tokens")),
            capacity=usage_count(info.get("model_context_window")),
            input_tokens=usage_count(total.get("input_tokens")),
            output_tokens=usage_count(total.get("output_tokens")),
        )
    return sample if sample != StaticUsage() else None


def _complete_sum(counts: Iterator[int | None]) -> int | None:
    # Missing fields cannot be counted as zero, either for a response or for a session.
    result = 0
    for count in counts:
        if count is None:
            return None
        result += count
    return usage_count(result)


def _keep_count(previous: int | None, candidate: int | None) -> int | None:
    if previous is None or candidate is None:
        return previous if candidate is None else candidate
    return max(previous, candidate)


def _claude_usage(rows: Iterator[dict[str, object]], session_id: str) -> StaticUsage | None:
    responses: dict[str, StaticUsage] = {}
    latest: str | None = None
    for row in rows:
        if row.get("type") != "assistant" or row.get("sessionId") != session_id:
            continue
        message = _object(row.get("message"))
        model, message_id = _model(message.get("model")), message.get("id")
        if model is None or not isinstance(message_id, str) or not safe_identifier(message_id, 128):
            continue
        usage = _object(message.get("usage"))
        if not usage:
            continue
        # Cache fields are optional in the provider usage format.
        context = _complete_sum(
            iter(
                usage_count(usage.get(key, default))
                for key, default in (
                    ("input_tokens", None),
                    ("cache_creation_input_tokens", 0),
                    ("cache_read_input_tokens", 0),
                )
            )
        )
        previous = responses.get(message_id, StaticUsage())
        output = _keep_count(previous.output_tokens, usage_count(usage.get("output_tokens")))
        context = _keep_count(previous.context, context)
        if message_id not in responses:
            latest = message_id
        responses[message_id] = StaticUsage(model, context, None, context, output)
    if latest is None:
        return None
    return replace(
        responses[latest],
        input_tokens=_complete_sum(item.input_tokens for item in responses.values()),
        output_tokens=_complete_sum(item.output_tokens for item in responses.values()),
    )


@lru_cache(maxsize=128)
def _sample(
    path: Path, harness: Harness, session_id: str, fingerprint: tuple[int, int, int, int]
) -> StaticUsage | None:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid():
            return None
        device, inode, size, changed = fingerprint
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
            device,
            inode,
            size,
            changed,
        ):
            return None
        if harness is Harness.CLAUDE:
            if size > _CLAUDE_LIMIT:
                return None  # A partial transcript cannot provide lifetime totals.
            return _claude_usage(_rows(stream.read(size)), session_id)
        first = _decode(stream.readline(_META_LIMIT))
        if (
            first.get("type") != "session_meta"
            or _object(first.get("payload")).get("id") != session_id
        ):
            return None
        start = max(stream.tell(), size - _CODEX_TAIL)
        stream.seek(start)
        data = stream.read(size - start)
        if start == size - _CODEX_TAIL:
            data = data.partition(b"\n")[2]
        return _codex_usage(_rows(data))


def read_usage(path: Path, harness: Harness, session_id: str) -> StaticUsage | None:
    if _uuid(session_id) is None or harness not in {Harness.CODEX, Harness.CLAUDE}:
        return None
    try:
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            return None
        return _sample(
            path,
            harness,
            session_id,
            (
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
            ),
        )
    except OSError as exc:
        log.debug("static usage source could not be read: %s", exc.strerror)
        return None


def bound_source(spec: AgentSpec, store: Store) -> tuple[str, Path] | None:
    """Resolve the same configured identity Relay uses for native delivery."""
    try:
        if spec.harness is Harness.CODEX and spec.codex_home and spec.codex_thread:
            route = store.codex_cutover_for(spec.name)
            if route is not None:
                if route.destination != spec.name:
                    return None
                session_id = _uuid(route.native_id)
            else:
                match = lookup_thread(spec.codex_home, spec.codex_thread)
                session_id = _uuid(match.thread.id) if match.count == 1 else None
                if session_id and store.codex_thread_owner(session_id) not in (None, spec.name):
                    return None
            if session_id is None:
                return None
            root = spec.codex_home / "sessions"
            path = find_rollout(spec.codex_home, session_id)
        elif spec.harness is Harness.CLAUDE and spec.claude_config_dir:
            registration = store.latest_delivery_registration(spec.name)
            binding = None if registration is None else registration.binding
            pid = None if binding is None else binding.get("pid")
            if type(pid) is not int or pid <= 0 or binding is None:
                return None
            entry = ClaudeRegistry(spec.claude_config_dir).read(pid)
            if entry is None or str(entry.messaging_socket) != binding.get("messaging_socket"):
                return None
            session_id = _uuid(entry.session_id)
            if session_id is None or binding.get("session_id") not in (None, session_id):
                return None
            root = spec.claude_config_dir / "projects"
            path = TranscriptWatcher(spec.claude_config_dir, session_id).path()
        else:
            return None
        if path is None or not path.resolve().is_relative_to(root.resolve()):
            return None
        return session_id, path
    except (CodexThreadMissing, OSError, ValueError):
        log.debug("no readable static usage source for %s", spec.name)
        return None


def static_usage_card(spec: AgentSpec, store: Store, *, now: float | None = None) -> UsageCard:
    source = bound_source(spec, store)
    session, sample = None, None
    if source is not None:
        session, path = source
        sample = read_usage(path, spec.harness, session)
    observed = (
        (session, sample.input_tokens, sample.output_tokens)
        if session is not None and sample is not None
        else None
    )
    history = (
        UsageObservation(
            spec.name,
            f"{spec.harness.value}:{session}",
            now,
            sample.model,
            sample.input_tokens,
            sample.output_tokens,
            sample.context,
            sample.capacity,
        )
        if session is not None and sample is not None and now is not None
        else None
    )
    input_tokens, output_tokens = store.static_usage_totals(
        spec.name, spec.harness, observed, history=history
    )
    recent = sample or StaticUsage()
    return UsageCard(
        attempt_id=None,
        native_session_id=session,
        model=recent.model,
        context_tokens=None if recent.context is None else str(recent.context),
        context_capacity=None if recent.capacity is None else str(recent.capacity),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        # A transcript contains completed observations, not a live view of the harness's window.
        context_current=False,
    )
