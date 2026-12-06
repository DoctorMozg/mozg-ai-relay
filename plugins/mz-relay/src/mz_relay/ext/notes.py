"""Notes: a per-project decision log, under the board's project permissions."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import TypedDict

from mz_relay.ext import board_data
from mz_relay.ext.item_links import (
    LINKS_SCHEMA,
    MAX_NOTE_ID,
    ItemLink,
    dump_links,
    ensure_targets,
    load_links,
    merge_links,
    parse_links,
)
from mz_relay.extensions import (
    ExtArgs,
    ExtensionError,
    ExtTool,
    HumanAction,
    HumanCall,
    ToolCall,
    object_schema,
)
from mz_relay.managed.contracts import WorkerAction
from mz_relay.protocol import MAX_LINE_BYTES, Response, encode
from mz_relay.roster import USER_NAME, AgentSpec, ToolMode
from mz_relay.store import Event

log = logging.getLogger(__name__)

SEARCH_LIMIT = 20
_NOTE_ID_SCHEMA = {"type": "integer", "minimum": 1, "maximum": MAX_NOTE_ID}
KINDS = ("decision", "note")
LIMITS = {"title": 200, "body": 8000}
SCHEMA = (
    """CREATE TABLE notes(
        id INTEGER PRIMARY KEY, project TEXT NOT NULL, author TEXT NOT NULL, kind TEXT NOT NULL,
        title TEXT NOT NULL, body TEXT NOT NULL, created_at REAL NOT NULL,
        links TEXT NOT NULL DEFAULT '[]')""",
    "CREATE INDEX notes_project ON notes(project, id)",
)
_SEQUENCE_SCHEMA = (
    """CREATE TABLE notes_sequence(
        singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
        high_watermark INTEGER NOT NULL CHECK(high_watermark >= 0))""",
    "INSERT INTO notes_sequence SELECT 1, COALESCE(MAX(id), 0) FROM notes",
    """CREATE TRIGGER notes_advance_sequence AFTER INSERT ON notes
        WHEN NEW.id > (SELECT high_watermark FROM notes_sequence WHERE singleton = 1)
        BEGIN
            UPDATE notes_sequence SET high_watermark = NEW.id WHERE singleton = 1;
        END""",
)
NO_BOARD = "notes uses the board's projects; enable the board extension and create a project"


class NoteRecord(TypedDict):
    id: int
    project: str
    author: str
    kind: str
    title: str
    body: str
    created_at: float
    links: list[ItemLink]


class NoteSearchEntry(TypedDict):
    id: int
    title: str
    links: list[ItemLink]


def reserve_note_ids(db: sqlite3.Connection, high_watermark: int) -> None:
    """Keep old references from resolving to newly allocated notes."""
    db.execute(
        "UPDATE notes_sequence SET high_watermark = MAX(high_watermark, ?) WHERE singleton = 1",
        (high_watermark,),
    )


def _note_record(row: sqlite3.Row) -> NoteRecord:
    return {
        "id": row["id"],
        "project": row["project"],
        "author": row["author"],
        "kind": row["kind"],
        "title": row["title"],
        "body": row["body"],
        "created_at": row["created_at"],
        "links": load_links(row["links"]),
    }


def _attach_board(db: sqlite3.Connection) -> bool:
    """Attach the Board database, which owns each Notes project's zone."""
    attached = {row[1]: row[2] for row in db.execute("PRAGMA database_list")}
    if "board" not in attached:
        board_db = Path(attached["main"]).with_name("board.db")
        if not board_db.exists():
            return False
        db.execute("ATTACH DATABASE ? AS board", (str(board_db),))
    zoning = db.execute(
        "SELECT 1 FROM pragma_table_info('projects', 'board') WHERE name = 'zone'"
    ).fetchone()
    return zoning is not None


