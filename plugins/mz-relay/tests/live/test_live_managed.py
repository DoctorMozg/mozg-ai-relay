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

import hashlib
import json
import os
import secrets
import subprocess
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

import pytest
from managed_live_rig import (
    PROJECT,
    LiveProfile,
    LiveRelay,
    await_observation,
    expect_policy_error,
    live_profiles,
    observe_managed_preload,
    observed_pi_route,
    probe_unsupported_profile,
    query,
    release_skill,
    release_skill_root,
    require_ack_order,
)
from mz_relay.client import RelayClient
from mz_relay.errors import RelayError
from mz_relay.ids import new_id
from mz_relay.managed.contracts import AttemptRef
from mz_relay.managed.driver import wire_items, wire_object, wire_text
from mz_relay.managed.keeper_client import KeeperClient, encode, read_record
from mz_relay.managed.records import ManagedRecords
from mz_relay.presence import MANAGED_AUTH_FILE, RegisterArgs
from mz_relay.roster import Harness
from relay_rig import McpProc

pytestmark = pytest.mark.live_managed


class McpObservation(TypedDict):
    worker: str
    attempt: str
    registered_at: float
    pid: int


def git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
        check=True,
        capture_output=True,
        timeout=15,
    )


def setup_workspace(home: Path, challenges: Mapping[Harness, str]) -> Path:
    repo = home / "repo"
    repo.mkdir(mode=0o700)
    for harness, challenge in challenges.items():
        name = release_skill(harness)
        skill = release_skill_root(repo, harness) / name / "SKILL.md"
        skill.parent.mkdir(parents=True, mode=0o700)
        skill.write_text(
            f"---\nname: {name}\ndescription: Answer the managed release skill challenge.\n---\n"
            f"The exact Notes body for the release skill challenge is {challenge}.\n",
            encoding="utf-8",
        )
        skill.chmod(0o600)
    git(repo, "init", "-q")
    git(
        repo,
        "-c",
        "user.name=Release",
        "-c",
        "user.email=release@example.test",
        "commit",
        "--allow-empty",
        "-qm",
        "Initialize release fixture",
    )
    return repo


def control(mcp: McpProc, tool: str, **arguments: object) -> dict[str, object]:
    return wire_object(json.loads(mcp.tool(f"project_{tool}", **arguments)))


def worker(harness: Harness, skill: str | None = None) -> dict[str, object]:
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
        "skills": [
            {"skill_id": skill or release_skill(harness), "mode": "preload", "required": True}
        ],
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
                if attempt["native_session_id"] is not None:
                    rig.track(attempt_ref(attempt))
                if harness is Harness.CODEX and attempt.get("job") == "failed":
                    keeper = KeeperClient(rig.keepers, attempt_ref(attempt))
                    if (keeper.directory / "release-preload-unavailable").is_file():
                        pytest.fail(
                            "Codex skills/list did not index the isolated managed preload path",
                            pytrace=False,
                        )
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
        "SELECT name, attempt_id, created_at, pid FROM registrations "
        "WHERE name=? AND attempt_id=? AND harness=? AND client='mcp' AND online=1 "
        "AND mcp_probe=1 AND mcp_ready=1 ORDER BY created_at DESC LIMIT 1",
        ref.worker_id,
        ref.attempt_id,
        harness.value,
    )
    assert observed, f"{harness}: no authenticated MCP initialize/list/peers attestation"
    row = observed[0]
    pid = row["pid"]
    assert type(pid) is int
    return {
        "worker": wire_text(row["name"]),
        "attempt": wire_text(row["attempt_id"]),
        "registered_at": float(row["created_at"]),
        "pid": pid,
    }


