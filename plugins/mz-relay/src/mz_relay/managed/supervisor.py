"""One daemon's managed launch pump and conservative keeper reconciliation."""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock

from mz_relay.errors import RelayError
from mz_relay.ids import new_id
from mz_relay.managed.attempts import (
    DEAD,
    STATUS_PAGE_LIMIT,
    AttemptRecords,
    AttemptStatus,
    LaunchStage,
    PreparedLaunch,
    RestartApproval,
)
from mz_relay.managed.config import ManagedConfig
from mz_relay.managed.contracts import (
    AttemptRef,
    JobState,
    NativeSessionState,
    PresenceState,
    ProcessState,
    WorkspaceMode,
)
from mz_relay.managed.driver import ExecutableIdentity, LaunchRequest, ProbeState, incomplete_usage
from mz_relay.managed.keeper_client import (
    KeeperClient,
    KeeperError,
    KeeperPhase,
    KeeperStatus,
    ProcessIdentity,
    read_record,
)
from mz_relay.managed.pool_records import PoolKey, PoolRecords, PoolStatus
from mz_relay.managed.records import ManagedRecords, MutationScope
from mz_relay.managed.resources import ResourceRequest, resolve_resources
from mz_relay.managed.team_data import project_peers
from mz_relay.managed.workspace import PreparedWorkspace, WorkspaceRequest, prepare_workspace
from mz_relay.roster import MANAGED_PREFIX, Harness

log = logging.getLogger(__name__)
_WAIT_S = 30
_PROBE_BACKOFF_S = 1
_RECONCILE_BATCH = 8
_STOPPED = frozenset(
    {
        KeeperPhase.SPAWN_FAILED,
        KeeperPhase.START_FAILED,
        KeeperPhase.EXITED,
        KeeperPhase.RELEASED,
        KeeperPhase.STOPPED,
    }
)


@dataclass(frozen=True)
class SupervisorDeps:
    config: Callable[[], ManagedConfig]
    worktree_root: Path
    keeper: Callable[[AttemptRef], KeeperClient]
    set_credential: Callable[[AttemptRef, str], None]
    # The epoch is a non-secret identifier of the current, independently attested MCP connection.
    mcp_epoch: Callable[[AttemptRef], str | None]
    authorize_restart: Callable[[RestartApproval], bool]
    notify: Callable[[str], None]
    prepare: Callable[[WorkspaceRequest], PreparedWorkspace] = prepare_workspace
    now: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic
    online: Callable[[AttemptRef], bool] = lambda _: False
    inspect: Callable[[KeeperClient, KeeperStatus], KeeperStatus] = lambda keeper, _: (
        keeper.inspect()
    )
    closing: Callable[[AttemptRef], bool] = lambda _: False
    launch_gate: Callable[[], AbstractContextManager[object]] = nullcontext


@dataclass
class _Probe:
    deadline: float
    scheduled: bool
    done: bool = False
    epoch: str | None = None
    retry_at: float = 0
    previous_epoch: str | None = None
    failure: str | None = None


class _SpawnNotRecorded(KeeperError):
    pass


def _confirmed_dead(identity: ProcessIdentity) -> bool:
    current = ProcessIdentity.capture(identity.pid)
    if current is not None:
        return current != identity
    try:
        stat = Path(f"/proc/{identity.pid}/stat").read_bytes()
        # The process name may contain parentheses. kill(pid, 0) also succeeds for zombies.
        state = stat.rsplit(b") ", 1)[1].split(maxsplit=1)[0]
    except (OSError, IndexError):
        state = None
    if state in (b"Z", b"X"):
        return True
    try:
        os.kill(identity.pid, 0)
    except ProcessLookupError:
        return True
    except (PermissionError, OverflowError):
        return False
    return False


