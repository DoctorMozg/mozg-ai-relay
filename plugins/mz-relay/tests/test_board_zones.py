"""Board and Notes use one immutable zone boundary for each project."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from mz_relay.ext.board import Board
from mz_relay.ext.board_admin import BoardAdmin
from mz_relay.ext.notes import Notes
from mz_relay.extensions import ExtensionError, HumanCall, ToolCall
from mz_relay.roster import parse_roster
from relay_rig import pull_roster


@pytest.fixture
def databases(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, sqlite3.Connection]]:
    with (
        closing(sqlite3.connect(tmp_path / "board.db", isolation_level=None)) as board,
        closing(sqlite3.connect(tmp_path / "notes.db", isolation_level=None)) as notes,
    ):
        board.row_factory = notes.row_factory = sqlite3.Row
        Board().migrate(board, 0)
        Notes().migrate(notes, 0)
        BoardAdmin().create_project(HumanCall({"name": "tenant", "zone": "personal"}, 1, board))
        yield board, notes


def test_board_and_notes_hide_zone_mismatches(
    databases: tuple[sqlite3.Connection, sqlite3.Connection], tmp_path: Path
) -> None:
    board, notes = databases
    roster = parse_roster(pull_roster(tmp_path), pw_home=tmp_path)
    alice, carol = roster.get("alice"), roster.get("carol")
    task = Board().post(
        ToolCall(
            alice,
            {"project": "tenant", "title": "Private", "body": "Work", "acceptance": "Done"},
            2,
            board,
        )
    )
    Notes().add(
        ToolCall(alice, {"project": "tenant", "title": "Private", "body": "Decision"}, 2, notes)
    )
    assert Board().list_tasks(ToolCall(carol, {}, 3, board)) == {"text": "no board projects"}
    with pytest.raises(ExtensionError) as foreign_ticket:
        Board().get(ToolCall(carol, {"id": task["id"]}, 3, board))
    assert foreign_ticket.value.code == "not_found"
    with pytest.raises(ExtensionError) as foreign_notes:
        Notes().search(ToolCall(carol, {"project": "tenant"}, 3, notes))
    assert foreign_notes.value.code == "not_found"
    assert "Decision" in str(Notes().search(ToolCall(alice, {"project": "tenant"}, 3, notes)))


def test_zone_is_immutable(databases: tuple[sqlite3.Connection, sqlite3.Connection]) -> None:
    board, _ = databases
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        board.execute("UPDATE projects SET zone='company-a' WHERE name='tenant'")
    assert board.execute("SELECT zone FROM projects").fetchone()[0] == "personal"


def test_old_board_schema_is_rejected_without_changing_the_data() -> None:
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        db.execute("CREATE TABLE projects(name TEXT PRIMARY KEY)")
        db.execute("INSERT INTO projects VALUES ('old')")
        with pytest.raises(RuntimeError, match="schema"):
            Board().migrate(db, 11)
        assert db.execute("SELECT name FROM projects").fetchone() == ("old",)


def test_old_notes_cannot_attach_to_a_fresh_board_with_a_reused_project_name() -> None:
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        db.execute("CREATE TABLE notes(project TEXT, body TEXT)")
        db.execute("INSERT INTO notes VALUES ('tenant', 'old decision')")
        with pytest.raises(RuntimeError, match="schema"):
            Notes().migrate(db, 1)
        row = db.execute("SELECT project, body FROM notes").fetchone()
        assert row == ("tenant", "old decision")
