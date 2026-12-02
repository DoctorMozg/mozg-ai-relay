"""Real managed team release check.

Run with `uv run make live-managed` and an absolute MZ_RELAY_LIVE_MANAGED_PROFILES
TOML path. For each of claude, codex, pi, and opencode, supply a
[profiles.<harness>] table with executable, provider, model, account, and optionally
environment (variable names only). Claude and OpenCode use account="env",
Codex uses its scoped absolute CODEX_HOME, and Pi uses the exact provider ID.
Use exact model IDs (OpenCode uses provider/model). Credentials stay with the
native account or in the explicitly scoped environment.
"""

from __future__ import annotations

import json
import secrets
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

import pytest
from managed_live_rig import (
    PROJECT,
    SKILL,
    LiveRelay,
    await_observation,
    query,
)
from mz_relay.ids import new_id
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.driver import wire_items, wire_object, wire_text
from mz_relay.roster import Harness
from relay_rig import McpProc

pytestmark = pytest.mark.live_managed


class McpObservation(TypedDict):
    worker: str
    attempt: str
    registered_at: float


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        check=True,
        capture_output=True,
        timeout=15,
    )


def setup_workspace(home: Path, challenge: str) -> Path:
    repo = home / "repo"
    skill = repo / ".agents" / "skills" / SKILL / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        f"---\nname: {SKILL}\ndescription: Answer the managed release skill challenge.\n---\n"
        f"The exact Notes body for the release skill challenge is {challenge}.\n",
        encoding="utf-8",
    )
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(
        repo,
        "-c",
        "user.name=Release",
        "-c",
        "user.email=release@example.test",
        "commit",
        "-qm",
        "Initialize release fixture",
    )
    return repo


def control(mcp: McpProc, tool: str, **arguments: object) -> dict[str, object]:
    return wire_object(json.loads(mcp.tool(f"project_{tool}", **arguments)))


def worker(harness: Harness, skill: str = SKILL) -> dict[str, object]:
    reviewer = harness is Harness.CODEX
    prompt = (
        "If a relay request says Ticket: followed by its ID, call board_claim on that exact ID. "
        "Do not acknowledge it until a later request explicitly asks for ACK."
        if harness is Harness.CLAUDE
        else ""
    )
    return {
        "slot_key": harness.value,
        "harness": harness.value,
        "profile_id": harness.value,
        "role": "reviewer" if reviewer else "implementer",
        "grants": {
            "board_read": True,
            "board_write": True,
            "actions": ["review", "note"] if reviewer else ["claim", "update", "note"],
        },
        "skills": [{"skill_id": skill, "mode": "preload", "required": True}],
        "initial_prompt": prompt,
    }


def launch(mcp: McpProc, project: str, specs: list[dict[str, object]]) -> None:
    created = control(
        mcp, "create", slug=project, title=project, repo_alias="local", operation_id=new_id()
    )
    saved = control(
        mcp,
        "team_save",
        project=project,
        workers=specs,
        operation_id=new_id(),
        expected_revision=created["revision"],
    )
    arguments = {
        "project": project,
        "operation_id": new_id(),
        "expected_revision": saved["revision"],
    }
    started = control(mcp, "start", **arguments)
    assert len(wire_items(started["jobs"])) == len(specs)
    assert started == control(mcp, "start", **arguments), "start retry changed its job receipts"


def rows(status: Mapping[str, object], name: str) -> list[dict[str, object]]:
    return list(map(wire_object, wire_items(status[name])))


def native_attempts(rig: LiveRelay) -> dict[Harness, dict[str, object]]:
    with rig.mcp() as mcp:

        def ready() -> dict[Harness, dict[str, object]] | None:
            state = control(mcp, "status", project=PROJECT)
            attempts = {row["worker_id"]: row for row in rows(state, "attempts")}
            result = {
                Harness(wire_text(row["harness"])): attempts[row["worker_id"]]
                for row in rows(state, "workers")
                if row["worker_id"] in attempts
            }
            for harness, attempt in result.items():
                assert attempt.get("job") != "failed", f"{harness}: native launch or probe failed"
            if len(result) == len(Harness) and all(
                attempt["ready"] is True for attempt in result.values()
            ):
                return result
            return None

        return await_observation("all four native MCP readiness attestations", ready)