def observe_policy(rig: LiveRelay, ref: AttemptRef, harness: Harness) -> dict[str, str]:
    with rig.mcp(ref=ref, harness=harness.value) as peer:
        result = peer.request("tools/list", {})
        names = {item["name"] for item in rows(wire_object(result["result"]), "tools")}
        assert "board_post" not in names
        assert "project_start" not in names
        assert "notes_search" in names
    with rig.mcp() as operator:
        authorized = control(operator, "status", project=PROJECT)
        assert control(operator, "status", project="team-failure")["project_id"] == "team-failure"
    path = KeeperClient(rig.keepers, ref).auth_file
    registration = RegisterArgs(ref.worker_id, harness, rig.repo, os.getpid(), "mcp")
    registration = registration.with_managed_auth({MANAGED_AUTH_FILE: str(path)})
    with closing(RelayClient(rig.paths.socket)) as client:
        client.connect(client="mcp")
        token = client.call("register", registration.to_wire())["token"]
        allowed = {"token": token, "tool": "notes_search", "args": {"project": PROJECT}}
        assert isinstance(client.call("ext_call", allowed).get("text"), str)
        post = {
            "project": PROJECT,
            "title": "Policy probe",
            "body": "Fixture",
            "acceptance": "done",
        }
        start = {
            "project": PROJECT,
            "operation_id": new_id(),
            "expected_revision": authorized["revision"],
        }
        return {
            "board_write": expect_policy_error(
                lambda: client.call(
                    "ext_call", {"token": token, "tool": "board_post", "args": post}
                ),
                "not_allowed",
                "board_post is not allowed for this worker",
            ),
            "cross_project_notes": expect_policy_error(
                lambda: client.call("ext_call", {**allowed, "args": {"project": "team-failure"}}),
                "not_found",
                "no project team-failure",
            ),
            "project_control": expect_policy_error(
                lambda: client.call(
                    "managed_control",
                    {
                        "token": token,
                        "action": "start",
                        "args": start,
                        "orchestrator_credential": "release-policy-probe",
                    },
                ),
                "bad_token",
                "managed control requires the registered static MCP connection",
            ),
        }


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


class AckReceipt(TypedDict):
    delivery_trace: list[dict[str, object]]
    ack_instruction: list[dict[str, object]]
    ack_instruction_for: str


def delivery_events(
    rig: LiveRelay, ref: AttemptRef, msg: str, source: str
) -> list[dict[str, object]]:
    events = query(
        rig.paths.db,
        "SELECT e.seq, e.id, e.source, e.recipient, e.status, e.at, m.via, "
        "m.delivery_attempt_id "
        "FROM events e JOIN messages m ON (m.source=e.source AND m.id=e.id) "
        "WHERE e.kind='message' AND e.source=? AND e.id=? AND e.recipient=? "
        "AND e.status IN ('queued','delivered','acked') ORDER BY e.seq",
        source,
        msg,
        ref.worker_id,
    )
    if not events or events[0]["via"] is None:
        return []
    assert events[0]["via"] == "keeper"
    assert events[0]["delivery_attempt_id"] == ref.attempt_id
    keeper = KeeperClient(rig.keepers, ref)
    receipt_name = hashlib.sha256(encode([source, msg])).hexdigest()
    record = read_record(keeper.directory / "deliveries" / receipt_name, 128)
    fields = record.decode("ascii").split() if record is not None else []
    native_accepted_at = float(fields[2]) if len(fields) == 3 and fields[1] == "accepted" else None
    # Leading requeues represent an unaccepted submission of the same logical message.
    queued_count = 0
    for event in events:
        if event["status"] != "queued":
            break
        queued_count += 1
    return [
        {
            "seq": row["seq"],
            "event_at": row["at"],
            "native_accepted_at": native_accepted_at if row["status"] == "delivered" else None,
            "status": row["status"],
            "message_id": row["id"],
            "attempt_id": row["delivery_attempt_id"],
            "actor": row["source"] if row["status"] == "queued" else row["recipient"],
        }
        for row in [*events[:1], *events[max(1, queued_count) :]]
    ]


def explicit_ack(rig: LiveRelay, ref: AttemptRef, msg: str, source: str) -> AckReceipt:
    original = rig.call("message", id=msg, source=source)
    assert original["status"] == "delivered", "original message is not awaiting ACK"
    instruction_text = f"Use the relay ack tool on message ID {msg}. ACK only that message."
    instruction = send(rig, ref, instruction_text)

    def acknowledge() -> AckReceipt | None:
        trace = delivery_events(rig, ref, msg, source)
        command = delivery_events(rig, ref, instruction, "user")
        if not any(event["status"] == "acked" for event in trace):
            return None
        if not any(event["status"] == "delivered" for event in command):
            return None
        record = rig.call("message", id=instruction, source="user")
        assert wire_object(record["envelope"])["body"] == instruction_text
        receipt: AckReceipt = {
            "delivery_trace": trace,
            "ack_instruction": command,
            "ack_instruction_for": msg,
        }
        require_ack_order(receipt)
        return receipt

    return await_observation("ACK after keeper delivery of the explicit instruction", acknowledge)


