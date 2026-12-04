"""Local, body-free observations for the operations dashboard."""

from __future__ import annotations

import sqlite3
from collections.abc import Collection
from dataclasses import dataclass

HOUR_S = 3600
HISTORY_S = 30 * 24 * HOUR_S
USAGE_GAP_S = 5 * 60

_EVENT_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS dashboard_events(
       seq INTEGER PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL,
       source TEXT, id TEXT, recipient TEXT, status TEXT, agent TEXT, online INTEGER)""",
    "CREATE INDEX IF NOT EXISTS dashboard_event_time ON dashboard_events(at)",
    """CREATE INDEX IF NOT EXISTS dashboard_presence_time
       ON dashboard_events(agent, at, seq) WHERE kind='presence'""",
    """CREATE TRIGGER IF NOT EXISTS dashboard_event_record AFTER INSERT ON events
       WHEN NEW.kind IN ('message', 'presence') BEGIN
         INSERT INTO dashboard_events(at,kind,source,id,recipient,status,agent,online) VALUES(
           NEW.at, NEW.kind, NEW.source, NEW.id, NEW.recipient,
           NEW.status, NEW.agent, NEW.online);
       END""",
    "CREATE TABLE IF NOT EXISTS dashboard_clock(at REAL NOT NULL)",
)
_USAGE_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS dashboard_usage_baseline(
       agent TEXT NOT NULL, session TEXT NOT NULL, at REAL NOT NULL, model TEXT NOT NULL,
       input_tokens INTEGER, output_tokens INTEGER, input_valid INTEGER NOT NULL,
       output_valid INTEGER NOT NULL, context_tokens INTEGER, context_capacity INTEGER,
       PRIMARY KEY(agent, session))""",
    "CREATE INDEX IF NOT EXISTS dashboard_baseline_time ON dashboard_usage_baseline(at)",
    """CREATE TABLE IF NOT EXISTS dashboard_usage(
       bucket INTEGER NOT NULL, agent TEXT NOT NULL, model TEXT NOT NULL,
       input_tokens TEXT NOT NULL, output_tokens TEXT NOT NULL,
       context_tokens INTEGER, context_capacity INTEGER, context_at REAL,
       PRIMARY KEY(bucket, agent, model))""",
)


def initialize_history(db: sqlite3.Connection) -> None:
    existing = db.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='dashboard_event_record' AND type='trigger'"
    ).fetchone()
    for statement in _EVENT_SCHEMA:
        db.execute(statement)
    if existing is None:
        db.execute(
            "INSERT INTO dashboard_events(at,kind,source,id,recipient,status,agent,online) "
            "SELECT at,kind,source,id,recipient,status,agent,online FROM events "
            "WHERE kind IN ('message', 'presence') ORDER BY seq"
        )
    initialize_usage(db)


def initialize_usage(db: sqlite3.Connection) -> None:
    for statement in _USAGE_SCHEMA:
        db.execute(statement)


_PRESENCE_INSERT = "INSERT INTO dashboard_events(at,kind,agent,online) VALUES(?, 'presence', ?, ?)"


def _latest_presence(db: sqlite3.Connection) -> dict[str, tuple[float, int | None]]:
    return {
        agent: (at, online)
        for agent, at, online in db.execute(
            """WITH names AS (
                 SELECT DISTINCT agent FROM dashboard_events WHERE kind='presence'
               )
               SELECT e.agent,e.at,e.online FROM names JOIN dashboard_events e
               ON e.seq=(SELECT seq FROM dashboard_events WHERE kind='presence'
                         AND agent=names.agent ORDER BY at DESC,seq DESC LIMIT 1)"""
        )
    }


def restart_boundary(db: sqlite3.Connection, now: float) -> None:
    last = db.execute("SELECT at FROM dashboard_clock").fetchone()
    # A daemon cannot vouch for presence after its last observation.
    boundaries = [
        (agent, min(now, max(at, last[0] if last else at)))
        for agent, (at, online) in _latest_presence(db).items()
        if online is not None
    ]
    db.executemany(_PRESENCE_INSERT, ((end, agent, None) for agent, end in boundaries))
    db.executemany(_PRESENCE_INSERT, ((now, agent, 0) for agent, _ in boundaries))
    prune_history(db, now)


def reconcile_presence(
    db: sqlite3.Connection, now: float, agents: Collection[str], online: Collection[str]
) -> None:
    prior = _latest_presence(db)
    changes: list[tuple[float, str, int | None]] = [
        (max(now, prior.get(agent, (now, None))[0]), agent, int(agent in online))
        for agent in agents
        if agent not in prior or prior[agent][1] != int(agent in online)
    ]
    changes.extend(
        (max(now, at), agent, None)
        for agent, (at, state) in prior.items()
        if agent not in agents and state is not None
    )
    db.executemany(_PRESENCE_INSERT, changes)