class Notes:
    name = "notes"
    schema_version = 3

    def migrate(self, db: sqlite3.Connection, from_version: int) -> None:
        if from_version == 0:
            for statement in SCHEMA:
                db.execute(statement)
        elif from_version == 2:
            db.execute("ALTER TABLE notes ADD COLUMN links TEXT NOT NULL DEFAULT '[]'")
        else:
            raise RuntimeError("Board zone schema requires a new Notes database")
        for statement in _SEQUENCE_SCHEMA:
            db.execute(statement)

    def tools(self) -> Sequence[ExtTool]:
        return [
            ExtTool(
                "add",
                "Record a decision or a note in a project's log, for agents who come later.",
                object_schema(
                    {
                        "project": {"type": "string"},
                        "title": {"type": "string"},
                        "body": {"type": "string"},
                        "kind": {"enum": list(KINDS), "default": "decision"},
                        "links": LINKS_SCHEMA,
                    },
                    ["project", "title", "body"],
                ),
                mutates=True,
                handler=self.add,
            ),
            ExtTool(
                "add_links",
                "Append links to a note you wrote in its own project.",
                object_schema({"id": _NOTE_ID_SCHEMA, "links": LINKS_SCHEMA}, ["id", "links"]),
                mutates=True,
                handler=self.add_links,
            ),
            ExtTool(
                "search",
                "Search a project's log by words in the title or body; newest first. "
                "Pass an exact note id to open a linked note instead.",
                object_schema(
                    {
                        "project": {"type": "string"},
                        "query": {"type": "string"},
                        "id": _NOTE_ID_SCHEMA,
                    }
                ),
                mutates=False,
                handler=self.search,
            ),
        ]

    def human_actions(self) -> Sequence[HumanAction]:
        return [
            HumanAction("add", self.add),
            HumanAction("add_links", self.add_links),
            HumanAction("list", self.list_notes, mutates=False),
            HumanAction("delete", self.delete),
        ]

    def brief(self, caller: AgentSpec) -> str:
        line = "notes: a decision log per project. Check notes_search before settling a question"
        if caller.tools is ToolMode.READ_ONLY:
            return line + "."
        return line + (
            " a peer may have settled already, then use notes_add to record decisions "
            "and notes_add_links to update your note's references."
        )

    def on_event(self, db: sqlite3.Connection, event: Event, now: float) -> None:
        return None

    def add(self, call: ToolCall | HumanCall) -> dict[str, object]:
        args = ExtArgs(call.args, {"project", "title", "body", "kind", "links"}, LIMITS)
        project = args.text("project")
        author = call.caller.name if isinstance(call, ToolCall) else USER_NAME
        links = parse_links(call.args.get("links", []))
        db = call.db
        self._require_board(db)
        # Lock the attached board while checking permissions and writing the note.
        with board_data.transaction(db):
            if isinstance(call, ToolCall):
                self._require(call, project, WorkerAction.NOTE)
            elif not db.execute(
                "SELECT 1 FROM board.projects WHERE name = ?", (project,)
            ).fetchone():
                raise board_data.not_found(f"project {project}")
            ensure_targets(db, project, links)
            high_watermark = db.execute(
                "SELECT high_watermark FROM notes_sequence WHERE singleton = 1"
            ).fetchone()[0]
            note_id = int(high_watermark) + 1
            if note_id > MAX_NOTE_ID:
                raise ExtensionError("cap_reached", "note IDs are exhausted")
            db.execute(
                "INSERT INTO notes(id, project, author, kind, title, body, created_at, links) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    note_id,
                    project,
                    author,
                    args.choice("kind", KINDS, "decision"),
                    args.text("title"),
                    args.text("body"),
                    call.now,
                    dump_links(links),
                ),
            )
        log.info("%s added note %s to %s", author, note_id, project)
        return {"text": f"recorded note {note_id} in {project}", "id": note_id, "links": links}

    def add_links(self, call: ToolCall | HumanCall) -> dict[str, object]:
        args = ExtArgs(call.args, {"id", "links"})
        note_id = args.integer("id", 0, 1, MAX_NOTE_ID)
        links = parse_links(call.args.get("links"))
        if not links:
            raise ExtensionError("invalid_args", "provide at least one link")
        db = call.db
        self._require_board(db)
        with board_data.transaction(db):
            note = db.execute(
                "SELECT project, author, links FROM notes WHERE id = ?", (note_id,)
            ).fetchone()
            if note is None:
                raise board_data.not_found(f"note {note_id}")
            project = str(note["project"])
            if isinstance(call, ToolCall):
                # Hide foreign notes before checking authorship.
                try:
                    self._require(call, project, WorkerAction.NOTE)
                except ExtensionError as exc:
                    if exc.code == "not_found":
                        raise board_data.not_found(f"note {note_id}") from None
                    raise
                if note["author"] != call.caller.name:
                    raise ExtensionError("not_allowed", "only the note author can add links")
            stored = str(note["links"])
            previous = load_links(stored)
            updated = merge_links(stored, links)
            added = updated[len(previous) :]
            ensure_targets(db, project, added)
            serialized = dump_links(updated)
            if added:
                db.execute("UPDATE notes SET links = ? WHERE id = ?", (serialized, note_id))
        if added:
            actor = call.caller.name if isinstance(call, ToolCall) else USER_NAME
            log.info("%s updated links for note %s in %s", actor, note_id, project)
        return {
            "text": f"links for note {note_id} in {project}: {serialized}",
            "id": note_id,
            "links": updated,
        }

    def search(self, call: ToolCall) -> dict[str, object]:
        args = ExtArgs(call.args, {"project", "query", "id"}, LIMITS)
        project = args.optional_text("project") or (
            call.managed.project if call.managed is not None else args.text("project")
        )
        query = args.optional_text("query")
        note_id = self._exact_id(args, project, query)
        self._require_board(call.db)
        with board_data.transaction(call.db):
            self._require(call, project, None)
            rows = self._rows(call.db, project, query, note_id=note_id)
        if not rows:
            no_match = (
                f"no notes in {project}" if note_id is None else f"no note {note_id} in {project}"
            )
            return {"text": no_match + (f" for {query!r}" if query else ""), "notes": []}
        lines = [f"{project} notes:"]
        notes: list[NoteSearchEntry] = []
        remaining = MAX_LINE_BYTES - 4096
        for row in rows:
            meta: NoteSearchEntry = {"id": row["id"], "title": row["title"], "links": row["links"]}
            line = (
                f"- #{row['id']} {row['kind']} by {row['author']}: {row['title']}\n  {row['body']}"
            )
            if row["links"]:
                line += f"\n  Links: {dump_links(row['links'])}"
            remaining -= len(encode(Response(0, True, {"text": line, "note": meta})))
            if remaining < 0:
                lines.append("More results available. Refine the search or read an exact note ID.")
                break
            lines.append(line)
            notes.append(meta)
        return {"text": "\n".join(lines), "notes": notes}

    def list_notes(self, call: HumanCall) -> dict[str, object]:
        args = ExtArgs(call.args, {"project", "query", "id"}, LIMITS)
        project, query = args.optional_text("project"), args.optional_text("query")
        note_id = self._exact_id(args, project, query)
        if not _attach_board(call.db):
            return {"text": NO_BOARD, "projects": [], "notes": []}
        projects = [
            row[0] for row in call.db.execute("SELECT name FROM board.projects ORDER BY name")
        ]
        notes: list[NoteRecord] = []
        remaining = MAX_LINE_BYTES - len(encode(Response(0, True, {"projects": projects}))) - 256
        for note in self._rows(call.db, project, query, note_id=note_id):
            remaining -= len(encode(Response(0, True, {"note": note})))
            if remaining < 0:
                return {
                    "text": f"{len(notes)} notes shown. Narrow the search to see more.",
                    "projects": projects,
                    "notes": notes,
                }
            notes.append(note)
        return {"text": f"{len(notes)} notes", "projects": projects, "notes": notes}

    def delete(self, call: HumanCall) -> dict[str, object]:
        note_id = ExtArgs(call.args, {"id"}).integer("id", 0, 1, MAX_NOTE_ID)
        if not call.db.execute("DELETE FROM notes WHERE id = ?", (note_id,)).rowcount:
            raise ExtensionError("not_found", f"no note {note_id}")
        log.info("user deleted note %s", note_id)
        return {"text": f"deleted note {note_id}"}

    @staticmethod
    def _require_board(db: sqlite3.Connection) -> None:
        if not _attach_board(db):
            raise ExtensionError("not_found", NO_BOARD)

    @staticmethod
    def _require(call: ToolCall, project: str, action: WorkerAction | None) -> None:
        board_data.require_managed(call, project, action)
        # Project queries resolve to the attached Board database, which owns the zone.
        if call.managed is None:
            board_data.require(call.db, call.caller, project, "read" if action is None else "write")

    @staticmethod
    def _exact_id(args: ExtArgs, project: str | None, query: str | None) -> int | None:
        if "id" not in args.args:
            return None
        if project is None or query is not None:
            raise ExtensionError("invalid_args", "a note ID requires a project and no query")
        return args.integer("id", 0, 1, MAX_NOTE_ID)

    @staticmethod
    def _rows(
        db: sqlite3.Connection, project: str | None, query: str | None, *, note_id: int | None
    ) -> list[NoteRecord]:
        where = ["1"]
        params: list[str | int] = []
        if project is not None:
            where.append("project = ?")
            params.append(project)
        if note_id is not None:
            where.append("id = ?")
            params.append(note_id)
        if query is not None:
            # instr, unlike LIKE, has no wildcards an agent could slip into its words.
            where.append("(instr(lower(title), lower(?)) OR instr(lower(body), lower(?)))")
            params += [query, query]
        sql = f"SELECT * FROM notes WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?"
        return [_note_record(row) for row in db.execute(sql, [*params, SEARCH_LIMIT])]


EXTENSION = Notes()