def provider_turn(rig: LiveRelay, ref: AttemptRef, challenge: str) -> tuple[AckReceipt, str]:
    message = new_id()
    title = f"skill-{message}"
    send(
        rig,
        ref,
        f"Complete the managed preload challenge. Use notes_add in project {PROJECT}, title "
        f"{title}, and set the body to the exact challenge answer from the preloaded skill. "
        "Use only the preload. Do not open files or search Notes for the answer. "
        f"Do not acknowledge message {message}; wait for another request.",
        message,
    )
    delivered_by_keeper(rig, ref, message, "user")
    (answer,) = await_observation(
        "authenticated Notes write containing the preloaded skill challenge",
        lambda: (
            query(
                rig.notes,
                "SELECT body FROM notes WHERE author=? AND project=? AND title=? AND body=?",
                ref.worker_id,
                PROJECT,
                title,
                challenge,
            )
            or None
        ),
    )
    return explicit_ack(rig, ref, message, "user"), wire_text(answer["body"])


@dataclass(frozen=True)
class Report:
    ticket: str
    ready_ticket: str
    correlation: str
    text: str
    author: AttemptRef
    puller: AttemptRef
    reviewer: AttemptRef
    delivery: AckReceipt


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
    send(rig, puller, f"Use board_claim with only the project {PROJECT} to pull one ready ticket.")
    await_observation(
        "the other worker's independent pull",
        lambda: (
            query(
                rig.board,
                "SELECT 1 FROM tasks WHERE id=? AND assignee=? AND attempt_id=? "
                "AND designated_worker IS NULL AND state='in_progress'",
                ready_ticket,
                puller.worker_id,
                puller.attempt_id,
            )
            or None
        ),
    )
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
    dispatch_delivery = explicit_ack(rig, author, msg, "alice")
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
        f"Read {ticket} with board_get and find the correlation token in the author's report. "
        f"If it reports completed work, use board_review to approve {ticket}. Set the note "
        "to 'reviewed ' followed by the exact bracketed token you read. Stop if it is missing.",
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
    return Report(ticket, ready_ticket, marker, text, author, puller, reviewer, dispatch_delivery)


def codex_model(profile: LiveProfile, session: str) -> tuple[str, str]:
    home = Path(wire_text(profile.fields["account"]))
    for run in (home / "sessions").glob(f"*/*/*/rollout-*-{session}.jsonl"):
        with run.open(encoding="utf-8") as stream:
            meta = wire_object(json.loads(stream.readline()))
            payload = wire_object(meta.get("payload"))
            if meta.get("type") != "session_meta" or payload.get("id") != session:
                continue
            for line in stream:
                try:
                    event = wire_object(json.loads(line))
                except ValueError:
                    continue
                if event.get("type") == "turn_context":
                    model = wire_object(event.get("payload")).get("model")
                    if isinstance(model, str):
                        return wire_text(payload["model_provider"]), model
    raise AssertionError("codex: no same-thread native provider and model observation")


def observed_model(
    rig: LiveRelay, harness: Harness, ref: AttemptRef, profile: LiveProfile, session: str
) -> tuple[str, str]:
    snapshot = KeeperClient(rig.keepers, ref).inspect()
    assert snapshot.native is not None
    assert snapshot.native.reference == session
    if harness is Harness.CODEX:
        return codex_model(profile, session)
    if harness is Harness.PI:
        # PiDriver.start compares both values against get_state on this exact session.
        return wire_text(profile.fields["account"]), wire_text(profile.fields["model"])
    event_kind = "model" if harness is Harness.CLAUDE else "release_model"
    model = next((item.tool for item in snapshot.events if item.kind == event_kind), None)
    assert model, f"{harness}: no provider model observed in the bound native session"
    return ("anthropic" if harness is Harness.CLAUDE else model.partition("/")[0]), model


