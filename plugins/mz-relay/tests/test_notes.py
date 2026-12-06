"""The notes extension: a per-project decision log under the board's project permissions."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from mz_relay.cli import Terminal, main
from mz_relay.client import RelayClient
from mz_relay.errors import RelayError
from mz_relay.ext.board import Board
from mz_relay.ext.notes import NO_BOARD, Notes, reserve_note_ids
from mz_relay.extensions import Extensions
from mz_relay.paths import Paths
from mz_relay.protocol import MAX_LINE_BYTES, Response, encode
from mz_relay.service import ConnState
from relay_rig import ServiceRig, project_operator, pull_roster, running_daemon

NOTE = {"title": "Use SQLite", "body": "One file per extension keeps migrations apart."}


class NotesRig:
    """A service rig with notes enabled; agents call notes tools, the user runs both extensions."""

    def __init__(self, rig: ServiceRig) -> None:
        self.rig = rig
        self.tokens: dict[str, tuple[ConnState, str]] = {}

    def tool(self, agent: str, tool: str, **args: object) -> dict[str, object]:
        if agent not in self.tokens:
            self.tokens[agent] = self.rig.connect(agent)
        conn, token = self.tokens[agent]
        return self.rig.call(conn, "ext_call", token=token, tool=f"notes_{tool}", args=args)

    def text(self, agent: str, tool: str, **args: object) -> str:
        return str(self.tool(agent, tool, **args)["text"])

    def refused(self, agent: str, tool: str, **args: object) -> RelayError:
        with pytest.raises(RelayError) as caught:
            self.tool(agent, tool, **args)
        return caught.value

    def human(self, ext: str, action: str, **args: object) -> dict[str, Any]:
        cli = self.rig.hello(client="cli")
        return self.rig.call(
            cli,
            "ext_human",
            ext=ext,
            action=action,
            args=args,
            operator_credential=self.rig.project_operator(),
        )

    def head(self) -> int:
        return int(self.rig.call(self.rig.hello(client="cli"), "watch")["last_seq"])


@pytest.fixture
def n(relay_home: Path) -> Iterator[NotesRig]:
    rig = ServiceRig(relay_home, extensions=[Board(), Notes()])
    live = NotesRig(rig)
    live.human("board", "create_project", name="web", zone="personal")
    try:
        yield live
    finally:
        rig.close()


class TestBrief:
    def test_the_brief_points_at_the_log_before_and_after_a_decision(self, n: NotesRig) -> None:
        brief = str(n.rig.register(n.rig.hello(), "bob")["brief"])

        assert "notes_search" in brief
        assert "notes_add" in brief
        assert "- board: " in brief


class TestAccess:
    def test_the_board_zone_controls_reads_and_writes(self, n: NotesRig) -> None:
        n.tool("bob", "add", project="web", **NOTE)

        assert "Use SQLite" in n.text("alice", "search", project="web")
        assert n.refused("carol", "search", project="web").code == "not_found"
        assert n.refused("carol", "add", project="web", **NOTE).code == "not_found"

    def test_an_unknown_project_looks_like_one_without_access(self, n: NotesRig) -> None:
        assert n.refused("bob", "search", project="nope").code == "not_found"

    def test_an_archived_project_keeps_its_log_readable_but_closed(self, n: NotesRig) -> None:
        n.tool("bob", "add", project="web", **NOTE)
        n.human("board", "archive_project", name="web")

        assert "Use SQLite" in n.text("bob", "search", project="web")
        assert n.refused("bob", "add", project="web", **NOTE).code == "not_allowed"

    def test_without_the_board_there_are_no_projects(self, relay_home: Path) -> None:
        rig = ServiceRig(relay_home, extensions=[Notes()])
        try:
            live = NotesRig(rig)
            err = live.refused("bob", "add", project="web", **NOTE)
            listed = live.human("notes", "list")
        finally:
            rig.close()

        assert (err.code, err.message) == ("not_found", NO_BOARD)
        assert listed["notes"] == []


class TestSearch:
    def test_words_match_title_or_body_ignoring_case_newest_first(self, n: NotesRig) -> None:
        n.tool("bob", "add", project="web", **NOTE)
        n.tool(
            "bob", "add", project="web", title="Port", body="The UI picks a free port.", kind="note"
        )
        n.tool("bob", "add", project="web", title="Logging", body="No bodies in logs.")

        found = n.text("alice", "search", project="web", query="PORT")
        everything = n.text("alice", "search", project="web")

        assert "#2 note by bob: Port" in found
        assert "SQLite" not in found
        assert everything.index("#3") < everything.index("#2") < everything.index("#1")

    def test_wildcards_in_a_query_are_plain_characters(self, n: NotesRig) -> None:
        n.tool("bob", "add", project="web", **NOTE)

        assert n.text("bob", "search", project="web", query="%") == "no notes in web for '%'"

    def test_bad_arguments_name_the_field(self, n: NotesRig) -> None:
        assert "kind" in n.refused("bob", "add", project="web", **NOTE, kind="rumour").message
        assert "title" in n.refused("bob", "add", project="web", title="x" * 201, body="b").message


class TestLinks:
    def test_author_and_operator_can_append_links_visible_to_agents_and_ui(
        self, n: NotesRig
    ) -> None:
        conn, token = n.rig.connect("bob")
        ticket = n.rig.call(
            conn,
            "ext_call",
            token=token,
            tool="board_post",
            args={
                "project": "web",
                "title": "Decide storage",
                "body": "Options",
                "acceptance": "Decide",
            },
        )["id"]
        target = n.tool("bob", "add", project="web", **NOTE)["id"]
        file_link = {"kind": "file", "path": "src/storage.py", "line": 14}
        note = n.tool("bob", "add", project="web", **NOTE, links=[file_link])["id"]
        note_link = {"kind": "note", "id": target}
        ticket_link = {"kind": "ticket", "id": ticket}
        url_link = {"kind": "url", "url": "https://sqlite.org/wal.html"}

        assert n.refused("alice", "add_links", id=note, links=[url_link]).code == "not_allowed"
        denied = n.refused("carol", "add_links", id=note, links=[url_link])
        assert (denied.code, denied.message) == ("not_found", f"no note {note}")
        n.tool("bob", "add_links", id=note, links=[file_link, ticket_link, note_link])
        expected = [file_link, ticket_link, note_link, url_link]
        assert n.human("notes", "add_links", id=note, links=[url_link])["links"] == expected

        result = n.tool("alice", "search", project="web", id=note)
        assert result["notes"] == [{"id": note, "title": NOTE["title"], "links": expected}]
        assert json.loads(str(result["text"]).split("Links: ", 1)[1]) == expected
        assert n.human("notes", "list", project="web", id=note)["notes"][0]["links"] == expected

    def test_links_cannot_reference_another_project_in_the_same_zone(self, n: NotesRig) -> None:
        n.human("board", "create_project", name="api", zone="personal")
        other = n.tool("bob", "add", project="api", **NOTE)["id"]
        note = n.tool("bob", "add", project="web", **NOTE)["id"]
        cross_project = {"kind": "note", "id": other}
        valid = {"kind": "file", "path": "README.md"}

        denied_append = n.refused("bob", "add_links", id=note, links=[valid, cross_project])
        denied_create = n.refused("bob", "add", project="web", **NOTE, links=[cross_project])
        assert denied_append.code == denied_create.code == "not_found"
        assert n.human("notes", "list", project="web", id=note)["notes"][0]["links"] == []
        assert n.human("notes", "list", project="web", id=other)["notes"] == []

    def test_deleting_the_newest_note_does_not_reuse_a_link_target(self, n: NotesRig) -> None:
        origin = n.tool("bob", "add", project="web", **NOTE)["id"]
        target = n.tool("bob", "add", project="web", **NOTE)["id"]
        link = {"kind": "note", "id": target}
        n.tool("bob", "add_links", id=origin, links=[link])
        n.human("notes", "delete", id=target)
        assert n.tool("bob", "add_links", id=origin, links=[link])["links"] == [link]
        newest = n.tool("bob", "add", project="web", **NOTE)["id"]

        assert type(newest) is type(target) is int
        assert newest > target
        assert n.human("notes", "list", project="web", id=target)["notes"] == []
        assert n.human("notes", "list", project="web", id=origin)["notes"][0]["links"] == [link]

    def test_large_search_results_are_bounded_and_exact_ids_remain_readable(
        self, n: NotesRig
    ) -> None:
        links = [{"kind": "file", "path": f"docs/{'x' * 445}{index}.md"} for index in range(16)]
        for i in range(20):
            n.tool("bob", "add", project="web", title=f"Note {i}", body="\0" * 8000, links=links)

        full = n.tool("bob", "search", project="web")
        assert "More results available" in str(full["text"])
        assert len(encode(Response(0, True, full))) <= MAX_LINE_BYTES
        exact = n.tool("bob", "search", project="web", id=1)
        assert exact["notes"] == [{"id": 1, "title": "Note 0", "links": links}]
        assert len(encode(Response(0, True, n.human("notes", "list")))) <= MAX_LINE_BYTES


def test_notes_schema_upgrade_preserves_data_and_reserves_ids(tmp_path: Path) -> None:
    path = tmp_path / "notes.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE notes(id INTEGER PRIMARY KEY, project TEXT NOT NULL,"
            "author TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,"
            "body TEXT NOT NULL, created_at REAL NOT NULL)"
        )
        db.execute(
            "INSERT INTO notes VALUES(20, 'web', 'user', 'note', 'Old title', 'Old body', 0)"
        )
        db.execute("PRAGMA user_version = 2")

    extensions = Extensions([Notes()], tmp_path)
    extensions.close()

    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("PRAGMA user_version").fetchone() == (3,)
        assert db.execute("SELECT id, title, body, links FROM notes").fetchall() == [
            (20, "Old title", "Old body", "[]")
        ]
        assert db.execute("SELECT high_watermark FROM notes_sequence").fetchone() == (20,)
        reserve_note_ids(db, 30)
        db.execute(
            "INSERT INTO notes(id, project, author, kind, title, body, created_at)"
            " VALUES(40, 'web', 'user', 'note', 'Restored title', 'Restored body', 0)"
        )
        assert db.execute("SELECT high_watermark FROM notes_sequence").fetchone() == (40,)


class TestUserActions:
    def test_list_covers_every_project_and_filters_by_project_and_words(self, n: NotesRig) -> None:
        n.human("board", "create_project", name="api", zone="company-a")
        n.tool("bob", "add", project="web", **NOTE)
        n.tool("carol", "add", project="api", title="Versioning", body="Paths carry v1.")

        everything = n.human("notes", "list")
        api = n.human("notes", "list", project="api")
        words = n.human("notes", "list", query="migrations")

        assert everything["projects"] == ["api", "web"]
        assert [(x["project"], x["author"]) for x in everything["notes"]] == [
            ("api", "carol"),
            ("web", "bob"),
        ]
        assert [x["title"] for x in api["notes"]] == ["Versioning"]
        assert [x["title"] for x in words["notes"]] == ["Use SQLite"]

    def test_delete_removes_a_note_and_an_unknown_id_is_not_found(self, n: NotesRig) -> None:
        note = n.tool("bob", "add", project="web", **NOTE)["id"]

        n.human("notes", "delete", id=note)

        assert n.human("notes", "list")["notes"] == []
        with pytest.raises(RelayError) as caught:
            n.human("notes", "delete", id=note)
        assert caught.value.code == "not_found"

    def test_an_added_note_is_an_ext_event_and_a_listing_is_not(self, n: NotesRig) -> None:
        head = n.head()

        n.tool("bob", "add", project="web", **NOTE)
        n.human("notes", "list")

        events = n.rig.call(n.rig.hello(client="cli"), "watch", since=head)["events"]
        assert [(e["ext"], e["agent"]) for e in events if e["kind"] == "ext"] == [("notes", "bob")]


class TestNotesCommand:
    def test_the_user_lists_notes_from_a_terminal(
        self, relay_paths: Paths, agent_free_env: dict[str, str], capsys: pytest.CaptureFixture[str]
    ) -> None:
        roster = (
            pull_roster(relay_paths.config_dir) + '\n[extensions]\nenabled = ["board", "notes"]\n'
        )
        terminal = Terminal(isatty=lambda: True, ask=lambda _: "", env={})
        project_operator(relay_paths)
        with running_daemon(relay_paths, roster_text=roster):
            main(["board", "create_project", "name=web", "zone=personal"], terminal=terminal)
            with closing(RelayClient(relay_paths.socket)) as agent:
                agent.connect(client="mcp")
                hello = {
                    "name": "bob",
                    "harness": "opencode",
                    "cwd": str(relay_paths.config_dir),
                    "pid": 1,
                }
                reg = agent.call("register", hello)
                agent.call(
                    "ext_call",
                    {
                        "token": reg["token"],
                        "tool": "notes_add",
                        "args": {"project": "web", **NOTE},
                    },
                )
            capsys.readouterr()

            assert main(["notes", "list", "project=web"], terminal=terminal) == 0

        tools = reg["ext_tools"]
        assert isinstance(tools, list)
        assert [t["name"] for t in tools][-3:] == ["notes_add", "notes_add_links", "notes_search"]
        assert "#1  web  decision  bob: Use SQLite" in capsys.readouterr().out
