"""The board's user actions: projects, access and overriding any task, from the CLI or the UI."""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from mz_relay.ext import board_data as data
from mz_relay.ext.board_data import board_args
from mz_relay.extensions import ExtensionError, HumanAction, HumanCall
from mz_relay.ids import valid_id
from mz_relay.managed.contracts import AttemptRef, ProcessState
from mz_relay.roster import USER_NAME

log = logging.getLogger(__name__)

PROJECT_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")
PROJECT_PAGE_SIZE = 100
GRANT_LEVELS = (*data.ACCESS, "inherit")


@dataclass(frozen=True)
class BoardGrant:
    project: str
    agent: str | None
    access: str

    @classmethod
    def parse(cls, arguments: Mapping[str, object]) -> BoardGrant:
        args = board_args(arguments, {"project", "agent", "access"})
        return cls(
            args.text("project"), args.optional_text("agent"), args.choice("access", GRANT_LEVELS)
        )

    def apply(self, db: sqlite3.Connection, *, actor: str, now: float) -> int | None:
        """Apply and audit a direct grant change in the caller's transaction."""
        if not db.in_transaction:
            raise ValueError("setting Board access requires a transaction")
        write_grant(db, self.project, self.agent, self.access, now=now, actor=actor)
        db.execute(
            "INSERT INTO board_access_changes(project, agent, access, actor, at) "
            "VALUES(?, ?, ?, ?, ?)",
            (self.project, self.agent, self.access, actor, now),
        )
        if not data.managed_project(db, self.project):
            return None
        # A stale team save must not overwrite the newer grant decision.
        row = db.execute(
            "UPDATE managed_projects SET revision=revision+1 WHERE project=? RETURNING revision",
            (self.project,),
        ).fetchone()
        return int(row[0])


def insert_project(
    db: sqlite3.Connection, name: str, title: str, now: float, *, access: str = "none"
) -> None:
    """Insert a board project in the caller's transaction."""
    if not isinstance(name, str) or PROJECT_RE.fullmatch(name) is None:
        raise ExtensionError("invalid_args", f"project name must match {PROJECT_RE.pattern}")
    board_args({"title": title}, {"title"}).text("title")
    if access not in data.ACCESS:
        raise ExtensionError("invalid_args", "invalid default project access")
    if db.execute("SELECT 1 FROM projects WHERE name = ?", (name,)).fetchone():
        raise ExtensionError("conflict", f"project {name} exists")
    db.execute(
        "INSERT INTO projects(name, title, default_access, created_at) VALUES(?, ?, ?, ?)",
        (name, title, access, now),
    )


def write_grant(
    db: sqlite3.Connection,
    project: str,
    agent: str | None,
    access: str,
    *,
    now: float | None = None,
    actor: str = USER_NAME,
) -> None:
    """Write a board grant in the caller's transaction."""
    args = board_args({"project": project, "agent": agent}, {"project", "agent"})
    args.text("project")
    args.optional_text("agent")
    if access not in GRANT_LEVELS:
        raise ExtensionError("invalid_args", "invalid project access")
    current = db.execute(
        "SELECT default_access, archived FROM projects WHERE name = ?", (project,)
    ).fetchone()
    if current is None:
        raise data.not_found(f"project {project}")
    if agent is None:
        static_grant_may_revoke = (
            not current["archived"] and current["default_access"] == "write" and access != "write"
        )
    else:
        static_grant_may_revoke = access != "write" and data.access(db, project, agent) == "write"
    if agent is None:
        if access == "inherit":
            raise ExtensionError("invalid_args", "the default access cannot inherit")
        db.execute("UPDATE projects SET default_access = ? WHERE name = ?", (access, project))
    elif access == "inherit":
        db.execute("DELETE FROM grants WHERE project = ? AND agent = ?", (project, agent))
    else:
        db.execute(
            "INSERT INTO grants(project, agent, access) VALUES(?, ?, ?) "
            "ON CONFLICT(project, agent) DO UPDATE SET access = excluded.access",
            (project, agent, access),
        )

    _retire_revoked_claims(
        db,
        project,
        time.time() if now is None else now,
        agent,
        actor=actor,
        static_grant_may_revoke=static_grant_may_revoke,
    )