class ManagedSupervisor:
    def __init__(
        self, records: ManagedRecords, attempts: AttemptRecords, deps: SupervisorDeps
    ) -> None:
        self.records = records
        self.attempts = attempts
        self.deps = deps
        self._owner = new_id()
        self._pump = Lock()
        self._reconcile_after: dict[str, str] = {}
        self._probes: dict[AttemptRef, _Probe] = {}
        self._pools = PoolRecords(records)

    def scale_pool(
        self,
        key: PoolKey,
        *,
        operation_id: str,
        scope: MutationScope,
        count: int | None = None,
    ) -> tuple[str, ...]:
        result = self._pools.queue(
            key,
            operation_id=operation_id,
            scope=scope,
            owner=self._owner,
            count=count,
            attested=self._ready,
        )
        if result.created:
            self.deps.notify(key.project)
        return result.jobs

    def pool_status(self, key: PoolKey) -> PoolStatus:
        return self._pools.status(key, self._ready)

    def protect_pool_idle(self, ref: AttemptRef) -> bool:
        return self._pools.protect_idle(ref, self._ready)

    def start_team(
        self,
        project: str,
        revision: int,
        *,
        operation_id: str,
        scope: MutationScope,
        connection: sqlite3.Connection | None = None,
    ) -> tuple[str, ...]:
        result = self.attempts.start(
            project,
            revision,
            operation_id=operation_id,
            scope=scope,
            owner=self._owner,
            connection=connection,
        )
        if result.created and connection is None:
            self.deps.notify(project)
        return result.jobs

    def start_worker(
        self,
        project: str,
        revision: int,
        *,
        worker_id: str,
        operation_id: str,
        scope: MutationScope,
        connection: sqlite3.Connection | None = None,
        retry_unspawned: AttemptRef | None = None,
    ) -> str:
        result = self.attempts.start_worker(
            project,
            revision,
            worker_id=worker_id,
            operation_id=operation_id,
            scope=scope,
            owner=self._owner,
            connection=connection,
            retry_unspawned=retry_unspawned,
        )
        if result.created and connection is None:
            self.deps.notify(project)
        (job,) = result.jobs
        return job

    def adopt_inbox_queue(self, db: sqlite3.Connection, ref: AttemptRef) -> None:
        # QUEUED is before preparation or any Keeper call. Do not adopt later stages.
        db.execute(
            """UPDATE managed_launch_jobs SET owner=? WHERE attempt_id=? AND stage='queued'
               AND job='pending' AND owner!=?
               AND EXISTS (SELECT 1 FROM managed_attempts a WHERE a.attempt_id=?
                           AND a.worker_id=? AND a.is_current=1 AND a.process_state='starting')""",
            (self._owner, ref.attempt_id, self._owner, ref.attempt_id, ref.worker_id),
        )

    def restart_attempt(self, approval: RestartApproval) -> str:
        if not isinstance(approval, RestartApproval) or not self.deps.authorize_restart(approval):
            raise RelayError("not_allowed", "valid operator restart approval required")
        job = self.attempts.restart(approval, owner=self._owner, now=self.deps.now())
        self.deps.notify(approval.project)
        return job

    def status(
        self, project: str, *, after: str | None = None, limit: int = STATUS_PAGE_LIMIT
    ) -> tuple[AttemptStatus, ...]:
        return tuple(
            map(self._observed_status, self.attempts.status(project, after=after, limit=limit))
        )

    def worker_status(self, project: str, revision: int, ref: AttemptRef) -> AttemptStatus:
        return self._observed_status(self.attempts.exact(project, revision, ref))

    def _observed_status(self, row: AttemptStatus) -> AttemptStatus:
        return replace(
            row,
            ready=self._ready(row),
            presence=PresenceState.ONLINE
            if self.deps.online(row.attempt.ref)
            else PresenceState.OFFLINE,
        )

    def ready_for_handoff(self, project: str, revision: int, ref: AttemptRef) -> bool:
        row = self.attempts.exact(project, revision, ref)
        return row.attempt.process_state is ProcessState.RUNNING and self._ready(row)

    def observed_readiness_failure(self, ref: AttemptRef, reason: str) -> bool:
        """Match a stored launch failure to this supervisor and the current MCP epoch."""
        probe = self._probes.get(ref)
        return (
            probe is not None
            and probe.done
            and probe.failure == reason
            and probe.epoch == self.deps.mcp_epoch(ref)
        )

    def _ready(self, row: AttemptStatus) -> bool:
        ref = row.attempt.ref
        observed = self._probes.get(ref)
        return (
            row.job is JobState.SUCCEEDED
            and row.attempt.process_state is ProcessState.RUNNING
            and row.probe is ProbeState.SUCCEEDED
            and not self.deps.closing(ref)
            and observed is not None
            and observed.done
            and row.ready_epoch is not None
            and observed.epoch == row.ready_epoch == self.deps.mcp_epoch(ref)
        )

    def reconcile(self, project: str) -> None:
        """One bounded pass. Only this daemon's newly queued intents may launch."""
        with self._pump:
            page = self.attempts.status(
                project, after=self._reconcile_after.get(project), limit=_RECONCILE_BATCH
            )
            if len(page) == _RECONCILE_BATCH:
                self._reconcile_after[project] = page[-1].attempt.ref.worker_id
            else:
                self._reconcile_after.pop(project, None)
            for row in page:
                if row.attempt.process_state in DEAD or row.stage is None:
                    continue
                if row.stage is LaunchStage.QUEUED:
                    queued = (
                        row
                        if row.owner == self._owner
                        else self.attempts.adopt_queued_pool(row, self._owner)
                    )
                    if queued is None:
                        self._fail(project, row, "interrupted_before_launch", ProcessState.LOST)
                    else:
                        self._launch(project, queued)
                elif row.stage is LaunchStage.HANDED_OFF:
                    self._observe(project, row)
                else:
                    self._fail(project, row, "interrupted_before_launch", ProcessState.LOST)

    def _save(
        self,
        project: str,
        old: AttemptStatus,
        new: AttemptStatus,
        *,
        prepared: PreparedLaunch | None = None,
    ) -> bool:
        if not self.attempts.transition(old, new, self.deps.now(), prepared=prepared):
            return False
        if old.reason != new.reason and new.reason is not None:
            log.info("managed attempt %s: %s", old.attempt.ref.attempt_id, new.reason)
        self.deps.notify(project)
        return True

    def _fail(self, project: str, row: AttemptStatus, reason: str, process: ProcessState) -> None:
        if process in DEAD:
            self._probes.pop(row.attempt.ref, None)
        self._save(
            project,
            row,
            replace(
                row,
                attempt=replace(row.attempt, process_state=process),
                job=JobState.FAILED,
                reason=reason,
                ready_epoch=None,
            ),
        )

    def _launch(self, project: str, queued: AttemptStatus) -> None:
        from mz_relay.managed.project_plan import launch_fingerprint

        row = queued
        ref = row.attempt.ref
        try:
            config = self.deps.config()
            worker = self.records.worker(ref.worker_id)
            desired = self.records.project(project)
            if worker is None or worker.spec is None or desired is None:
                raise RelayError("conflict", "managed worker is no longer desired")
            spec = worker.spec
            repository = config.resolve_repository(desired.spec)
            profile = config.resolve_profile(spec, zone=desired.spec.zone)
            fingerprint = launch_fingerprint(repository, profile, spec)
            peers = {
                peer
                for peer in spec.grants.send_peers
                if peer != ref.worker_id and peer.startswith(MANAGED_PREFIX)
            }
            web_research = False
            with self.records.connect() as db:
                approved = db.execute(
                    "SELECT fingerprint FROM managed_plan_launches WHERE job_id=?", (queued.job_id,)
                ).fetchone()
                peer_requests = bool(peers) and any(
                    member.worker_id in peers for member in project_peers(db, project)
                )
                if profile.harness is Harness.CLAUDE:
                    web_grant = db.execute(
                        "SELECT 1 FROM managed_plan_web_profiles "
                        "WHERE worker_id=? AND fingerprint=?",
                        (ref.worker_id, fingerprint),
                    ).fetchone()
                    web_research = web_grant is not None
            if approved is not None and approved[0] != fingerprint:
                self._fail(project, row, "approved_plan_changed", ProcessState.EXITED)
                return
            executable_stat = profile.executable.stat()
            path = repository
            if spec.workspace.mode is WorkspaceMode.WORKTREE:
                self.deps.worktree_root.mkdir(mode=0o700, exist_ok=True)
                path = self.deps.worktree_root / f"{ref.worker_id}.{ref.attempt_id}"
            prepared = replace(
                row,
                stage=LaunchStage.PREPARING,
                job=JobState.RUNNING,
                attempt=replace(row.attempt, workspace_path=str(path)),
            )
            if not self._save(project, row, prepared):
                return
            row = prepared
            workspace_request = WorkspaceRequest(
                repository, spec.workspace, ref, self.deps.worktree_root
            )
            workspace = self.deps.prepare(workspace_request)
            if workspace.path != path:
                raise RelayError("conflict", "prepared workspace does not match attempt")
            # The keeper validates actual native preload support before calling the driver.
            resources = resolve_resources(
                ResourceRequest(spec, config.guide_roots, config.skill_roots, True)
            )
            keeper = self.deps.keeper(ref)
            launch = LaunchRequest(
                ref,
                profile,
                workspace,
                resources,
                spec.initial_prompt,
                _WAIT_S,
                executable_identity=ExecutableIdentity.from_stat(executable_stat),
                peer_requests=peer_requests,
                web_research=web_research,
            )
            identity = PreparedLaunch(launch, workspace_request, workspace.path.stat())
            launch.check_executable()
            auth = keeper.prepare(launch)
            self.deps.set_credential(ref, auth.credential)
            handed_off = replace(
                row, stage=LaunchStage.HANDED_OFF, deadline=self.deps.now() + _WAIT_S
            )
            with self.deps.launch_gate():
                if not self._save(project, row, handed_off, prepared=identity):
                    return
                row = handed_off
                with self.attempts.spawn_admission(ref) as allowed:
                    if allowed:
                        keeper.start()
            if not allowed:
                self.finish_close(project, row, stopped=False)
        except (RelayError, OSError, ValueError):
            if row.stage is LaunchStage.HANDED_OFF:
                self._observe(project, row)
            else:
                self._fail(project, row, "launch_preparation_failed", ProcessState.EXITED)

    def _keeper_status(
        self, keeper: KeeperClient, row: AttemptStatus
    ) -> tuple[KeeperStatus, Harness]:
        ref = row.attempt.ref
        with keeper.open_directory() as directory:
            request = keeper.read_launch(directory)
            if request.attempt != ref or str(request.workspace.path) != row.attempt.workspace_path:
                raise KeeperError("keeper workspace does not match attempt")
            keeper.read_auth(directory)
            try:
                snapshot = keeper.snapshot()
            except KeeperError:
                # The singleton daemon can only spawn after the keeper intent reaches disk.
                if (
                    row.attempt.process_state is ProcessState.STARTING
                    and row.reason not in ("native_start_unknown", "keeper_unverified")
                    and read_record(directory / keeper.status_file.name) is None
                ):
                    raise _SpawnNotRecorded("keeper never recorded spawn intent") from None
                raise
        if snapshot.attempt != ref:
            raise KeeperError("keeper attempt does not match")
        if row.keeper_pid is not None and (
            snapshot.keeper is None or snapshot.keeper.pid != row.keeper_pid
        ):
            raise KeeperError("keeper process no longer matches the bound attempt")
        expected = row.attempt.native_session_id
        if expected is not None and (
            snapshot.native is None or snapshot.native.reference != expected
        ):
            raise KeeperError("native session no longer matches")
        harness = request.profile.harness
        if snapshot.phase is not KeeperPhase.RUNNING:
            return snapshot, harness
        process = snapshot.native_process
        native_dead = process is not None and _confirmed_dead(process)
        if snapshot.keeper is None or not snapshot.keeper.is_current() or snapshot.native is None:
            if native_dead:
                usage = snapshot.usage
                if harness in (Harness.CODEX, Harness.CLAUDE, Harness.AGY):
                    usage = incomplete_usage(usage)
                return replace(snapshot, phase=KeeperPhase.EXITED, usage=usage), harness
            raise KeeperError("keeper process or native session is unverified")
        if self.deps.closing(ref) and not native_dead:
            return snapshot, harness
        # A live keeper can finalize cached usage even after its native PID has exited.
        observed = (
            self.deps.inspect(keeper, snapshot)
            if native_dead or ref in self._probes
            else keeper.attach()
        )
        if (
            observed.attempt != ref
            or observed.keeper != snapshot.keeper
            or observed.native != snapshot.native
            or observed.native_process != snapshot.native_process
        ):
            raise KeeperError("keeper changed identity during observation")
        if native_dead and observed.phase not in _STOPPED:
            raise KeeperError("keeper did not finalize the dead native process")
        return observed, harness

    def _observe(self, project: str, row: AttemptStatus) -> None:
        ref = row.attempt.ref
        now = self.deps.now()
        keeper = self.deps.keeper(ref)
        try:
            state, harness = self._keeper_status(keeper, row)
        except _SpawnNotRecorded:
            self._fail(project, row, "interrupted_before_spawn", ProcessState.LOST)
            return
        except (KeeperError, OSError, ValueError, KeyError):
            state = None
        if state is not None:
            if state.phase in {KeeperPhase.RELEASING, KeeperPhase.STOPPING}:
                self._probes.pop(ref, None)
                self._fail(project, row, "native_close_unresolved", row.attempt.process_state)
                return
            if state.phase in _STOPPED:
                process = state.native_process
                if process is not None and not _confirmed_dead(process):
                    self._record_usage(row, state)
                    self._probes.pop(ref, None)
                    self._fail(
                        project, row, "native_transport_unresolved", row.attempt.process_state
                    )
                else:
                    native, owner = state.native, state.keeper
                    if (
                        row.attempt.native_state is NativeSessionState.UNBOUND
                        and state.phase
                        in (KeeperPhase.EXITED, KeeperPhase.STOPPED, KeeperPhase.RELEASED)
                        and native is not None
                        and owner is not None
                        and (
                            process is not None
                            or harness not in (Harness.CODEX, Harness.CLAUDE, Harness.AGY)
                        )
                        and native.pid == (process.pid if process is not None else None)
                    ):
                        # Bind first so reconciliation can resume after an interrupted ledger write.
                        bound = replace(
                            row,
                            keeper_pid=owner.pid,
                            attempt=replace(
                                row.attempt,
                                native_state=NativeSessionState.BOUND,
                                native_session_id=native.reference,
                            ),
                        )
                        if not self._save(project, row, bound):
                            return
                        row = bound
                    self._record_usage(row, state)
                    if state.phase in {KeeperPhase.RELEASED, KeeperPhase.STOPPED}:
                        self.finish_close(project, row, stopped=state.phase is KeeperPhase.STOPPED)
                    else:
                        self._fail(project, row, state.phase, ProcessState.EXITED)
                return
            owner, native = state.keeper, state.native
            if state.phase is KeeperPhase.RUNNING and owner and owner.is_current() and native:
                running = replace(
                    row,
                    keeper_pid=owner.pid,
                    attempt=replace(
                        row.attempt,
                        process_state=ProcessState.RUNNING,
                        native_state=NativeSessionState.BOUND,
                        native_session_id=native.reference,
                    ),
                )
                if not self.deps.closing(ref) and self._save(
                    project, row, self._readiness(keeper, running, state)
                ):
                    self._record_usage(running, state)
                return
        self._probes.pop(ref, None)
        if state is not None and state.phase is KeeperPhase.START_UNKNOWN:
            self._fail(project, row, "native_start_unknown", row.attempt.process_state)
        elif row.attempt.process_state is ProcessState.RUNNING or (
            row.deadline is not None and now >= row.deadline
        ):
            reason = row.reason if row.reason == "native_start_unknown" else "keeper_unverified"
            self._fail(project, row, reason, row.attempt.process_state)

    def _record_usage(self, row: AttemptStatus, state: KeeperStatus) -> None:
        native, usage = state.native, state.usage
        ref = row.attempt.ref
        if (
            native is None
            or usage is None
            or (
                usage.input_tokens is None
                and usage.output_tokens is None
                and usage.context_tokens is None
                and usage.context_capacity is None
                and not usage.input_incomplete
                and not usage.output_incomplete
            )
            or ref != state.attempt
            or row.attempt.native_session_id != native.reference
        ):
            return
        try:
            self.records.record_usage(ref, native, usage, now=self.deps.now(), model=state.model)
        except RelayError as exc:
            log.warning("could not record token usage for %s: %s", ref.worker_id, exc.code)

    def finish_close(self, project: str, row: AttemptStatus, *, stopped: bool) -> None:
        self._probes.pop(row.attempt.ref, None)
        job = JobState.STOPPED if stopped else JobState.RELEASED
        self._save(
            project,
            row,
            replace(
                row,
                attempt=replace(row.attempt, process_state=ProcessState.EXITED),
                job=job,
                reason=job.value,
                ready_epoch=None,
            ),
        )

    def _readiness(
        self, keeper: KeeperClient, row: AttemptStatus, state: KeeperStatus
    ) -> AttemptStatus:
        ref = row.attempt.ref
        epoch = self.deps.mcp_epoch(ref)
        now = self.deps.monotonic()
        probe = self._probes.get(ref)
        if probe is None:
            startup = (
                row.owner == self._owner and row.reason is None and row.job is JobState.RUNNING
            )
            probe = self._probes[ref] = _Probe(now + _WAIT_S, startup)
        elif probe.done:
            retry_timeout = row.reason == "probe_timed_out" and now >= probe.retry_at
            if probe.epoch == epoch and not retry_timeout:
                return row
            probe = self._probes[ref] = _Probe(now + _WAIT_S, False)
        reason = None
        observed = (
            state.probe
            if probe.scheduled or state.probe is ProbeState.DEFERRED
            else ProbeState.BUSY
        )
        if now >= probe.deadline:
            if observed is ProbeState.SUCCEEDED:
                reason = "registration_timeout"
            else:
                reason, observed = "probe_timed_out", ProbeState.TIMED_OUT
        elif probe.scheduled and observed is ProbeState.DEFERRED:
            probe.scheduled = False
            probe.retry_at = now + _PROBE_BACKOFF_S
        elif not probe.scheduled and now >= probe.retry_at:
            probe.retry_at = now + _PROBE_BACKOFF_S
            try:
                observed = keeper.probe()
            except (KeeperError, OSError, ValueError, KeyError):
                log.debug("keeper probe not scheduled for %s", ref.attempt_id)
            if observed is ProbeState.PENDING:
                probe.scheduled = True
                probe.previous_epoch = epoch
        ready = (
            reason is None
            and probe.scheduled
            and observed is ProbeState.SUCCEEDED
            and epoch is not None
            and epoch != probe.previous_epoch
        )
        if reason is None and observed in {
            ProbeState.FAILED,
            ProbeState.TIMED_OUT,
            ProbeState.UNSUPPORTED,
        }:
            reason = f"probe_{observed.value}"
        if ready or reason is not None:
            probe.done, probe.epoch, probe.failure = True, epoch, reason
            if reason == "probe_timed_out":
                # A live native turn can outlast the probe window without changing the MCP epoch.
                probe.retry_at = now + _WAIT_S
        job = JobState.RUNNING
        if ready:
            job = JobState.SUCCEEDED
        elif reason is not None:
            job = JobState.FAILED
        return replace(
            row, probe=observed, job=job, reason=reason, ready_epoch=epoch if ready else None
        )
