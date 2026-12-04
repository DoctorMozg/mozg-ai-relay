"""Durable pool slots and capacity reservations on the managed Board database."""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from enum import StrEnum
from itertools import chain, islice
from typing import cast

from mz_relay.errors import RelayError
from mz_relay.ext.board_admin import write_grant
from mz_relay.ext.board_data import transaction
from mz_relay.ids import new_id, valid_id
from mz_relay.managed.config import ControlSelection
from mz_relay.managed.contracts import ControlAction, ProcessState
from mz_relay.managed.records import ManagedRecords, MutationScope, _Mutation
from mz_relay.managed.team_data import worker_record
from mz_relay.roster import NAME_RE

log = logging.getLogger(__name__)
MAX_POOL_SLOTS = 64
_LIVE = (ProcessState.STARTING, ProcessState.RUNNING)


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

    @property
    def occupies_capacity(self) -> bool:
        return self.reserved or self.process_state in _LIVE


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
    free = max(0, pool.maximum - sum(slot.process_state in _LIVE for slot in slots))
    for slot in slots:
        if not slot.reserved or slot.process_state in _LIVE:
            continue
        if slot.desired is PoolDesired.ACTIVE and slot.process_state is None and free:
            free -= 1
        else:
            db.execute(
                """UPDATE managed_pool_slots
                   SET reservation_principal=NULL, reservation_operation=NULL WHERE worker_id=?""",
                (slot.worker_id,),
            )


class PoolRecords:
    """Reserve identities for a later lifecycle consumer to admit under the same write fence.

    Replay returns historical selections. Admission must check current reservation ownership
    and desired state in the transaction that creates the starting attempt.
    """

    def __init__(self, records: ManagedRecords) -> None:
        self.records = records

    def configure(self, key: PoolKey, spec: PoolSpec, *, scope: MutationScope) -> None:
        with self.records.connect() as db, transaction(db):
            template = db.execute(
                """SELECT w.worker_id, COALESCE(pool.profile_id, w.profile_id) AS profile_id,
                          COALESCE(pool.role, json_extract(w.launch_spec, '$.role')) AS role,
                          m.repo_alias
                   FROM managed_workers w JOIN managed_projects m USING(project)
                   LEFT JOIN managed_worker_pools pool ON pool.project=w.project AND pool.name=?
                   WHERE w.project=? AND w.slot_key=?
                   AND (w.profile_id IS NOT NULL OR pool.template_id=w.worker_id)""",
                (key.name, key.project, spec.template_slot),
            ).fetchone()
            if template is None:
                raise RelayError("not_found", "no configured pool template in the project")
            scope.require(
                ControlSelection(
                    ControlAction.TEAM_SAVE,
                    key.project,
                    template["repo_alias"],
                    frozenset({template["profile_id"]}),
                )
            )
            row = db.execute(
                """INSERT INTO managed_worker_pools VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(project, name) DO UPDATE SET minimum=excluded.minimum,
                       maximum=excluded.maximum, enabled=excluded.enabled
                   WHERE template_id=excluded.template_id RETURNING name""",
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
            _retire_excess(db, key, _pool(db, key))
        log.info("configured managed pool %s/%s", key.project, key.name)

    def slots(self, key: PoolKey) -> tuple[PoolSlot, ...]:
        with self.records.connect() as db:
            # Keep desired settings and the observed attempt rows in one snapshot.
            db.execute("BEGIN")
            return _slots(db, key, _pool(db, key))

    def reserve(
        self,
        key: PoolKey,
        *,
        operation_id: str,
        scope: MutationScope,
        count: int | None = None,
    ) -> tuple[str, ...]:
        if count is not None and (type(count) is not int or not 1 <= count <= MAX_POOL_SLOTS):
            raise RelayError("invalid_args", f"requested capacity must be 1 to {MAX_POOL_SLOTS}")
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
                template = worker_record(db, pool.template_id)
                if (
                    template is None
                    or template.spec is None
                    or (template.spec.profile_id, template.spec.role)
                    != (pool.profile_id, pool.role)
                ):
                    raise RelayError("conflict", "configured pool template has changed")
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
    def _select(pool: _Pool, slots: tuple[PoolSlot, ...], count: int | None) -> tuple[int, ...]:
        # Enforce the allocation limit even for settings stored before validation.
        ceiling = min(pool.maximum, MAX_POOL_SLOTS)
        free = max(0, ceiling - sum(slot.occupies_capacity for slot in slots))
        eligible = slots[:ceiling]
        available = tuple(
            slot.ordinal
            for slot in eligible
            if not slot.reserved and not slot.holding and slot.process_state is None
        )
        total = len(available) + max(0, ceiling - len(slots))
        if count is not None and count > min(free, total):
            raise RelayError("conflict", "insufficient managed pool capacity")
        occupied = sum(slot.occupies_capacity for slot in eligible)
        needed = min(free, total, max(0, pool.minimum - occupied)) if count is None else count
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
            scope.require(_pool(db, key).selection(key, ControlAction.START))
            db.execute(
                """UPDATE managed_pool_slots
                   SET reservation_principal=NULL, reservation_operation=NULL
                   WHERE project=? AND pool=? AND worker_id=?
                     AND reservation_principal=? AND reservation_operation=?""",
                (key.project, key.name, worker_id, scope.principal, operation_id),
            )
