"""Durable pool slots and capacity reservations on the managed Board database."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from itertools import chain, islice
from typing import cast

from mz_relay.errors import RelayError
from mz_relay.ext.board_admin import write_grant
from mz_relay.ext.board_data import transaction
from mz_relay.ids import new_id, valid_id
from mz_relay.managed.attempts import AttemptRecords, AttemptStatus, StartResult
from mz_relay.managed.config import ControlSelection
from mz_relay.managed.contracts import AttemptRef, ControlAction, JobState, ProcessState
from mz_relay.managed.records import ManagedRecords, MutationScope, _Mutation
from mz_relay.managed.team_data import current_attempt, pool_allows_work, worker_record
from mz_relay.roster import NAME_RE

log = logging.getLogger(__name__)
MAX_POOL_SLOTS = 64
_LIVE = (ProcessState.STARTING, ProcessState.RUNNING)
_OVERVIEW = """SELECT p.name,w.slot_key AS template_slot,substr(p.role,1,256) AS role,
                     p.minimum,p.maximum,p.enabled,p.settings_revision
              FROM managed_worker_pools p JOIN managed_workers w ON w.worker_id=p.template_id"""


@dataclass(frozen=True)
class PoolKey:
    project: str
    name: str

    def __post_init__(self) -> None:
        if not all(
            isinstance(value, str) and NAME_RE.fullmatch(value)
            for value in (self.project, self.name)
        ):
            raise RelayError("invalid_args", "invalid managed project or pool name")


@dataclass(frozen=True)
class PoolSpec:
    template_slot: str
    minimum: int
    maximum: int
    enabled: bool = True

    def __post_init__(self) -> None:
        if (
            type(self.minimum) is not int
            or type(self.maximum) is not int
            or not 0 <= self.minimum <= self.maximum <= MAX_POOL_SLOTS
            or type(self.enabled) is not bool
            or not isinstance(self.template_slot, str)
            or not NAME_RE.fullmatch(self.template_slot)
        ):
            raise RelayError("invalid_args", "invalid pool bounds, template or enabled setting")


class PoolDesired(StrEnum):
    ACTIVE = "active"
    DRAINING = "draining"
    STOPPED = "stopped"


@dataclass(frozen=True)
class PoolSlot:
    worker_id: str
    ordinal: int
    desired: PoolDesired
    process_state: ProcessState | None
    reserved: bool
    holding: bool
    ready: bool = False
    starting: bool = False

    @property
    def occupies_capacity(self) -> bool:
        return self.reserved or self.process_state in _LIVE or self.desired is PoolDesired.DRAINING


@dataclass(frozen=True)
class PoolOverview:
    name: str
    template_slot: str
    role: str
    minimum: int
    maximum: int
    enabled: bool
    settings_revision: int


@dataclass(frozen=True)
class PoolAvailability:
    ready: int
    starting: int
    occupied: int
    shortfall: int
    at_capacity: bool
    recovery_blocked: bool


@dataclass(frozen=True)
class PoolStatus:
    settings: PoolOverview
    slots: tuple[PoolSlot, ...]
    availability: PoolAvailability


def _overview(row: sqlite3.Row) -> PoolOverview:
    return PoolOverview(
        row["name"],
        row["template_slot"],
        row["role"],
        row["minimum"],
        row["maximum"],
        bool(row["enabled"]),
        row["settings_revision"],
    )


@dataclass(frozen=True)
class _Pool:
    template_id: str
    profile_id: str
    role: str
    minimum: int
    maximum: int
    enabled: bool
    repo_alias: str
    revision: int
    archived: bool

    def selection(self, key: PoolKey, action: ControlAction) -> ControlSelection:
        return ControlSelection(action, key.project, self.repo_alias, frozenset({self.profile_id}))


def _pool(db: sqlite3.Connection, key: PoolKey) -> _Pool:
    row = db.execute(
        """SELECT pool.template_id, pool.profile_id, pool.role, pool.minimum, pool.maximum,
                  pool.enabled, mp.repo_alias, mp.revision, p.archived
           FROM managed_worker_pools pool JOIN managed_projects mp USING(project)
           JOIN projects p ON p.name=mp.project WHERE pool.project=? AND pool.name=?""",
        (key.project, key.name),
    ).fetchone()
    if row is None:
        raise RelayError("not_found", "no such managed worker pool")
    return _Pool(*row)


def _slots(db: sqlite3.Connection, key: PoolKey, pool: _Pool) -> tuple[PoolSlot, ...]:
    rows = db.execute(
        """SELECT s.worker_id, s.ordinal, s.reservation_operation, a.process_state,
                  EXISTS (SELECT 1 FROM tasks t WHERE t.project=s.project
                          AND t.assignee=s.worker_id AND t.state IN ('in_progress', 'review'))
                     AS holding
           FROM managed_pool_slots s LEFT JOIN managed_attempts a
                ON a.worker_id=s.worker_id AND a.is_current=1
           WHERE s.project=? AND s.pool=? ORDER BY s.ordinal""",
        (key.project, key.name),
    )
    slots: list[PoolSlot] = []
    for row in rows:
        state = ProcessState(row["process_state"]) if row["process_state"] is not None else None
        holding = bool(row["holding"])
        desired = PoolDesired.ACTIVE
        if not pool.enabled or pool.archived or row["ordinal"] > pool.maximum:
            desired = PoolDesired.DRAINING if state in _LIVE or holding else PoolDesired.STOPPED
        slots.append(
            PoolSlot(
                row["worker_id"],
                row["ordinal"],
                desired,
                state,
                row["reservation_operation"] is not None,
                holding,
            )
        )
    return tuple(slots)


def _retire_excess(db: sqlite3.Connection, key: PoolKey, pool: _Pool) -> None:
    slots = _slots(db, key, pool)
    pending_spawn = {
        row["worker_id"]
        for row in db.execute(
            """SELECT w.worker_id FROM managed_pool_workers w
               JOIN managed_pool_slots s USING(worker_id)
               WHERE s.project=? AND s.pool=? AND w.spawn_attempt IS NOT NULL""",
            (key.project, key.name),
        )
    }
    fixed = {
        slot.worker_id
        for slot in slots
        if slot.process_state in _LIVE or slot.desired is PoolDesired.DRAINING
    } - pending_spawn
    free = max(0, pool.maximum - len(fixed))
    for slot in slots:
        if slot.worker_id in fixed:
            continue
        if not slot.reserved and slot.worker_id not in pending_spawn:
            continue
        if (
            slot.desired is PoolDesired.ACTIVE
            and free
            and (slot.process_state is None or slot.worker_id in pending_spawn)
        ):
            free -= 1
        else:
            _cancel(db, slot.worker_id)


def _cancel(db: sqlite3.Connection, worker_id: str) -> None:
    db.execute("UPDATE managed_pool_workers SET spawn_attempt=NULL WHERE worker_id=?", (worker_id,))
    db.execute(
        """UPDATE managed_pool_slots
           SET reservation_principal=NULL, reservation_operation=NULL WHERE worker_id=?""",
        (worker_id,),
    )


def _health_slots(
    db: sqlite3.Connection,
    slots: tuple[PoolSlot, ...],
    attested: Callable[[AttemptStatus], bool] | None,
) -> tuple[PoolSlot, ...]:
    checked: list[PoolSlot] = []
    for slot in slots:
        if slot.desired is PoolDesired.ACTIVE and slot.process_state in _LIVE:
            attempt = current_attempt(db, slot.worker_id)
            assert attempt is not None
            row = AttemptRecords._hydrate(db, attempt)
            ready = attested is not None and attested(row)
            starting = row.job in {JobState.PENDING, JobState.RUNNING}
            slot = replace(slot, ready=ready, starting=starting)
        checked.append(slot)
    return tuple(checked)


def _released_slots(db: sqlite3.Connection, key: PoolKey) -> frozenset[str]:
    return frozenset(
        row["worker_id"]
        for row in db.execute(
            """SELECT a.worker_id FROM managed_pool_slots s
               JOIN managed_attempts a USING(worker_id)
               JOIN managed_launch_jobs j USING(attempt_id)
               WHERE s.project=? AND s.pool=? AND a.is_current=1
                 AND a.process_state=? AND j.job=?""",
            (key.project, key.name, ProcessState.EXITED, JobState.RELEASED),
        )
    )


class PoolRecords:
    """Manage durable desired capacity and reserve exact identities under the Board fence."""

    def __init__(self, records: ManagedRecords) -> None:
        self.records = records

    def configure(
        self,
        key: PoolKey,
        spec: PoolSpec,
        *,
        scope: MutationScope,
        operation_id: str | None = None,
        expected_revision: int | None = None,
    ) -> int:
        if expected_revision is not None and (
            type(expected_revision) is not int or expected_revision < 0
        ):
            raise RelayError("invalid_args", "invalid pool settings revision")
        mutation = (
            None
            if operation_id is None
            else _Mutation.from_input(
                scope,
                operation_id,
                ("pool_configure", key.project, key.name, asdict(spec), expected_revision),
            )
        )
        with self.records.connect() as db, transaction(db):
            if mutation is not None and (replay := mutation.replay(db)) is not None:
                return replay
            template = db.execute(
                """SELECT w.worker_id, COALESCE(pool.profile_id, w.profile_id) AS profile_id,
                          COALESCE(pool.role, json_extract(w.launch_spec, '$.role')) AS role,
                          m.repo_alias, COALESCE(pool.settings_revision, 0) AS settings_revision
                   FROM managed_workers w JOIN managed_projects m USING(project)
                   LEFT JOIN managed_worker_pools pool ON pool.project=w.project AND pool.name=?
                   WHERE w.project=? AND w.slot_key=?
                   AND (w.profile_id IS NOT NULL OR pool.template_id=w.worker_id)""",
                (key.name, key.project, spec.template_slot),
            ).fetchone()
            if template is None:
                raise RelayError("not_found", "no configured pool template in the project")
            selection = ControlSelection(
                ControlAction.TEAM_SAVE,
                key.project,
                template["repo_alias"],
                frozenset({template["profile_id"]}),
            )
            scope.require(selection)
            current = int(template["settings_revision"])
            if expected_revision is not None and current != expected_revision:
                raise RelayError("conflict", f"pool settings revision is {current}")
            row = db.execute(
                """INSERT INTO managed_worker_pools(
                       project,name,template_id,profile_id,role,minimum,maximum,enabled
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(project, name) DO UPDATE SET minimum=excluded.minimum,
                       maximum=excluded.maximum, enabled=excluded.enabled,
                       settings_revision=managed_worker_pools.settings_revision+1
                   WHERE template_id=excluded.template_id RETURNING settings_revision""",
                (
                    key.project,
                    key.name,
                    template["worker_id"],
                    template["profile_id"],
                    template["role"],
                    spec.minimum,
                    spec.maximum,
                    spec.enabled,
                ),
            ).fetchone()
            if row is None:
                raise RelayError("conflict", "the pool template, role and profile are fixed")
            revision = int(row["settings_revision"])
            _retire_excess(db, key, _pool(db, key))
            if mutation is not None:
                mutation.record(db, selection, revision)
        log.info("configured managed pool %s/%s", key.project, key.name)
        return revision

    def slots(self, key: PoolKey) -> tuple[PoolSlot, ...]:
        with self.records.connect() as db:
            # Keep desired settings and the observed attempt rows in one snapshot.
            db.execute("BEGIN")
            return _slots(db, key, _pool(db, key))

    def overview(self, project: str, after: str, limit: int) -> tuple[PoolOverview, ...]:
        with self.records.connect() as db:
            return tuple(
                _overview(row)
                for row in db.execute(
                    f"{_OVERVIEW} WHERE p.project=? AND p.name>? ORDER BY p.name LIMIT ?",
                    (project, after, limit),
                )
            )

    def status(self, key: PoolKey, attested: Callable[[AttemptStatus], bool]) -> PoolStatus:
        with self.records.connect() as db:
            db.execute("BEGIN")
            pool = _pool(db, key)
            settings = _overview(
                db.execute(
                    f"{_OVERVIEW} WHERE p.project=? AND p.name=?", (key.project, key.name)
                ).fetchone()
            )
            slots = _health_slots(db, _slots(db, key, pool), attested)
            ready = sum(slot.ready for slot in slots)
            starting = sum(slot.starting for slot in slots)
            occupied = sum(slot.occupies_capacity for slot in slots)
            shortfall = max(0, pool.minimum - ready) if pool.enabled and not pool.archived else 0
            recovery_blocked = shortfall > starting and not self._select(
                pool, slots, None, reusable=_released_slots(db, key), runtime=True
            )
            return PoolStatus(
                settings,
                slots,
                PoolAvailability(
                    ready=ready,
                    starting=starting,
                    occupied=occupied,
                    shortfall=shortfall,
                    at_capacity=occupied >= pool.maximum,
                    recovery_blocked=recovery_blocked,
                ),
            )

    def selection(self, key: PoolKey) -> ControlSelection:
        with self.records.connect() as db:
            return _pool(db, key).selection(key, ControlAction.POOL_SCALE)

    def enabled_page(self, project: str, after: str, limit: int) -> tuple[PoolKey, ...]:
        with self.records.connect() as db:
            return tuple(
                PoolKey(project, row["name"])
                for row in db.execute(
                    "SELECT name FROM managed_worker_pools WHERE project=? AND name>? "
                    "AND enabled=1 AND minimum>0 ORDER BY name LIMIT ?",
                    (project, after, limit),
                )
            )

    def protect_idle(self, ref: AttemptRef, attested: Callable[[AttemptStatus], bool]) -> bool:
        """Protect the active floor and let draining ticket owners finish their reports."""
        with self.records.connect() as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT project,pool FROM managed_pool_slots WHERE worker_id=?", (ref.worker_id,)
            ).fetchone()
            if row is None:
                return False
            key = PoolKey(row["project"], row["pool"])
            pool = _pool(db, key)
            slots = _health_slots(db, _slots(db, key, pool), attested)
            warm = [slot.worker_id for slot in slots if slot.ready][: pool.minimum]
            if ref.worker_id in warm:
                return True
            return (
                not pool_allows_work(db, ref.worker_id)
                and db.execute(
                    "SELECT 1 FROM tasks WHERE project=? AND assignee=? AND attempt_id=? "
                    "AND state='review' LIMIT 1",
                    (key.project, ref.worker_id, ref.attempt_id),
                ).fetchone()
                is not None
            )

    def queue(
        self,
        key: PoolKey,
        *,
        operation_id: str,
        scope: MutationScope,
        owner: str,
        count: int | None = None,
        attested: Callable[[AttemptStatus], bool] | None = None,
    ) -> StartResult:
        """Allocate exact identities and queue their starts in one Board transaction."""
        self._validate_count(count)
        mutation = _Mutation.from_input(
            scope, operation_id, (ControlAction.POOL_SCALE, key.project, key.name, count)
        )
        with self.records.connect() as db, transaction(db):
            if mutation.replay(db) is not None:
                row = db.execute(
                    "SELECT jobs FROM managed_start_results WHERE principal=? AND operation_id=?",
                    (scope.principal, operation_id),
                ).fetchone()
                return StartResult(tuple(cast(list[str], json.loads(row["jobs"]))), False)
            pool = _pool(db, key)
            selection = pool.selection(key, ControlAction.POOL_SCALE)
            scope.require(selection)
            if not pool.enabled or pool.archived:
                if count is not None:
                    raise RelayError("conflict", "managed pool capacity is disabled")
                return StartResult((), False)
            self._require_template(db, pool)
            slots = _slots(db, key, pool)
            if count is None:
                slots = _health_slots(db, slots, attested)
            reusable = _released_slots(db, key)
            ordinals = self._select(pool, slots, count, reusable=reusable, runtime=True)
            if not ordinals:
                return StartResult((), False)
            mutation.record(db, selection, pool.revision)
            jobs = []
            for ordinal in ordinals:
                worker = self._reserve_slot(db, key, slots, ordinal, mutation)
                self._materialize(db, key.project, pool.template_id, worker)
                if worker in reusable:
                    db.execute(
                        "UPDATE managed_attempts SET is_current=0 "
                        "WHERE worker_id=? AND is_current=1",
                        (worker,),
                    )
                jobs.append(AttemptRecords._queue_pool(db, worker, pool.revision, owner))
            db.execute(
                "INSERT INTO managed_start_results VALUES (?, ?, ?)",
                (scope.principal, operation_id, json.dumps(jobs)),
            )
        log.info("queued %d starts for managed pool %s/%s", len(jobs), key.project, key.name)
        return StartResult(tuple(jobs), True)

    @staticmethod
    def _materialize(db: sqlite3.Connection, project: str, template: str, worker: str) -> None:
        inserted = db.execute(
            """INSERT INTO managed_pool_workers(worker_id,profile_id,launch_spec,limits)
               SELECT ?, profile_id, launch_spec, limits FROM managed_workers WHERE worker_id=?
               ON CONFLICT(worker_id) DO UPDATE SET profile_id=excluded.profile_id,
                   launch_spec=excluded.launch_spec, limits=excluded.limits
               RETURNING worker_id""",
            (worker, template),
        ).fetchone()
        assert inserted is not None
        # A reused slot keeps its own current grant, including any operator revocation.
        if (
            db.execute(
                "SELECT 1 FROM managed_attempts WHERE worker_id=? LIMIT 1", (worker,)
            ).fetchone()
            is None
        ):
            access = db.execute(
                """SELECT COALESCE(g.access,p.default_access) FROM projects p
                   LEFT JOIN grants g ON g.project=p.name AND g.agent=? WHERE p.name=?""",
                (template, project),
            ).fetchone()[0]
            write_grant(db, project, worker, access)

    @staticmethod
    def _validate_count(count: int | None) -> None:
        if count is not None and (type(count) is not int or not 1 <= count <= MAX_POOL_SLOTS):
            raise RelayError("invalid_args", f"requested capacity must be 1 to {MAX_POOL_SLOTS}")

    @staticmethod
    def _require_template(db: sqlite3.Connection, pool: _Pool) -> None:
        template = worker_record(db, pool.template_id)
        if (
            template is None
            or template.spec is None
            or (template.spec.profile_id, template.spec.role) != (pool.profile_id, pool.role)
        ):
            raise RelayError("conflict", "configured pool template has changed")

    def reserve(
        self,
        key: PoolKey,
        *,
        operation_id: str,
        scope: MutationScope,
        count: int | None = None,
    ) -> tuple[str, ...]:
        self._validate_count(count)
        mutation = _Mutation.from_input(
            scope, operation_id, ("pool_reserve", key.project, key.name, count)
        )
        with self.records.connect() as db, transaction(db):
            if mutation.replay(db) is not None:
                result = db.execute(
                    "SELECT workers FROM managed_pool_results WHERE principal=? AND operation_id=?",
                    (scope.principal, operation_id),
                ).fetchone()
                return tuple(cast(list[str], json.loads(result["workers"])))
            pool = _pool(db, key)
            selection = pool.selection(key, ControlAction.START)
            scope.require(selection)
            if pool.archived or (not pool.enabled and count is not None):
                raise RelayError("conflict", "managed pool capacity is disabled")
            if pool.enabled:
                self._require_template(db, pool)
            slots = _slots(db, key, pool)
            ordinals = self._select(pool, slots, count) if pool.enabled else ()
            mutation.record(db, selection, pool.revision)
            workers = tuple(
                self._reserve_slot(db, key, slots, ordinal, mutation) for ordinal in ordinals
            )
            db.execute(
                "INSERT INTO managed_pool_results VALUES (?, ?, ?)",
                (scope.principal, operation_id, json.dumps(workers)),
            )
        if workers:
            log.info(
                "reserved %d slots for managed pool %s/%s", len(workers), key.project, key.name
            )
        return workers

    @staticmethod
    def _select(
        pool: _Pool,
        slots: tuple[PoolSlot, ...],
        count: int | None,
        *,
        reusable: frozenset[str] = frozenset(),
        runtime: bool = False,
    ) -> tuple[int, ...]:
        # Enforce the allocation limit even for settings stored before validation.
        ceiling = min(pool.maximum, MAX_POOL_SLOTS)
        free = max(0, ceiling - sum(slot.occupies_capacity for slot in slots))
        eligible = slots[:ceiling]
        available = tuple(
            slot.ordinal
            for slot in eligible
            if not slot.reserved
            and not slot.holding
            and (slot.process_state is None or slot.worker_id in reusable)
        )
        total = len(available) + max(0, ceiling - len(slots))
        if count is not None and count > min(free, total):
            raise RelayError("conflict", "insufficient managed pool capacity")
        provisioned = sum(
            (slot.ready or slot.starting) if runtime else slot.occupies_capacity
            for slot in eligible
        )
        needed = min(free, total, max(0, pool.minimum - provisioned)) if count is None else count
        return tuple(islice(chain(available, range(len(slots) + 1, ceiling + 1)), needed))

    @staticmethod
    def _reserve_slot(
        db: sqlite3.Connection,
        key: PoolKey,
        slots: tuple[PoolSlot, ...],
        ordinal: int,
        mutation: _Mutation,
    ) -> str:
        if ordinal <= len(slots):
            worker = slots[ordinal - 1].worker_id
        else:
            worker = f"mzr-{new_id().lower()}"
            # A pool identity must not be picked up by an ordinary team start.
            db.execute(
                "INSERT INTO managed_workers(worker_id,project,slot_key) VALUES (?,?,?)",
                (worker, key.project, worker),
            )
            write_grant(db, key.project, worker, "none")
            db.execute(
                "INSERT INTO managed_pool_slots(project,pool,ordinal,worker_id) VALUES (?,?,?,?)",
                (key.project, key.name, ordinal, worker),
            )
        db.execute(
            """UPDATE managed_pool_slots SET reservation_principal=?, reservation_operation=?
               WHERE worker_id=?""",
            (mutation.scope.principal, mutation.operation_id, worker),
        )
        return worker

    def cancel(
        self, key: PoolKey, worker_id: str, *, operation_id: str, scope: MutationScope
    ) -> None:
        """Release a reservation using the original reserve operation ID as its fence."""
        if not isinstance(worker_id, str) or not NAME_RE.fullmatch(worker_id):
            raise RelayError("invalid_args", "invalid managed pool worker identity")
        if not valid_id(operation_id):
            raise RelayError("invalid_args", "invalid pool reservation operation ID")
        with self.records.connect() as db, transaction(db):
            row = db.execute(
                """SELECT m.action FROM managed_pool_slots s
                   JOIN managed_mutations m ON (s.reservation_principal,s.reservation_operation)
                                              =(m.principal,m.operation_id)
                   WHERE s.project=? AND s.pool=? AND s.worker_id=?
                     AND s.reservation_principal=? AND s.reservation_operation=?""",
                (key.project, key.name, worker_id, scope.principal, operation_id),
            ).fetchone()
            if row is not None:
                scope.require(_pool(db, key).selection(key, ControlAction(row["action"])))
                _cancel(db, worker_id)