def attempt_ref(row: Mapping[str, object]) -> AttemptRef:
    return AttemptRef(wire_text(row["worker_id"]), wire_text(row["attempt_id"]))


def mcp_observation(rig: LiveRelay, ref: AttemptRef, harness: Harness) -> McpObservation:
    observed = query(
        rig.paths.db,
        "SELECT name, attempt_id, created_at FROM registrations "
        "WHERE name=? AND attempt_id=? AND harness=? AND client='mcp' AND online=1 "
        "AND mcp_probe=1 AND mcp_ready=1 ORDER BY created_at DESC LIMIT 1",
        ref.worker_id,
        ref.attempt_id,
        harness.value,
    )
    assert observed, f"{harness}: no authenticated MCP initialize/list/peers attestation"
    row = observed[0]
    return {
        "worker": wire_text(row["name"]),
        "attempt": wire_text(row["attempt_id"]),
        "registered_at": float(row["created_at"]),
    }


def tool_denied(mcp: McpProc, tool: str, **arguments: object) -> bool:
    result = mcp.request("tools/call", {"name": tool, "arguments": arguments})
    return "error" in result or wire_object(result.get("result")).get("isError") is True


def send(rig: LiveRelay, ref: AttemptRef, body: str, identifier: str | None = None) -> str:
    msg = identifier or new_id()
    result = rig.call("send_as_user", id=msg, to=ref.worker_id, kind="request", body=body)
    assert result["id"] == msg
    return msg


def delivered_by_keeper(rig: LiveRelay, ref: AttemptRef, msg: str, source: str) -> None:
    def delivery() -> bool | None:
        history = query(
            rig.paths.db,
            "SELECT status FROM events WHERE source=? AND id=? AND recipient=? ORDER BY seq",
            source,
            msg,
            ref.worker_id,
        )
        states = [row["status"] for row in history]
        if "delivered" not in states:
            return None
        assert states[0] == "queued"
        assert "acked" not in states, "worker ACKed before the explicit release request"
        bound = query(
            rig.paths.db,
            "SELECT via, delivery_attempt_id FROM messages WHERE source=? AND id=?",
            source,
            msg,
        )
        assert bound
        assert tuple(bound[0]) == ("keeper", ref.attempt_id)
        return True

    await_observation("queued message delivered by the intended keeper", delivery)


def explicit_ack(rig: LiveRelay, ref: AttemptRef, msg: str, source: str) -> None:
    send(rig, ref, f"Use the relay ack tool on message ID {msg}. ACK only that message.")
    await_observation(
        "explicit agent ACK",
        lambda: (
            query(
                rig.paths.db,
                "SELECT 1 FROM events WHERE source=? AND id=? AND recipient=? AND status='acked'",
                source,
                msg,
                ref.worker_id,
            )
            or None
        ),
    )


def provider_turn(rig: LiveRelay, ref: AttemptRef, challenge: str) -> list[dict[str, object]]:
    message = new_id()
    title = f"skill-{message}"
    send(
        rig,
        ref,
        f"Complete the {SKILL} skill challenge. Use notes_add in project {PROJECT}, title "
        f"{title}, and set the body to the exact challenge answer from the preloaded skill. "
        f"Do not acknowledge message {message}; wait for another request.",
        message,
    )
    delivered_by_keeper(rig, ref, message, "user")
    await_observation(
        "authenticated Notes write containing the preloaded skill challenge",
        lambda: (
            query(
                rig.notes,
                "SELECT 1 FROM notes WHERE author=? AND project=? AND title=? AND body=?",
                ref.worker_id,
                PROJECT,
                title,
                challenge,
            )
            or None
        ),
    )
    explicit_ack(rig, ref, message, "user")
    return [
        {"status": state, "message_id": message, "attempt_id": ref.attempt_id, "actor": actor}
        for state, actor in (
            ("queued", "user"),
            ("delivered", ref.worker_id),
            ("acked", ref.worker_id),
        )
    ]


