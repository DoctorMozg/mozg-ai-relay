"""Project controls over the actual MCP stdio and daemon socket."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest
from mz_relay.client import RelayClient
from mz_relay.envelope import Kind, Status
from mz_relay.errors import PolicyViolation, RelayError
from mz_relay.identity import ManagedIdentity
from mz_relay.ids import new_id
from mz_relay.managed.config import load_managed_config
from mz_relay.managed.contracts import AttemptRef, WorkerAction
from mz_relay.managed.crew_templates import load_catalog
from mz_relay.managed.driver import wire_items, wire_object, wire_text
from mz_relay.managed.records import ManagedRecords
from mz_relay.managed.workspace import WorkspaceRequest, prepare_workspace
from mz_relay.paths import Paths
from mz_relay.policy import Policy, PolicyFacts, SendRequest
from mz_relay.roster import Harness, parse_roster
from relay_rig import McpProc, pull_roster, running_daemon, wait_until

OPERATOR = "fixture-operator-proof"
ORCHESTRATOR = "fixture-orchestrator-proof"
CONTROL_ENV = "MZ_RELAY_ORCHESTRATOR_AUTH_FILE"
ATTEMPT_ENV = "MZ_RELAY_MANAGED_AUTH_FILE"
CONTROL_TOOLS = {
    "project_create",
    "project_team_save",
    "project_start",
    "project_status",
    "project_dispatch",
    "crew_template_list",
    "crew_template_get",
    "crew_template_profiles",
    "crew_template_preview",
}
TICKET = {"title": "Implement", "body": "Make it work", "acceptance": "Tests pass"}
NOTE = {"project": "team", "title": "Decision", "body": "Keep it"}


@dataclass(frozen=True)
class ManagedFiles:
    paths: Paths
    config: Path
    repo: Path

    @property
    def roster(self) -> str:
        return pull_roster(self.paths.config_dir) + '\n[extensions]\nenabled = ["board", "notes"]\n'

    def edit_config(self, before: str, after: str) -> None:
        text = self.config.read_text()
        assert before in text
        self.config.write_text(text.replace(before, after, 1))

    @contextmanager
    def mcp(
        self, env: dict[str, str], name: str = "alice", *, harness: str = "opencode", **extra: str
    ) -> Iterator[McpProc]:
        child = McpProc(
            name, {**env, **extra}, cwd=self.repo, log=self.repo / f"{name}.log", harness=harness
        )
        try:
            child.initialize()
            yield child
        finally:
            child.close()

    def orchestrator(self, env: dict[str, str]) -> dict[str, str]:
        return {**env, CONTROL_ENV: str(self.config.with_name("alice.key"))}

    @contextmanager
    def client(self, kind: str = "cli") -> Iterator[RelayClient]:
        with closing(RelayClient(self.paths.socket)) as client:
            client.connect(client=kind)
            yield client


@pytest.fixture
def managed_files(relay_paths: Paths) -> ManagedFiles:
    root = relay_paths.config_dir
    repo = root / "repository"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
        check=True,
    )
    runner = root / "runner"
    runner.touch(mode=0o700)
    for name, proof in (("alice", ORCHESTRATOR), ("operator", OPERATOR)):
        key = root / f"{name}.key"
        key.write_text(f"{proof}\n")
        key.chmod(0o600)
    config = root / "managed.toml"
    profiles = "".join(
        f"""
[profiles.{harness.value}]
harness = "{harness.value}"
executable = "{runner}"
account = "fixture"
model = "fixture-{harness.value}"
label = "personal"
zone = "personal"
tools = "{"read_only" if harness is Harness.CODEX else "full"}"
scope = "{"read_only" if harness is Harness.CODEX else "workspace"}"
"""
        for harness in Harness
    )
    config.write_text(f"""
