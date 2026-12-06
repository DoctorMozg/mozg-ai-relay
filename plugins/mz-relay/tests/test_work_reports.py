"""Current work across the wire, the Board access boundary, and relay restarts."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest
from mz_relay.clock import iso_utc
from mz_relay.errors import RelayError
from mz_relay.identity import ManagedIdentity
from mz_relay.store import Store
from relay_rig import ServiceRig
from test_board import BoardRig
from test_board import b as b
from test_managed_identity import add_worker, launch, register
from test_managed_identity import managed_rig as managed_rig


def test_replacement_survives_reopen_and_reports_server_time(rig: ServiceRig) -> None:
    agent, token = rig.connect("alice")
    operator = rig.hello(client="cli")
    first = rig.call(agent, "work_report", token=token, summary="Planning", reference="job-1")
    rig.clock.advance(15)
    current = rig.call(agent, "work_report", token=token, summary="Checking the plan")

    assert first["report"]["reference"] == "job-1"
    expected = {
        "agent": "alice",
        "summary": "Checking the plan",
        "project": None,
        "reference": None,
        "updated_at": iso_utc(rig.clock.now()),
        "online": True,
        "previous_attempt": False,
    }
    assert current == {"report": expected}
    assert rig.call(agent, "work_get", token=token) == current
    proof = rig.project_operator()
    assert rig.call(operator, "work_list", operator_credential=proof) == {"reports": [expected]}

    rig.service.connection_closed(agent)
    with closing(Store(rig.paths.db)) as reopened:
        report = reopened.work_report("alice")
        assert report is not None
        assert report.summary == "Checking the plan"
        assert report.updated_at == rig.clock.now()
    assert rig.call(operator, "work_list", operator_credential=proof) == {
        "reports": [{**expected, "online": False}]
    }


def test_project_zone_limits_sharing_and_unscoped_reports_stay_private(b: BoardRig) -> None:
    rig = b.rig
    alice, alice_token = rig.connect("alice")
    bob, bob_token = rig.connect("bob")
    carol, carol_token = rig.connect("carol")

    rig.call(alice, "work_report", token=alice_token, summary="Private planning")
    hidden = rig.call(bob, "work_get", token=bob_token, agent="alice")
    assert hidden == rig.call(bob, "work_get", token=bob_token, agent="missing")
    assert hidden == {"report": None}

    report = rig.call(alice, "work_report", token=alice_token, summary="Testing", project="web")
    assert rig.call(bob, "work_get", token=bob_token, agent="alice") == report
    assert rig.call(carol, "work_get", token=carol_token, agent="alice") == hidden
    with pytest.raises(RelayError, match="not found"):
        rig.call(carol, "work_report", token=carol_token, summary="Testing", project="web")


def test_version_three_store_gains_report_storage_without_losing_existing_data(
    rig: ServiceRig,
) -> None:
    _, token = rig.connect("alice")
    with closing(sqlite3.connect(rig.paths.db)) as db:
        db.execute("DROP TABLE work_reports")

    with closing(Store(rig.paths.db)) as migrated:
        assert migrated.registration(token) is not None
        assert migrated.work_report("alice") is None


def test_work_report_is_private_to_the_zone_it_was_written_in(rig: ServiceRig) -> None:
    conn, token = rig.connect("alice")
    rig.call(conn, "work_report", token=token, summary="Work from the old zone")
    roster = rig.roster_path.read_text()
    rig.write_roster(roster.replace('zone = "personal"', 'zone = "company-a"', 1))
    rig.service.connection_closed(conn)

    conn, token = rig.connect("alice")
    assert rig.call(conn, "work_get", token=token) == {"report": None}
    operator = rig.hello(client="cli")
    proof = rig.project_operator()
    [old] = rig.call(operator, "work_list", operator_credential=proof)["reports"]
    assert old["summary"] == "Work from the old zone"

    replacement = rig.call(conn, "work_report", token=token, summary="Work in the new zone")
    assert rig.call(conn, "work_get", token=token) == replacement
    stored = rig.store.work_report("alice")
    assert stored is not None
    assert stored.zone == "company-a"


def test_version_seven_reports_remain_operator_only_after_upgrade(rig: ServiceRig) -> None:
    conn, token = rig.connect("alice")
    with closing(sqlite3.connect(rig.paths.db)) as db, db:
        db.execute("DROP TABLE work_reports")
        db.execute(
            "CREATE TABLE work_reports("
            "agent TEXT PRIMARY KEY, summary TEXT NOT NULL, project TEXT, reference TEXT, "
            "attempt_id TEXT, updated_at REAL NOT NULL)"
        )
        db.execute(
            "INSERT INTO work_reports VALUES ('alice', 'Old report', NULL, NULL, NULL, ?)",
            (rig.clock.now(),),
        )
        db.execute("UPDATE meta SET value = '7' WHERE key = 'schema_version'")

    with closing(Store(rig.paths.db)) as upgraded:
        legacy = upgraded.work_report("alice")
        assert legacy is not None
        assert legacy.summary == "Old report"
        assert legacy.zone is None

    assert rig.call(conn, "work_get", token=token) == {"report": None}
    operator = rig.hello(client="cli")
    view = rig.call(operator, "work_list", operator_credential=rig.project_operator())
    [report] = view["reports"]
    assert report["summary"] == "Old report"


@pytest.mark.parametrize(
    "extra",
    [
        {"agent": "bob"},
        {"updated_at": "2025-01-01"},
        {"summary": "   "},
        {"summary": "x" * 513},
        {"summary": "line\nbreak"},
        {"summary": "\ud800"},
        {"reference": "x" * 129},
    ],
)
def test_report_rejects_spoofing_and_unbounded_or_invalid_fields(
    rig: ServiceRig, extra: dict[str, object]
) -> None:
    conn, token = rig.connect("alice")
    args = {"summary": "Working", **extra}
    with pytest.raises(RelayError) as caught:
        rig.call(conn, "work_report", token=token, **args)
    assert caught.value.code == "invalid_args"


def test_report_access_requires_an_online_identity_or_the_operator(rig: ServiceRig) -> None:
    conn, token = rig.connect("alice")
    rig.call(conn, "work_report", token=token, summary="Working")
    with pytest.raises(RelayError, match="token"):
        rig.call(conn, "work_get", agent="alice")
    with pytest.raises(RelayError, match="only the mz-relay CLI"):
        rig.call(conn, "work_list")
    assert all("report" not in agent for agent in rig.call(conn, "peers")["agents"])

    rig.service.connection_closed(conn)
    with pytest.raises(RelayError, match="online"):
        rig.call(rig.hello(), "work_report", token=token, summary="Offline")


def test_reporting_does_not_tick_board_or_change_claim(b: BoardRig) -> None:
    rig = b.rig
    ticket = b.post()
    b.tool("bob", "claim", id=ticket)
    conn, token = rig.connect("bob")
    rig.extensions.pump(rig.store, rig.clock.now())

    with closing(sqlite3.connect(rig.paths.state_dir / "ext" / "board.db")) as db:
        query = "SELECT state, assignee, lease_until, version FROM tasks WHERE id = ?"
        before = db.execute(query, (ticket,)).fetchone()
        assert before[:2] == ("in_progress", "bob")
        since = rig.call(conn, "watch")["last_seq"]
        rig.clock.advance(3600)
        rig.call(
            conn, "work_report", token=token, summary="Testing", reference=ticket, project="web"
        )
        rig.extensions.pump(rig.store, rig.clock.now())
        assert db.execute(query, (ticket,)).fetchone() == before
        events = rig.call(conn, "watch", since=since)["events"]
        assert [(event["ext"], event["agent"]) for event in events] == [("work", None)]


def test_managed_scope_and_attempt_fence(managed_rig: tuple[ServiceRig, ManagedIdentity]) -> None:
    rig, identity = managed_rig
    worker = add_worker(identity, "first")
    other = add_worker(identity, "second")
    conn, other_conn = rig.hello(), rig.hello()
    token = register(rig, conn, launch(identity, worker, rig.home))
    other_token = register(rig, other_conn, launch(identity, other, rig.home))

    with pytest.raises(RelayError, match="not found"):
        rig.call(conn, "work_report", token=token, summary="Working", project="second")
    report = rig.call(conn, "work_report", token=token, summary="Working")["report"]
    assert report["project"] == "first"
    assert rig.call(other_conn, "work_get", token=other_token, agent=worker) == {"report": None}
    alice, alice_token = rig.connect("alice")
    assert rig.call(alice, "work_get", token=alice_token, agent=worker) == {"report": report}

    new_conn = rig.hello()
    new_token = register(rig, new_conn, launch(identity, worker, rig.home))
    with pytest.raises(RelayError, match="attempt"):
        rig.call(conn, "work_report", token=token, summary="Superseded worker")
    assert rig.call(new_conn, "work_get", token=new_token)["report"] == {
        **report,
        "previous_attempt": True,
    }


def test_managed_report_sharing_ends_when_the_reader_changes_zone(
    managed_rig: tuple[ServiceRig, ManagedIdentity],
) -> None:
    rig, identity = managed_rig
    worker = add_worker(identity, "first")
    conn = rig.hello()
    token = register(rig, conn, launch(identity, worker, rig.home))
    reader, reader_token = rig.connect("alice")

    report = rig.call(conn, "work_report", token=token, summary="Checking the build")
    assert rig.call(reader, "work_get", token=reader_token, agent=worker) == report

    roster = rig.roster_path.read_text()
    rig.write_roster(roster.replace('zone = "personal"', 'zone = "company-a"', 1))
    with pytest.raises(RelayError, match="different zone"):
        rig.call(reader, "work_get", token=reader_token, agent=worker)
    reader, reader_token = rig.connect("alice")
    assert rig.call(reader, "work_get", token=reader_token, agent=worker) == {"report": None}
    replacement = rig.call(conn, "work_report", token=token, summary="Waiting on review")
    assert rig.call(reader, "work_get", token=reader_token, agent=worker) == {"report": None}
    assert rig.call(conn, "work_get", token=token) == replacement
    assert rig.call(
        rig.hello(client="cli"), "work_list", operator_credential=rig.project_operator()
    ) == {"reports": [replacement["report"]]}