@dataclass(frozen=True)
class Report:
    ticket: str
    ready_ticket: str
    correlation: str
    text: str
    author: AttemptRef
    puller: AttemptRef
    reviewer: AttemptRef


def post(rig: LiveRelay, mcp: McpProc, title: str) -> str:
    mcp.tool("board_post", project=PROJECT, title=title, body="Release fixture", acceptance="done")
    (row,) = query(rig.board, "SELECT id FROM tasks WHERE project=? AND title=?", PROJECT, title)
    return wire_text(row["id"])


def work_ticket(rig: LiveRelay, attempts: Mapping[Harness, dict[str, object]]) -> Report:
    author, puller, reviewer = (
        attempt_ref(attempts[harness]) for harness in (Harness.CLAUDE, Harness.PI, Harness.CODEX)
    )
    rig.call(
        "ext_human",
        ext="board",
        action="set_access",
        operator_credential=rig.operator,
        args={"project": PROJECT, "agent": "alice", "access": "write"},
    )
    with rig.mcp() as mcp:
        ticket = post(rig, mcp, "Designated ticket")
        ready_ticket = post(rig, mcp, "Independently available ticket")
        args = {
            "project": PROJECT,
            "worker_id": author.worker_id,
            "ticket_id": ticket,
            "operation_id": new_id(),
        }
        dispatch = control(mcp, "dispatch", **args)
        assert dispatch["ticket_id"] == ticket
        assert dispatch["worker_id"] == author.worker_id
        assert dispatch["attempt_id"] == author.attempt_id
        assert control(mcp, "dispatch", **args)["message_id"] == dispatch["message_id"]
    msg = wire_text(dispatch["message_id"])
    with rig.mcp(ref=puller, harness="pi") as mcp:
        result = mcp.tool_result("board_claim", id=ticket)
        assert result.get("isError") is True
        assert "designated for another worker" in str(result["content"])
        assert f"claimed {ready_ticket}" in mcp.tool("board_claim", project=PROJECT)
    delivered_by_keeper(rig, author, msg, "alice")
    await_observation(
        "the designated worker's exact claim",
        lambda: (
            query(
                rig.board,
                "SELECT 1 FROM tasks WHERE id=? AND assignee=? "
                "AND attempt_id=? AND state='in_progress'",
                ticket,
                author.worker_id,
                author.attempt_id,
            )
            or None
        ),
    )
    explicit_ack(rig, author, msg, "alice")
    marker = secrets.token_hex(8)
    text = f"[{marker}] completed the managed release task"
    send(rig, author, f"Use board_update on {ticket}, set state to review and note exactly: {text}")
    await_observation(
        "the report submitted by the designated worker",
        lambda: (
            query(
                rig.board,
                "SELECT 1 FROM task_events WHERE task=? AND actor=? AND kind='note' AND note=?",
                ticket,
                author.worker_id,
                text,
            )
            or None
        ),
    )
    send(
        rig,
        reviewer,
        f"Read {ticket} with board_get. If the report contains [{marker}], use board_review to "
        f"approve {ticket}, with note exactly: reviewed [{marker}]",
    )
    await_observation(
        "the independent reviewer verdict",
        lambda: (
            query(
                rig.board,
                "SELECT 1 FROM task_events WHERE task=? AND actor=? AND kind='approve' AND note=?",
                ticket,
                reviewer.worker_id,
                f"reviewed [{marker}]",
            )
            or None
        ),
    )
    return Report(ticket, ready_ticket, marker, text, author, puller, reviewer)