def _retire_revoked_claims(
    db: sqlite3.Connection,
    project: str,
    now: float,
    agent: str | None = None,
    *,
    actor: str = USER_NAME,
    static_grant_may_revoke: bool = False,
) -> None:
    managed = data.managed_project(db, project)
    if not managed:
        rows = db.execute(
            "SELECT r.operation_id, r.ticket_id, r.worker FROM static_reservations r "
            "JOIN tasks t ON t.id=r.ticket_id AND t.designated_worker=r.worker "
            "WHERE t.project=? AND r.active=1 "
            "AND (? IS NULL OR r.worker=?)",
            (project, agent, agent),
        ).fetchall()
        for row in rows:
            if data.access(db, project, row["worker"]) != "write":
                data.retire_static_reservation(
                    db, row["ticket_id"], operation_id=row["operation_id"]
                )
                data.add_event(
                    db,
                    row["ticket_id"],
                    now,
                    actor,
                    "reservation_revoked",
                    f"{row['worker']} no longer has Board write access",
                )
    if not managed and not static_grant_may_revoke:
        return

    def lost_static_write(name: str) -> bool:
        if not static_grant_may_revoke:
            return False
        if agent is not None:
            return data.access(db, project, name) != "write"
        # An explicit override is unaffected by a demotion of the project default.
        override = db.execute(
            "SELECT 1 FROM grants WHERE project = ? AND agent = ?", (project, name)
        ).fetchone()
        return override is None

    query = (
        "SELECT * FROM tasks WHERE project = ? AND state IN ('open', 'in_progress', 'review') "
        "AND (state = 'in_progress' OR attempt_id IS NOT NULL OR designated_worker IS NOT NULL)"
    )
    params: tuple[str, ...] = (project,)
    if agent is not None:
        query += " AND (assignee = ? OR designated_worker = ?)"
        params += (agent, agent)
    tasks = db.execute(query, params).fetchall()
    for task in tasks:
        assignee = task["assignee"]
        if assignee is not None and (agent is None or assignee == agent):
            if task["attempt_id"] is not None:
                revoke = managed and not data.may_claim(db, project, assignee)
            else:
                revoke = task["state"] == "in_progress" and lost_static_write(assignee)
            if revoke:
                in_review = task["state"] == "review"
                data.set_state(
                    db,
                    task["id"],
                    "review" if in_review else "open",
                    now,
                    keep_assignee=in_review,
                )
                data.add_event(db, task["id"], now, actor, "claim_revoked")
        designated = task["designated_worker"]
        if designated is None or (agent is not None and designated != agent):
            continue
        revoke_designation = (
            not data.may_claim(db, project, designated)
            if managed
            else lost_static_write(designated)
        )
        if revoke_designation:
            db.execute(
                "UPDATE tasks SET designated_worker = NULL, version = version + 1 WHERE id = ?",
                (task["id"],),
            )


