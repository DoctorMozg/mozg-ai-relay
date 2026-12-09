"""Compose the managed runtime before accepting relay clients."""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path

from mz_relay.clock import Clock
from mz_relay.delivery import DeliveryBinding, DeliveryJob, DeliveryResult, HarnessAdapter, Outcome
from mz_relay.envelope import Status
from mz_relay.errors import AuthError, BindingError, RelayError
from mz_relay.extensions import Extensions
from mz_relay.identity import ManagedIdentity
from mz_relay.ids import new_id
from mz_relay.managed.archive import RESTORE_INTENT, ArchiveDeps, ProjectArchive
from mz_relay.managed.attempts import AttemptRecords, AttemptStatus, PreparedLaunch, RestartApproval
from mz_relay.managed.config import ManagedConfig, ManagedConfigError, load_managed_config
from mz_relay.managed.contracts import AttemptRef, ControlAction, JobState, ProcessState
from mz_relay.managed.control import ControlDeps, ProjectControl
from mz_relay.managed.driver import DeliveryAcceptance, DriverEvent, DriverRegistry
from mz_relay.managed.inbox_wake import ManagedInboxWake
from mz_relay.managed.keeper_client import KeeperClient, KeeperError, KeeperPhase, KeeperStatus
from mz_relay.managed.records import ManagedRecords, MutationScope, migrate_managed, project_record
from mz_relay.managed.schedule_runtime import ScheduleRuntime
from mz_relay.managed.supervisor import ManagedSupervisor, SupervisorDeps
from mz_relay.managed.team_data import CurrentAttempt, pool_allows_work, worker_record
from mz_relay.managed.usage_view import UsageCard, UsageObservation, usage_cards
from mz_relay.paths import Paths
from mz_relay.roster import MANAGED_PREFIX, AgentSpec, Harness, RosterCache
from mz_relay.service import RelayService
from mz_relay.store import Store

log = logging.getLogger(__name__)
_BATCH = 8
_KEEPER_BINDING = DeliveryBinding("keeper", {"keeper": True})
type KeeperFactory = Callable[[Path, AttemptRef], KeeperClient]


def keeper_drivers() -> DriverRegistry:
    from mz_relay.managed.agy_driver import AgyDriver
    from mz_relay.managed.claude_driver import ClaudeDriver
    from mz_relay.managed.codex_driver import CodexDriver
    from mz_relay.managed.opencode_driver import OpenCodeDriver
    from mz_relay.managed.pi_driver import PiDriver

    return {
        Harness.CLAUDE: ClaudeDriver,
        Harness.CODEX: CodexDriver,
        Harness.PI: PiDriver,
        Harness.OPENCODE: OpenCodeDriver,
        Harness.AGY: AgyDriver,
    }


