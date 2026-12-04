"""Project analytics from committed local records and bounded telemetry."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from itertools import groupby

from mz_relay.errors import RelayError
from mz_relay.ids import CROCKFORD
from mz_relay.paths import Paths
from mz_relay.roster import NAME_RE

HOUR = 3600
RANGES = frozenset({24, 168, 720})
PROJECT_LIMIT = 256
AGENT_LIMIT = 128
USAGE_MODELS = 20
USAGE_AGENTS = 12


@dataclass(frozen=True)
class Window:
    start: float
    end: float
    hours: int
    project: str | None

    @property
    def params(self) -> dict[str, object]:
        return {
            "start": self.start,
            "end": self.end,
            "project": self.project,
            "width": HOUR if self.hours == 24 else 24 * HOUR,
            "bins": 24 if self.hours == 24 else self.hours // 24,
            "usage_start": math.ceil(self.start / HOUR) * HOUR,
            "usage_end": math.floor(self.end / HOUR) * HOUR,
        }


_LINKED_COUNTS = """
    SELECT key,count,{links} FROM (
        SELECT *,count(*) OVER (PARTITION BY key) AS count,
            row_number() OVER (PARTITION BY key ORDER BY recent DESC) AS rank
        FROM ({source})
    ) WHERE rank=1 ORDER BY key
"""
_BINS = """
    bins(i) AS (
        VALUES (0) UNION ALL SELECT i+1 FROM bins WHERE i+1<:bins
    )
"""
_TREND = """
    SELECT :start+b.i*:width AS at,{totals},
        max(first_id) FILTER (WHERE rank=1) AS {first},
        max(second_id) FILTER (WHERE rank=1) AS {second}
    FROM bins b LEFT JOIN (
        SELECT *,row_number() OVER (PARTITION BY i ORDER BY at DESC,first_id,second_id) AS rank
        FROM (
            SELECT min(:bins-1,CAST((at-:start)/:width AS INTEGER)) AS i,*
            FROM ({points}) WHERE at BETWEEN :start AND :end
        )
    ) p ON b.i=p.i
    GROUP BY b.i ORDER BY b.i