def designate_worker(
    db: sqlite3.Connection,
    project: str,
    ticket: str,
    worker_id: str,
    *,
    admit: Callable[[AttemptRef], None] | None = None,
) -> AttemptRef:
    """Designate an open ticket in the caller's board transaction."""
    from mz_relay.managed.team_data import current_attempt, pool_allows_work

    if not db.in_transaction:
        raise ValueError("designating a worker requires a board transaction")
    task = data.any_task(db, ticket)
    if task["project"] != project:
        raise data.not_found(f"task {ticket}")
    if task["state"] != "open":
        raise ExtensionError("conflict", f"{ticket} must be open to designate a worker")
    if not data.managed_project(db, project) or not data.may_claim(db, project, worker_id):
        raise ExtensionError("not_allowed", f"{worker_id} is not eligible to claim in {project}")
    if not pool_allows_work(db, worker_id):
        raise ExtensionError("conflict", "managed pool worker is draining")
    current = current_attempt(db, worker_id)
    if current is None or current.process_state not in (
        ProcessState.STARTING,
        ProcessState.RUNNING,
    ):
        raise ExtensionError("not_allowed", f"{worker_id} has no active attempt")
    if admit is not None:
        admit(current.ref)
    if task["designated_worker"] == worker_id:
        return current.ref
    if not db.execute(
        "UPDATE tasks SET designated_worker = ?, version = version + 1 "
        "WHERE id = ? AND state = 'open' AND version = ?",
        (worker_id, ticket, task["version"]),
    ).rowcount:
        raise ExtensionError("conflict", f"{ticket} changed while designating a worker")
    return current.ref


def commit_static_reservation(
    db: sqlite3.Connection,
    task: sqlite3.Row,
    reservation: data.StaticReservation,
    *,
    actor: str,
    now: float,
) -> None:
    if not db.in_transaction:
        raise ValueError("reserving a worker requires a Board transaction")
    ticket, worker = reservation["ticket_id"], reservation["worker"]
    if task["state"] != "open" or any(
        task[field] is not None for field in ("assignee", "attempt_id", "lease_until")
    ):
        raise ExtensionError("conflict", f"{ticket} must be open and unheld")
    if task["designated_worker"] is not None:
        raise ExtensionError("conflict", f"{ticket} is already designated")
    if not data.ready(db, ticket):
        raise ExtensionError("conflict", f"{ticket} waits on unfinished dependencies")
    db.execute(
        "UPDATE tasks SET designated_worker=?, version=version+1, updated_at=? WHERE id=?",
        (worker, now, ticket),
    )
    db.execute(
        "INSERT INTO static_reservations(operation_id,ticket_id,worker) VALUES(?,?,?)",
        (reservation["operation_id"], ticket, worker),
    )
    data.add_event(db, ticket, now, actor, "reserved", worker)