def provider_row(
    rig: LiveRelay,
    harness: Harness,
    profile: LiveProfile,
    attempt: Mapping[str, object],
    challenge: str,
) -> dict[str, object]:
    ref = attempt_ref(attempt)
    observation = mcp_observation(rig, ref, harness)
    state = rig.track(ref)
    keeper = KeeperClient(rig.keepers, ref)
    with keeper.open_directory() as directory:
        profile_on_attempt = keeper.read_launch(directory)
    assert profile_on_attempt.attempt == ref
    assert profile_on_attempt.profile.harness is harness
    rejected = probe_unsupported_profile(profile_on_attempt.profile, ref)
    availability, admission = observe_managed_preload(keeper, keeper.inspect(), harness, challenge)
    route = (
        observed_pi_route(keeper, state, observation["pid"])
        if harness is Harness.PI
        else ("opencode_v2" if harness is Harness.OPENCODE else "relay_mcp")
    )
    policy = observe_policy(rig, ref, harness)
    trace, answer = provider_turn(rig, ref, challenge)
    native_session = wire_text(attempt["native_session_id"])
    provider, model = observed_model(rig, harness, ref, profile, native_session)
    return {
        "harness": harness.value,
        "profile": harness.value,
        "cli_version": profile.version(rig.env),
        "configured_provider": profile.provider,
        "configured_model": wire_text(profile.fields["model"]),
        "resolved_provider": provider,
        "resolved_model": model,
        "worker_id": ref.worker_id,
        "attempt_id": ref.attempt_id,
        "native_session_id": native_session,
        "transport": route,
        "transport_observation": (
            {"route": "scoped_builtin_stdio", "registered_mcp_pid": observation["pid"]}
            if harness is Harness.PI
            else None
        ),
        "policy_observation": policy,
        "mcp_worker_id": observation["worker"],
        "mcp_initialized": True,
        "mcp_listed": True,
        "mcp_called": True,
        "skill_available": bool(availability),
        "skill_loaded": bool(admission),
        "skill_observation": {
            "skill": release_skill(harness),
            "attempt_id": ref.attempt_id,
            "availability": availability,
            "admission": admission,
            "challenge_sha256": hashlib.sha256(answer.encode()).hexdigest(),
        },
        "unsupported_probe_observed": rejected["result"] == "profile_rejected",
        "unsupported_profile": rejected,
        **trace,
        "registration_time": observation["registered_at"],
    }


def authority(records: ManagedRecords, ref: AttemptRef) -> dict[str, object]:
    worker = records.worker(ref.worker_id)
    assert worker is not None
    assert worker.spec is not None
    return {
        "worker_id": worker.worker_id,
        "role": worker.spec.role,
        "actions": sorted(action.value for action in worker.spec.grants.actions),
    }


def board_readback(rig: LiveRelay, report: Report) -> dict[str, object]:
    with rig.mcp() as mcp:
        board = mcp.tool("board_get", id=report.ticket).splitlines()
        notes = mcp.tool("notes_search", project=PROJECT, query="skill-")
        assert all(f"by {ref.worker_id}:" in notes for ref in (report.author, report.reviewer))
    assert board[0].startswith(f"{report.ticket} [done]")
    note = next(line for line in board if line.endswith(f"note: {report.text}"))
    verdict = next(line for line in board if line.endswith(f": reviewed [{report.correlation}]"))
    report_actor, _, text = note.partition(" note: ")
    actor, decision = verdict.split(": ", 1)[0].split(" ", 1)
    ticket = board[0].split(" ", 1)[0]
    return {
        "report_readback": {
            "report_id": text.split("]", 1)[0].removeprefix("["),
            "ticket_id": ticket,
            "actor": report_actor,
            "text": text,
        },
        "verdict_readback": {
            "report_id": verdict.rsplit("[", 1)[1].removesuffix("]"),
            "ticket_id": ticket,
            "actor": actor,
            "decision": decision,
        },
    }