class _KeeperRoute:
    via = "keeper"

    def __init__(
        self,
        legacy: HarnessAdapter | None,
        keeper: Callable[[AttemptRef], KeeperClient],
        closing: Callable[[AttemptRef], bool] = lambda _: False,
    ) -> None:
        self._legacy = legacy
        self._keeper = keeper
        self._closing = closing
        self.exhausted_status = Status.FALLBACK if legacy is None else legacy.exhausted_status

    def validate_binding(
        self, spec: AgentSpec, binding: Mapping[str, object] | None
    ) -> DeliveryBinding | None:
        if spec.name.startswith(MANAGED_PREFIX):
            if binding != _KEEPER_BINDING.data:
                raise BindingError("managed delivery requires the current keeper route")
            return _KEEPER_BINDING
        return None if self._legacy is None else self._legacy.validate_binding(spec, binding)

    def deliver(self, job: DeliveryJob) -> DeliveryResult:
        if job.binding.mode == _KEEPER_BINDING.mode:
            return self._deliver(job)
        if self._legacy is None:
            return DeliveryResult(Outcome.FALLBACK)
        result = self._legacy.deliver(job)
        return replace(result, via=result.via or self._legacy.via)

    def confirm(self, job: DeliveryJob) -> DeliveryResult:
        if job.binding.mode == _KEEPER_BINDING.mode:
            return self._deliver(job)
        if self._legacy is None:
            return DeliveryResult(Outcome.FALLBACK)
        result = self._legacy.confirm(job)
        return replace(result, via=result.via or self._legacy.via)

    def _deliver(self, job: DeliveryJob) -> DeliveryResult:
        if job.attempt_id is None or not job.spec.name.startswith(MANAGED_PREFIX):
            return DeliveryResult(Outcome.UNREACHABLE, "missing current keeper attempt")
        ref = AttemptRef(job.spec.name, job.attempt_id)
        if self._closing(ref):
            outcome = (
                Outcome.HANDED_OFF if job.message.status is Status.HANDED_OFF else Outcome.DEFERRED
            )
            return DeliveryResult(outcome, "keeper session is closing")
        envelope = job.message.envelope
        try:
            accepted = self._keeper(ref).deliver(envelope.id, job.text, source=envelope.source)
        except (KeeperError, OSError, ValueError):
            log.debug("keeper delivery receipt unavailable for %s", envelope.id)
            return DeliveryResult(Outcome.HANDED_OFF, "keeper receipt unavailable")
        match accepted:
            case DeliveryAcceptance.ACCEPTED:
                return DeliveryResult(Outcome.CONFIRMED)
            case DeliveryAcceptance.REJECTED:
                return DeliveryResult(Outcome.DEFERRED, "keeper deferred input")
            case DeliveryAcceptance.UNSUPPORTED:
                return DeliveryResult(Outcome.UNREACHABLE, "keeper delivery unsupported")
            case DeliveryAcceptance.UNKNOWN:
                return DeliveryResult(Outcome.HANDED_OFF, "keeper acceptance unknown")


class _ProjectGate:
    def __init__(self, pending: Callable[[], bool], wait: Callable[[], None]) -> None:
        self._lock = threading.RLock()
        self._pending = pending
        self._wait = wait

    def __enter__(self) -> None:
        if not self._lock.acquire(blocking=False):
            self._wait()
            self._lock.acquire()
        try:
            if self._pending():
                raise RelayError("restore_pending", "project restore requires recovery")
        except BaseException:
            self._lock.release()
            raise

    def __exit__(self, *_error: object) -> None:
        self._lock.release()


class _CoordinatedRecords(ManagedRecords):
    def __init__(self, board_db: Path, archive: ProjectArchive) -> None:
        super().__init__(board_db)
        self._archive = archive

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        # Delivery may already hold its notification lock while reading the roster.
        epoch = self._archive.read_epoch()
        with super().connect() as db:
            yield db
        if self._archive.read_epoch() != epoch:
            raise RelayError("restore_pending", "project restore changed the read view")


class _CoordinatedAttempts(AttemptRecords):
    def __init__(
        self,
        records: ManagedRecords,
        lock: _ProjectGate,
        store: Store,
        handoff: Callable[[sqlite3.Connection, AttemptRef, PreparedLaunch | None], None],
    ) -> None:
        super().__init__(records)
        self._lock = lock
        self._store = store
        self._handoff = handoff

    def _check_handoff(
        self, db: sqlite3.Connection, attempt: CurrentAttempt, prepared: PreparedLaunch | None
    ) -> None:
        self._handoff(db, attempt.ref, prepared)

    def transition(
        self,
        previous: AttemptStatus,
        update: AttemptStatus,
        now: float,
        *,
        prepared: PreparedLaunch | None = None,
    ) -> bool:
        with self._lock:
            if update.job is JobState.RELEASED:
                close = self._store.managed_close(update.attempt.ref)
                if close is not None and close.generation is None:
                    update = replace(update, job=JobState.STOPPED, reason=JobState.STOPPED.value)
            return super().transition(previous, update, now, prepared=prepared)