def prune_history(db: sqlite3.Connection, now: float) -> None:
    cutoff = now - HISTORY_S
    db.execute(
        """DELETE FROM dashboard_events AS old WHERE old.at < ? AND
           (old.kind != 'presence' OR EXISTS (
              SELECT 1 FROM dashboard_events AS newer
              WHERE newer.kind='presence' AND newer.agent=old.agent
                AND newer.at < ? AND (newer.at,newer.seq) > (old.at,old.seq)))""",
        (cutoff, cutoff),
    )
    prune_usage(db, now)
    db.execute("DELETE FROM dashboard_clock")
    db.execute("INSERT INTO dashboard_clock(at) VALUES (?)", (now,))


def prune_usage(db: sqlite3.Connection, now: float) -> None:
    cutoff = now - HISTORY_S
    db.execute("DELETE FROM dashboard_usage WHERE bucket < ?", (int(cutoff // HOUR_S) * HOUR_S,))
    db.execute("DELETE FROM dashboard_usage_baseline WHERE at < ?", (cutoff,))


@dataclass(frozen=True)
class UsageObservation:
    agent: str
    session: str
    at: float
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    context_tokens: int | None = None
    context_capacity: int | None = None


def _counter(previous: int | None, current: int | None) -> tuple[int | None, bool, int]:
    if current is None or (previous is not None and current < previous):
        return previous, False, 0
    return current, True, 0 if previous is None else current - previous


def record_usage(db: sqlite3.Connection, sample: UsageObservation) -> None:
    before = db.execute(
        "SELECT at,model,input_tokens,output_tokens,input_valid,output_valid,"
        "context_tokens,context_capacity "
        "FROM dashboard_usage_baseline "
        "WHERE agent=? AND session=?",
        (sample.agent, sample.session),
    ).fetchone()
    if before is not None and sample.at < before[0]:
        return
    model = sample.model or ""
    bucket = int(sample.at // HOUR_S) * HOUR_S
    if before is not None and sample.at - before[0] > HISTORY_S:
        before = None
    contiguous = before is not None and sample.at - before[0] <= USAGE_GAP_S
    input_total, input_valid, input_delta = _counter(
        None if before is None else before[2], sample.input_tokens
    )
    output_total, output_valid, output_delta = _counter(
        None if before is None else before[3], sample.output_tokens
    )
    if before is None or before[0] < bucket:
        prune_usage(db, sample.at)
    db.execute(
        """INSERT INTO dashboard_usage_baseline VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(agent,session) DO UPDATE SET
             at=excluded.at, model=excluded.model,
             input_tokens=excluded.input_tokens, output_tokens=excluded.output_tokens,
             input_valid=excluded.input_valid, output_valid=excluded.output_valid,
             context_tokens=excluded.context_tokens, context_capacity=excluded.context_capacity""",
        (
            sample.agent,
            sample.session,
            sample.at,
            model,
            input_total,
            output_total,
            input_valid,
            output_valid,
            sample.context_tokens,
            sample.context_capacity,
        ),
    )
    if before is not None and contiguous and (input_delta or output_delta):
        # A sample gap or model switch leaves the affected counter unattributed.
        attributed_input = input_delta if model == before[1] and before[4] else 0
        attributed_output = output_delta if model == before[1] and before[5] else 0
        for name, input_count, output_count in (
            (model, attributed_input, attributed_output),
            ("", input_delta - attributed_input, output_delta - attributed_output),
        ):
            if input_count or output_count:
                key = (bucket, sample.agent, name)
                previous = db.execute(
                    """SELECT input_tokens,output_tokens FROM dashboard_usage
                       WHERE bucket=? AND agent=? AND model=?""",
                    key,
                ).fetchone()
                prior_input, prior_output = (0, 0) if previous is None else map(int, previous)
                db.execute(
                    """INSERT INTO dashboard_usage(bucket,agent,model,input_tokens,output_tokens)
                       VALUES (?, ?, ?, ?, ?) ON CONFLICT(bucket,agent,model) DO UPDATE SET
                       input_tokens=excluded.input_tokens, output_tokens=excluded.output_tokens""",
                    (*key, str(prior_input + input_count), str(prior_output + output_count)),
                )
    context_changed = (
        before is None
        or model != before[1]
        or input_delta
        or output_delta
        or (sample.context_tokens, sample.context_capacity) != tuple(before[6:])
    )
    if context_changed and (
        sample.context_tokens is not None or sample.context_capacity is not None
    ):
        db.execute(
            """INSERT INTO dashboard_usage VALUES (?, ?, ?, 0, 0, ?, ?, ?)
               ON CONFLICT(bucket,agent,model) DO UPDATE SET context_tokens=excluded.context_tokens,
                 context_capacity=excluded.context_capacity, context_at=excluded.context_at
               WHERE context_at IS NULL OR excluded.context_at >= context_at""",
            (
                bucket,
                sample.agent,
                model,
                sample.context_tokens,
                sample.context_capacity,
                sample.at,
            ),
        )