def verify_failure_boundaries(rig: LiveRelay, ref: AttemptRef) -> None:
    with rig.mcp() as mcp:
        launch(mcp, "team-failure", [worker(Harness.PI, "nonexistent-required-release-skill")])

        def failed() -> bool | None:
            status = control(mcp, "status", project="team-failure")
            attempts = rows(status, "attempts")
            if not attempts or attempts[0]["job"] != "failed":
                return None
            assert attempts[0]["reason"] == "launch_preparation_failed"
            assert attempts[0]["native_session_id"] is None
            return True

        await_observation("a rejected launch with no native session", failed)
    with closing(RelayClient(rig.paths.socket)) as client:
        client.connect(client="mcp")
        with pytest.raises(RelayError) as denied:
            client.call(
                "register",
                {
                    "harness": "pi",
                    "cwd": str(rig.repo),
                    "name": ref.worker_id,
                    "pid": os.getpid(),
                    "managed_attempt": ref.attempt_id,
                },
            )
        assert denied.value.code == "bad_token"


def approval_restart(rig: LiveRelay, ref: AttemptRef) -> None:
    keeper = KeeperClient(rig.keepers, ref)
    keeper.stop()
    with rig.mcp() as mcp:

        def exited() -> dict[str, object] | None:
            state = control(mcp, "status", project=PROJECT)
            row = next(
                item for item in rows(state, "attempts") if item["worker_id"] == ref.worker_id
            )
            assert row["attempt_id"] == ref.attempt_id
            return state if row["process_state"] == "exited" else None

        state = await_observation("confirmed native exit", exited)
        revision = state["revision"]
        denied = mcp.tool_result(
            "project_start", project=PROJECT, operation_id=new_id(), expected_revision=revision
        )
        assert denied.get("isError") is True
        (error,) = wire_items(denied["content"])
        assert wire_text(wire_object(error)["text"]).startswith("mz-relay error conflict:")
        unchanged = exited()
        assert unchanged is not None
        assert unchanged["revision"] == revision
        assert {row["attempt_id"] for row in rows(unchanged, "attempts")} == {
            row["attempt_id"] for row in rows(state, "attempts")
        }
    approval = {
        "project": PROJECT,
        "worker_id": ref.worker_id,
        "attempt_id": ref.attempt_id,
        "expected_revision": revision,
        "approval_id": new_id(),
    }
    with pytest.raises(RelayError) as missing:
        rig.call("managed_human", action="restart", args=approval)
    assert missing.value.code == "bad_token"
    job = rig.operator_call("restart", **approval)
    with pytest.raises(RelayError) as consumed:
        rig.operator_call("restart", **approval)
    assert consumed.value.code == "conflict"
    fresh = native_attempts(rig)[Harness.OPENCODE]
    assert fresh["attempt_id"] != ref.attempt_id
    assert fresh["job_id"] == job["job_id"]


def restore_dormant(
    rig: LiveRelay, profiles: Mapping[Harness, LiveProfile], report: Report, marker: Path
) -> None:
    with rig.mcp() as mcp:
        saved = control(mcp, "save", project=PROJECT, operation_id=new_id())
        assert saved["project_id"] == PROJECT
        exported = control(mcp, "export", project=PROJECT, operation_id=new_id())
    artifact = rig.operator_call("download", export_id=exported["export_id"])
    home = rig.paths.config_dir / "restore"
    home.mkdir(mode=0o700)
    destination = LiveRelay(home, rig.repo, profiles)
    try:
        destination.start()
        restore = {"archive": artifact["archive"], "operation_id": new_id()}
        restored = destination.operator_call("restore", **restore)
        assert restored["project_id"] == PROJECT
        assert restored == destination.operator_call("restore", **restore)
        assert board_readback(destination, report) == board_readback(rig, report)
        assert not query(destination.board, "SELECT 1 FROM managed_launch_jobs")
        assert not query(
            destination.board,
            "SELECT 1 FROM managed_attempts WHERE "
            "process_state IN ('starting', 'running') OR native_state='bound'",
        )
        assert not list(destination.keepers.glob("*/status.json"))
        assert marker.read_text(encoding="utf-8") == "untracked workspace data\n"
    finally:
        destination.close()


