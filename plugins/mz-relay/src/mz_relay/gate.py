"""The read-only PreToolUse gates for Claude Code and Antigravity CLI."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from mz_relay.adapters.claude_registry import claude_config_dir
from mz_relay.adapters.claude_transcript import Transcript, TranscriptWatcher
from mz_relay.errors import EnvelopeError, IdentityError, PathError
from mz_relay.hooks import HookInput, read_offset
from mz_relay.identity import IdentityQuery, resolve_identity
from mz_relay.paths import Paths
from mz_relay.presence import configured_name
from mz_relay.roster import Harness, RosterCache, ToolMode

log = logging.getLogger(__name__)

PRE_TOOL_USE = "PreToolUse"
# ToolSearch stays so a read_only agent can load the deferred mz-relay tools to reply.
READ_ONLY_TOOLS = frozenset({"Read", "Glob", "Grep", "LS", "WebSearch", "TodoWrite", "ToolSearch"})
OWN_TOOL_PREFIX = "mcp__plugin_mz-relay_mz-relay__"
AGY_FILE_READ_TOOLS = frozenset(
    {
        "read_file",
        "view_file",
        "view_file_outline",
        "view_code_item",
        "find_by_name",
        "grep_search",
        "list_dir",
    }
)
AGY_WEB_READ_TOOLS = frozenset({"search_web", "read_url_content", "view_content_chunk"})
AGY_READ_ONLY_TOOLS = (
    AGY_FILE_READ_TOOLS
    | AGY_WEB_READ_TOOLS
    | frozenset({"list_resources", "read_resource", "update_steps", "ask_question"})
)
AGY_PATH_ARG_KEYS = (
    "Path",
    "path",
    "DirectoryPath",
    "SearchPath",
    "SearchDirectory",
    "AbsolutePath",
    "file_path",
    "directory",
)
AGY_MCP_SERVERS = frozenset({"mz-relay", "relay"})
AGY_OWN_TOOL_PREFIXES = ("mcp__relay__", "mcp__mz-relay__", "mz_relay_", "relay__")
GATE_REASON = (
    "mz-relay: {tool} is blocked because a peer message is part of this turn and your roster "
    "role is read_only. The limit lifts when the turn ends or your user types."
)
AGY_GATE_REASON = "mz-relay: {tool} is blocked because your Antigravity roster role is read_only."
AGY_MANAGED_RO_REASON = (
    "mz-relay: {tool} is blocked because this managed Antigravity worker is read_only."
)
AGY_WORKSPACE_REASON = (
    "mz-relay: {tool} is blocked because the requested path is outside the worker workspace."
)


def always_allowed(tool: str) -> bool:
    """Read tools and this plugin's own MCP tools; an allowlist, so unknown tools are denied."""
    return tool in READ_ONLY_TOOLS or tool.startswith(OWN_TOOL_PREFIX)


class Gate:
    """Denies non-read tools to a read_only agent while a peer message leads the current turn."""

    def __init__(self, paths: Paths, roster: RosterCache, *, env: Mapping[str, str]) -> None:
        self._paths = paths
        self._roster = roster
        self._env = dict(env)

    def decide(self, hook: HookInput) -> dict[str, object] | None:
        """The PreToolUse deny object, or None to allow without output."""
        if hook.event != PRE_TOOL_USE:
            raise ValueError(f"the gate runs on {PRE_TOOL_USE}, got {hook.event!r}")
        tool = hook.tool_name
        if tool is None:
            raise ValueError(f"{PRE_TOOL_USE} hook input for {hook.session_id} has no tool_name")
        if always_allowed(tool):
            return None
        try:
            config_dir = claude_config_dir(self._env)
            query = IdentityQuery(
                harness=Harness.CLAUDE,
                cwd=hook.cwd,
                name=configured_name(self._env),
                config_dir=config_dir,
            )
            agent = resolve_identity(self._roster.current(), query)
        except (PathError, IdentityError) as exc:
            log.debug("gate allows %s: no agent for this session (%s)", tool, exc.code)
            return None
        if agent.tools is not ToolMode.READ_ONLY:
            return None
        if not self._peer_turn(config_dir, hook):
            return None
        log.warning(
            "denied %s to %s in a peer turn of session %s", tool, agent.name, hook.session_id
        )
        return {
            "hookSpecificOutput": {
                "hookEventName": PRE_TOOL_USE,
                "permissionDecision": "deny",
                "permissionDecisionReason": GATE_REASON.format(tool=tool),
            }
        }

    def _peer_turn(self, config_dir: Path, hook: HookInput) -> bool:
        sid = hook.session_id
        # The file the Stop hook measured; the config-dir lookup is for input without the path.
        if hook.transcript_path is not None:
            transcript: Transcript | None = Transcript(hook.transcript_path)
        else:
            transcript = TranscriptWatcher(config_dir, sid).transcript()
        if transcript is None:
            return False
        turn_end = read_offset(self._paths.turn_end_dir / sid) or 0
        if transcript.peer_turn_since(turn_end):
            return True
        marker = read_offset(self._paths.marker_dir / sid)
        if marker is None:
            return False
        # A rewake leaves no recognizable prompt line; only a human prompt after it ends the turn.
        return not transcript.human_since(marker)


@dataclass(frozen=True)
class AgyHookInput:
    conversation_id: str
    cwd: Path
    event: str
    tool_name: str
    tool_args: Mapping[str, object]


