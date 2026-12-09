"""Wake an enrolled Antigravity CLI conversation through a private ACP process."""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from mz_relay import __version__
from mz_relay.errors import RelayError
from mz_relay.managed.agy_driver import (
    AcpClient,
    AcpPermissionPolicy,
    configure_acp_session,
    write_read_only_hooks,
)
from mz_relay.managed.driver import wire_items, wire_object
from mz_relay.managed.keeper_client import ProcessIdentity

log = logging.getLogger(__name__)

_APP_DATA_DIR = "antigravity-cli"
STARTUP_S = 15.0
WAIT_S = 300.0


@dataclass(frozen=True)
class AgyWakeConfig:
    executable: Path
    workspace: Path
    gemini_dir: Path
    env: Mapping[str, str]
    model: str
    session_id: str
    mcp_server: dict[str, object]
    read_only: bool
    auth_method: str | None
    prompt: str


def _parse_workspace_paths(raw: str) -> list[Path]:
    text = raw.strip()
    if not text:
        return []
    items: list[str] = []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            items = [entry for entry in parsed if isinstance(entry, str) and entry.strip()]
    if not items:
        for line in text.splitlines():
            for part in line.split(","):
                stripped = part.strip()
                if stripped:
                    items.append(stripped)
    paths: list[Path] = []
    for entry in items:
        if entry.startswith("file://"):
            parsed_uri = urlparse(entry)
            candidate = unquote(parsed_uri.path)
        else:
            candidate = entry
        if candidate.startswith("/"):
            try:
                paths.append(Path(candidate).resolve())
            except (OSError, RuntimeError):
                continue
    return paths


def verify_conversation(gemini_dir: Path, workspace: Path, session_id: str) -> None:
    """Confirm the saved Antigravity conversation exists and belongs to the roster workspace."""
    db_path = gemini_dir / _APP_DATA_DIR / "conversation_summaries.db"
    try:
        resolved_workspace = workspace.resolve()
        if not db_path.is_file() or not db_path.resolve().is_relative_to(gemini_dir.resolve()):
            raise RelayError(
                "wake_session_unverified",
                "Antigravity conversation index is unavailable in the authorized account",
            )
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            row = db.execute(
                "SELECT workspace_uris FROM conversation_summaries WHERE conversation_id = ?",
                (session_id,),
            ).fetchone()
    except RelayError:
        raise
    except (OSError, sqlite3.Error, ValueError):
        row = None
    if (
        row is not None
        and isinstance(row[0], str)
        and resolved_workspace in _parse_workspace_paths(row[0])
    ):
        return
    raise RelayError(
        "wake_session_unverified",
        "Antigravity conversation was not verified in the authorized account and workspace",
    )


def _run_wake_turn(
    client: AcpClient, config: AgyWakeConfig, isolated_dir: Path | None = None
) -> None:
    try:
        startup_deadline = time.monotonic() + STARTUP_S
        init = client.call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "mz-relay-wake", "version": __version__},
            },
            startup_deadline,
        )
        caps = wire_object(init.get("agentCapabilities", {}))
        sess_caps = caps.get("sessionCapabilities")
        if isinstance(sess_caps, dict):
            client.can_resume = "resume" in sess_caps
            client.can_close = "close" in sess_caps
        if config.auth_method is not None:
            client.call("authenticate", {"methodId": config.auth_method}, startup_deadline)
        resumed = client.call(
            "session/resume",
            {
                "sessionId": config.session_id,
                "cwd": str(config.workspace),
                "mcpServers": [config.mcp_server],
            },
            startup_deadline,
        )
        client.session_id = config.session_id
        raw_opts = resumed.get("configOptions")
        config_options: list[object] = wire_items(raw_opts) if isinstance(raw_opts, list) else []
        configure_acp_session(
            client,
            config.session_id,
            config_options,
            config.model,
            startup_deadline,
            models=resumed.get("models"),
        )
        turn_deadline = time.monotonic() + WAIT_S
        turn = client.start_prompt(config.session_id, config.prompt, turn_deadline)
        client.wait_prompt(turn, turn_deadline)
    except Exception:
        log.warning("Antigravity static wake turn failed for session %s", config.session_id)
    finally:
        client.close()
        if isolated_dir is not None:
            shutil.rmtree(isolated_dir, ignore_errors=True)


def launch_agy_wake(config: AgyWakeConfig) -> ProcessIdentity:
    """Spawn `agy acp` for one enrolled static conversation and run the wake prompt."""
    isolated_dir: Path | None = None
    gemini_dir = config.gemini_dir
    if config.read_only:
        isolated_dir = Path(tempfile.mkdtemp(prefix="mz-relay-agy-wake-"))
        try:
            isolated_dir.chmod(0o700)
            source_app_data = config.gemini_dir / _APP_DATA_DIR
            if source_app_data.exists():
                (isolated_dir / _APP_DATA_DIR).symlink_to(source_app_data)
            write_read_only_hooks(isolated_dir, config.workspace)
            gemini_dir = isolated_dir
        except Exception:
            shutil.rmtree(isolated_dir, ignore_errors=True)
            raise
    command = [
        str(config.executable),
        "acp",
        "--stdio",
        "--disable-telemetry",
        "--gemini-dir",
        str(gemini_dir),
        "--app-data-dir",
        _APP_DATA_DIR,
        "--sandbox",
    ]
    try:
        child = subprocess.Popen(
            command,
            cwd=config.workspace,
            env=dict(config.env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        identity = ProcessIdentity.capture(child.pid)
        if identity is None:
            child.terminate()
            child.wait(timeout=1)
            raise RuntimeError("could not capture the launched Antigravity wake process identity")
    except Exception:
        if isolated_dir is not None:
            shutil.rmtree(isolated_dir, ignore_errors=True)
        raise
    policy = AcpPermissionPolicy(config.workspace, read_only=config.read_only)
    client = AcpClient(child, policy)
    threading.Thread(
        target=_run_wake_turn,
        args=(client, config, isolated_dir),
        name=f"agy-wake-{config.session_id[:8]}",
        daemon=True,
    ).start()
    return identity