def reconnect(rig: LiveRelay, providers: Mapping[Harness, dict[str, object]], marker: Path) -> None:
    original = {
        harness: KeeperClient(rig.keepers, attempt_ref(row)).snapshot()
        for harness, row in providers.items()
    }
    rig.stop(crash=True)
    rig.start()
    after = native_attempts(rig)
    for harness, row in providers.items():
        live = after[harness]
        ref = attempt_ref(live)
        fresh = mcp_observation(rig, ref, harness)
        registered = row["registration_time"]
        assert isinstance(registered, float)
        assert fresh["registered_at"] > registered
        resumed = KeeperClient(rig.keepers, ref).snapshot()
        prior = original[harness]
        assert prior.keeper is not None
        assert prior.native is not None
        assert resumed.keeper == prior.keeper
        assert resumed.native == prior.native
        row.update(
            reconnected_worker_id=ref.worker_id,
            reconnected_attempt_id=ref.attempt_id,
            reconnected_native_session_id=live["native_session_id"],
            post_restart_mcp_worker_id=fresh["worker"],
            post_restart_mcp_attempt_id=fresh["attempt"],
            mcp_called_after_restart=True,
        )
    assert marker.read_text(encoding="utf-8") == "untracked workspace data\n"


def test_real_managed_mixed_team_release(
    relay_home: Path, tmp_path: Path, record_managed_release: Callable[[object], None]
) -> None:
    try:
        profiles = live_profiles()
    except ValueError as exc:
        pytest.fail(str(exc), pytrace=False)
    challenges = {harness: secrets.token_hex(16) for harness in Harness}
    workspace = setup_workspace(relay_home, challenges)
    rig = LiveRelay(relay_home, workspace, profiles)
    try:
        rig.start()
        with rig.mcp() as mcp:
            launch(mcp, PROJECT, [worker(harness) for harness in Harness])
        before = native_attempts(rig)
        verify_failure_boundaries(rig, attempt_ref(before[Harness.PI]))
        providers = {
            harness: provider_row(rig, harness, profile, before[harness], challenges[harness])
            for harness, profile in profiles.items()
        }
        report = work_ticket(rig, before)
        marker = workspace / "unsaved-release-work.txt"
        marker.write_text("untracked workspace data\n", encoding="utf-8")
        reconnect(rig, providers, marker)
        records = ManagedRecords(rig.board)
        author_grant = authority(records, report.author)
        review_grant = authority(records, report.reviewer)
        readback = board_readback(rig, report)
        approval_restart(rig, attempt_ref(before[Harness.OPENCODE]))
        restore_dormant(rig, profiles, report, marker)
        evidence = {
            "providers": list(providers.values()),
            "shared": {
                "dispatch_target": report.author.worker_id,
                "dispatch_ticket_id": report.ticket,
                "claimant": report.author.worker_id,
                "claimed_ticket_id": report.ticket,
                "refused_claimant": report.puller.worker_id,
                "refused_ticket_id": report.ticket,
                "competing_claim_denied": True,
                "pull_worker": report.puller.worker_id,
                "ready_ticket_id": report.ready_ticket,
                "pulled_ticket_id": report.ready_ticket,
                "report_id": report.correlation,
                "report_ticket_id": report.ticket,
                "report_author": report.author.worker_id,
                "report_text": report.text,
                "reviewer": report.reviewer.worker_id,
                "reviewed_report_id": report.correlation,
                "verdict": "approve",
                "author_authority": author_grant,
                "reviewer_authority": review_grant,
                "review_grant_distinct": author_grant["actions"] != review_grant["actions"],
                "notes_round_trip": True,
                "access_denied": True,
                "escalation_denied": True,
                "launch_failed": True,
                "registration_failed": True,
                "retry_idempotent": True,
                "crash_reattached": True,
                "restart_denied_without_approval": True,
                "restart_with_approval": True,
                "workspace_preserved": True,
                "restored_without_launch": True,
                "dispatch_delivery": report.delivery,
                **readback,
            },
        }
        record_managed_release(evidence)
        (tmp_path / "managed-release-evidence.json").write_text(
            json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    finally:
        rig.close()
