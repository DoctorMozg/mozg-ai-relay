"""Acceptance evidence and Git ownership checks for planned implementation tickets."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from os import fsdecode
from pathlib import Path, PurePosixPath

from mz_relay.ext import item_links
from mz_relay.extensions import ExtArgs, ExtensionError, HumanCall, ToolCall, object_schema
from mz_relay.managed.workspace import WorkspaceError, _git, resolve_commit

_SCHEMA = (
    """CREATE TABLE board_acceptance_policy(
        ticket TEXT PRIMARY KEY REFERENCES tasks(id), repository TEXT NOT NULL,
        base_commit TEXT NOT NULL, owned_paths TEXT NOT NULL, test_paths TEXT NOT NULL,
        coder TEXT NOT NULL, test_writer TEXT NOT NULL, reviewer TEXT NOT NULL,
        red_ticket TEXT NOT NULL UNIQUE REFERENCES tasks(id))""",
    """CREATE TABLE board_test_requests(
        id INTEGER PRIMARY KEY, ticket TEXT NOT NULL REFERENCES board_acceptance_policy(ticket),
        actor TEXT NOT NULL, candidate_commit TEXT NOT NULL, expected_behavior TEXT NOT NULL,
        test_ticket TEXT UNIQUE REFERENCES tasks(id),
        UNIQUE(ticket, actor, candidate_commit, expected_behavior))""",
    """CREATE TABLE board_test_reports(
        ticket TEXT PRIMARY KEY REFERENCES tasks(id), actor TEXT NOT NULL, attempt TEXT NOT NULL,
        base_commit TEXT NOT NULL, commit_sha TEXT NOT NULL, command TEXT NOT NULL,
        result TEXT NOT NULL, details TEXT NOT NULL)""",
    """CREATE TABLE board_green_reports(
        ticket TEXT PRIMARY KEY REFERENCES board_acceptance_policy(ticket),
        actor TEXT NOT NULL, attempt TEXT NOT NULL, base_commit TEXT NOT NULL,
        commit_sha TEXT NOT NULL, command TEXT NOT NULL, details TEXT NOT NULL)""",
    """CREATE TABLE board_red_exceptions(
        ticket TEXT PRIMARY KEY REFERENCES tasks(id), commit_sha TEXT NOT NULL,
        reason TEXT NOT NULL)""",
)
_COMMIT = r"(?:[0-9a-f]{40}|[0-9a-f]{64})"
COMMIT_SCHEMA = {"type": "string", "pattern": f"^{_COMMIT}$"}
_TEXT_SCHEMA = {"type": "string", "minLength": 1, "maxLength": 2000}
TEST_REPORT_SCHEMA = object_schema(
    {
        "commit": COMMIT_SCHEMA,
        "command": _TEXT_SCHEMA,
        "result": {"enum": ["red", "green"]},
        "details": _TEXT_SCHEMA,
    },
    ["commit", "command", "result", "details"],
)
GREEN_REPORT_SCHEMA = object_schema(
    {"command": _TEXT_SCHEMA, "details": _TEXT_SCHEMA}, ["command", "details"]
)
_REPORT_LIMITS = {"command": 2000, "details": 2000, "expected_behavior": 2000}
_DIFF_BYTES = 1024 * 1024


@dataclass(frozen=True, kw_only=True)
class AcceptancePolicy:
    repository: Path
    base_commit: str
    owned_paths: tuple[str, ...]
    test_paths: tuple[str, ...]
    coder: str
    test_writer: str
    reviewer: str
    red_ticket: str


@dataclass(frozen=True)
class ReviewApproval:
    actor: str
    candidate_commit: str
    note: str


@dataclass(frozen=True)
class _TestScope:
    policy: AcceptancePolicy
    implementation: str
    requested_base: str | None

    @property
    def initial(self) -> bool:
        return self.requested_base is None

    def base(self, db: sqlite3.Connection) -> str:
        return self.requested_base or _effective_base(db, self.implementation, self.policy)


def migrate(db: sqlite3.Connection) -> None:
    for sql in _SCHEMA:
        db.execute(sql)


def _owns(path: str, allowed: tuple[str, ...]) -> bool:
    return any(path == entry or path.startswith(entry + "/") for entry in allowed)


def _path_valid(path: str) -> bool:
    parts = PurePosixPath(path)
    return (
        path == str(parts)
        and path != "."
        and not parts.is_absolute()
        and ".." not in parts.parts
        and "\0" not in path
    )


def _pin(repository: Path, commit: str) -> str:
    if re.fullmatch(_COMMIT, commit) is None:
        raise ExtensionError("invalid_args", "use a full pinned Git commit SHA")
    try:
        if resolve_commit(repository, commit) == commit:
            return commit
    except WorkspaceError:
        pass
    raise ExtensionError("conflict", "pinned commit is unavailable in the project repository")


def _descends(repository: Path, base: str, commit: str) -> bool:
    try:
        result = _git(repository, "merge-base", "--is-ancestor", base, commit)
    except WorkspaceError as error:
        raise ExtensionError("conflict", "could not verify commit ancestry") from error
    if result.returncode not in (0, 1):
        raise ExtensionError("conflict", "could not verify commit ancestry")
    return result.returncode == 0


def _effective_base(db: sqlite3.Connection, ticket: str, policy: AcceptancePolicy) -> str:
    # Plan approval anchors the graph, while reviewed prerequisite work supplies its inputs.
    predecessors = db.execute(
        "WITH RECURSIVE upstream(id) AS ("
        "SELECT depends_on FROM task_deps WHERE task IN (?, ?) UNION "
        "SELECT d.depends_on FROM task_deps d JOIN upstream u ON u.id=d.task) "
        "SELECT t.state, r.commit_sha FROM upstream u "
        "JOIN board_acceptance_policy p ON p.ticket=u.id "
        "JOIN tasks t ON t.id=p.ticket LEFT JOIN board_green_reports r ON r.ticket=p.ticket "
        "WHERE p.ticket!=?",
        (ticket, policy.red_ticket, ticket),
    ).fetchall()
    if not predecessors:
        return policy.base_commit
    if any(row["state"] != "done" or not row["commit_sha"] for row in predecessors):
        raise ExtensionError("conflict", "finish the prerequisite implementation tickets first")
    commits = sorted({policy.base_commit, *(str(row["commit_sha"]) for row in predecessors)})
    try:
        result = _git(policy.repository, "merge-base", "--independent", *commits)
    except WorkspaceError as error:
        raise ExtensionError(
            "conflict", "cannot resolve the accepted prerequisite baseline"
        ) from error
    if result.returncode:
        raise ExtensionError("conflict", "cannot resolve the accepted prerequisite baseline")
    bases = fsdecode(result.stdout).splitlines()
    if len(bases) != 1 or bases[0] not in commits:
        raise ExtensionError(
            "conflict", "divergent prerequisite commits need an approved integration baseline"
        )
    return bases[0]


def _changes(repository: Path, base: str, commit: str) -> set[str]:
    try:
        result = _git(
            repository,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--no-relative",
            "--ignore-submodules=none",
            "--name-only",
            "-z",
            base,
            commit,
            "--",
            stdout_limit=_DIFF_BYTES,
        )
    except WorkspaceError as error:
        raise ExtensionError("conflict", "could not verify pinned Git diff") from error
    if result.returncode or len(result.stdout) > _DIFF_BYTES:
        raise ExtensionError("conflict", "could not verify the full pinned Git diff")
    return {fsdecode(path) for path in result.stdout.split(b"\0") if path}


def _task(db: sqlite3.Connection, ticket: str) -> sqlite3.Row:
    row: sqlite3.Row | None = db.execute("SELECT * FROM tasks WHERE id=?", (ticket,)).fetchone()
    if row is None:
        raise ExtensionError("not_found", f"no task {ticket}")
    return row


def _policy(row: sqlite3.Row) -> AcceptancePolicy:
    return AcceptancePolicy(
        repository=Path(row["repository"]),
        base_commit=row["base_commit"],
        owned_paths=tuple(json.loads(row["owned_paths"])),
        test_paths=tuple(json.loads(row["test_paths"])),
        coder=row["coder"],
        test_writer=row["test_writer"],
        reviewer=row["reviewer"],
        red_ticket=row["red_ticket"],
    )


def _implementation(db: sqlite3.Connection, ticket: str) -> AcceptancePolicy | None:
    row = db.execute("SELECT * FROM board_acceptance_policy WHERE ticket=?", (ticket,)).fetchone()
    return _policy(row) if row is not None else None


def _test_scope(db: sqlite3.Connection, ticket: str) -> _TestScope | None:
    row = db.execute(
        "SELECT p.*, r.candidate_commit AS request_base FROM board_acceptance_policy p "
        "LEFT JOIN board_test_requests r ON r.ticket=p.ticket AND r.test_ticket=? "
        "WHERE p.red_ticket=? OR r.id IS NOT NULL",
        (ticket, ticket),
    ).fetchone()
    if row is None:
        return None
    return _TestScope(_policy(row), row["ticket"], row["request_base"])


def _link(db: sqlite3.Connection, left: sqlite3.Row, right: str) -> None:
    link: item_links.TicketLink = {"kind": "ticket", "id": right}
    db.execute(
        "UPDATE tasks SET links=? WHERE id=?",
        (item_links.dump_links(item_links.merge_links(left["links"], [link])), left["id"]),
    )


def install_policy(db: sqlite3.Connection, ticket_id: str, policy: AcceptancePolicy) -> None:
    """Protect an implementation ticket while applying its approved plan."""
    if not db.in_transaction:
        raise RuntimeError("acceptance policy requires the plan transaction")
    ticket, red = _task(db, ticket_id), _task(db, policy.red_ticket)
    if ticket_id == policy.red_ticket or ticket["project"] != red["project"]:
        raise ExtensionError("invalid_args", "RED ticket must be distinct and in the same project")
    if ticket["state"] != "open" or red["state"] != "open":
        raise ExtensionError("conflict", "acceptance policy requires new open tickets")
    if (
        not policy.repository.is_absolute()
        or not policy.owned_paths
        or not policy.test_paths
        or not all(map(_path_valid, (*policy.owned_paths, *policy.test_paths)))
        or any(_owns(p, policy.test_paths) for p in policy.owned_paths)
        or any(_owns(p, policy.owned_paths) for p in policy.test_paths)
    ):
        raise ExtensionError(
            "invalid_args", "use disjoint, repository-relative code and test paths"
        )
    _pin(policy.repository, policy.base_commit)
    actors = {policy.coder, policy.test_writer, policy.reviewer}
    known = db.execute(
        "SELECT count(*) FROM managed_workers WHERE project=? AND profile_id IS NOT NULL "
        "AND worker_id IN (?, ?, ?)",
        (ticket["project"], policy.coder, policy.test_writer, policy.reviewer),
    ).fetchone()[0]
    if len(actors) != 3 or known != 3:
        raise ExtensionError("invalid_args", "acceptance requires three distinct project workers")
    db.execute(
        "INSERT INTO board_acceptance_policy VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ticket_id,
            str(policy.repository),
            policy.base_commit,
            json.dumps(policy.owned_paths),
            json.dumps(policy.test_paths),
            policy.coder,
            policy.test_writer,
            policy.reviewer,
            policy.red_ticket,
        ),
    )
    db.execute(
        "INSERT OR IGNORE INTO task_deps(task, depends_on) VALUES (?, ?)",
        (ticket_id, policy.red_ticket),
    )
    _link(db, ticket, policy.red_ticket)


def project_has_policy(db: sqlite3.Connection, project: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM board_acceptance_policy p JOIN tasks t ON t.id=p.ticket "
            "WHERE t.project=?",
            (project,),
        ).fetchone()
        is not None
    )


def get_test_request(db: sqlite3.Connection, ticket: str, request_id: int) -> sqlite3.Row:
    row: sqlite3.Row | None = db.execute(
        "SELECT r.* FROM board_test_requests r JOIN board_acceptance_policy p ON p.ticket=r.ticket "
        "WHERE r.ticket=? AND r.id=? AND r.actor=p.coder",
        (ticket, request_id),
    ).fetchone()
    if row is None:
        raise ExtensionError("not_found", "no test request for this implementation ticket")
    return row


def attach_test(
    db: sqlite3.Connection, implementation_ticket: str, request_id: int, test_ticket: str
) -> None:
    """Attach a new same-project ticket to an authenticated coder request."""
    if not db.in_transaction:
        raise RuntimeError("attaching a test ticket requires the plan transaction")
    request = get_test_request(db, implementation_ticket, request_id)
    if request["test_ticket"] == test_ticket:
        return
    implementation, test = _task(db, implementation_ticket), _task(db, test_ticket)
    if (
        request["test_ticket"] is not None
        or implementation_ticket == test_ticket
        or implementation["project"] != test["project"]
        or implementation["state"] not in ("open", "in_progress", "review")
        or test["state"] != "open"
        or _implementation(db, test_ticket) is not None
        or _test_scope(db, test_ticket) is not None
    ):
        raise ExtensionError("conflict", "test handoff needs a new same-project test ticket")
    db.execute("UPDATE board_test_requests SET test_ticket=? WHERE id=?", (test_ticket, request_id))
    _link(db, test, implementation_ticket)
    _link(db, implementation, test_ticket)


def can_claim(db: sqlite3.Connection, ticket: str, actor: str) -> bool:
    policy = _implementation(db, ticket)
    if policy is not None:
        return actor == policy.coder
    scope = _test_scope(db, ticket)
    return scope is None or actor == scope.policy.test_writer


def require_claim(call: ToolCall, ticket: str) -> None:
    policy = _implementation(call.db, ticket)
    scope = _test_scope(call.db, ticket)
    if scope is not None and (call.managed is None or call.caller.name != scope.policy.test_writer):
        raise ExtensionError("not_allowed", "this test ticket requires the selected test writer")
    if policy is not None and (call.managed is None or call.caller.name != policy.coder):
        raise ExtensionError(
            "not_allowed", "this implementation ticket requires the selected coder"
        )


def claim_baseline(db: sqlite3.Connection, ticket: str) -> str | None:
    policy = _implementation(db, ticket)
    if policy is not None:
        return _effective_base(db, ticket, policy)
    scope = _test_scope(db, ticket)
    return scope.base(db) if scope is not None else None


def request_test(call: ToolCall, task: sqlite3.Row) -> int:
    args = ExtArgs(call.args, {"id", "candidate_commit", "expected_behavior"}, _REPORT_LIMITS)
    policy = _implementation(call.db, task["id"])
    if (
        policy is None
        or call.managed is None
        or policy.coder != call.caller.name
        or task["state"] != "in_progress"
        or task["assignee"] != call.caller.name
        or task["attempt_id"] != call.managed.attempt.attempt_id
    ):
        raise ExtensionError("not_allowed", "only the current coder can request a test handoff")
    candidate = _pin(policy.repository, args.text("candidate_commit"))
    base = _effective_base(call.db, task["id"], policy)
    if not _descends(policy.repository, base, candidate):
        raise ExtensionError("conflict", "test request candidate must descend from the pinned base")
    behavior = args.text("expected_behavior")
    fields = (task["id"], call.caller.name, candidate, behavior)
    call.db.execute(
        "INSERT OR IGNORE INTO board_test_requests "
        "(ticket, actor, candidate_commit, expected_behavior) VALUES (?, ?, ?, ?)",
        fields,
    )
    return int(
        call.db.execute(
            "SELECT id FROM board_test_requests WHERE ticket=? AND actor=? AND candidate_commit=? "
            "AND expected_behavior=?",
            fields,
        ).fetchone()[0]
    )


def _checked_report(report: object, *, test: bool) -> ExtArgs:
    if not isinstance(report, Mapping):
        raise ExtensionError("invalid_args", "attach the required structured test evidence")
    fields = {"command", "details"}
    if test:
        fields.update({"commit", "result"})
    return ExtArgs(report, fields, _REPORT_LIMITS)


def record_submission(
    call: ToolCall,
    ticket: str,
    *,
    state: str | None,
    candidate: str | None,
    green_report: object,
    test_report: object,
) -> None:
    policy = _implementation(call.db, ticket)
    scope = _test_scope(call.db, ticket)
    green_given = candidate is not None or green_report is not None
    if (green_given and (policy is None or state != "review")) or (
        test_report is not None and (scope is None or state != "review")
    ):
        raise ExtensionError(
            "invalid_args", "test evidence belongs to a protected review submission"
        )
    if state != "review" or (policy is None and scope is None):
        return
    require_claim(call, ticket)
    assert call.managed is not None
    actor, attempt = call.caller.name, call.managed.attempt.attempt_id
    if policy is not None:
        commit = _pin(policy.repository, candidate or "")
        base = _effective_base(call.db, ticket, policy)
        if not _descends(policy.repository, base, commit):
            raise ExtensionError("conflict", "implementation candidate must descend from its base")
        green = _checked_report(green_report, test=False)
        call.db.execute(
            "INSERT OR REPLACE INTO board_green_reports VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ticket, actor, attempt, base, commit, green.text("command"), green.text("details")),
        )
        return
    assert scope is not None
    test = _checked_report(test_report, test=True)
    commit = _pin(scope.policy.repository, test.text("commit"))
    base = scope.base(call.db)
    _check_test_diff(scope, base, commit)
    call.db.execute(
        "INSERT OR REPLACE INTO board_test_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ticket,
            actor,
            attempt,
            base,
            commit,
            test.text("command"),
            test.choice("result", ["red", "green"]),
            test.text("details"),
        ),
    )


def _check_test_diff(scope: _TestScope, base: str, commit: str) -> set[str]:
    repo = scope.policy.repository
    if not _descends(repo, base, commit):
        raise ExtensionError("conflict", "test commit must descend from the requested revision")
    changed = _changes(repo, base, commit)
    if any(not _owns(path, scope.policy.test_paths) for path in changed):
        raise ExtensionError("conflict", "test writer changed files outside the owned test paths")
    return changed


def _test_report(db: sqlite3.Connection, ticket: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = db.execute(
        "SELECT * FROM board_test_reports WHERE ticket=?", (ticket,)
    ).fetchone()
    return row


def _red_exception(db: sqlite3.Connection, ticket: str, commit: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = db.execute(
        "SELECT reason FROM board_red_exceptions WHERE ticket=? AND commit_sha=?", (ticket, commit)
    ).fetchone()
    return row


def _require_test_report(
    db: sqlite3.Connection, task: sqlite3.Row, scope: _TestScope
) -> tuple[str, set[str]]:
    report = _test_report(db, task["id"])
    if (
        report is None
        or report["actor"] != scope.policy.test_writer
        or task["assignee"] != report["actor"]
        or (task["state"] == "review" and task["attempt_id"] != report["attempt"])
    ):
        raise ExtensionError("conflict", "test writer must claim and report this test handoff")
    commit = report["commit_sha"]
    base = scope.base(db)
    if report["base_commit"] != base:
        raise ExtensionError(
            "conflict", "test report baseline is stale; report against the current base"
        )
    changed = _check_test_diff(scope, base, commit)
    if (
        scope.initial
        and (report["result"] != "red" or not changed)
        and _red_exception(db, task["id"], commit) is None
    ):
        raise ExtensionError(
            "conflict", "RED evidence or an explicit operator exception is required"
        )
    if not scope.initial and not changed:
        raise ExtensionError("conflict", "the test handoff commit must contain a test change")
    return str(commit), changed


def allow_red_exception(call: HumanCall) -> dict[str, object]:
    from mz_relay.ext import board_data as data

    args = data.board_args(call.args, {"id", "commit", "reason"})
    with data.transaction(call.db):
        ticket, reason = args.text("id"), args.text("reason")
        task = _task(call.db, ticket)
        scope, report = _test_scope(call.db, ticket), _test_report(call.db, ticket)
        if (
            scope is None
            or not scope.initial
            or report is None
            or task["state"] != "review"
            or report["attempt"] != task["attempt_id"]
            or not data.project_open(call.db, task["project"])
        ):
            raise ExtensionError(
                "conflict", "RED exception requires an initial test report in review"
            )
        if args.text("commit") != report["commit_sha"]:
            raise ExtensionError("conflict", "RED exception must match the current test commit")
        if report["base_commit"] != scope.base(call.db):
            raise ExtensionError(
                "conflict", "RED exception requires a test report on the current base"
            )
        if _red_exception(call.db, ticket, report["commit_sha"]) is not None:
            raise ExtensionError("conflict", "this RED exception already has a recorded reason")
        call.db.execute(
            "INSERT OR REPLACE INTO board_red_exceptions VALUES (?, ?, ?)",
            (ticket, report["commit_sha"], reason),
        )
        data.add_event(
            call.db, ticket, call.now, "user", "red_exception", f"{report['commit_sha']} {reason}"
        )
    return {"text": f"recorded RED exception for {ticket}"}


def _required_test_commits(
    db: sqlite3.Connection, ticket: str, policy: AcceptancePolicy
) -> list[tuple[str, set[str]]]:
    handoffs: list[tuple[str | None, str | None]] = [(policy.red_ticket, None)]
    handoffs.extend(
        (row["test_ticket"], row["candidate_commit"])
        for row in db.execute(
            "SELECT * FROM board_test_requests WHERE ticket=? ORDER BY id", (ticket,)
        )
    )
    commits = []
    for test_ticket, requested_base in handoffs:
        if test_ticket is None:
            raise ExtensionError("conflict", "link the pending test handoff before acceptance")
        test = _task(db, test_ticket)
        if test["state"] != "done":
            raise ExtensionError("conflict", "test handoff must be reviewed before acceptance")
        scope = _TestScope(policy, ticket, requested_base)
        commits.append(_require_test_report(db, test, scope))
    return commits


def _check_candidate(
    policy: AcceptancePolicy, base: str, candidate: str, test_commits: list[tuple[str, set[str]]]
) -> None:
    expected_tests: dict[str, str] = {}
    repo = policy.repository
    for commit, changed in test_commits:
        if not _descends(repo, commit, candidate):
            raise ExtensionError("conflict", "candidate must contain every reviewed test commit")
        for path in changed:
            previous = expected_tests.get(path)
            if previous is None or _descends(repo, previous, commit):
                expected_tests[path] = commit
            elif not _descends(repo, commit, previous):
                raise ExtensionError(
                    "conflict", "test writer must reconcile conflicting test commits"
                )
    for commit in set(expected_tests.values()):
        changed = _changes(repo, commit, candidate)
        if any(path in changed for path, source in expected_tests.items() if source == commit):
            raise ExtensionError(
                "conflict", "candidate changed approved tests outside the coder's owned paths"
            )
    difference = _changes(repo, base, candidate) - expected_tests.keys()
    if any(not _owns(path, policy.owned_paths) for path in difference):
        raise ExtensionError("conflict", "candidate changed files outside the coder's owned paths")


def require_done(db: sqlite3.Connection, ticket: str, approval: ReviewApproval | None) -> None:
    policy, scope = _implementation(db, ticket), _test_scope(db, ticket)
    if policy is None and scope is None:
        return
    task = _task(db, ticket)
    if task["state"] == "done":
        return
    if task["state"] != "review":
        raise ExtensionError("conflict", "protected ticket must be in review before acceptance")
    if scope is not None:
        _require_test_report(db, task, scope)
        return
    assert policy is not None
    if approval is None or approval.actor != policy.reviewer or not approval.note.strip():
        raise ExtensionError(
            "not_allowed", "the selected reviewer must verify the owned paths and acceptance"
        )
    green = db.execute("SELECT * FROM board_green_reports WHERE ticket=?", (ticket,)).fetchone()
    if (
        green is None
        or task["assignee"] != policy.coder
        or task["attempt_id"] != green["attempt"]
        or approval.candidate_commit != green["commit_sha"]
    ):
        raise ExtensionError(
            "conflict", "review must match the coder's current candidate and GREEN report"
        )
    candidate = _pin(policy.repository, approval.candidate_commit)
    base = _effective_base(db, ticket, policy)
    if base != green["base_commit"]:
        raise ExtensionError(
            "conflict", "candidate baseline is stale; submit against the current base"
        )
    _check_candidate(policy, base, candidate, _required_test_commits(db, ticket, policy))


def evidence(db: sqlite3.Connection, ticket: str) -> dict[str, object]:
    policy, scope = _implementation(db, ticket), _test_scope(db, ticket)
    if policy is None and scope is None:
        return {}
    try:
        baseline: dict[str, object] = {"base_commit": claim_baseline(db, ticket)}
    except ExtensionError as error:
        baseline = {"base_commit": None, "baseline_blocker": error.message}
    if policy is not None:
        green = db.execute(
            "SELECT actor, base_commit, commit_sha AS commit_id, command, details "
            "FROM board_green_reports WHERE ticket=?",
            (ticket,),
        ).fetchone()
        requests = db.execute(
            "SELECT id AS request_id, actor, candidate_commit, expected_behavior, test_ticket "
            "FROM board_test_requests WHERE ticket=? ORDER BY id",
            (ticket,),
        ).fetchall()
        return {
            "role": "implementation",
            **baseline,
            "owned_paths": list(policy.owned_paths),
            "test_paths": list(policy.test_paths),
            "coder": policy.coder,
            "test_writer": policy.test_writer,
            "reviewer": policy.reviewer,
            "red_ticket": policy.red_ticket,
            "requests": [dict(row) for row in requests],
            "green_report": dict(green) if green is not None else None,
        }
    assert scope is not None
    report = _test_report(db, ticket)
    exception = None if report is None else _red_exception(db, ticket, report["commit_sha"])
    return {
        "role": "red" if scope.initial else "follow_up_test",
        **baseline,
        "test_writer": scope.policy.test_writer,
        "test_report": None
        if report is None
        else {
            "commit": report["commit_sha"],
            "base_commit": report["base_commit"],
            "actor": report["actor"],
            "command": report["command"],
            "result": report["result"],
            "details": report["details"],
        },
        "red_exception": exception["reason"] if exception is not None else None,
    }