def parse_agy_hook_input(raw: str) -> AgyHookInput:
    """Parse Antigravity CLI's camelCase PreToolUse stdin payload."""
    if not isinstance(raw, str):
        raise EnvelopeError(f"hook input must be text, got {type(raw).__name__}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise EnvelopeError(f"hook input is not JSON: {exc.msg} at char {exc.pos}") from exc
    if not isinstance(data, dict):
        raise EnvelopeError(f"hook input must be a JSON object, got {type(data).__name__}")
    conversation_id = data.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id:
        raise EnvelopeError(
            f"hook input conversationId must be a non-empty string, got {conversation_id!r}"
        )
    cwd = data.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        raise EnvelopeError(f"hook input cwd must be an absolute path, got {cwd!r}")
    event = data.get("hookEventName")
    if not isinstance(event, str) or not event:
        raise EnvelopeError(f"hook input hookEventName must be a string, got {event!r}")
    tool_call = data.get("toolCall")
    if not isinstance(tool_call, dict):
        raise EnvelopeError("hook input toolCall must be an object")
    tool_name = tool_call.get("name")
    if not isinstance(tool_name, str) or not tool_name:
        raise EnvelopeError(f"hook input toolCall.name must be a string, got {tool_name!r}")
    tool_args = tool_call.get("args")
    args = tool_args if isinstance(tool_args, dict) else {}
    return AgyHookInput(
        conversation_id=conversation_id,
        cwd=Path(cwd),
        event=event,
        tool_name=tool_name,
        tool_args=args,
    )


def _is_agy_relay_tool(tool: str, args: Mapping[str, object]) -> bool:
    if tool.startswith(AGY_OWN_TOOL_PREFIXES):
        return True
    if tool == "call_mcp_tool":
        server = args.get("ServerName")
        return isinstance(server, str) and server in AGY_MCP_SERVERS
    return False


def agy_always_allowed(tool: str, args: Mapping[str, object]) -> bool:
    """Read-only Antigravity tools and Relay MCP tool calls."""
    return tool in AGY_READ_ONLY_TOOLS or _is_agy_relay_tool(tool, args)


def _args_within_workspace(args: Mapping[str, object], workspace: Path) -> bool:
    try:
        root = workspace.resolve()
    except (OSError, RuntimeError):
        return False
    for key in AGY_PATH_ARG_KEYS:
        raw = args.get(key)
        if not isinstance(raw, str) or not raw:
            continue
        try:
            candidate = Path(raw)
            resolved = (
                (root / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
            )
        except (OSError, RuntimeError, ValueError):
            return False
        if not resolved.is_relative_to(root):
            return False
    return True


def managed_agy_read_only_decision(
    hook: AgyHookInput, workspace: Path, *, web_research: bool = False
) -> dict[str, object]:
    """Fail-closed PreToolUse allowlist for managed or static-wake read-only Antigravity turns."""
    if hook.event != PRE_TOOL_USE:
        raise ValueError(f"the gate runs on {PRE_TOOL_USE}, got {hook.event!r}")
    if _is_agy_relay_tool(hook.tool_name, hook.tool_args):
        return {"decision": "allow"}
    if web_research and hook.tool_name in AGY_WEB_READ_TOOLS:
        return {"decision": "allow"}
    if hook.tool_name in AGY_FILE_READ_TOOLS:
        if not _args_within_workspace(hook.tool_args, workspace):
            log.warning(
                "denied out-of-workspace %s in read-only Antigravity conversation %s",
                hook.tool_name,
                hook.conversation_id,
            )
            return {
                "decision": "deny",
                "reason": AGY_WORKSPACE_REASON.format(tool=hook.tool_name),
            }
        return {"decision": "allow"}
    log.warning(
        "denied %s to read-only Antigravity conversation %s",
        hook.tool_name,
        hook.conversation_id,
    )
    return {
        "decision": "deny",
        "reason": AGY_MANAGED_RO_REASON.format(tool=hook.tool_name),
    }


class AgyGate:
    """Enforces read_only roster roles through Antigravity CLI's PreToolUse hook."""

    def __init__(self, roster: RosterCache, *, env: Mapping[str, str]) -> None:
        self._roster = roster
        self._env = dict(env)

    def decide(self, hook: AgyHookInput) -> dict[str, object]:
        """Return strict protojson PreToolUse output: allow or deny."""
        if hook.event != PRE_TOOL_USE:
            raise ValueError(f"the gate runs on {PRE_TOOL_USE}, got {hook.event!r}")
        if agy_always_allowed(hook.tool_name, hook.tool_args):
            return {"decision": "allow"}
        try:
            query = IdentityQuery(
                harness=Harness.AGY,
                cwd=hook.cwd,
                name=configured_name(self._env),
            )
            agent = resolve_identity(self._roster.current(), query)
        except (PathError, IdentityError) as exc:
            log.debug(
                "agy gate allows %s: no agent for this session (%s)", hook.tool_name, exc.code
            )
            return {"decision": "allow"}
        if agent.tools is not ToolMode.READ_ONLY:
            return {"decision": "allow"}
        log.warning(
            "denied %s to %s in Antigravity conversation %s",
            hook.tool_name,
            agent.name,
            hook.conversation_id,
        )
        return {
            "decision": "deny",
            "reason": AGY_GATE_REASON.format(tool=hook.tool_name),
        }