class BoardAdmin:
    def actions(self) -> Sequence[HumanAction]:
        return [
            HumanAction("create_project", self.create_project),
            HumanAction("archive_project", self.archive_project),
            HumanAction("archive_task", self.archive_task),
            HumanAction("restore_task", self.restore_task),
            HumanAction("set_access", self.set_access),
            HumanAction("move", self.move),
            HumanAction("reprioritize", self.reprioritize),
            HumanAction("reassign", self.reassign),
            HumanAction("reserve", self.reserve),
            HumanAction("revoke_reservation", self.revoke_reservation),
            HumanAction("repair_managed_reservation", self.repair_managed_reservation),
            HumanAction("approve", self.approve),
            HumanAction("cancel", self.cancel),
            HumanAction("overview", self.overview, mutates=False),
            HumanAction("projects", self.projects, mutates=False),
            HumanAction("task", self.task_detail, mutates=False),
        ]

    def create_project(self, call: HumanCall) -> dict[str, object]:
        args = board_args(call.args, {"name", "title", "default_access"})
        name = args.text("name")
        access = args.choice("default_access", data.ACCESS, "none")
        with data.transaction(call.db):
            insert_project(
                call.db, name, args.optional_text("title") or name, call.now, access=access
            )
        return {"text": f"created project {name}, default access {access}"}

    def archive_project(self, call: HumanCall) -> dict[str, object]:
        name = board_args(call.args, {"name"}).text("name")
        with data.transaction(call.db):
            if not call.db.execute(
                "UPDATE projects SET archived = 1 WHERE name = ?", (name,)
            ).rowcount:
                raise data.not_found(f"project {name}")
            _retire_revoked_claims(call.db, name, call.now)
        return {"text": f"archived project {name}; agents can still read it"}

    def set_access(self, call: HumanCall) -> dict[str, object]:
        grant = BoardGrant.parse(call.args)
        project, agent, access = grant.project, grant.agent, grant.access
        with data.transaction(call.db):
            grant.apply(call.db, actor=USER_NAME, now=call.now)
        if agent is None:
            return {"text": f"{project} default access is now {access}"}
        return {"text": f"{agent} on {project}: {access}"}

    def archive_task(self, call: HumanCall) -> dict[str, object]:
        return self._set_task_archive(call, archived=True)

    def restore_task(self, call: HumanCall) -> dict[str, object]:
        return self._set_task_archive(call, archived=False)

    def _set_task_archive(self, call: HumanCall, *, archived: bool) -> dict[str, object]:
        ticket = board_args(call.args, {"id"}).text("id")
        change = "archived" if archived else "restored"
        with data.transaction(call.db):
            task = data.any_task(call.db, ticket)
            if archived and task["state"] not in ("done", "cancelled"):
                raise ExtensionError("conflict", f"{ticket} must be done or cancelled to archive")
            if bool(task["archived"]) != archived:
                call.db.execute(
                    "UPDATE tasks SET archived = ?, version = version + 1, updated_at = ? "
                    "WHERE id = ?",
                    (archived, call.now, ticket),
                )
                data.add_event(call.db, ticket, call.now, USER_NAME, change)
        return {"text": f"{change} {ticket}", "id": ticket, "archived": archived}

    def move(self, call: HumanCall) -> dict[str, object]:
        args = board_args(call.args, {"id", "state"})
        state = args.choice("state", data.STATES)
        with data.transaction(call.db):
            task = self._unarchived_task(call.db, args.text("id"))
            if state == "in_progress" and data.managed_project(call.db, task["project"]):
                raise ExtensionError("conflict", "a managed worker must claim the ticket")
            data.set_state(call.db, task["id"], state, call.now, keep_assignee=state != "open")
            data.add_event(call.db, task["id"], call.now, "user", f"moved_{state}")
        return {"text": f"moved {task['id']} to {state}"}

    @staticmethod
    def _unarchived_task(db: sqlite3.Connection, ticket: str) -> sqlite3.Row:
        task = data.any_task(db, ticket)
        if task["archived"]:
            raise ExtensionError("conflict", f"restore {ticket} before changing it")
        return task

    def reprioritize(self, call: HumanCall) -> dict[str, object]:
        args = board_args(call.args, {"id", "priority"})
        priority = args.integer("priority", 0, data.PRIORITY_MIN, data.PRIORITY_MAX)
        with data.transaction(call.db):
            task = self._unarchived_task(call.db, args.text("id"))
            call.db.execute(
                "UPDATE tasks SET priority = ?, version = version + 1, updated_at = ? WHERE id = ?",
                (priority, call.now, task["id"]),
            )
            data.add_event(call.db, task["id"], call.now, "user", "reprioritized", str(priority))
        return {"text": f"{task['id']} priority is now {priority}"}

    def reserve(self, call: HumanCall) -> dict[str, object]:
        from mz_relay.ext.board_observation import PLANNER_WAKE_PREFIX

        args = board_args(call.args, {"project", "id", "agent", "operation_id"})
        project, ticket = args.text("project"), args.text("id")
        agent, operation = args.text("agent"), args.text("operation_id")
        if operation.startswith(PLANNER_WAKE_PREFIX):
            raise ExtensionError("invalid_args", "reservation operation ID uses a reserved prefix")
        db = call.db
        worker = None if call.static_agents is None else call.static_agents.get(agent)
        with data.transaction(db):
            task = data.any_task(db, ticket)
            if task["project"] != project:
                raise data.not_found(f"task {ticket}")
            if (
                worker is None
                or worker.name != agent
                or not data.can_reserve_for(db, project, worker)
            ):
                raise ExtensionError(
                    "not_allowed", f"{agent} is not eligible to claim in {project}"
                )
            previous = db.execute(
                "SELECT ticket_id, worker FROM static_reservations WHERE operation_id=?",
                (operation,),
            ).fetchone()
            if previous is not None:
                if (previous["ticket_id"], previous["worker"]) != (ticket, agent):
                    raise ExtensionError("conflict", "reservation operation ID already used")
                reserved = data.next_static_reservation(db, worker, operation_id=operation)
                if reserved is None:
                    raise ExtensionError("conflict", "reservation is no longer eligible")
                return {"text": f"reserved {ticket} for {agent}", "reservation": reserved}
            if data.retire_ineligible_reservations(
                db, call.static_agents, call.now, ticket_id=ticket
            ):
                task = data.any_task(db, ticket)
            reservation = data.StaticReservation(
                operation_id=operation, project=project, ticket_id=ticket, worker=agent
            )
            commit_static_reservation(db, task, reservation, actor=USER_NAME, now=call.now)
            log.info("operator reserved Board ticket %s for %s", ticket, agent)
        return {"text": f"reserved {ticket} for {agent}", "reservation": reservation}

    def revoke_reservation(self, call: HumanCall) -> dict[str, object]:
        operation = board_args(call.args, {"operation_id"}).text("operation_id")
        db = call.db
        with data.transaction(db):
            row = db.execute(
                "SELECT ticket_id, active FROM static_reservations WHERE operation_id=?",
                (operation,),
            ).fetchone()
            if row is None:
                raise data.not_found("reservation")
            ticket = row["ticket_id"]
            if row["active"]:
                data.retire_static_reservation(db, ticket, operation_id=operation)
                data.add_event(db, ticket, call.now, "user", "reservation_revoked")
                log.info("operator revoked Board reservation for %s", ticket)
        return {"text": f"reservation for {ticket} is inactive"}

    def repair_managed_reservation(self, call: HumanCall) -> dict[str, object]:
        args = board_args(call.args, {"id", "reservation_id"})
        ticket, reservation = args.text("id"), args.text("reservation_id")
        if not valid_id(reservation):
            raise ExtensionError("invalid_args", "invalid managed reservation ID")
        db = call.db
        with data.transaction(db):
            task = data.any_task(db, ticket)
            if not data.wake_owners_available(db) or not data.managed_project(db, task["project"]):
                raise data.not_found("managed reservation")
            wake = db.execute(
                "SELECT state, reason FROM managed_board_wakes "
                "WHERE reservation_id=? AND ticket_id=? AND project=?",
                (reservation, ticket, task["project"]),
            ).fetchone()
            if wake is None:
                raise data.not_found("managed reservation")
            if wake["state"] != "failed":
                raise ExtensionError("conflict", "only failed managed reservations can be repaired")
            data.recover_legacy_wake_owner(db, reservation)
            cleared = data.clear_wake_designation(db, ticket, reservation)
            if cleared:
                data.add_event(
                    db, ticket, call.now, USER_NAME, "managed_start_repaired", reservation
                )
                task = data.any_task(db, ticket)
            archived = bool(
                db.execute(
                    "SELECT archived FROM projects WHERE name=?", (task["project"],)
                ).fetchone()[0]
            )
            retryable = (
                not archived
                and task["state"] == "open"
                and all(
                    task[field] is None
                    for field in (
                        "designated_worker",
                        "assignee",
                        "attempt_id",
                        "lease_until",
                    )
                )
                and data.ready(db, ticket)
            )
        if archived:
            text = f"{ticket} belongs to an archived project and cannot be dispatched."
        elif retryable:
            text = f"{ticket} is ready for a fresh dispatch operation."
        else:
            worker = task["designated_worker"] or "none"
            text = (
                f"{ticket} needs operator review before retry. "
                f"Board version {task['version']}, current designation {worker}."
            )
        return {
            "text": text,
            "id": ticket,
            "reservation_id": reservation,
            "reason": wake["reason"],
            "version": task["version"],
            "designated_worker": task["designated_worker"],
            "cleared": cleared,
            "retryable": retryable,
        }

    def reassign(self, call: HumanCall) -> dict[str, object]:
        args = board_args(call.args, {"id", "agent"})
        agent = args.optional_text("agent")
        db = call.db
        with data.transaction(db):
            task = self._unarchived_task(db, args.text("id"))
            managed = data.managed_project(db, task["project"])
            if managed:
                if task["state"] not in data.ACTIVE:
                    raise ExtensionError("conflict", f"{task['id']} must be active to reassign it")
                data.set_state(db, task["id"], "open", call.now, keep_assignee=False)
                if agent is None:
                    db.execute(
                        "UPDATE tasks SET designated_worker = NULL WHERE id = ?", (task["id"],)
                    )
                else:
                    designate_worker(db, task["project"], task["id"], agent)
                    data.add_notice(
                        db, task["project"], agent, f"your user designated you for {task['id']}"
                    )
            elif agent is None:
                data.set_state(db, task["id"], "open", call.now, keep_assignee=False)
            else:
                data.retire_static_reservation(db, task["id"])
                db.execute(
                    "UPDATE tasks SET assignee = ?, state = CASE state WHEN 'open' THEN "
                    "'in_progress' ELSE state END, lease_until = ?, version = version + 1, "
                    "updated_at = ? WHERE id = ?",
                    (agent, call.now + data.LEASE_S, call.now, task["id"]),
                )
                data.add_notice(
                    db, task["project"], agent, f"your user gave you {task['id']}: {task['title']}"
                )
            data.add_event(db, task["id"], call.now, "user", "reassigned", agent)
        if managed and agent is not None:
            return {"text": f"{task['id']} is now designated for {agent}"}
        return {"text": f"{task['id']} is now with {agent or 'nobody'}"}

    def approve(self, call: HumanCall) -> dict[str, object]:
        from mz_relay.managed import schedule_board

        task_id = board_args(call.args, {"id"}).text("id")
        with data.transaction(call.db):
            task = data.any_task(call.db, task_id)
            if task["state"] != "review":
                raise ExtensionError("conflict", f"{task_id} is {task['state']}, not in review")
            schedule_board.approve(call.db, task, "user", call.now)
            data.set_state(call.db, task_id, "done", call.now, keep_assignee=True)
            data.add_event(call.db, task_id, call.now, "user", "approve")
        return {"text": f"approved {task_id}"}

    def cancel(self, call: HumanCall) -> dict[str, object]:
        args = board_args(call.args, {"id", "reason"})
        with data.transaction(call.db):
            task = self._unarchived_task(call.db, args.text("id"))
            data.set_state(call.db, task["id"], "cancelled", call.now, keep_assignee=True)
            data.add_event(
                call.db, task["id"], call.now, "user", "cancelled", args.optional_text("reason")
            )
        return {"text": f"cancelled {task['id']}"}

    def projects(self, call: HumanCall) -> dict[str, object]:
        """A bounded project catalog for surfaces that do not render tickets or grants."""
        after = board_args(call.args, {"after"}).optional_text("after")
        if after is not None and PROJECT_RE.fullmatch(after) is None:
            raise ExtensionError("invalid_args", "invalid Board project cursor")
        rows = call.db.execute(
            "SELECT name, title, archived FROM projects WHERE name > ? ORDER BY name LIMIT ?",
            (after or "", PROJECT_PAGE_SIZE + 1),
        ).fetchall()
        projects = [
            {"name": row["name"], "title": row["title"], "archived": bool(row["archived"])}
            for row in rows[:PROJECT_PAGE_SIZE]
        ]
        cursor = projects[-1]["name"] if len(rows) > PROJECT_PAGE_SIZE else None
        return {"text": f"{len(projects)} projects", "projects": projects, "next_cursor": cursor}

    def overview(self, call: HumanCall) -> dict[str, object]:
        """Show the active Board or a page of archived tasks for a selected project."""
        args = board_args(call.args, {"archived", "project", "after"})
        archived = args.flag("archived")
        project, after = args.optional_text("project"), args.optional_text("after")
        if (not archived and project is not None) or (
            after is not None and (not archived or project is None)
        ):
            raise ExtensionError("invalid_args", "archive filters require an archived project view")
        db = call.db
        with data.transaction(db):
            if not archived:
                data.reclaim(db, call.now)
                data.retire_ineligible_reservations(db, call.static_agents, call.now)
            grants: dict[str, dict[str, str]] = {}
            for row in db.execute("SELECT project, agent, access FROM grants ORDER BY agent"):
                grants.setdefault(row["project"], {})[row["agent"]] = row["access"]
            projects = [
                {
                    "name": row["name"],
                    "title": row["title"],
                    "default_access": row["default_access"],
                    "archived": bool(row["archived"]),
                    "grants": grants.get(row["name"], {}),
                }
                for row in db.execute("SELECT * FROM projects ORDER BY name")
            ]
            if archived:
                rows = self._archived_page(db, project, after)
                next_cursor = (
                    rows[PROJECT_PAGE_SIZE - 1]["id"] if len(rows) > PROJECT_PAGE_SIZE else None
                )
                rows = rows[:PROJECT_PAGE_SIZE]
            else:
                rows = db.execute(
                    "SELECT * FROM tasks WHERE archived = 0 ORDER BY project, priority DESC, n"
                ).fetchall()
                next_cursor = None
            tasks = [
                {
                    **{key: row[key] for key in data.TASK_FIELDS},
                    "archived": bool(row["archived"]),
                    "ready": row["state"] == "open" and data.ready(db, row["id"]),
                }
                for row in rows
            ]
        text = f"{len(projects)} projects, {len(tasks)} tasks"
        return {"text": text, "projects": projects, "tasks": tasks, "next_cursor": next_cursor}

    @staticmethod
    def _archived_page(
        db: sqlite3.Connection, project: str | None, after: str | None
    ) -> list[sqlite3.Row]:
        if project is None:
            return []
        number = 0
        if after is not None:
            row = db.execute(
                "SELECT n FROM tasks WHERE project = ? AND id = ?", (project, after)
            ).fetchone()
            if row is None:
                raise ExtensionError("invalid_args", "invalid Board archive cursor")
            number = int(row["n"])
        return db.execute(
            "SELECT * FROM tasks WHERE project = ? AND archived = 1 AND n > ? ORDER BY n LIMIT ?",
            (project, number, PROJECT_PAGE_SIZE + 1),
        ).fetchall()

    def task_detail(self, call: HumanCall) -> dict[str, object]:
        task_id = board_args(call.args, {"id"}).text("id")
        db = call.db
        if call.static_agents is not None:
            with data.transaction(db):
                data.retire_ineligible_reservations(
                    db, call.static_agents, call.now, ticket_id=task_id
                )
        task = data.any_task(db, task_id)
        deps = db.execute(
            "SELECT t.id, t.state FROM task_deps d JOIN tasks t ON t.id = d.depends_on "
            "WHERE d.task = ? ORDER BY t.n",
            (task_id,),
        ).fetchall()
        events = db.execute(
            "SELECT at, actor, kind, note FROM task_events WHERE task = ? ORDER BY id", (task_id,)
        ).fetchall()
        return {
            "text": data.task_text(db, task, call.now),
            "task": {
                **{key: task[key] for key in (*data.TASK_FIELDS, "body", "acceptance")},
                "archived": bool(task["archived"]),
            },
            "deps": [dict(dep) for dep in deps],
            "events": [dict(event) for event in events],
        }