operator_capability = "operator.key"
executable_roots = ["{root}"]
[repositories]
local = "{repo}"
[orchestrators.alice]
capability = "alice.key"
projects = ["team", "demo-*"]
profiles = {json.dumps([h.value for h in Harness])}
repositories = ["local"]
actions = ["create", "team_save", "start", "status", "dispatch"]
{profiles}
""")
    config.chmod(0o600)
    return ManagedFiles(relay_paths, config, repo)


def call(mcp: McpProc, tool: str, **args: object) -> dict[str, object]:
    result: object = json.loads(mcp.tool(tool, **args))
    assert isinstance(result, dict)
    return cast(dict[str, object], result)


def catalog(mcp: McpProc) -> set[str]:
    return {str(tool["name"]) for tool in mcp.request("tools/list", {})["result"]["tools"]}


def create(mcp: McpProc, slug: str = "team") -> dict[str, object]:
    return call(
        mcp,
        "project_create",
        slug=slug,
        title="Fixture",
        repo_alias="local",
        zone="personal",
        operation_id=f"create-{slug}",
    )


def worker_specs(profiles: tuple[Harness, ...]) -> list[dict[str, object]]:
    return [
        {
            "slot_key": harness.value,
            "harness": harness.value,
            "profile_id": harness.value,
            "role": "reviewer" if harness is Harness.CODEX else "worker",
            "grants": {
                "actions": ["review"] if harness is Harness.CODEX else ["claim", "update", "note"],
            },
        }
        for harness in profiles
    ]


def team(mcp: McpProc, *, profiles: tuple[Harness, ...] = (Harness.OPENCODE,)) -> dict[str, object]:
    return call(
        mcp,
        "project_team_save",
        project="team",
        operation_id="save-team",
        expected_revision=0,
        workers=worker_specs(profiles),
    )


def rows(response: dict[str, object], field: str) -> list[dict[str, object]]:
    return [wire_object(item) for item in wire_items(response[field])]


def start(mcp: McpProc) -> dict[str, object]:
    return call(
        mcp, "project_start", project="team", operation_id="start-team", expected_revision=1
    )


def human(client: RelayClient, action: str, **args: object) -> dict[str, object]:
    return client.call(
        "managed_human", {"action": action, "operator_credential": OPERATOR, "args": args}
    )


def test_scoped_tools_retry_and_page_over_stdio(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    with running_daemon(files.paths, roster_text=files.roster):
        with files.mcp(relay_env, name="bob") as outsider:
            assert not (catalog(outsider) & CONTROL_TOOLS)
        with files.mcp(files.orchestrator(relay_env)) as mcp:
            assert catalog(mcp) >= CONTROL_TOOLS
            made = create(mcp)
            assert made["project_id"] == "team"
            assert create(mcp) == made
            assert mcp.tool_result(
                "project_create",
                slug="team",
                title="Changed",
                repo_alias="local",
                zone="personal",
                operation_id="create-team",
            )["isError"]
            assert mcp.tool_result(
                "project_create",
                slug="outside",
                title="Outside",
                repo_alias="local",
                zone="personal",
                operation_id="outside",
            )["isError"]
            saved = team(mcp, profiles=(Harness.OPENCODE, Harness.CLAUDE))
            assert saved["revision"] == 1
            assert team(mcp, profiles=(Harness.OPENCODE, Harness.CLAUDE)) == saved
            assert mcp.tool_result(
                "project_start", project="team", expected_revision=0, operation_id="stale-start"
            )["isError"]
            page = call(mcp, "project_status", project="team", limit=1)
            assert page["revision"] == 1
            rest = call(mcp, "project_status", project="team", limit=1, after=page["next_cursor"])
            assert rest["revision"] == page["revision"]
            (first,) = rows(page, "workers")
            (last,) = rows(rest, "workers")
            assert {first["slot_key"], last["slot_key"]} == {"opencode", "claude"}
            assert str(first["worker_id"]) < str(last["worker_id"])
            assert rest.get("next_cursor") is None
            assert mcp.tool_result("project_status", project="team", limit=0)["isError"]
            files.edit_config('"status", ', "")
            reply = mcp.request(
                "tools/call", {"name": "project_status", "arguments": {"project": "team"}}
            )
            assert "error" in reply or reply["result"]["isError"]
            assert "project_status" not in catalog(mcp)
            assert "project_create" in catalog(mcp)


@pytest.mark.parametrize("panel", [False, True], ids=["single", "panel"])
def test_plan_approval_binds_exact_preview_and_applies_once(
    managed_files: ManagedFiles, relay_env: dict[str, str], panel: bool
) -> None:
    files = managed_files
    files.edit_config("[orchestrators.alice]", "[orchestrators.alice]\nhuman_decisions = true")
    if panel:
        files.edit_config('model = "fixture-pi"', 'model = "google/fixture"')
    with (
        running_daemon(files.paths, roster_text=files.roster),
        files.mcp(files.orchestrator(relay_env)) as mcp,
        files.client() as operator,
    ):
        assert "project_plan_preview" in catalog(mcp)
        create(mcp)
        dev = call(mcp, "crew_template_get", template_id="development-crew")
        slots: tuple[tuple[str, str, str], ...] = (
            ("researcher", "research", "claude"),
            ("test-writer", "tests", "claude"),
            ("code-writer", "coder", "claude"),
            ("reviewer", "review", "codex"),
        )
        if panel:
            slots += (("reviewer", "claude-review", "claude"), ("reviewer", "pi-review", "pi"))
        review = (
            {"reviewer_slots": ["review", "claude-review", "pi-review"]}
            if panel
            else {"reviewer_slot": "review"}
        )
        args: dict[str, object] = {
            "crew": {
                "project": "team",
                "expected_revision": 0,
                "template_digests": {"development-crew": dev["sha256"]},
                "slots": [
                    {
                        "template_id": "development-crew",
                        "source_slot": source,
                        "slot_key": slot,
                        "profile_id": profile,
                    }
                    for source, slot, profile in slots
                ],
            },
            "tickets": [
                {
                    "key": "implement",
                    "slot": "coder",
                    **TICKET,
                    "verify": "pytest",
                    "after": ["red"],
                    "red_ticket": "red",
                    **review,
                    "owned_paths": ["src"],
                },
                {
                    "key": "red",
                    "slot": "tests",
                    **TICKET,
                    "verify": "pytest",
                    "after": ["investigate"],
                    "owned_paths": ["tests"],
                },
                {
                    "key": "investigate",
                    "slot": "research",
                    **TICKET,
                    "verify": "Read the pinned source",
                    "after": [],
                },
            ],
            "answers": [{"question": "Which revision?", "answer": "Current HEAD"}],
            "interactions": [
                {
                    "from_slot": "coder",
                    "to_slot": "tests",
                    "when": "The candidate introduces a new seam",
                    "request": "Assess whether the seam is testable using the pinned candidate.",
                }
            ],
        }
        preview = call(mcp, "project_plan_preview", **args)
        assert preview["order"] == ["investigate", "red", "implement"]
        assert preview["interactions"] == args["interactions"]
        cards = {card["slot_key"]: card for card in rows(preview, "slots")}
        assert cards["coder"]["send_to_slots"] == ["tests"]
        assert cards["tests"]["send_to_slots"] == ["coder"]
        assert cards["review"]["send_to_slots"] == []
        assert cards["review"]["relay_send"] is False
        if panel:
            assert {
                cards[key]["model_vendor"] for key in ("review", "claude-review", "pi-review")
            } == {"openai", "anthropic", "google"}
            crew = wire_object(args["crew"])
            duplicate_vendor = [
                {**row, "profile_id": "claude"} if row["slot_key"] == "pi-review" else row
                for row in rows(crew, "slots")
            ]
            refusal = mcp.tool_result(
                "project_plan_preview", **{**args, "crew": {**crew, "slots": duplicate_vendor}}
            )
            assert refusal["isError"]
            assert "distinct model vendors" in str(refusal["content"])
        interaction = rows(args, "interactions")[0]
        for invalid_slot in ("outsider", "coder"):
            invalid = {**args, "interactions": [{**interaction, "to_slot": invalid_slot}]}
            assert mcp.tool_result("project_plan_preview", **invalid)["isError"]
        for from_slot, to_slot in (("review", "@orchestrator"), ("@orchestrator", "review")):
            unavailable = {
                **args,
                "interactions": [
                    interaction,
                    {**interaction, "from_slot": from_slot, "to_slot": to_slot},
                ],
            }
            rejected = mcp.tool_result("project_plan_preview", **unavailable)
            assert rejected["isError"]
            assert "read-only Codex" in str(rejected["content"])
            assert "review" in str(rejected["content"])
        unresolved = {**args, "answers": [{"question": "Which revision?", "answer": ""}]}
        assert mcp.tool_result("project_plan_preview", **unresolved)["isError"]
        requested = call(mcp, "project_plan_request", **args, operation_id="board-plan-1")
        assert requested["plan_digest"] == preview["digest"]
        with closing(sqlite3.connect(files.paths.state_dir / "ext" / "board.db")) as db:
            assert db.execute("SELECT COUNT(*) FROM tasks").fetchone() == (0,)
        apply_args = {**args, "operation_id": "board-plan-1", "decision_id": requested["id"]}
        pending = mcp.request("tools/call", {"name": "project_plan_apply", "arguments": apply_args})
        assert pending["result"]["isError"]
        operator.call(
            "managed_human",
            {
                "action": "decision_answer",
                "operator_credential": OPERATOR,
                "args": {"id": requested["id"], "status": "approved"},
            },
        )
        edited = {**apply_args, "answers": [{"question": "Which revision?", "answer": "Any"}]}
        refusal = mcp.request("tools/call", {"name": "project_plan_apply", "arguments": edited})
        assert refusal["result"]["isError"]
        edited = {**apply_args, "interactions": [{**interaction, "request": "Change the tests."}]}
        assert mcp.tool_result("project_plan_apply", **edited)["isError"]
        receipt = call(mcp, "project_plan_apply", **apply_args)
        assert receipt["ticket_ids"] == {
            "investigate": "team-1",
            "red": "team-2",
            "implement": "team-3",
        }
        assert len(wire_items(receipt["jobs"])) == len(slots)
        assert call(mcp, "project_plan_apply", **apply_args) == receipt
        team = ManagedRecords(files.paths.state_dir / "ext" / "board.db").team("team")
        prompts = {}
        peers = {}
        ids = {member.slot_key: member.worker_id for member in team}
        for member in team:
            assert member.spec is not None
            prompts[member.slot_key] = member.spec.initial_prompt
            peers[member.slot_key] = member.spec.grants.send_peers
            assert all(peer.worker_id in prompts[member.slot_key] for peer in team)
        development = load_catalog(()).templates["development-crew"]
        briefs = {slot.slot_key: slot.brief.strip() for slot in development.slots}
        for source, slot_key, _profile in slots:
            assert briefs[source] in prompts[slot_key]
        assert f"Ask tests ({ids['tests']})" in prompts["coder"]
        assert f"When coder ({ids['coder']})" in prompts["tests"]
        assert ids["tests"] in peers["coder"]
        assert ids["coder"] in peers["tests"]
        assert ids["review"] not in peers["coder"]
        assert str(interaction["request"]) in prompts["coder"]
        assert str(interaction["request"]) in prompts["tests"]
        assert str(interaction["request"]) not in prompts["review"]
        assert "Report your results or blockers through the Relay Board" in prompts["review"]
        assert "Send ticket reports" not in prompts["review"]
        assert "through the orchestrator" in prompts["review"]
        assert "board_request_test" in prompts["coder"]
        if panel:
            for key in ("review", "claude-review", "pi-review"):
                assert "review_round" in prompts[key]
                member = next(member for member in team if member.slot_key == key)
                assert member.spec is not None
                assert member.spec.grants.actions == {WorkerAction.REVIEW}
        with closing(sqlite3.connect(files.paths.state_dir / "ext" / "board.db")) as db:
            assert db.execute(
                "SELECT task, depends_on FROM task_deps ORDER BY task"
            ).fetchall() == [
                ("team-2", "team-1"),
                ("team-3", "team-2"),
            ]
            coder, tester = db.execute(
                "SELECT coder, test_writer FROM board_acceptance_policy WHERE ticket='team-3'"
            ).fetchone()
            if panel:
                (reviewers,) = db.execute(
                    "SELECT panel_reviewers FROM board_acceptance_policy WHERE ticket='team-3'"
                ).fetchone()
                assert json.loads(reviewers) == [
                    ids["review"],
                    ids["claude-review"],
                    ids["pi-review"],
                ]
            db.execute(
                "INSERT INTO board_test_requests(ticket,actor,candidate_commit,expected_behavior) "
                "VALUES(?,?,?,?)",
                ("team-3", coder, preview["base_ref"], "Handle the empty case"),
            )
            db.commit()
        blocked = mcp.tool_result(
            "project_dispatch",
            project="team",
            worker_id=coder,
            ticket_id="team-3",
            operation_id="dispatch-too-early",
        )
        assert blocked["isError"]
        assert "conflict" in str(blocked["content"])
        with closing(sqlite3.connect(files.paths.state_dir / "ext" / "board.db")) as db:
            assert db.execute(
                "SELECT designated_worker FROM tasks WHERE id='team-3'"
            ).fetchone() == (None,)
        followup = {
            "project": "team",
            "operation_id": "test-handoff-1",
            "implementation_ticket": "team-3",
            "request_id": 1,
            **TICKET,
        }
        linked = call(mcp, "project_plan_test_ticket", **followup)
        assert linked == {"project": "team", "ticket_id": "team-4", "worker_id": tester}
        assert call(mcp, "project_plan_test_ticket", **followup) == linked
        with closing(sqlite3.connect(files.paths.state_dir / "ext" / "board.db")) as db:
            assert db.execute(
                "SELECT test_ticket FROM board_test_requests WHERE id=1"
            ).fetchone() == ("team-4",)


def test_specialists_and_shared_helpers_in_an_adaptive_plan(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    files.edit_config("[orchestrators.alice]", "[orchestrators.alice]\nhuman_decisions = true")
    with (
        running_daemon(files.paths, roster_text=files.roster),
        files.mcp(files.orchestrator(relay_env)) as mcp,
        files.client() as operator,
    ):
        assert "project_plan_preview" in catalog(mcp)
        create(mcp)
        task_crew = call(mcp, "crew_template_get", template_id="task-crew")
        slots = (
            ("analyst", "indexing", "codex"),
            ("analyst", "content", "codex"),
            ("reviewer", "evidence-review", "codex"),
            ("advisor", "advisor", "codex"),
            ("web-researcher", "sources", "claude"),
        )
        args: dict[str, object] = {
            "crew": {
                "project": "team",
                "expected_revision": 0,
                "template_digests": {"task-crew": task_crew["sha256"]},
                "slots": [
                    {
                        "template_id": "task-crew",
                        "source_slot": role,
                        "slot_key": slot,
                        "profile_id": profile,
                    }
                    for role, slot, profile in slots
                ],
            },
            "tickets": [
                {
                    "key": "indexing",
                    "slot": "indexing",
                    **TICKET,
                    "verify": "Check canonical URLs",
                    "after": [],
                    "reviewer_slot": "evidence-review",
                },
                {
                    "key": "content",
                    "slot": "content",
                    **TICKET,
                    "verify": "Sample page content",
                    "after": [],
                    "reviewer_slot": "evidence-review",
                },
            ],
            "answers": [],
            "interactions": [
                {
                    "from_slot": "@orchestrator",
                    "to_slot": "advisor",
                    "when": "After launch, before assigning the first audit ticket",
                    "request": "Review the audit plan for missing evidence.",
                },
            ],
        }
        preview = call(mcp, "project_plan_preview", **args)
        cards = {card["slot_key"]: card for card in rows(preview, "slots")}
        assert cards["indexing"]["send_to_slots"] == ["advisor", "sources"]
        assert cards["advisor"]["send_to_slots"] == [
            "content",
            "evidence-review",
            "indexing",
            "sources",
        ]
        assert wire_object(cards["evidence-review"]["grants"])["actions"] == ["review"]
        assert cards["sources"]["web_research"] is True
        assert cards["advisor"]["relay_send"] is True
        crew = wire_object(args["crew"])
        advisor = next(slot for slot in rows(crew, "slots") if slot["slot_key"] == "advisor")
        lone_advisor = {
            **args,
            "crew": {**crew, "slots": [advisor]},
            "tickets": [
                {
                    "key": "advice",
                    "slot": "advisor",
                    **TICKET,
                    "verify": "Read sources",
                    "after": [],
                }
            ],
            "interactions": [],
        }
        rejected = mcp.tool_result("project_plan_preview", **lone_advisor)
        assert rejected["isError"]
        assert "read-only Codex cannot send Relay messages for advisor" in str(rejected["content"])
        decision = call(mcp, "project_plan_request", **args, operation_id="seo-plan-1")
        human(operator, "decision_answer", id=decision["id"], status="approved")
        receipt = call(
            mcp, "project_plan_apply", **args, operation_id="seo-plan-1", decision_id=decision["id"]
        )
        workers = wire_object(receipt["worker_ids"])
        assert len(wire_items(receipt["jobs"])) == len(slots)
        with closing(sqlite3.connect(files.paths.state_dir / "ext" / "board.db")) as db:
            grants = db.execute(
                "SELECT limits FROM managed_workers WHERE worker_id=?", (workers["indexing"],)
            ).fetchone()
            assert set(json.loads(grants[0])["send_peers"]) == {
                "alice",
                workers["advisor"],
                workers["sources"],
            }
            grants = db.execute(
                "SELECT limits FROM managed_workers WHERE worker_id=?", (workers["advisor"],)
            ).fetchone()
            assert set(json.loads(grants[0])["send_peers"]) == {
                "alice",
                *(value for key, value in workers.items() if key != "advisor"),
            }
            assert db.execute("SELECT worker_id FROM managed_plan_web_profiles").fetchall() == [
                (workers["sources"],)
            ]
            assert db.execute("SELECT COUNT(*) FROM board_acceptance_policy").fetchone() == (0,)

        records = ManagedRecords(files.paths.state_dir / "ext" / "board.db")
        identity = ManagedIdentity(records, lambda: load_managed_config(files.paths))
        roster = identity.roster(parse_roster(files.roster, pw_home=files.paths.config_dir))
        policy = Policy(roster)
        for source, recipient in (
            ("indexing", "advisor"),
            ("indexing", "sources"),
            ("advisor", "indexing"),
        ):
            request = SendRequest(
                new_id(),
                roster.agents[str(workers[source])],
                str(workers[recipient]),
                Kind.INFORM,
                "Confirm the evidence",
                None,
                None,
            )
            assert policy.check(request, PolicyFacts(None)).status is Status.QUEUED
        blocked = SendRequest(
            new_id(),
            roster.agents[str(workers["indexing"])],
            str(workers["content"]),
            Kind.INFORM,
            "Confirm the evidence",
            None,
            None,
        )
        with pytest.raises(PolicyViolation, match="may not send"):
            policy.check(blocked, PolicyFacts(None))
        for member in records.team("team"):
            assert member.spec is not None
            prompt = member.spec.initial_prompt
            if member.slot_key in {"advisor", "sources"}:
                assert "request from an authorized crew peer" in prompt
            if member.slot_key == "advisor":
                assert "Review the audit plan for missing evidence." in prompt
            if member.slot_key == "indexing":
                assert "Ask approved advisors and web researchers directly for on-demand" in prompt
                assert "Route other unplanned requests, Board assignments" in prompt
        kept = {
            **args,
            "crew": {
                **wire_object(args["crew"]),
                "expected_revision": receipt["revision"],
                "existing_slots": dict.fromkeys(workers, "keep"),
            },
        }
        assert {
            card["change"] for card in rows(call(mcp, "project_plan_preview", **kept), "slots")
        } == {"keep"}


def test_composed_crew_preview_over_stdio(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    local_root = files.config.parent / "templates"
    package = local_root / "local-review"
    package.mkdir(parents=True, mode=0o700)
    (package / "template.toml").write_text(
        'schema_version = 1\nid = "local-review"\ntitle = "Local review"\n'
        'description = "Review with a separate brief"\nguide = "guide.md"\n'
        '[[slots]]\nslot_key = "reviewer"\nrole = "Reviewer"\nbrief = "guide.md"\n'
    )
    guide = package / "guide.md"
    guide.write_text("Wait for the candidate handoff.\n")
    files.edit_config(
        "operator_capability", f'template_roots = ["{local_root}"]\noperator_capability'
    )
    files.edit_config(
        'profiles = ["claude", "codex", "pi", "opencode", "agy"]',
        'profiles = ["claude", "codex", "pi", "opencode", "agy", "alternate"]',
    )
    files.edit_config(
        "[profiles.pi]",
        '[profiles.alternate]\nharness = "claude"\n'
        f'executable = "{files.config.parent / "runner"}"\n'
        'account = "fixture"\nmodel = "alternate-model"\nlabel = "personal"\nzone = "personal"\n'
        'tools = "full"\nscope = "workspace"\n[profiles.pi]',
    )
    files.edit_config(
        'account = "fixture"\nmodel = "fixture-pi"',
        'account = "openrouter"\nmodel = "fixture-pi"',
    )
    with running_daemon(files.paths, roster_text=files.roster):
        with files.mcp(files.orchestrator(relay_env)) as mcp:
            assert "crew_template_preview" in catalog(mcp)
            create(mcp)
            dev = call(mcp, "crew_template_get", template_id="development-crew")
            panel = call(mcp, "crew_template_get", template_id="review-panel")
            local = call(mcp, "crew_template_get", template_id="local-review")
            listed = call(mcp, "crew_template_list")
            assert {item["template_id"] for item in rows(listed, "templates")} == {
                "development-crew",
                "review-panel",
                "local-review",
                "task-crew",
            }
            profiles = call(
                mcp,
                "crew_template_profiles",
                project="team",
                template_id="review-panel",
                slot_key="codex-review",
            )
            assert [p["profile_id"] for p in rows(profiles, "profiles")] == ["codex"]
            writing_profiles = call(
                mcp,
                "crew_template_profiles",
                project="team",
                template_id="development-crew",
                slot_key="code-writer",
            )
            assert "codex" not in {p["profile_id"] for p in rows(writing_profiles, "profiles")}
            assert "alternate" in {p["profile_id"] for p in rows(writing_profiles, "profiles")}
            slots: list[dict[str, object]] = [
                {
                    "template_id": "development-crew",
                    "source_slot": "researcher",
                    "slot_key": "research",
                    "profile_id": "claude",
                },
                {
                    "template_id": "development-crew",
                    "source_slot": "researcher",
                    "slot_key": "alternate-research",
                    "profile_id": "alternate",
                    "rationale": "Compare research from another model",
                },
                {
                    "template_id": "review-panel",
                    "source_slot": "codex-review",
                    "slot_key": "review",
                    "profile_id": "codex",
                    "after": ["research"],
                },
                {
                    "template_id": "review-panel",
                    "source_slot": "pi-review",
                    "slot_key": "pi-review",
                    "profile_id": "pi",
                },
                {
                    "template_id": "review-panel",
                    "source_slot": "claude-review",
                    "slot_key": "claude-review",
                    "profile_id": "claude",
                },
                {
                    "template_id": "local-review",
                    "source_slot": "reviewer",
                    "slot_key": "local",
                    "profile_id": "claude",
                },
            ]
            args: dict[str, object] = {
                "project": "team",
                "expected_revision": 0,
                "template_digests": {
                    "development-crew": dev["sha256"],
                    "review-panel": panel["sha256"],
                    "local-review": local["sha256"],
                },
                "slots": slots,
            }
            preview = call(mcp, "crew_template_preview", **args)
            cards = {str(card["slot_key"]): card for card in rows(preview, "slots")}
            assert wire_object(cards["alternate-research"]["profile"])["model"] == "alternate-model"
            assert cards["alternate-research"]["rationale"] == "Compare research from another model"
            assert wire_object(cards["pi-review"]["profile"])["provider"] == "openrouter"
            assert cards["review"]["after"] == ["research"]
            workers = rows(preview, "workers")
            assert all(
                wire_object(w["workspace"])["base_ref"] == preview["base_ref"] for w in workers
            )
            assert all(wire_object(w["grants"])["send_peers"] == ["alice"] for w in workers)
            panel_keys = {"review", "pi-review", "claude-review"}
            assert len({w["initial_prompt"] for w in workers if w["slot_key"] in panel_keys}) == 1
            assert all(
                "Wait for a Relay assignment from alice" in str(w["initial_prompt"])
                for w in workers
            )
            cycle = {**args, "slots": [{**slots[0], "after": ["review"]}, *slots[1:]]}
            assert mcp.tool_result("crew_template_preview", **cycle)["isError"]
            blind = {
                **slots[0],
                "source_slot": "blind-reviewer",
                "dependency_bindings": {"code-writer": {"evidence": "fixture-candidate"}},
            }
            rejected = mcp.tool_result(
                "crew_template_preview", **{**args, "slots": [blind, *slots[1:]]}
            )
            assert rejected["isError"]
            assert "blind isolation is unavailable" in str(rejected["content"])
            guide.write_text("Changed guide.\n")
            assert mcp.tool_result("crew_template_preview", **args)["isError"]
            guide.write_text("Wait for the candidate handoff.\n")
            assert call(mcp, "project_status", project="team")["workers"] == []
            assert [worker["slot_key"] for worker in workers] == [
                slot["slot_key"] for slot in slots
            ]
            saved = call(
                mcp,
                "project_team_save",
                project="team",
                expected_revision=0,
                operation_id="save-crew",
                workers=preview["workers"],
            )
            assert saved["revision"] == 1
            assert mcp.tool_result("crew_template_preview", **args)["isError"]
            verify_review_panel(files, str(preview["base_ref"]))
        with files.mcp(relay_env, name="bob") as outsider:
            assert "crew_template_list" not in catalog(outsider)
            reply = outsider.request("tools/call", {"name": "crew_template_list", "arguments": {}})
            assert "error" in reply


def verify_review_panel(files: ManagedFiles, base: str) -> None:
    records = ManagedRecords(files.paths.state_dir / "ext" / "board.db")
    identity = ManagedIdentity(records, lambda: load_managed_config(files.paths))
    roster = identity.roster(parse_roster(files.roster, pw_home=files.paths.config_dir))
    policy = Policy(roster)
    panel = [
        worker
        for worker in records.team("team")
        if worker.slot_key in {"review", "claude-review", "pi-review"}
    ]
    assert len(panel) == 3
    worktree_root = files.repo.with_name("review-worktrees")
    worktree_root.mkdir(mode=0o700)
    paths = set()
    for worker in panel:
        assert worker.spec is not None
        request = WorkspaceRequest(
            files.repo, worker.spec.workspace, AttemptRef.fresh(worker.worker_id), worktree_root
        )
        workspace = prepare_workspace(request)
        assert workspace.base_commit == base
        paths.add(workspace.path)
        report = SendRequest(
            new_id(),
            roster.agents[worker.worker_id],
            "alice",
            Kind.INFORM,
            "Review result",
            None,
            None,
        )
        assert policy.check(report, PolicyFacts(None)).status is Status.QUEUED
        for other in panel:
            if other != worker:
                cross_report = SendRequest(
                    new_id(), report.source, other.worker_id, Kind.INFORM, report.body, None, None
                )
                with pytest.raises(PolicyViolation) as denied:
                    policy.check(cross_report, PolicyFacts(None))
                assert denied.value.code == "not_allowed"
    assert len(paths) == 3


def test_crew_preview_handoffs_and_existing_workers(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    with (
        running_daemon(files.paths, roster_text=files.roster),
        files.mcp(files.orchestrator(relay_env)) as mcp,
    ):
        assert "crew_template_preview" in catalog(mcp)
        create(mcp)
        dev = call(mcp, "crew_template_get", template_id="development-crew")
        panel = call(mcp, "crew_template_get", template_id="review-panel")
        research = {
            "template_id": "development-crew",
            "source_slot": "researcher",
            "slot_key": "research",
            "profile_id": "claude",
        }
        verify = {
            "template_id": "review-panel",
            "source_slot": "codex-review",
            "slot_key": "verify",
            "profile_id": "codex",
        }
        tests = {
            **research,
            "source_slot": "test-writer",
            "slot_key": "tests",
            "dependency_bindings": {"researcher": "verify"},
        }
        args: dict[str, object] = {
            "project": "team",
            "expected_revision": 0,
            "template_digests": {
                "development-crew": dev["sha256"],
                "review-panel": panel["sha256"],
            },
            "slots": [tests, research, verify],
        }
        proposed = call(mcp, "crew_template_preview", **args)
        assert wire_items(proposed["order"]).index("verify") < wire_items(proposed["order"]).index(
            "tests"
        )
        evidence = {"evidence": "Review handoff 42"}
        prior = {**tests, "dependency_bindings": {"researcher": evidence}}
        preview = call(mcp, "crew_template_preview", **{**args, "slots": [prior, research, verify]})
        assert preview["declared_prerequisite_evidence"] == {
            "tests": {"researcher": evidence["evidence"]}
        }
        for bad_slot, message in (
            ({**tests, "dependency_bindings": {"researcher": "missing"}}, "selected crew slot"),
            ({**tests, "slot_key": "research"}, "duplicate crew slot key"),
            ({**tests, "dependency_bindings": {"code-writer": "verify"}}, "unknown source"),
            ({**tests, "profile_id": "codex"}, "unavailable or incompatible"),
        ):
            rejected = mcp.tool_result(
                "crew_template_preview", **{**args, "slots": [bad_slot, research, verify]}
            )
            assert rejected["isError"]
            assert message in str(rejected["content"])
        assert mcp.tool_result("crew_template_preview", **{**args, "base_ref": "missing-ref"})[
            "isError"
        ]

        save_args: dict[str, object] = {"project": "team", "operation_id": "save-handoffs"}
        saved = call(
            mcp, "project_team_save", **save_args, expected_revision=0, workers=proposed["workers"]
        )
        assert saved["revision"] == 1
        args["expected_revision"] = 1
        assert mcp.tool_result("crew_template_preview", **args)["isError"]
        kept = call(
            mcp,
            "crew_template_preview",
            **args,
            existing_slots={"tests": "keep", "research": "keep", "verify": "keep"},
        )
        assert {row["change"] for row in rows(kept, "slots")} == {"keep"}
        change = {**research, "profile_id": "opencode"}
        replacement: dict[str, object] = {
            **args,
            "slots": [change],
            "template_digests": {"development-crew": dev["sha256"]},
        }
        assert mcp.tool_result(
            "crew_template_preview", **replacement, existing_slots={"research": "keep"}
        )["isError"]
        changed = call(
            mcp, "crew_template_preview", **replacement, existing_slots={"research": "replace"}
        )
        assert {row["slot_key"]: row["profile_id"] for row in rows(changed, "workers")} == {
            "tests": "claude",
            "research": "opencode",
            "verify": "codex",
        }
        assert call(mcp, "project_status", project="team")["revision"] == 1
        saved = call(
            mcp,
            "project_team_save",
            project="team",
            operation_id="save-replacement",
            expected_revision=1,
            workers=changed["workers"],
        )
        assert saved["revision"] == 2
        status = call(mcp, "project_status", project="team")
        assert {row["slot_key"]: row["profile_id"] for row in rows(status, "workers")} == {
            "tests": "claude",
            "research": "opencode",
            "verify": "codex",
        }


def test_crew_catalog_paginates_and_filters_profiles(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    root = files.config.parent / "templates"
    names = [f"custom-{index:02d}" for index in range(34)]
    for name in names:
        package = root / name
        package.mkdir(parents=True)
        (package / "guide.md").write_text("Run a scoped test")
        (package / "template.toml").write_text(
            f'schema_version = 1\nid = "{name}"\ntitle = "Local crew"\n'
            'description = "Test pagination"\nguide = "guide.md"\n'
            '[[slots]]\nslot_key = "review"\nrole = "Reviewer"\nbrief = "guide.md"\n'
        )
    files.edit_config("operator_capability", f'template_roots = ["{root}"]\noperator_capability')
    allowed = ["claude", "codex", "pi", "opencode", "agy"]
    files.edit_config(
        f"profiles = {json.dumps(allowed)}", f"profiles = {json.dumps([*allowed, *names])}"
    )
    codex_profile = (
        files.config.read_text().split("[profiles.codex]", 1)[1].split("[profiles.", 1)[0]
    )
    with files.config.open("a") as config:
        for name in [*names, "ungranted"]:
            config.write(f"\n[profiles.{name}]{codex_profile}")

    with (
        running_daemon(files.paths, roster_text=files.roster),
        files.mcp(files.orchestrator(relay_env)) as mcp,
    ):
        assert "crew_template_profiles" in catalog(mcp)
        create(mcp)
        first = call(mcp, "crew_template_list")
        last = call(mcp, "crew_template_list", after=first["next_cursor"])
        assert len(rows(first, "templates")) == 32
        assert last["next_cursor"] is None
        assert [
            row["template_id"] for page in (first, last) for row in rows(page, "templates")
        ] == [*names, "development-crew", "review-panel", "task-crew"]

        profile_args = {
            "project": "team",
            "template_id": "review-panel",
            "slot_key": "codex-review",
        }
        first = call(mcp, "crew_template_profiles", **profile_args)
        last = call(mcp, "crew_template_profiles", **profile_args, after=first["next_cursor"])
        assert len(rows(first, "profiles")) == 32
        assert last["next_cursor"] is None
        assert [row["profile_id"] for page in (first, last) for row in rows(page, "profiles")] == [
            "codex",
            *names,
        ]

        assert mcp.tool_result("crew_template_profiles", **{**profile_args, "project": "outside"})[
            "isError"
        ]
        blocked = call(
            mcp,
            "crew_template_profiles",
            project="team",
            template_id="development-crew",
            slot_key="blind-reviewer",
        )
        assert blocked["profiles"] == []
        assert blocked["blocker"] == "blind isolation is unavailable"
        files.edit_config('repositories = ["local"]', "repositories = []")
        assert "crew_template_profiles" not in catalog(mcp)


def test_crew_start_prepares_pinned_worktree_in_fresh_state(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    assert not (files.paths.state_dir / "worktrees").exists()
    with (
        running_daemon(files.paths, roster_text=files.roster),
        files.mcp(files.orchestrator(relay_env)) as mcp,
    ):
        assert "crew_template_preview" in catalog(mcp)
        create(mcp)
        panel = call(mcp, "crew_template_get", template_id="review-panel")
        proposed = call(
            mcp,
            "crew_template_preview",
            project="team",
            expected_revision=0,
            template_digests={"review-panel": panel["sha256"]},
            slots=[
                {
                    "template_id": "review-panel",
                    "source_slot": "codex-review",
                    "slot_key": "review",
                    "profile_id": "codex",
                }
            ],
        )
        assert call(mcp, "project_status", project="team")["attempts"] == []
        call(
            mcp,
            "project_team_save",
            project="team",
            operation_id="save-panel",
            expected_revision=0,
            workers=proposed["workers"],
        )
        assert call(mcp, "project_status", project="team")["attempts"] == []
        assert len(wire_items(start(mcp)["jobs"])) == 1

        def finished_preparing() -> bool:
            (attempt,) = rows(call(mcp, "project_status", project="team"), "attempts")
            return attempt["stage"] == "handed_off" or attempt["job"] == "failed"

        assert wait_until(finished_preparing, 10)
        (attempt,) = rows(call(mcp, "project_status", project="team"), "attempts")
        checkout = Path(str(attempt["workspace_path"]))
        assert checkout.is_dir(), attempt
        assert checkout != files.repo
        assert (
            subprocess.check_output(
                ["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True
            ).strip()
            == proposed["base_ref"]
        )


def test_discovery_refreshes_capability_on_same_stdio_connection(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    configured = files.config.with_name("alice.key")
    separate = files.config.with_name("mcp.key")
    separate.write_text("wrong-fixture-proof\n")
    separate.chmod(0o600)
    with running_daemon(files.paths, roster_text=files.roster):
        with files.mcp(relay_env) as unspecified:
            base = catalog(unspecified)
            assert "peers" in base
            assert not (base & CONTROL_TOOLS)
        with files.mcp(relay_env, **{CONTROL_ENV: str(separate)}) as mcp:
            assert catalog(mcp) == base
            separate.write_text(configured.read_text())
            assert catalog(mcp) == base | CONTROL_TOOLS
            configured.write_text("rotated-fixture-proof\n")
            assert catalog(mcp) == base
            separate.write_text(configured.read_text())
            assert catalog(mcp) == base | CONTROL_TOOLS
            separate.unlink()
            assert catalog(mcp) == base


def test_managed_discovery_retries_failed_initial_registration() -> None:
    from unittest.mock import create_autospec

    from mz_relay.tool_backend import LateRegistrationBackend, RelayToolBackend

    backend = create_autospec(RelayToolBackend, instance=True)
    backend.managed_tools.return_value = [{"name": "project_status"}]
    attempts = 0

    def register() -> RelayToolBackend:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RelayError("daemon_unavailable", "fixture daemon unavailable")
        return cast(RelayToolBackend, backend)

    late = LateRegistrationBackend(RelayError("daemon_unavailable", "fixture startup"), register)
    assert late.managed_tools() == []
    assert late.managed_tools() == [{"name": "project_status"}]
    assert late.managed_tools() == [{"name": "project_status"}]
    assert attempts == 2


def test_live_scope_fences_valid_repository_and_profile_selections(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    files.edit_config(f'local = "{files.repo}"', f'local = "{files.repo}"\nother = "{files.repo}"')
    all_profiles = json.dumps([h.value for h in Harness])
    narrower = json.dumps([h.value for h in Harness if h is not Harness.OPENCODE])
    files.edit_config(f"profiles = {all_profiles}", f"profiles = {narrower}")
    repo = {
        "slug": "demo-other",
        "title": "Other",
        "repo_alias": "other",
        "zone": "personal",
        "operation_id": "create-other",
    }
    save = {
        "project": "team",
        "expected_revision": 0,
        "operation_id": "save-scoped",
        "workers": worker_specs((Harness.OPENCODE,)),
    }
    with (
        running_daemon(files.paths, roster_text=files.roster),
        files.mcp(files.orchestrator(relay_env)) as mcp,
    ):
        assert catalog(mcp) >= CONTROL_TOOLS
        create(mcp)
        assert mcp.tool_result("project_create", **repo)["isError"]
        assert mcp.tool_result("project_team_save", **save)["isError"]
        untouched = call(mcp, "project_status", project="team")
        assert untouched["revision"] == 0
        assert rows(untouched, "workers") == []
        files.edit_config('repositories = ["local"]', 'repositories = ["local", "other"]')
        files.edit_config(f"profiles = {narrower}", f"profiles = {all_profiles}")
        assert call(mcp, "project_create", **repo)["project_id"] == "demo-other"
        assert call(mcp, "project_team_save", **save)["revision"] == 1
        assert call(mcp, "project_status", project="demo-other")["project_id"] == "demo-other"
        assert call(mcp, "project_status", project="team")["revision"] == 1
        files.edit_config('repositories = ["local", "other"]', 'repositories = ["local"]')
        files.edit_config(f"profiles = {all_profiles}", f"profiles = {narrower}")
        assert mcp.tool_result("project_create", **repo)["isError"]
        assert mcp.tool_result("project_team_save", **save)["isError"]
        assert mcp.tool_result("project_status", project="demo-other")["isError"]
        assert mcp.tool_result("project_status", project="team")["isError"]


def test_operator_board_and_notes_use_the_operator_capability(managed_files: ManagedFiles) -> None:
    files = managed_files
    with running_daemon(files.paths, roster_text=files.roster), files.client() as cli:
        unauthorized = {"action": "list", "args": {}, "operator_credential": ORCHESTRATOR}
        with pytest.raises(RelayError, match="operator"):
            cli.call("managed_human", unauthorized)
        assert human(cli, "list")["projects"] == []
        made = human(
            cli,
            "create",
            slug="team",
            title="Operator project",
            repo_alias="local",
            zone="personal",
            operation_id="operator-create",
        )
        assert made["project_id"] == "team"
        (project,) = rows(human(cli, "list", limit=1), "projects")
        assert project["project_id"] == "team"
        profiles = rows(human(cli, "profiles"), "profiles")
        assert {row["id"] for row in profiles} == {h.value for h in Harness}
        assert all(Path(wire_text(row["executable"])).is_absolute() for row in profiles)
        assert all(row["account"] and row["keep_alive_s"] for row in profiles)
        (repo,) = rows(human(cli, "repositories"), "repositories")
        assert repo["alias"] == "local"
        saved = human(
            cli,
            "team_save",
            project="team",
            expected_revision=0,
            workers=worker_specs((Harness.OPENCODE,)),
            operation_id="operator-save",
        )
        assert saved["revision"] == 1
        started = human(
            cli, "start", project="team", expected_revision=1, operation_id="operator-start"
        )
        (job,) = wire_items(started["jobs"])
        (attempt,) = rows(human(cli, "status", project="team"), "attempts")
        assert attempt["job_id"] == job
        assert attempt["attempt_id"]
        ticket = post(files)
        ticket_action = {
            "ext": "board",
            "action": "reprioritize",
            "args": {"id": ticket, "priority": 7},
        }
        with pytest.raises(RelayError, match="operator"):
            cli.call("ext_human", ticket_action)
        cli.call("ext_human", {**ticket_action, "operator_credential": OPERATOR})
        (summary,) = rows(human(cli, "status", project="team"), "tickets")
        assert (summary["id"], summary["priority"]) == (ticket, 7)
        for ext, action, args in (
            ("board", "archive_project", {"name": "team"}),
            ("board", "projects", {}),
            ("notes", "add", NOTE),
            ("notes", "list", {}),
        ):
            with pytest.raises(RelayError, match="operator"):
                cli.call("ext_human", {"ext": ext, "action": action, "args": args})
        note = human(cli, "notes_add", **NOTE)
        assert human(cli, "notes_list", project="team")["notes"]
        with pytest.raises(RelayError, match="operator"):
            cli.call("ext_human", {"ext": "notes", "action": "delete", "args": {"id": note["id"]}})
        human(cli, "notes_delete", id=note["id"])
        assert human(cli, "notes_list", project="team")["notes"] == []
        cli.call(
            "ext_human",
            {
                "ext": "board",
                "action": "create_project",
                "args": {"name": "other", "zone": "company-b"},
                "operator_credential": OPERATOR,
            },
        )
        assert cli.call(
            "ext_human",
            {
                "ext": "notes",
                "action": "add",
                "args": {**NOTE, "project": "other"},
                "operator_credential": OPERATOR,
            },
        )["id"]


def test_operator_capability_works_with_a_board_only_daemon(managed_files: ManagedFiles) -> None:
    files = managed_files
    files.config.write_text('operator_capability = "operator.key"\n')
    roster = files.roster.replace('enabled = ["board", "notes"]', 'enabled = ["board"]')
    with running_daemon(files.paths, roster_text=roster), files.client() as cli:
        arguments = {"ext": "board", "action": "create_project", "args": {"name": "x", "zone": "y"}}
        with pytest.raises(RelayError, match="operator"):
            cli.call("ext_human", arguments)
        assert cli.call("ext_human", {**arguments, "operator_credential": OPERATOR})


def test_managed_create_status_and_team_require_matching_zone(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    project = {
        "slug": "demo-foreign",
        "title": "Foreign project",
        "repo_alias": "local",
        "zone": "company-b",
        "operation_id": new_id(),
    }
    with (
        running_daemon(files.paths, roster_text=files.roster),
        files.mcp(files.orchestrator(relay_env)) as mcp,
        files.client() as cli,
    ):
        assert catalog(mcp) >= CONTROL_TOOLS
        assert mcp.tool_result("project_create", **project)["isError"]
        assert human(cli, "create", **project)["project_id"] == project["slug"]
        assert mcp.tool_result("project_status", project=project["slug"])["isError"]
        assert human(cli, "status", project=project["slug"])["zone"] == "company-b"
        create(mcp)
        files.edit_config(
            'model = "fixture-opencode"\nlabel = "personal"\nzone = "personal"',
            'model = "fixture-opencode"\nlabel = "personal"\nzone = "company-b"',
        )
        assert mcp.tool_result(
            "project_team_save",
            project="team",
            expected_revision=0,
            workers=worker_specs((Harness.OPENCODE,)),
            operation_id=new_id(),
        )["isError"]
        assert rows(call(mcp, "project_status", project="team"), "workers") == []


def test_status_bounds_large_display_fields_without_losing_stored_text(
    managed_files: ManagedFiles,
) -> None:
    files = managed_files
    with running_daemon(files.paths, roster_text=files.roster), files.client() as cli:
        human(
            cli,
            "create",
            slug="team",
            title="Team",
            repo_alias="local",
            zone="personal",
            operation_id=new_id(),
        )
        workers = worker_specs((Harness.OPENCODE,))
        role = "reviewer " + "r" * 1_030_000
        workers[0]["role"] = role
        human(
            cli,
            "team_save",
            project="team",
            workers=workers,
            expected_revision=0,
            operation_id=new_id(),
        )
        ticket = post(files)
        report = "report " + "x" * 1_990
        board = files.paths.state_dir / "ext" / "board.db"
        with closing(sqlite3.connect(board)) as db, db:
            db.executemany(
                "INSERT INTO task_events(task, at, actor, kind, note) VALUES (?, ?, ?, 'note', ?)",
                [(ticket, index, "alice", report) for index in range(16)],
            )
        status = human(cli, "status", project="team", limit=64)
        (worker,) = rows(status, "workers")
        assert 0 < len(str(worker["role"])) < len(role)
        reports = rows(status, "reports")
        assert len(reports) == 16
        assert all(0 < len(str(row["text"])) < len(report) for row in reports)
        (record,) = ManagedRecords(board).worker_specs("team")
        assert record.role == role
        with closing(sqlite3.connect(board)) as db:
            assert db.execute(
                "SELECT note FROM task_events WHERE task=? AND kind='note' LIMIT 1", (ticket,)
            ).fetchone() == (report,)


def test_restart_approval_is_exact_and_single_use(
    managed_files: ManagedFiles, relay_env: dict[str, str]
) -> None:
    files = managed_files
    board = files.paths.state_dir / "ext" / "board.db"
    records = ManagedRecords(board)
    with (
        running_daemon(files.paths, roster_text=files.roster),
        files.mcp(files.orchestrator(relay_env)) as mcp,
    ):
        catalog(mcp)
        create(mcp)
        team(mcp)
    (worker,) = records.team("team")
    old = AttemptRef.fresh(worker.worker_id)
    with records.connect() as db:
        db.execute(
            "INSERT INTO managed_attempts(attempt_id, worker_id, revision, process_state)"
            " VALUES (?, ?, 1, 'lost')",
            (old.attempt_id, old.worker_id),
        )
    args = {
        "project": "team",
        "worker_id": old.worker_id,
        "attempt_id": old.attempt_id,
        "expected_revision": 1,
    }
    receipt = new_id()
    with running_daemon(files.paths, roster_text=files.roster), files.client() as cli:
        with pytest.raises(RelayError, match="approval"):
            human(cli, "restart", **args)
        with pytest.raises(RelayError, match="revision"):
            human(cli, "restart", **{**args, "expected_revision": 0}, approval_id=receipt)
        with pytest.raises(RelayError, match=r"exact|current attempt"):
            human(cli, "restart", **{**args, "attempt_id": new_id()}, approval_id=receipt)
        restarted = human(cli, "restart", **args, approval_id=receipt)
        assert restarted["job_id"]
        (current,) = rows(human(cli, "status", project="team"), "attempts")
        assert current["attempt_id"] != old.attempt_id
        assert current["job_id"] == restarted["job_id"]
    with records.connect() as db:
        stored = db.execute(
            "SELECT old_attempt FROM managed_restart_receipts WHERE receipt_id=?", (receipt,)
        ).fetchone()
        assert stored is not None
        assert stored["old_attempt"] == old.attempt_id
    with (
        running_daemon(files.paths, roster_text=files.roster),
        files.client() as cli,
        pytest.raises(RelayError, match="consumed"),
    ):
        human(cli, "restart", **args, approval_id=receipt)


def post(files: ManagedFiles) -> str:
    with files.client("mcp") as client:
        reg = client.call(
            "register",
            {
                "name": "alice",
                "harness": "opencode",
                "pid": os.getpid(),
                "cwd": str(files.repo),
            },
        )
        result = client.call(
            "ext_call",
            {"token": reg["token"], "tool": "board_post", "args": {"project": "team", **TICKET}},
        )
    return str(result["id"])
