"""The board: per-project task lists that agents post to, claim, report on and review."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Sequence

from mz_relay.ext import board_data as data
from mz_relay.ext import board_handoff, board_observation, board_planner, board_watchers, item_links
from mz_relay.ext.board_admin import BoardAdmin
from mz_relay.ext.board_data import board_args
from mz_relay.ext.board_review_request import REVIEWER_ROLE, request_review
from mz_relay.extensions import (
    ExtArgs,
    ExtensionError,
    ExtTool,
    HumanAction,
    ToolCall,
    object_schema,
)
from mz_relay.human_decisions import DECISION_EVENT_SOURCE
from mz_relay.ids import valid_id
from mz_relay.managed import schedule_board
from mz_relay.managed.contracts import WorkerAction
from mz_relay.managed.team_data import pool_allows_work
from mz_relay.roster import MANAGED_PREFIX, AgentSpec, PlannerScope, ToolMode
from mz_relay.store import WORK_EVENT_SOURCE, Event

log = logging.getLogger(__name__)

OPEN_CAP = 50

_STR = {"type": "string"}
_TASK_ID = {"type": "string", "description": "Task id such as web-3."}
_PROJECT = {"type": "string", "description": "Project name such as web."}
_POSITIVE_INT = {"type": "integer", "minimum": 1}


class Board:
    name = "board"
    schema_version = 16

    def __init__(self) -> None:
        self._admin = BoardAdmin()

    def migrate(self, db: sqlite3.Connection, from_version: int) -> None:
        if from_version == 12:
            db.execute(f"ALTER TABLE tasks ADD COLUMN {data.LINKS_COLUMN}")
        if from_version in (12, 13):
            board_observation.migrate_event_tracking(db)
            board_watchers.migrate(db)
        if from_version in (12, 13, 14):
            board_handoff.migrate(db)
            return
        if from_version == 15:
            board_handoff.migrate_panels(db)
            return
        if from_version:
            raise RuntimeError("Board zone schema requires a new Board database")
        for statement in (*data.SCHEMA, *data.RESERVATION_SCHEMA, data.STATIC_WAKE_ORDER_INDEX):
            db.execute(statement)
        board_observation.migrate(db)
        board_planner.migrate_origin(db)
        board_watchers.migrate(db)
        board_handoff.migrate(db)

    def tools(self) -> Sequence[ExtTool]:
        return [
            ExtTool(
                "list",
                "Without project: the board projects you can see. With project: its tasks, "
                "ready ones marked; filter by state or your own. A managed worker can pass "
                "assignment=true to read its exact startup ticket.",
                object_schema(
                    {
                        "project": _PROJECT,
                        "state": {"enum": list(data.STATES)},
                        "mine": {"type": "boolean"},
                        "assignment": {"type": "boolean"},
                    }
                ),
                mutates=False,
                handler=self.list_tasks,
            ),
            ExtTool(
                "get",
                "Read a ticket, its links, recent workflow events and a page of comments. "
                "Pass comments_before from the response to read older comments.",
                object_schema(
                    {"id": _TASK_ID, "comments_before": {"type": "integer", "minimum": 1}}, ["id"]
                ),
                mutates=False,
                handler=self.get,
            ),
            ExtTool(
                "post",
                "Post a task to a project. Acceptance criteria are required: how is done checked?",
                object_schema(
                    {
                        "project": _PROJECT,
                        "title": _STR,
                        "body": _STR,
                        "acceptance": _STR,
                        "priority": {
                            "type": "integer",
                            "minimum": data.PRIORITY_MIN,
                            "maximum": data.PRIORITY_MAX,
                        },
                        "depends_on": {"type": "array", "items": _TASK_ID},
                        "links": item_links.LINKS_SCHEMA,
                    },
                    ["project", "title", "body", "acceptance"],
                ),
                mutates=True,
                handler=self.post,
            ),
            ExtTool(
                "reservation",
                "Read your next reserved ticket ID, or pass the exact operation ID.",
                object_schema({"operation_id": _STR}),
                mutates=False,
                handler=self.reservation,
            ),
            ExtTool(
                "planner_notices",
                "Read pending Board notices for your configured project. Acknowledge each by ID.",
                object_schema({}),
                mutates=False,
                handler=self.planner_notices,
                planner_only=True,
            ),
            ExtTool(
                "planner_ack",
                "Acknowledge an exact Board notice from board_planner_notices.",
                object_schema({"ticket_id": _TASK_ID, "id": _STR}, ["ticket_id", "id"]),
                mutates=False,
                handler=self.planner_ack,
                planner_only=True,
            ),
            ExtTool(
                "planner_edit",
                "Revise an open, unheld ticket in your planner project and record the reason.",
                object_schema(
                    {
                        "id": _TASK_ID,
                        "expected_version": _POSITIVE_INT,
                        "reason": _STR,
                        "title": _STR,
                        "body": _STR,
                        "acceptance": _STR,
                        "priority": {
                            "type": "integer",
                            "minimum": data.PRIORITY_MIN,
                            "maximum": data.PRIORITY_MAX,
                        },
                        "depends_on": {
                            "type": "array",
                            "items": _TASK_ID,
                            "maxItems": board_planner.EDIT_DEP_LIMIT,
                        },
                    },
                    ["id", "expected_version", "reason"],
                ),
                mutates=True,
                handler=board_planner.edit,
                planner_only=True,
            ),
            ExtTool(
                "planner_handoff",
                "Reserve a ready ticket for an exact static worker. Uses the revision and "
                "generation from your notice or edit. Supply the bound approval when required.",
                object_schema(
                    {
                        "id": _TASK_ID,
                        "expected_version": _POSITIVE_INT,
                        "ready_generation": _POSITIVE_INT,
                        "worker": _STR,
                        "decision_id": _POSITIVE_INT,
                    },
                    ["id", "expected_version", "ready_generation", "worker"],
                ),
                mutates=True,
                handler=board_planner.handoff,
                planner_only=True,
            ),
            ExtTool(
                "planner_review",
                "Ask one eligible worker to independently review a ticket in review. "
                "Pass the version from the planner notice and the exact reviewer name or ID.",
                object_schema(
                    {"id": _TASK_ID, "expected_version": _POSITIVE_INT, "worker": _STR},
                    ["id", "expected_version", "worker"],
                ),
                mutates=True,
                handler=request_review,
                planner_only=True,
            ),
            ExtTool(
                "claim",
                "Take a ready task: by id, or the top ready task of a project. Your claim holds "
                f"{data.LEASE_S // 60} minutes. Board calls other than comments renew it.",
                object_schema({"id": _TASK_ID, "project": _PROJECT}),
                mutates=True,
                handler=self.claim,
            ),
            ExtTool(
                "update",
                "Report on a task you hold: add a note or links, hand it to review, or release it.",
                object_schema(
                    {
                        "id": _TASK_ID,
                        "note": _STR,
                        "state": {"enum": ["review", "open"]},
                        "links": item_links.LINKS_SCHEMA,
                        "candidate_commit": board_handoff.COMMIT_SCHEMA,
                        "green_report": board_handoff.GREEN_REPORT_SCHEMA,
                        "test_report": board_handoff.TEST_REPORT_SCHEMA,
                    },
                    ["id"],
                ),
                mutates=True,
                handler=self.update,
            ),
            ExtTool(
                "request_test",
                "Record a test handoff for a planned implementation ticket you hold. "
                "Send the returned request ID and details to your orchestrator through Relay.",
                object_schema(
                    {
                        "id": _TASK_ID,
                        "candidate_commit": board_handoff.COMMIT_SCHEMA,
                        "expected_behavior": _STR,
                    },
                    ["id", "candidate_commit", "expected_behavior"],
                ),
                mutates=True,
                handler=self.request_test,
            ),
            ExtTool(
                "comment",
                "Add a comment to a ticket in a project you can write to, regardless of holder.",
                object_schema(
                    {
                        "id": _TASK_ID,
                        "comment": {"type": "string", "maxLength": data.LIMITS["comment"]},
                    },
                    ["id", "comment"],
                ),
                mutates=True,
                handler=self.comment,
            ),
            ExtTool(
                "watch",
                "Add or remove an agent watcher for a ticket you can write to.",
                object_schema(
                    {"id": _TASK_ID, "watcher": _STR, "watching": {"type": "boolean"}},
                    ["id", "watcher", "watching"],
                ),
                mutates=True,
                handler=board_watchers.change,
            ),
            ExtTool(
                "watcher_notices",
                "Read your pending ticket watcher notices. Read each ticket with board_get.",
                object_schema({}),
                mutates=False,
                handler=board_watchers.notices,
            ),
            ExtTool(
                "watcher_ack",
                "Acknowledge a handled ticket watcher notice by its numeric ID.",
                object_schema({"notice_id": _POSITIVE_INT}, ["notice_id"]),
                mutates=False,
                handler=board_watchers.acknowledge,
            ),
            ExtTool(
                "review",
                "Submit an approval or rejection. A panel verdict requires the pinned candidate, "
                "review round, and a note. Panel outcomes are published after every verdict.",
                object_schema(
                    {
                        "id": _TASK_ID,
                        "decision": {"enum": ["approve", "reject"]},
                        "note": _STR,
                        "candidate_commit": board_handoff.COMMIT_SCHEMA,
                        "review_round": _POSITIVE_INT,
                    },
                    ["id", "decision"],
                ),
                mutates=True,
                handler=self.review,
            ),
        ]

    def human_actions(self) -> Sequence[HumanAction]:
        return self._admin.actions()

    def brief(self, caller: AgentSpec) -> str:
        if caller.tools is ToolMode.READ_ONLY:
            return "board: tasks per project; read them with board_list and board_get."
        line = (
            "board: tasks per project. Check board_list before starting work and board_claim "
            f"a task before working on it; a claim lapses after {data.LEASE_S // 60} minutes "
            "without a renewing board call. Use board_comment to discuss any ticket you can "
            "write to. Report with board_update and hand it to review once its acceptance "
            "criteria hold."
        )
        if caller.role == REVIEWER_ROLE:
            line += " As reviewer, approve or reject tasks in review with board_review."
        if caller.name.startswith(MANAGED_PREFIX):
            line += " First check board_list with assignment=true for your exact assigned ticket."
        return line

    def on_event(self, db: sqlite3.Connection, event: Event, now: float) -> None:
        # Decision, report, and comment updates leave Board leases alone.
        if event.kind == "ext" and (
            event.source in (DECISION_EVENT_SOURCE, WORK_EVENT_SOURCE)
            or (event.source == self.name and event.status == "comment")
        ):
            return
        # Other relay activity is a tick; leases need no thread of their own.
        with data.transaction(db):
            data.reclaim(db, now)

    def list_tasks(self, call: ToolCall) -> dict[str, object]:
        args = board_args(call.args, {"project", "state", "mine", "assignment"})
        if args.flag("assignment"):
            if set(call.args) != {"assignment"}:
                raise ExtensionError("invalid_args", "assignment takes no other Board filters")
            scope = call.managed
            if scope is None:
                raise ExtensionError("not_allowed", "assignment requires a managed attempt")
            data.require_managed(call, scope.project, WorkerAction.CLAIM)
            task = data.live_wake_ticket(call.db, scope.attempt)
            if task is not None:
                return {"text": f"Assigned ticket: {task['id']}", "id": task["id"]}
            scheduled = schedule_board.assignment(call.db, scope.attempt)
            if scheduled is None:
                return {"text": "No pending Board assignment.", "id": None}
            return {
                "text": f"Scheduled ticket: {scheduled['id']} (run {scheduled['run_id']}, "
                f"generation {scheduled['generation']})",
                "id": scheduled["id"],
                "run_id": scheduled["run_id"],
                "generation": scheduled["generation"],
            }
        project = args.optional_text("project")
        with data.transaction(call.db):
            self._tick(call)
            if project is None:
                text = self._project_lines(call)
            else:
                if call.managed is not None and call.managed.project != project:
                    raise data.not_found(f"project {project}")
                text = self._task_lines(call.db, call.caller, project, args)
            return self._answer(call, text)

    def get(self, call: ToolCall) -> dict[str, object]:
        args = board_args(call.args, {"id", "comments_before"})
        task_id = args.text("id")
        before = (
            args.integer("comments_before", 1, 1, 2**63 - 1)
            if "comments_before" in call.args
            else None
        )
        with data.transaction(call.db):
            self._tick(call)
            task = data.task_for(call, task_id, "read")
            text = data.task_text(
                call.db, task, call.now, scoped=call.managed is not None, comments_before=before
            )
            links = item_links.load_links(task["links"])
            watchers = board_watchers.membership(call.db, task_id)
            if watchers:
                text += "\n\nWatchers: " + ", ".join(watchers)
            handoff = board_handoff.evidence(call.db, task_id)
            if handoff:
                text += "\n\nTest handoff evidence\n" + json.dumps(handoff, indent=2)
                return self._answer(
                    call, text, links=links, watchers=watchers, test_handoff=handoff
                )
            return self._answer(call, text, links=links, watchers=watchers)

    def post(self, call: ToolCall) -> dict[str, object]:
        if call.managed is not None:
            raise ExtensionError("not_allowed", "managed workers cannot post tickets")
        args = board_args(
            call.args, {"project", "title", "body", "acceptance", "priority", "depends_on", "links"}
        )
        project = args.text("project")
        links = item_links.parse_links(call.args.get("links", []))
        db, me = call.db, call.caller
        with data.transaction(db):
            self._tick(call)
            data.require(db, me, project, "write")
            item_links.ensure_targets(db, project, links)
            active = db.execute(
                f"SELECT count(*) FROM tasks JOIN projects p ON tasks.project=p.name "
                f"WHERE tasks.creator = ? AND p.zone = ? AND tasks.state IN {data.ACTIVE}",
                (me.name, me.zone),
            ).fetchone()[0]
            if active >= OPEN_CAP:
                raise ExtensionError(
                    "cap_reached", f"{me.name} has {active} unfinished tasks, the cap is {OPEN_CAP}"
                )
            deps = [data.task_for(call, dep, "read")["id"] for dep in args.strings("depends_on")]
            n = db.execute(
                "SELECT coalesce(max(n), 0) + 1 FROM tasks WHERE project = ?", (project,)
            ).fetchone()[0]
            task_id = f"{project}-{n}"
            db.execute(
                "INSERT INTO tasks(id, project, n, title, body, acceptance, state, priority, "
                "creator, created_at, updated_at, links) "
                "VALUES(?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)",
                (
                    task_id,
                    project,
                    n,
                    args.text("title"),
                    args.text("body"),
                    args.text("acceptance"),
                    args.integer("priority", 0, data.PRIORITY_MIN, data.PRIORITY_MAX),
                    me.name,
                    call.now,
                    call.now,
                    item_links.dump_links(links),
                ),
            )
            db.executemany(
                "INSERT INTO task_deps(task, depends_on) VALUES(?, ?)", [(task_id, d) for d in deps]
            )
            data.add_event(db, task_id, call.now, me.name, "posted")
            log.info("%s posted %s", me.name, task_id)
            waits = f", waiting on {', '.join(deps)}" if deps else ""
            return self._answer(call, f"posted {task_id}{waits}", id=task_id)

    def reservation(self, call: ToolCall) -> dict[str, object]:
        args = board_args(call.args, {"operation_id"})
        operation = args.optional_text("operation_id")
        if operation is not None and not valid_id(operation):
            raise ExtensionError("invalid_args", "invalid Board reservation operation ID")
        reserved = next(
            (
                item
                for item in data.static_reservations(call.db, call.caller, operation_id=operation)
                if board_planner.admits_origin(
                    call.db,
                    item["operation_id"],
                    call.permits_handoff,
                    static_agents=call.static_agents,
                )
            ),
            None,
        )
        text = "no ready reservation" if reserved is None else f"reserved {reserved['ticket_id']}"
        return {"text": text, "reservation": reserved}

    def planner_notices(self, call: ToolCall) -> dict[str, object]:
        board_args(call.args, set())
        scope = self._planner_scope(call)
        result = {"notices": board_observation.notices(call.db, scope, zone=call.caller.zone)}
        return {**result, "text": json.dumps(result)}

    def planner_ack(self, call: ToolCall) -> dict[str, object]:
        args = ExtArgs(call.args, {"ticket_id", "id"}, {"ticket_id": 52, "id": 64})
        ticket_id, notice_id = args.text("ticket_id"), args.text("id")
        with data.transaction(call.db):
            scope = self._planner_scope(call)
            acknowledged = board_observation.acknowledge(
                call.db, scope, ticket_id, notice_id, zone=call.caller.zone
            )
        result = {"acknowledged": acknowledged}
        return {**result, "text": json.dumps(result)}

    @staticmethod
    def _planner_scope(call: ToolCall) -> PlannerScope:
        scope = call.planner
        if scope is None or not board_observation.allows_feed(call.db, scope, call.caller):
            raise ExtensionError("not_allowed", "planner notice feed is not available")
        return scope

    def claim(self, call: ToolCall) -> dict[str, object]:
        args = board_args(call.args, {"id", "project"})
        task_id, project = args.optional_text("id"), args.optional_text("project")
        if (task_id is None) == (project is None):
            raise ExtensionError("invalid_args", "claim takes either id or project")
        db, me = call.db, call.caller
        with data.transaction(db):
            self._tick(call, WorkerAction.CLAIM)
            draining = call.managed is not None and not pool_allows_work(db, me.name)
            if draining and task_id is None:
                raise ExtensionError("conflict", "managed pool worker is draining")
            if task_id is not None:
                task = data.task_for(call, task_id, "write")
                static = call.managed is None and not data.managed_project(db, task["project"])
                if static and data.retire_ineligible_reservations(
                    db, call.static_agents, call.now, ticket_id=task_id
                ):
                    task = data.any_task(db, task_id)
                if task["designated_worker"] not in (None, me.name):
                    raise ExtensionError("conflict", f"{task_id} is designated for another worker")
                if task["state"] != "open":
                    holder = f" by {task['assignee']}" if task["assignee"] else ""
                    raise ExtensionError("conflict", f"{task_id} is {task['state']}{holder}")
                if not data.ready(db, task_id):
                    raise ExtensionError("conflict", f"{task_id} waits on unfinished dependencies")
                if draining and not data.has_admitted_dispatch(db, task, call.managed):
                    raise ExtensionError("conflict", "managed pool worker is draining")
            else:
                if call.managed is not None and call.managed.project != project:
                    raise data.not_found(f"project {project}")
                data.require(db, me, str(project), "write")
                static = call.managed is None and not data.managed_project(db, str(project))
                if static:
                    data.retire_ineligible_reservations(
                        db, call.static_agents, call.now, project=project
                    )
                top = (
                    data.live_wake_ticket(db, call.managed.attempt)
                    if call.managed is not None
                    else None
                )
                if top is None and call.managed is not None:
                    top = schedule_board.assignment(db, call.managed.attempt)
                if top is None:
                    top = data.top_ready(db, str(project), me.name, call.managed)
                if top is None:
                    return self._answer(call, f"no ready task in {project}")
                task = top
            board_handoff.require_claim(call, task["id"])
            if not data.claim_is_eligible(db, task, me.name, call.managed):
                raise ExtensionError(
                    "not_allowed", "a planned ticket requires its admitted dispatch"
                )
            baseline = board_handoff.claim_baseline(db, task["id"])
            reservation = data.require_wake_claim(
                db, task["id"], call.managed.attempt if call.managed is not None else None
            )
            if task["designated_worker"] == me.name and call.managed is None:
                static_reservation = db.execute(
                    "SELECT operation_id FROM static_reservations WHERE ticket_id=? AND active=1",
                    (task["id"],),
                ).fetchone()
                if static_reservation is not None and not board_planner.admits_origin(
                    db,
                    static_reservation["operation_id"],
                    call.permits_handoff,
                    static_agents=call.static_agents,
                ):
                    raise ExtensionError("not_allowed", "planner reservation authority changed")
            schedule_board.claim(db, task, me.name, self._attempt_id(call), call.now)
            claimed = db.execute(
                "UPDATE tasks SET state = 'in_progress', assignee = ?, attempt_id = ?, "
                "lease_until = ?, version = version + 1, updated_at = ? "
                "WHERE id = ? AND version = ? AND state = 'open' AND attempt_id IS NULL "
                "AND (designated_worker IS NULL OR designated_worker = ?)",
                (
                    me.name,
                    self._attempt_id(call),
                    call.now + data.LEASE_S,
                    call.now,
                    task["id"],
                    task["version"],
                    me.name,
                ),
            ).rowcount
            if not claimed:
                raise ExtensionError("conflict", f"{task['id']} changed while claiming; try again")
            if reservation is not None:
                data.record_wake_claim(db, reservation)
            if static:
                data.retire_static_reservation(db, task["id"])
            data.add_event(db, task["id"], call.now, me.name, "claimed")
            log.info("%s claimed %s", me.name, task["id"])
            text = f"claimed {task['id']}: {task['title']}\nacceptance: {task['acceptance']}"
            if baseline is not None:
                text += f"\npinned work baseline: {baseline}"
            return self._answer(call, text, id=task["id"])

    def update(self, call: ToolCall) -> dict[str, object]:
        args = board_args(
            call.args,
            {"id", "note", "state", "links", "candidate_commit", "green_report", "test_report"},
        )
        note = args.optional_text("note")
        state = args.optional_choice("state", ["review", "open"])
        links = item_links.parse_links(call.args.get("links", []))
        if note is None and state is None and not links:
            raise ExtensionError("invalid_args", "update needs a note, a state or links")
        db, me = call.db, call.caller
        with data.transaction(db):
            self._tick(call, WorkerAction.UPDATE)
            task = data.task_for(call, args.text("id"), "write")
            attempt_id = self._attempt_id(call)
            if (
                task["state"] != "in_progress"
                or task["assignee"] != me.name
                or task["attempt_id"] != attempt_id
            ):
                raise ExtensionError("conflict", f"{task['id']} is not in progress with you")
            board_handoff.record_submission(
                call,
                task["id"],
                state=state,
                candidate=args.optional_text("candidate_commit"),
                green_report=call.args.get("green_report"),
                test_report=call.args.get("test_report"),
            )
            schedule_board.report(db, task["id"], me.name, attempt_id, state, note)
            if state is not None or (note is not None and attempt_id is not None):
                data.set_state(
                    db,
                    task["id"],
                    state or "in_progress",
                    call.now,
                    keep_assignee=state != "open",
                    expected=task if attempt_id is not None else None,
                )
            result = {"links": data.append_task_links(call, task, links)} if links else {}
            if note is not None:
                data.add_event(db, task["id"], call.now, me.name, "note", note)
            if state == "review":
                data.add_event(db, task["id"], call.now, me.name, "to_review")
                board_handoff.open_panel_round(db, task["id"])
            elif state == "open":
                data.add_event(db, task["id"], call.now, me.name, "released")
            return self._answer(
                call, f"updated {task['id']}" + (f": now {state}" if state else ""), **result
            )

    def request_test(self, call: ToolCall) -> dict[str, object]:
        args = board_args(call.args, {"id", "candidate_commit", "expected_behavior"})
        with data.transaction(call.db):
            self._tick(call, WorkerAction.UPDATE)
            task = data.task_for(call, args.text("id"), "write")
            request_id = board_handoff.request_test(call, task)
            return self._answer(
                call,
                f"recorded test handoff request {request_id} for {task['id']}",
                request_id=request_id,
            )

    def comment(self, call: ToolCall) -> dict[str, object]:
        args = board_args(call.args, {"id", "comment"})
        task_id, comment = args.text("id"), args.text("comment")
        with data.transaction(call.db):
            task = data.task_for(call, task_id, "write")
            # The usual Board tick renews claims. Comments only append to history.
            data.require_managed(call, task["project"], None, write=True)
            data.add_event(call.db, task_id, call.now, call.caller.name, "comment", comment)
            log.info("%s commented on %s", call.caller.name, task_id)
            return self._answer(call, f"commented on {task_id}", id=task_id)

    def review(self, call: ToolCall) -> dict[str, object]:
        args = board_args(call.args, {"id", "decision", "note", "candidate_commit", "review_round"})
        decision = args.choice("decision", ["approve", "reject"])
        note = args.optional_text("note")
        candidate = args.optional_text("candidate_commit")
        review_round = (
            args.integer("review_round", 0, 1, 2**63 - 1) if "review_round" in call.args else 0
        )
        db, me = call.db, call.caller
        if call.managed is None and me.role != REVIEWER_ROLE:
            raise ExtensionError(
                "not_allowed", f"only an agent with role {REVIEWER_ROLE!r} reviews"
            )
        if decision == "reject" and note is None:
            raise ExtensionError("invalid_args", "a rejection needs a note saying what is missing")
        with data.transaction(db):
            self._tick(call, WorkerAction.REVIEW)
            task = data.task_for(call, args.text("id"), "write")
            if task["state"] != "review" and review_round == 0:
                raise ExtensionError("conflict", f"{task['id']} is {task['state']}, not in review")
            if not data.reviewer_is_independent(db, task, me.name):
                raise ExtensionError("not_allowed", f"{me.name} cannot review its own work")
            approval = board_handoff.ReviewApproval(me.name, candidate or "", note or "")
            progress = board_handoff.record_panel_vote(
                call, task, board_handoff.PanelVote(approval, review_round, decision)
            )
            if progress is not None:
                if progress.replay or progress.outcome is None:
                    return self._answer(
                        call,
                        f"recorded panel verdict for {task['id']}; {progress.pending} pending",
                        pending=progress.pending,
                        outcome=progress.outcome,
                    )
                decision = progress.outcome
                note = (
                    "The review panel requested changes. Read the published reviews on this ticket."
                    if decision == "reject"
                    else "All panel reviewers approved the pinned candidate."
                )
            if task["state"] != "review":
                raise ExtensionError("conflict", f"{task['id']} is {task['state']}, not in review")
            if decision == "approve":
                try:
                    schedule_board.approve(db, task, me.name, call.now)
                    data.set_state(
                        db, task["id"], "done", call.now, keep_assignee=True, approval=approval
                    )
                except ExtensionError as error:
                    if progress is None or error.code != "conflict":
                        raise
                    raise ExtensionError(
                        "conflict",
                        f"{error.message}. Submit a rejection to return the ticket for rework.",
                    ) from error
                if candidate is not None:
                    data.add_event(
                        db, task["id"], call.now, me.name, "reviewed_candidate", candidate
                    )
            elif data.can_resume_claim(db, task, call.static_agents):
                db.execute(
                    "UPDATE tasks SET state = 'in_progress', lease_until = ?, "
                    "version = version + 1, updated_at = ? WHERE id = ?",
                    (call.now + data.LEASE_S, call.now, task["id"]),
                )
                data.add_notice(
                    db,
                    task["project"],
                    str(task["assignee"]),
                    f"{task['id']} came back from review: {note}",
                )
            else:
                data.set_state(db, task["id"], "open", call.now, keep_assignee=False)
                if progress is not None and task["assignee"] is not None:
                    data.add_notice(
                        db,
                        task["project"],
                        str(task["assignee"]),
                        f"{task['id']} came back from review: {note}",
                    )
            if decision == "reject":
                schedule_board.reject(db, task["id"])
            data.add_event(db, task["id"], call.now, me.name, decision, note)
            log.info("%s %sd %s", me.name, decision, task["id"])
            if progress is not None:
                assert note is not None
                return self._answer(call, note, pending=0, outcome=decision)
            return self._answer(call, f"{decision}d {task['id']}")

    def _tick(self, call: ToolCall, action: WorkerAction | None = None) -> None:
        scope = call.managed
        project = "" if scope is None else scope.project
        grants = data.require_managed(call, project, action)
        data.reclaim(call.db, call.now)
        if scope is None:
            data.renew_static_claims(call.db, call.caller, call.now)
        elif (
            grants is not None
            and scope.permits(WorkerAction.CLAIM)
            and WorkerAction.CLAIM in grants.actions
            and data.project_open(call.db, project)
        ):
            call.db.execute(
                "UPDATE tasks SET lease_until = max(lease_until, ?) WHERE "
                "project = ? AND assignee = ? AND attempt_id = ? AND state = 'in_progress'",
                (call.now + data.LEASE_S, project, call.caller.name, scope.attempt.attempt_id),
            )

    @staticmethod
    def _attempt_id(call: ToolCall) -> str | None:
        return None if call.managed is None else call.managed.attempt.attempt_id

    def _answer(self, call: ToolCall, text: str, **extra: object) -> dict[str, object]:
        """The tool text, with the caller's pending notices appended and cleared."""
        sql = "FROM notices WHERE agent = ? AND project IN (SELECT name FROM projects WHERE zone=?)"
        params: tuple[str, ...] = (call.caller.name, call.caller.zone)
        if call.managed is not None:
            sql += " AND project = ?"
            params += (call.managed.project,)
        notices = call.db.execute(f"SELECT text {sql} ORDER BY id", params).fetchall()
        if notices:
            call.db.execute(f"DELETE {sql}", params)
            text += "\n\nboard notices:\n" + "\n".join(f"- {n['text']}" for n in notices)
        return {"text": text, **extra}

    def _project_lines(self, call: ToolCall) -> str:
        db, me = call.db, call.caller
        query = "SELECT name, title FROM projects WHERE zone = ?"
        params: tuple[str, ...] = (me.zone,)
        if call.managed is not None:
            query += " AND name = ?"
            params += (call.managed.project,)
        lines: list[str] = []
        for project in db.execute(query + " ORDER BY name", params):
            counts = dict(
                db.execute(
                    "SELECT state, count(*) FROM tasks WHERE project = ? GROUP BY state",
                    (project["name"],),
                ).fetchall()
            )
            summary = ", ".join(f"{counts.get(s, 0)} {s}" for s in data.ACTIVE)
            lines.append(f"- {project['name']}: {project['title']}; {summary}")
        return "board projects you can see:\n" + "\n".join(lines) if lines else "no board projects"

    def _task_lines(
        self, db: sqlite3.Connection, me: AgentSpec, project: str, args: ExtArgs
    ) -> str:
        data.require(db, me, project, "read")
        state = args.optional_choice("state", data.STATES)
        query = "SELECT * FROM tasks WHERE project = ? AND archived = 0"
        params: list[object] = [project]
        if state is not None:
            query += " AND state = ?"
            params.append(state)
        if args.flag("mine"):
            query += " AND assignee = ?"
            params.append(me.name)
        rows = db.execute(query + " ORDER BY priority DESC, n", params).fetchall()
        lines = []
        for task in rows:
            marks = [task["state"]]
            if (
                task["state"] == "open"
                and task["designated_worker"] in (None, me.name)
                and data.ready(db, task["id"])
            ):
                marks.append("ready")
            holder = f", with {task['assignee']}" if task["assignee"] else ""
            lines.append(
                f"- {task['id']} [{', '.join(marks)}] p{task['priority']} {task['title']}{holder}"
            )
        return f"{project}:\n" + "\n".join(lines) if lines else f"no matching tasks in {project}"


EXTENSION = Board()
