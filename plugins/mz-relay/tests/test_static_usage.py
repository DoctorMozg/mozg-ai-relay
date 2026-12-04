"""Telemetry recorded by static harnesses stays bound to their native sessions."""

import json
from pathlib import Path
from uuid import uuid4

from mz_relay.roster import Harness
from mz_relay.static_usage import read_usage
from mz_relay.store import Store


def write(path: Path, *rows: dict[str, object]) -> None:
    path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))


def test_codex_uses_absolute_totals_and_last_context(tmp_path: Path) -> None:
    session = str(uuid4())
    path = tmp_path / "thread.jsonl"
    event: dict[str, object] = {
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "total_token_usage": {"input_tokens": 120, "output_tokens": 30},
                "last_token_usage": {"total_tokens": 90},
                "model_context_window": 200_000,
            },
        },
    }
    write(
        path,
        {"type": "session_meta", "payload": {"id": session}},
        {"type": "turn_context", "payload": {"model": "fixture-model"}},
        event,
        event,
    )
    with path.open("ab") as stream:
        stream.write(b'{"type":"turn_context"')
    sample = read_usage(path, Harness.CODEX, session)
    assert sample is not None
    assert (sample.model, sample.context, sample.capacity) == ("fixture-model", 90, 200_000)
    assert (sample.input_tokens, sample.output_tokens) == (120, 30)
    assert read_usage(path, Harness.CODEX, str(uuid4())) is None


def test_claude_deduplicates_assistant_records_with_cache_usage(tmp_path: Path) -> None:
    session = str(uuid4())
    path = tmp_path / "transcript.jsonl"

    def assistant(session_id: str, message_id: str, generated: int) -> dict[str, object]:
        return {
            "type": "assistant",
            "sessionId": session_id,
            "message": {
                "id": message_id,
                "model": "claude-fixture",
                "content": "must not be included in telemetry",
                "usage": {
                    "input_tokens": 11,
                    "cache_creation_input_tokens": 2,
                    "cache_read_input_tokens": 7,
                    "output_tokens": generated,
                },
            },
        }

    write(
        path,
        assistant(session, "a", 2),
        assistant(session, "a", 6),
        assistant(str(uuid4()), "foreign", 100),
        assistant(session, "b", 4),
    )
    sample = read_usage(path, Harness.CLAUDE, session)
    assert sample is not None
    assert (sample.model, sample.context, sample.capacity) == ("claude-fixture", 20, None)
    assert (sample.input_tokens, sample.output_tokens) == (40, 10)


def test_static_sessions_accumulate_once_and_survive_daemon_restart(tmp_path: Path) -> None:
    path = tmp_path / "relay.db"
    first, second = str(uuid4()), str(uuid4())
    store = Store(path)
    try:
        assert store.static_usage_totals("builder", Harness.CODEX, (first, 100, 7)) == ("100", "7")
        assert store.static_usage_totals("builder", Harness.CODEX, (first, 90, 4)) == ("100", "7")
        assert store.static_usage_totals("builder", Harness.CODEX, (second, 20, 3)) == ("120", "10")
        assert store.static_usage_totals("other", Harness.CODEX, (first, 100, 7)) == (None, None)
    finally:
        store.close()
    reopened = Store(path)
    try:
        assert reopened.static_usage_totals("builder", Harness.CODEX, None) == ("120", "10")
    finally:
        reopened.close()