@dataclass(frozen=True)
class _Attestation:
    ref: AttemptRef
    token: str
    connection_id: int
    epoch: str


@dataclass(frozen=True)
class ManagedDeps:
    paths: Paths
    store: Store
    roster: RosterCache
    extensions: Extensions
    clock: Clock
    keeper_factory: KeeperFactory = KeeperClient


class ManagedRuntime:
    def __init__(self, deps: ManagedDeps) -> None:
        self._deps = deps
        self.keeper_root = (deps.paths.state_dir / "keepers").resolve()
        raw_records = ManagedRecords(deps.paths.state_dir / "ext" / "board.db")
        with raw_records.connect() as db:
            migrate_managed(db)
        self.archive = ProjectArchive(
            ArchiveDeps(
                deps.paths.state_dir,
                raw_records,
                self.config,
                lambda: deps.roster.current().agents.keys(),
                lambda stage, boundary: self._archive_stage(stage, boundary),
            )
        )
        # Roll forward before any project reader or background reconciler is exposed.
        self.archive.recover()
        self.project_lock = _ProjectGate(
            lambda: self.archive.pending,
            lambda: self._archive_fence_wait(),
        )
        self.records = _CoordinatedRecords(raw_records.board_db, self.archive)
        self.identity = ManagedIdentity(self.records, self._load)
        self.attempts = _CoordinatedAttempts(
            self.records,
            self.project_lock,
            deps.store,
            self._check_handoff,
        )
        self._restart: ContextVar[RestartApproval | None] = ContextVar("restart", default=None)
        self._epochs: dict[str, _Attestation] = {}
        self._after_project = ""
        self._after_worker: dict[str, str] = {}
        self._after_pool: dict[str, str] = {}
        self._activity: dict[str, UsageObservation] = {}
        self.supervisor = ManagedSupervisor(
            self.records,
            self.attempts,
            SupervisorDeps(
                config=self.config,
                worktree_root=deps.paths.state_dir / "worktrees",
                keeper=self.keeper,
                set_credential=self._set_credential,
                mcp_epoch=self._mcp_epoch,
                authorize_restart=self._approved_restart,
                notify=self._notify,
                now=deps.clock.now,
                online=self._online,
                inspect=self._inspect_keeper,
                closing=deps.store.managed_closing,
                launch_gate=lambda: self.project_lock,
            ),
        )
        self.control = ProjectControl(
            ControlDeps(
                self.records,
                self.supervisor,
                self.config,
                deps.roster,
                deps.store,
                deps.clock,
                deps.extensions,
                self._attempt_activity,
                self._attestation_live,
                self.archive,
                self._usage_cards,
            )
        )
        self.schedules = ScheduleRuntime(self.control.deps)
        self.inbox_wake = ManagedInboxWake(
            self.control.deps,
            lambda config: self.identity.roster(self._deps.roster.current(), config=config),
        )

    def _check_handoff(
        self, db: sqlite3.Connection, ref: AttemptRef, prepared: PreparedLaunch | None
    ) -> None:
        if prepared is not None:
            member = worker_record(db, ref.worker_id)
            desired = None if member is None else project_record(db, member.project)
            if member is None or member.spec is None or desired is None:
                raise RelayError("conflict", "managed worker is no longer desired")
            if prepared.request.profile.zone != desired.spec.zone:
                raise RelayError("conflict", "prepared launch is outside the project zone")
            self.config().resolve_profile(member.spec, zone=desired.spec.zone)
        self.control.board_wakes.check_handoff(db, ref)
        self.schedules.check_handoff(db, ref)
        self.inbox_wake.check_handoff(db, ref, prepared)

    def _archive_stage(self, stage: str, boundary: str) -> None:
        """Fault boundary around a durable archive operation."""

    def _archive_fence_wait(self) -> None:
        """Called when an operation actually contends for the project fence."""

    @classmethod
    def open(cls, deps: ManagedDeps) -> ManagedRuntime | None:
        config = load_managed_config(deps.paths)
        restore_pending = (deps.paths.state_dir / RESTORE_INTENT).exists()
        if config is None:
            if restore_pending:
                raise ManagedConfigError("managed configuration is required to recover a restore")
            return None
        missing = {"board", "notes"} - set(deps.extensions.names())
        if missing:
            if not (config.repositories or config.profiles or restore_pending):
                return None
            raise ManagedConfigError(
                f"managed mode requires extensions: {', '.join(sorted(missing))}"
            )
        return cls(deps)

    def _load(self) -> ManagedConfig | None:
        return load_managed_config(self._deps.paths)

    def config(self) -> ManagedConfig:
        config = self._load()
        if config is None:
            raise ManagedConfigError("managed configuration is unavailable")
        return config

    def keeper(self, ref: AttemptRef) -> KeeperClient:
        return self._deps.keeper_factory(self.keeper_root, ref)

    def adapters(self, legacy: Mapping[Harness, HarnessAdapter]) -> dict[Harness, HarnessAdapter]:
        return {
            harness: _KeeperRoute(
                legacy.get(harness), self.keeper, self._deps.store.managed_closing
            )
            for harness in Harness
        }

    @contextmanager
    def fence(self, worker: str) -> Iterator[str | None]:
        with self.project_lock, self.identity.fence(worker) as attempt:
            yield attempt

    def _set_credential(self, ref: AttemptRef, credential: str) -> None:
        with self.project_lock:
            keeper = self.keeper(ref)
            with keeper.open_directory() as directory:
                launch = keeper.read_launch(directory)
            self.identity.set_credential(ref, credential, zone=launch.profile.zone)

    def attest(self, ref: AttemptRef, token: str, connection_id: int) -> None:
        current = self._epochs.get(ref.worker_id)
        if current is None or connection_id > current.connection_id:
            self._epochs[ref.worker_id] = _Attestation(ref, token, connection_id, new_id())

    def _attestation(self, ref: AttemptRef) -> _Attestation | None:
        attested = self._epochs.get(ref.worker_id)
        return attested if attested is not None and attested.ref == ref else None

    def _mcp_epoch(self, ref: AttemptRef) -> str | None:
        # Keep the connection watermark but stop trusting a disconnected socket.
        attestation = self._attestation(ref)
        if attestation is None:
            return None
        reg = self._deps.store.registration(attestation.token)
        return attestation.epoch if reg is not None and reg.online else None

    def _attestation_live(self, ref: AttemptRef) -> bool:
        return self._mcp_epoch(ref) is not None

    def _attempt_activity(self, row: AttemptStatus) -> tuple[DriverEvent, ...]:
        attempt = row.attempt
        observed = self._activity.get(attempt.ref.worker_id)
        if (
            observed is None
            or not observed.current
            or not observed.matches(attempt.ref, attempt.native_session_id, row.keeper_pid)
        ):
            return ()
        return observed.snapshot.events

    def _usage_cards(self, worker_ids: tuple[str, ...]) -> dict[str, UsageCard]:
        return usage_cards(self.records, worker_ids, self._activity)

    def _online(self, ref: AttemptRef) -> bool:
        return ref.worker_id in self._deps.store.online_names({ref.worker_id: ref.attempt_id})

    def _inspect_keeper(self, keeper: KeeperClient, state: KeeperStatus) -> KeeperStatus:
        if state.capabilities is None or not state.capabilities.turn_activity:
            return keeper.inspect()
        ref = state.attempt
        now = self._deps.clock.now()
        with self.project_lock:
            drained = not (
                self._board_work_pending(ref, now)
                or self._deps.store.managed_work_pending(ref, now)
            )
        return keeper.inspect_drained(drained)

    def _board_work_pending(self, ref: AttemptRef, now: float) -> bool:
        return (
            self.attempts.has_live_claim(ref, now)
            or self.control.has_pending_handoff(ref)
            or self.schedules.has_pending(ref)
            or self.supervisor.protect_pool_idle(ref)
        )

    def allows_new_work(self, worker: str) -> bool:
        with self.records.connect() as db:
            return pool_allows_work(db, worker)

    def _notify(self, actor: str) -> None:
        self._deps.store.record_ext_change("managed", actor, self._deps.clock.now())

    def authorize_operator(self, proof: str | None) -> ManagedConfig:
        if proof is None or (config := self.config().authorize_operator(proof)) is None:
            raise AuthError("managed operator capability required")
        return config

    def _approved_restart(self, approval: RestartApproval) -> bool:
        return self._restart.get() == approval

    def operator(
        self, action: str, arguments: Mapping[str, object], proof: str
    ) -> dict[str, object]:
        with self.project_lock:
            config = self.authorize_operator(proof)
            if action == "stop":
                return self._stop(arguments)
            if action.startswith("schedule_"):
                return self.schedules.operator(action, arguments)

            def restart(approval: RestartApproval) -> str:
                self.authorize_operator(proof)
                token = self._restart.set(approval)
                try:
                    return self.supervisor.restart_attempt(approval)
                finally:
                    self._restart.reset(token)

            return self.control.operator(action, arguments, config, restart)

    def _stop(self, arguments: Mapping[str, object]) -> dict[str, object]:
        project = arguments.get("project")
        revision = arguments.get("expected_revision")
        worker, attempt = arguments.get("worker_id"), arguments.get("attempt_id")
        if (
            set(arguments) != {"project", "expected_revision", "worker_id", "attempt_id"}
            or not isinstance(project, str)
            or type(revision) is not int
            or revision < 0
            or not isinstance(worker, str)
            or not isinstance(attempt, str)
        ):
            raise RelayError(
                "invalid_args", "stop requires the exact project, revision and attempt"
            )
        try:
            ref = AttemptRef(worker, attempt)
        except ValueError as exc:
            raise RelayError("invalid_args", "invalid managed attempt") from exc
        row = self.attempts.exact(project, revision, ref)
        if row.job not in {JobState.RELEASED, JobState.STOPPED} and (
            row.attempt.process_state is not ProcessState.RUNNING
        ):
            raise RelayError("conflict", "managed session is not running")
        if row.job is JobState.RELEASED:
            # The attempt is already closed. Record stop directly in its durable job state.
            self.supervisor.finish_close(project, row, stopped=True)
        else:
            self._deps.store.reserve_managed_close(ref, self._deps.clock.now(), generation=None)
        return {
            "project_id": project,
            "attempt_id": attempt,
            "status": "stopping"
            if row.attempt.process_state is ProcessState.RUNNING
            else "stopped",
        }

    def reconcile(self, service: RelayService) -> None:
        with self.project_lock:
            if self.control.board_wakes.drain():
                self._notify("board")
            if self.schedules.reconcile():
                self._notify("schedule")
            if self.control.drain(service.dispatch_to_worker):
                self._notify("outbox")
            if self.inbox_wake.reconcile():
                self._notify("inbox")
        with self.records.connect() as db:
            projects = db.execute(
                "SELECT project FROM managed_projects WHERE project>? ORDER BY project LIMIT ?",
                (self._after_project, _BATCH),
            ).fetchall()
        self._after_project = projects[-1]["project"] if len(projects) == _BATCH else ""
        for row in projects:
            project = row["project"]
            with self.project_lock:
                self._maintain_pools(project)
            self.supervisor.reconcile(project)
            self._read_activity(project)

    def _maintain_pools(self, project: str) -> None:
        keys = self.control.pools.enabled_page(project, self._after_pool.get(project, ""), _BATCH)
        if len(keys) == _BATCH:
            self._after_pool[project] = keys[-1].name
        else:
            self._after_pool.pop(project, None)
        if not keys:
            return
        try:
            config = self.config()
        except ManagedConfigError as exc:
            log.debug("pool floor deferred for %s: %s", project, exc.code)
            return
        scope = MutationScope(
            "mzr-pool-floor",
            lambda selection: (
                selection.action is ControlAction.POOL_SCALE
                and selection.project == project
                and selection.repo_alias in config.repositories
                and all(
                    (profile := config.profiles.get(profile_id)) is not None
                    and profile.zone == selection.zone
                    for profile_id in selection.profile_ids
                )
            ),
        )
        for key in keys:
            try:
                self.supervisor.scale_pool(key, operation_id=new_id(), scope=scope)
            except RelayError as exc:
                log.debug("pool floor deferred for %s/%s: %s", key.project, key.name, exc.code)

    def _read_activity(self, project: str) -> None:
        page = self.attempts.status(project, after=self._after_worker.get(project), limit=_BATCH)
        if len(page) == _BATCH:
            self._after_worker[project] = page[-1].attempt.ref.worker_id
        else:
            self._after_worker.pop(project, None)
        for row in page:
            attempt = row.attempt
            worker = attempt.ref.worker_id
            seen = self._activity.get(worker)
            if attempt.native_session_id is None:
                self._activity.pop(worker, None)
                continue
            if seen is not None and not seen.matches(
                attempt.ref, attempt.native_session_id, row.keeper_pid
            ):
                self._activity.pop(worker, None)
                seen = None
            if (
                seen is not None
                and seen.snapshot.phase
                in {KeeperPhase.EXITED, KeeperPhase.STOPPED, KeeperPhase.RELEASED}
                and attempt.process_state is not ProcessState.RUNNING
            ):
                continue
            try:
                keeper = self.keeper(attempt.ref)
                observed = UsageObservation(keeper.snapshot())
            except (KeeperError, OSError, ValueError):
                if seen is not None:
                    self._activity[worker] = replace(seen, current=False)
                log.debug("keeper activity unavailable for %s", attempt.ref.attempt_id)
                continue
            if observed.matches(attempt.ref, attempt.native_session_id, row.keeper_pid):
                self._activity[worker] = observed
                state = observed.snapshot
                if (
                    attempt.process_state is ProcessState.RUNNING
                    and row.keeper_pid is not None
                    and state.capabilities is not None
                ):
                    try:
                        closed = self._reconcile_close(keeper, state)
                    except (KeeperError, OSError, ValueError):
                        self._activity[worker] = replace(observed, current=False)
                        log.debug("keeper close unavailable for %s", attempt.ref.attempt_id)
                    else:
                        if closed is not None:
                            if closed.identity == state.identity:
                                self._activity[worker] = UsageObservation(closed)
                            else:
                                self._activity.pop(worker, None)
            else:
                self._activity.pop(worker, None)
                log.debug("keeper activity identity changed for %s", attempt.ref.attempt_id)

    def _reconcile_close(self, keeper: KeeperClient, state: KeeperStatus) -> KeeperStatus | None:
        ref, store = state.attempt, self._deps.store
        close = store.managed_close(ref)
        generation = state.idle_generation
        if close is None and state.phase is KeeperPhase.RUNNING and generation is not None:
            with self.project_lock:
                now = self._deps.clock.now()
                if not self._board_work_pending(ref, now):
                    store.reserve_managed_close(ref, now, generation=generation)
                close = store.managed_close(ref)
            if close is None:
                keeper.defer_idle(expected=state.identity)
                return None
        if close is None:
            return None
        if close.generation is None and state.phase in {KeeperPhase.RUNNING, KeeperPhase.EXITED}:
            return keeper.stop(expected=state.identity)
        if close.generation is not None and state.phase is KeeperPhase.RUNNING:
            result = keeper.release(close.generation, expected=state.identity)
            if result.phase is KeeperPhase.RUNNING:
                store.cancel_idle_close(ref, close.generation)
            return result
        return None