"""
_STAGE_EVENTS = {
    "posted": "open",
    "schedule_posted": "open",
    "claimed": "in_progress",
    "to_review": "review",
    "approve": "done",
    "cancelled": "cancelled",
    "released": "open",
    "reclaimed": "open",
    **{f"moved_{state}": state for state in ("open", "in_progress", "review", "done", "cancelled")},
    **dict.fromkeys(("reassigned", "reject", "claim_revoked", "schedule_failed"), None),
}


def _rows(rows: Iterable[sqlite3.Row]) -> list[dict[str, object]]:
    return [dict(row) for row in rows]


def _tables(db: sqlite3.Connection, schema: str) -> set[str]:
    rows = db.execute(f"SELECT name FROM {schema}.sqlite_schema WHERE type='table'")
    return {row[0] for row in rows}


def _trend(points: str, fields: Iterable[str], link: tuple[str, str]) -> str:
    totals = ",".join(f"count(*) FILTER (WHERE kind='{field}') AS {field}" for field in fields)
    return _TREND.format(totals=totals, points=points, first=link[0], second=link[1])


def _latencies(samples: str) -> str:
    return f"""
        SELECT key, count(*) AS count,
            avg(seconds) FILTER (WHERE rank IN ((n+1)/2,(n+2)/2)) AS median_s,
            max(seconds) FILTER (WHERE rank=(95*n+99)/100) AS p95_s
        FROM (
            SELECT *,row_number() OVER (PARTITION BY key ORDER BY seconds) AS rank,
                count(*) OVER (PARTITION BY key) AS n
            FROM ({samples}) WHERE seconds>=0
        ) GROUP BY key ORDER BY key
    """


def _tickets(db: sqlite3.Connection, window: Window, board: set[str]) -> dict[str, object]:
    if "tasks" not in board:
        return {"stages": [], "throughput": [], "time_in_stage": []}
    filter_ = "(:project IS NULL OR t.project=:project)"
    columns = {row[1] for row in db.execute("PRAGMA board.table_info(tasks)")}
    state = (
        "CASE WHEN t.archived THEN 'archived' ELSE t.state END"
        if "archived" in columns
        else "t.state"
    )
    stages = _LINKED_COUNTS.format(
        source=f"""SELECT {state} AS key,t.project,t.id AS ticket,t.updated_at AS recent
                   FROM board.tasks t WHERE {filter_}""",
        links="project,ticket",
    )
    points = f"""SELECT t.created_at AS at,'opened' AS kind,t.project AS first_id,t.id AS second_id
                FROM board.tasks t WHERE {filter_}"""
    spans: list[dict[str, object]] = []
    if "task_events" in board:
        kinds = ",".join(f"'{kind}'" for kind in _STAGE_EVENTS)
        cases = " ".join(
            f"WHEN '{kind}' THEN '{state}'" for kind, state in _STAGE_EVENTS.items() if state
        )
        cte = f"""
            stages AS (
                SELECT e.task,e.at,e.id,e.kind,t.project,CASE e.kind {cases} END AS stage
                FROM board.task_events e JOIN board.tasks t ON t.id=e.task
                WHERE {filter_} AND e.kind IN ({kinds}) AND e.at<=:end
                  AND (t.updated_at>=:start OR t.created_at>=:start)
            ),
            states AS (
                SELECT *, lag(stage) OVER (PARTITION BY task ORDER BY id) AS previous
                FROM stages
            ),
            changes AS (
                SELECT * FROM states WHERE stage IS NOT previous OR stage IS NULL
            )
        """
        durations = """
            SELECT stage AS key,finished-at AS seconds FROM (
                SELECT stage,at,lead(at) OVER timeline AS finished,
                       lead(stage) OVER timeline AS next,lead(kind) OVER timeline AS transition
                FROM changes WINDOW timeline AS (PARTITION BY task ORDER BY id)
            ) WHERE stage IN ('open','in_progress','review')
                AND (next IS NOT NULL OR (stage='review' AND transition='reject'))
                AND finished BETWEEN :start AND :end
        """
        spans = _rows(db.execute(f"WITH {cte} {_latencies(durations)}", window.params))
        points += (
            " UNION ALL SELECT at,stage,project,task FROM changes "
            "WHERE stage IN ('done','cancelled')"
        )
        trend_cte = f"WITH RECURSIVE {_BINS}, {cte}"
    else:
        trend_cte = f"WITH RECURSIVE {_BINS}"
    trend = _trend(points, ("opened", "done", "cancelled"), ("project", "ticket"))
    return {
        "stages": _rows(db.execute(stages, window.params)),
        "throughput": _rows(db.execute(f"{trend_cte} {trend}", window.params)),
        "time_in_stage": spans,
    }


def _event_table(relay: set[str]) -> str | None:
    return next((f"main.{name}" for name in ("dashboard_events", "events") if name in relay), None)


def _messages(
    db: sqlite3.Connection, window: Window, relay: set[str], board: set[str]
) -> dict[str, object]:
    empty = {"count": 0, "median_s": None, "p95_s": None}
    result: dict[str, object] = {
        "outcomes": [],
        "activity": [],
        "delivery": empty,
        "ack": empty,
        "observed_from": None,
    }
    if "messages" not in relay:
        return result
    project_scope = "0"
    if "managed_workers" in board:
        project_scope = """EXISTS(SELECT 1 FROM board.managed_workers w
            WHERE w.worker_id IN (m.source,m.recipient) AND w.project=:project)
            AND NOT EXISTS(SELECT 1 FROM board.managed_workers w
                WHERE w.worker_id IN (m.source,m.recipient) AND w.project<>:project)"""
    if "managed_dispatch_outbox" in board:
        project_scope = f"""COALESCE((SELECT d.project=:project FROM board.managed_dispatch_outbox d
            WHERE d.message_id=m.id AND d.principal=m.source AND d.worker_id=m.recipient),
            ({project_scope}))"""
    eligible = f"(:project IS NULL OR ({project_scope}))"
    groups = _LINKED_COUNTS.format(
        source=f"""SELECT m.source,m.id,m.status AS key,m.updated_at AS recent
                   FROM main.messages m WHERE {eligible} AND m.created_at BETWEEN :start AND :end
                """,
        links="source,id",
    )
    result["outcomes"] = _rows(db.execute(groups, window.params))
    cte = f"WITH RECURSIVE {_BINS}"
    points = f"""SELECT m.created_at AS at,'sent' AS kind,m.source AS first_id,m.id AS second_id
                 FROM main.messages m WHERE {eligible}"""
    if (events := _event_table(relay)) is not None:
        result["observed_from"] = db.execute(
            f"SELECT min(at) FROM {events} WHERE kind='message' AND at<=:end", window.params
        ).fetchone()[0]
        cte += f""",
            observed AS (
                SELECT e.source,e.id,min(e.at)<=m.created_at AS start_observed,
                    min(e.at) FILTER (WHERE e.status='queued') AS queued,
                    min(e.at) FILTER (WHERE e.status='delivered') AS delivered,
                    min(e.at) FILTER (WHERE e.status='acked') AS acked
                FROM {events} e JOIN main.messages m ON m.source=e.source AND m.id=e.id
                WHERE {eligible} AND e.kind='message' AND e.at<=:end
                    AND m.updated_at>=:start
                GROUP BY e.source,e.id
            )
        """
        # Ignore a later requeue if pruning removed the start of the message's history.
        samples = """
            SELECT 'delivery' AS key,delivered-queued AS seconds
            FROM observed WHERE start_observed AND delivered BETWEEN :start AND :end
            UNION ALL
            SELECT 'ack' AS key,acked-delivered AS seconds
            FROM observed WHERE acked BETWEEN :start AND :end
        """
        for row in db.execute(f"{cte} {_latencies(samples)}", window.params):
            result[row["key"]] = {k: row[k] for k in ("count", "median_s", "p95_s")}
        points += """
            UNION ALL SELECT delivered,'delivered',source,id FROM observed
            UNION ALL SELECT acked,'acked',source,id FROM observed
        """
    trend = _trend(points, ("sent", "delivered", "acked"), ("source", "id"))
    result["activity"] = _rows(db.execute(f"{cte} {trend}", window.params))
    return result


def _ulid_prefix(milliseconds: int) -> str:
    # Launch job IDs are minted locally and encode the creation timestamp.
    stamp = min((1 << 48) - 1, max(0, milliseconds))
    return "".join(CROCKFORD[(stamp >> shift) & 31] for shift in range(45, -1, -5))


def _agents(
    db: sqlite3.Connection, window: Window, relay: set[str], board: set[str]
) -> tuple[dict[str, object], bool]:
    params = window.params
    presence: list[dict[str, object]] = []
    jobs: list[dict[str, object]] = []
    if (events := _event_table(relay)) is not None:
        worker_join = (
            "LEFT JOIN board.managed_workers w ON w.worker_id=e.agent"
            if "managed_workers" in board
            else "LEFT JOIN (SELECT NULL AS worker_id,NULL AS project WHERE 0) w ON 0"
        )
        presence = _rows(
            db.execute(
                f"""
            WITH history AS (
                SELECT e.*, w.project, lead(e.at,1,:end) OVER (
                    PARTITION BY e.agent ORDER BY e.at,e.seq
                ) AS next
                FROM {events} e {worker_join}
                WHERE e.kind='presence' AND e.at<=:end AND (:project IS NULL OR w.project=:project)
            )
            SELECT agent,project,
                sum(CASE WHEN online=1 THEN next-max(at,:start) ELSE 0 END) AS online_s,
                sum(next-max(at,:start)) AS observed_s
            FROM history WHERE next>max(at,:start) AND online IS NOT NULL
            GROUP BY agent,project ORDER BY observed_s DESC,agent LIMIT {AGENT_LIMIT + 1}
        """,
                params,
            )
        )
    if {"managed_workers", "managed_attempts", "managed_launch_jobs"} <= board:
        first = _ulid_prefix(math.ceil(window.start * 1000))
        last = _ulid_prefix(math.floor(window.end * 1000)) + "Z" * 16
        groups = _LINKED_COUNTS.format(
            source="""SELECT j.job AS key,w.worker_id AS agent,j.job_id AS recent
                FROM board.managed_launch_jobs j JOIN board.managed_attempts a USING(attempt_id)
                JOIN board.managed_workers w USING(worker_id)
                WHERE (:project IS NULL OR w.project=:project)
                    AND j.job_id BETWEEN :first AND :last""",
            links="agent",
        )
        jobs = _rows(db.execute(groups, {**params, "first": first, "last": last}))
    return {"presence": presence[:AGENT_LIMIT], "jobs": jobs}, len(presence) > AGENT_LIMIT


def _usage_agents(rows: Iterable[sqlite3.Row]) -> Iterator[dict[str, object]]:
    for agent, samples in groupby(rows, key=lambda row: row["agent"]):
        inputs = outputs = 0
        context_at: float | None = None
        context: int | None = None
        capacity: int | None = None
        project: str | None = None
        for sample in samples:
            project = sample["project"]
            inputs += int(sample["input_tokens"])
            outputs += int(sample["output_tokens"])
            if sample["context_at"] is not None and (
                context_at is None or sample["context_at"] > context_at
            ):
                context_at = sample["context_at"]
                context = sample["context_tokens"]
                capacity = sample["context_capacity"]
        yield {
            "agent": agent,
            "project": project,
            # An hourly bucket may contain only context. No delta is stored for an idle sample.
            "input_tokens": str(inputs) if inputs else None,
            "output_tokens": str(outputs) if outputs else None,
            "context_at": context_at,
            "context_tokens": None if context is None else str(context),
            "context_capacity": None if capacity is None else str(capacity),
        }


def _token_count(row: dict[str, object], kind: str) -> int:
    return int(str(row[kind] or 0))


def _token_total(row: dict[str, object]) -> int:
    return _token_count(row, "input_tokens") + _token_count(row, "output_tokens")


def _lifetime_usage(
    db: sqlite3.Connection, window: Window, relay: set[str], board: set[str]
) -> tuple[list[dict[str, object]], bool]:
    sources = []
    if "static_session_usage" in relay and window.project is None:
        sources.append("""SELECT agent,input_tokens,output_tokens,
            input_tokens IS NULL AS input_incomplete,output_tokens IS NULL AS output_incomplete
            FROM main.static_session_usage""")
    if {"managed_session_usage", "managed_workers"} <= board:
        sources.append("""SELECT u.worker_id AS agent,u.input_tokens,u.output_tokens,
            u.input_incomplete,u.output_incomplete FROM board.managed_session_usage u
            JOIN board.managed_workers w ON w.worker_id=u.worker_id
            WHERE (:project IS NULL OR w.project=:project)""")
    if not sources:
        return [], False
    sessions = db.execute(" UNION ALL ".join(sources) + " ORDER BY agent", window.params)
    totals: list[dict[str, object]] = []
    for agent, samples in groupby(sessions, key=lambda row: row["agent"]):
        recorded = list(samples)
        row: dict[str, object] = {"agent": agent}
        for direction in ("input", "output"):
            key = f"{direction}_tokens"
            values = [sample[key] for sample in recorded if sample[key] is not None]
            incomplete = any(sample[f"{direction}_incomplete"] for sample in recorded)
            row[key] = str(sum(values)) if values and not incomplete else None
        if row["input_tokens"] is not None or row["output_tokens"] is not None:
            totals.append(row)
    totals.sort(key=_token_total, reverse=True)
    return totals[:AGENT_LIMIT], len(totals) > AGENT_LIMIT


def _usage(
    db: sqlite3.Connection, window: Window, relay: set[str], board: set[str]
) -> tuple[list[dict[str, object]], bool]:
    sources = []
    within = "u.bucket BETWEEN :usage_start AND :usage_end"
    if "dashboard_usage" in relay and window.project is None:
        sources.append(f"SELECT u.*,NULL AS project FROM main.dashboard_usage u WHERE {within}")
    if {"dashboard_usage", "managed_workers"} <= board:
        sources.append(f"""SELECT u.*,w.project FROM board.dashboard_usage u
            JOIN board.managed_workers w ON w.worker_id=u.agent
            WHERE (:project IS NULL OR w.project=:project) AND {within}""")
    if not sources:
        return [], False
    query = " UNION ALL ".join(sources)
    output: list[dict[str, object]] = []
    omitted = False
    for model, rows in groupby(
        db.execute(query + " ORDER BY model,agent", window.params), key=lambda row: row["model"]
    ):
        agents = sorted(_usage_agents(rows), key=_token_total, reverse=True)
        inputs = sum(_token_count(row, "input_tokens") for row in agents)
        outputs = sum(_token_count(row, "output_tokens") for row in agents)
        output.append(
            {
                "model": model or None,
                "input_tokens": str(inputs) if inputs else None,
                "output_tokens": str(outputs) if outputs else None,
                "agents": agents[:USAGE_AGENTS],
            }
        )
        omitted |= len(agents) > USAGE_AGENTS
    output.sort(key=_token_total, reverse=True)
    return output[:USAGE_MODELS], omitted or len(output) > USAGE_MODELS


def _runs_and_decisions(
    db: sqlite3.Connection, window: Window, relay: set[str], board: set[str]
) -> dict[str, object]:
    result: dict[str, object] = {"schedules": [], "decisions": []}
    if {"managed_schedule_runs", "managed_schedules"} <= board:
        has_tickets = "managed_schedule_tickets" in board
        join = (
            """LEFT JOIN board.managed_schedule_tickets t
            ON t.run_id=r.run_id AND t.generation=r.generation"""
            if has_tickets
            else ""
        )
        ticket = "t.ticket_id" if has_tickets else "NULL"
        source = f"""SELECT r.state AS key,s.project,{ticket} AS ticket,r.updated_at AS recent
            FROM board.managed_schedule_runs r JOIN board.managed_schedules s USING(schedule_id)
            {join} WHERE (:project IS NULL OR s.project=:project)
                AND r.created_at BETWEEN :start AND :end"""
        result["schedules"] = _rows(
            db.execute(_LINKED_COUNTS.format(source=source, links="project,ticket"), window.params)
        )
    if "human_decisions" in relay:
        source = """SELECT status AS key,project,
                CASE WHEN json_valid(request) THEN json_extract(request,'$.ticket') END AS ticket,
                coalesce(answered_at,created_at) AS recent
            FROM main.human_decisions WHERE (:project IS NULL OR project=:project)
                AND created_at<=:end AND (status='pending' OR answered_at BETWEEN :start AND :end)
            """
        result["decisions"] = _rows(
            db.execute(_LINKED_COUNTS.format(source=source, links="project,ticket"), window.params)
        )
    return result


def dashboard_stats(paths: Paths, now: float, hours: int, project: str | None) -> dict[str, object]:
    """Read the chart data without opening a write transaction or retaining message text."""
    if type(hours) is not int or hours not in RANGES or not math.isfinite(now):
        raise RelayError("invalid_args", "invalid Dashboard time range")
    if project is not None and (not isinstance(project, str) or not NAME_RE.fullmatch(project)):
        raise RelayError("invalid_args", "invalid Dashboard project")
    window = Window(now - hours * HOUR, now, hours, project)
    path = paths.state_dir / "ext" / "board.db"
    main = paths.db.resolve().as_uri() + "?mode=ro" if paths.db.is_file() else ":memory:"
    attached = path.resolve().as_uri() + "?mode=ro" if path.is_file() else ":memory:"
    with closing(sqlite3.connect(main, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("ATTACH DATABASE ? AS board", (attached,))
        db.execute("BEGIN")
        relay, board = _tables(db, "main"), _tables(db, "board")
        projects: list[dict[str, object]] = []
        if "projects" in board:
            projects = _rows(
                db.execute(
                    "SELECT name AS id,substr(title,1,160) AS title FROM board.projects "
                    "ORDER BY name LIMIT ?",
                    (PROJECT_LIMIT + 1,),
                )
            )
        agents, presence_omitted = _agents(db, window, relay, board)
        usage, usage_omitted = _usage(db, window, relay, board)
        lifetime_usage, lifetime_omitted = _lifetime_usage(db, window, relay, board)
        return {
            "from": window.start,
            "to": now,
            "hours": hours,
            "project": project,
            "projects": projects[:PROJECT_LIMIT],
            "tickets": _tickets(db, window, board),
            "relay": _messages(db, window, relay, board),
            "agents": agents,
            **_runs_and_decisions(db, window, relay, board),
            "usage": usage,
            "lifetime_usage": lifetime_usage,
            "usage_from": window.params["usage_start"],
            "links": {"board": "projects" in board},
            "limits": {
                "projects": len(projects) > PROJECT_LIMIT,
                "presence": presence_omitted,
                "usage": usage_omitted,
                "lifetime_usage": lifetime_omitted,
            },
        }
