"""The delivery engine: claims due rows, hands them to harness adapters and applies outcomes."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Protocol, assert_never

from mz_relay.clock import Clock, iso_utc
from mz_relay.envelope import Envelope, Kind, Status, render_text
from mz_relay.errors import BindingError
from mz_relay.ids import new_id
from mz_relay.roster import (
    BOARD_SIGNAL_SOURCE,
    MANAGED_PREFIX,
    REQUEST_REMINDER_SOURCE,
    USER_NAME,
    AgentSpec,
    Harness,
    Roster,
    ToolMode,
    ZoneAction,
)
from mz_relay.store import (
    TTL_REASON,
    UNREACHABLE_PREFIX,
    Registration,
    RouteZones,
    StatusChange,
    Store,
    StoredMessage,
)

log = logging.getLogger(__name__)


def peer_route_zones(roster: Roster, source: str, recipient: str) -> RouteZones | None:
    sender, receiver = roster.agents.get(source), roster.agents.get(recipient)
    if sender is None or receiver is None:
        return None
    return RouteZones(sender.zone, receiver.zone)


def zone_route_rejection(
    roster: Roster, row: StoredMessage, *, approving: bool = False
) -> str | None:
    env = row.envelope
    if env.source == BOARD_SIGNAL_SOURCE:
        return None  # Board signals have their own admission fence.
    if env.source == REQUEST_REMINDER_SOURCE:
        zones = row.route_zones
        receiver = roster.agents.get(env.to)
        if zones is not None and (
            (env.to == USER_NAME and zones.recipient == USER_NAME)
            or (receiver is not None and zones == RouteZones(receiver.zone, receiver.zone))
        ):
            return None
        return "request reminder recipient zone changed before delivery"
    action = roster.zone_action(env.source, env.to)
    if action is ZoneAction.DENY:
        return "zone policy denies this route"
    current = peer_route_zones(roster, env.source, env.to)
    if row.route_zones is not None and row.route_zones != current:
        return "message zone assignment changed after send"
    if approving and row.route_zones is None:
        return "held message has no recorded zone route"
    if action is ZoneAction.HOLD and not (approving or row.zone_approved):
        return "zone policy now requires approval"
    return None


def _request_coordinator(roster: Roster, request: Envelope, handler: AgentSpec) -> str | None:
    if request.source == USER_NAME:
        return USER_NAME
    original = roster.agents.get(request.source)
    project = roster.projects.get(handler.name)
    if project is None:
        return original.name if original is not None and original.zone == handler.zone else None

    # The effective roster gives a static principal a managed worker's route only for
    # an authorized dispatch to that exact project, repository, and worker profile.
    authorized = {
        principal.name
        for principal in roster.agents.values()
        if not principal.name.startswith(MANAGED_PREFIX)
        and principal.zone == handler.zone
        and principal.tools is ToolMode.FULL
        and handler.name in principal.may_send_to
        and roster.allows_inbound(handler.name, principal.name)
        and roster.zone_action(principal.name, handler.name) is ZoneAction.ALLOW
    }
    if request.source in authorized:
        return request.source
    planner = roster.planner
    if planner is not None and planner.project == project and planner.principal in authorized:
        return planner.principal
    return next(iter(authorized)) if len(authorized) == 1 else None


def _reminder_message(
    roster: Roster, request: Envelope, handler: AgentSpec, recipient: str, now: float
) -> Envelope:
    notice_id = new_id()
    body = (
        f"Request {request.id} is still active 15 minutes after acknowledgment. "
        f"If you completed it, call ack with id={request.id} and finished=true."
        if recipient == handler.name
        else f"Request {request.id} assigned to {handler.name} is still active "
        "30 minutes after acknowledgment."
    )
    return Envelope(
        id=notice_id,
        source=REQUEST_REMINDER_SOURCE,
        to=recipient,
        kind=Kind.INFORM,
        context_id=notice_id,
        in_reply_to=None,
        hop=0,
        time=iso_utc(now),
        ttl_s=roster.policy.default_ttl_s,
        label=handler.label,
        ack_required=False,
        body=body,
    )


BACKOFF_S = (0.0, 2.0, 8.0)
MAX_ATTEMPTS = 3
# HANDED_OFF rows reuse next_attempt_at as their next confirm time.
CONFIRM_EVERY_S = 1.0
LEASE_S = 30.0
# Longer than any adapter timeout, so a live claim is never swept from under the adapter.
CLAIM_S = 120.0
DEFER_S = 2.0
WAKEUP_STATUSES = frozenset({Status.QUEUED, Status.HANDED_OFF})
NO_BINDING_DETAIL = "no live binding"
# HELD waits for the user and DELIVERING for an adapter call in flight, so neither expires.
EXPIRING = frozenset({Status.QUEUED, Status.HANDED_OFF, Status.FALLBACK, Status.LEASED})
CODEX_NATIVE_CLAIM = "Codex queue attempt in progress"
CODEX_INTERRUPTED = "Codex queue acceptance unknown after interrupted attempt"
RETRYABLE_CLAIM = "Retryable delivery attempt in progress"
UNKNOWN_INTERRUPTED = "Delivery acceptance unknown after interrupted legacy claim"
INTERRUPTED_CLAIMS = frozenset({CODEX_INTERRUPTED, UNKNOWN_INTERRUPTED})


class Outcome(StrEnum):
    CONFIRMED = "confirmed"
    HANDED_OFF = "handed_off"
    NOT_CONFIRMED = "not_confirmed"
    UNREACHABLE = "unreachable"
    FALLBACK = "fallback"
    PULL_ONLY = "pull_only"
    DEFERRED = "deferred"


@dataclass(frozen=True)
class DeliveryResult:
    outcome: Outcome
    detail: str = ""
    via: str | None = None


@dataclass(frozen=True)
class DeliveryBinding:
    mode: str
    data: Mapping[str, object]


@dataclass(frozen=True)
class DeliveryJob:
    message: StoredMessage
    text: str
    spec: AgentSpec
    binding: DeliveryBinding
    now: float
    attempt_id: str | None = None
    codex_thread_owner: Callable[[str], str | None] | None = None


class HarnessAdapter(Protocol):
    exhausted_status: Status
    via: str

    # Raises BindingError for a broken binding. An adapter whose validate_binding(spec, None)
    # returns a roster binding never returns UNREACHABLE.
    def validate_binding(
        self, spec: AgentSpec, binding: Mapping[str, object] | None
    ) -> DeliveryBinding | None: ...

    def deliver(self, job: DeliveryJob) -> DeliveryResult: ...

    def confirm(self, job: DeliveryJob) -> DeliveryResult: ...


@dataclass(frozen=True)
class EngineDeps:
    store: Store
    roster: Callable[[], Roster]
    adapters: Mapping[Harness, HarnessAdapter]
    clock: Clock
    board_signal_admission: Callable[[Envelope], AbstractContextManager[bool]] | None = None


def pull_only_reason(to: str) -> str:
    return f"pull-only: {to} has no wake-up channel; waits for its inbox call"


def unreachable_reason(to: str, detail: str) -> str:
    return f"{UNREACHABLE_PREFIX} {detail}; waits for {to} to reconnect"


def _same_route(a: Registration, b: Registration) -> bool:
    # last_seen and online change on every heartbeat; only these say where delivery goes.
    return (a.token, a.delivery_mode, a.binding) == (b.token, b.delivery_mode, b.binding)


def sender_gone_reason(source: str) -> str:
    return f"sender {source} is no longer in the roster"


def retry_reason(attempt: int, detail: str) -> str:
    return f"attempt {attempt} failed: {detail}"


@dataclass(frozen=True)
class _Attempt:
    """A row being handled, its recipient, and the registration and binding it goes through."""

    row: StoredMessage
    spec: AgentSpec
    adapter: HarnessAdapter
    registration: Registration | None
    binding: DeliveryBinding | None
    attempt_id: str | None

    @property
    def static_codex(self) -> bool:
        return self.spec.harness is Harness.CODEX and not self.spec.name.startswith(MANAGED_PREFIX)


class DeliveryEngine:
    """Moves QUEUED and HANDED_OFF rows forward; every status write is a compare-and-set."""

    def __init__(self, deps: EngineDeps) -> None:
        if not isinstance(deps, EngineDeps):
            raise ValueError(f"deps must be EngineDeps, got {type(deps).__name__}")
        self._deps = deps
        # Rows already warned about, so a persistent fault logs one WARNING, not one per pass.
        self._warned: set[tuple[str, str]] = set()
        # Rows deferred before, so a long busy turn logs one INFO line per row, not one per pass.
        self._deferred: set[tuple[str, str]] = set()

    def run_once(self, harness: Harness) -> int:
        """Delivers due QUEUED rows and confirms due HANDED_OFF rows of the harness's recipients."""
        adapter = self._adapter(harness)
        names = [
            spec.name for spec in self._deps.roster().agents.values() if spec.harness == harness
        ]
        store, now = self._deps.store, self._deps.clock.now()
        handled = 0
        for row in store.due(now, names):
            handled += self._guarded(harness, adapter, row)
        for row in store.confirm_due(now, names):
            handled += self._guarded(harness, adapter, row)
        return handled

    def sweep(self) -> int:
        """Expires rows past their ttl, returns lapsed leases to FALLBACK, requeues stale claims."""
        store, now = self._deps.store, self._deps.clock.now()
        swept = 0
        for row in store.past_ttl(EXPIRING, now):
            change = StatusChange(Status.EXPIRED, reason=TTL_REASON)
            if self._write(row, change, row.status, "ttl expiry"):
                log.info(
                    "%s to %s expired after its ttl of %d s",
                    row.envelope.id,
                    row.envelope.to,
                    row.envelope.ttl_s,
                )
                swept += 1
        for row in store.with_status(frozenset({Status.LEASED})):
            if row.lease_until is not None and row.lease_until <= now:
                change = StatusChange(Status.FALLBACK)
                if self._write(row, change, Status.LEASED, "lease expiry"):
                    log.info(
                        "lease of %s to %s expired; back to fallback",
                        row.envelope.id,
                        row.envelope.to,
                    )
                    swept += 1
        for row in store.with_status(frozenset({Status.DELIVERING})):
            if row.lease_until is not None and row.lease_until <= now:
                change = self._interrupted_claim(row, now)
                if self._write(row, change, Status.DELIVERING, "claim expiry"):
                    log.warning(
                        "claim on %s to %s expired after %.0f s; now %s",
                        row.envelope.id,
                        row.envelope.to,
                        CLAIM_S,
                        change.status,
                    )
                    swept += 1
        return swept + self._remind_requests(now)

    def _remind_requests(self, now: float) -> int:
        store = self._deps.store
        due = store.due_request_reminders(now)
        if not due:
            return 0
        roster = self._deps.roster()
        sent = 0
        for row, stage in due:
            request = row.envelope
            handler = roster.agents.get(request.to)
            if handler is None or (
                row.route_zones is not None and row.route_zones.recipient != handler.zone
            ):
                continue
            recipient = (
                handler.name if stage == 1 else _request_coordinator(roster, request, handler)
            )
            if recipient is None:
                continue
            if recipient == request.source != USER_NAME and (
                row.route_zones is not None and row.route_zones.source != handler.zone
            ):
                continue
            notice = _reminder_message(roster, request, handler, recipient, now)
            zones = RouteZones(handler.zone, USER_NAME if recipient == USER_NAME else handler.zone)
            if store.enqueue_request_reminder(row, stage, notice, now, route_zones=zones):
                sent += 1
        return sent

    def next_wakeup(self, harness: Harness) -> float | None:
        """The earliest absolute time a QUEUED or HANDED_OFF row of the harness is due."""
        if not isinstance(harness, Harness):
            raise ValueError(f"harness must be a Harness, got {harness!r}")
        names = [
            spec.name for spec in self._deps.roster().agents.values() if spec.harness == harness
        ]
        return self._deps.store.earliest_due(WAKEUP_STATUSES, names)

    def recover(self) -> int:
        """Recover interrupted claims at startup and return the number safe to requeue."""
        store, now = self._deps.store, self._deps.clock.now()
        requeued = 0
        for row in store.with_status(frozenset({Status.DELIVERING})):
            change = self._interrupted_claim(row, now)
            if self._write(row, change, Status.DELIVERING, "claim recovery"):
                requeued += int(change.status is Status.QUEUED)
                log.info("recovered interrupted claim for %s as %s", row.envelope.id, change.status)
        return requeued

    @staticmethod
    def _interrupted_claim(row: StoredMessage, now: float) -> StatusChange:
        if row.envelope.source == BOARD_SIGNAL_SOURCE and row.reason != CODEX_NATIVE_CLAIM:
            return StatusChange(
                Status.HANDED_OFF,
                reason=UNKNOWN_INTERRUPTED,
                handed_off_at=now,
                next_attempt_at=now,
            )
        # A managed attempt ID was already persisted before static claims recorded their route.
        if row.reason == RETRYABLE_CLAIM or (
            row.reason != CODEX_NATIVE_CLAIM
            and row.envelope.to.startswith(MANAGED_PREFIX)
            and row.delivery_attempt_id is not None
        ):
            return StatusChange(Status.QUEUED, next_attempt_at=now)
        reason = CODEX_INTERRUPTED if row.reason == CODEX_NATIVE_CLAIM else UNKNOWN_INTERRUPTED
        return StatusChange(
            Status.HANDED_OFF, reason=reason, next_attempt_at=now, handed_off_at=now
        )

    def _adapter(self, harness: Harness) -> HarnessAdapter:
        if not isinstance(harness, Harness):
            raise ValueError(f"harness must be a Harness, got {harness!r}")
        adapter = self._deps.adapters.get(harness)
        if adapter is None:
            raise ValueError(f"no delivery adapter for {harness}")
        return adapter

    def _guarded(self, harness: Harness, adapter: HarnessAdapter, row: StoredMessage) -> int:
        # Worker boundary: one bad row must not skip the rest of the harness's rows.
        try:
            # Another delivery in this batch can block while the operator edits the roster.
            roster = self._deps.roster()
            spec = roster.agents.get(row.envelope.to)
            if spec is None or spec.harness is not harness:
                return 0
            store = self._deps.store
            static_codex = spec.harness is Harness.CODEX and not spec.name.startswith(
                MANAGED_PREFIX
            )
            with store.codex_cutover_lock if static_codex else nullcontext():
                route = store.codex_cutover_for(spec.name) if static_codex else None
                signal = row.envelope.source == BOARD_SIGNAL_SOURCE
                if (
                    not signal
                    and row.reason in INTERRUPTED_CLAIMS
                    and (not static_codex or (route is not None and route.source == spec.name))
                ):
                    # A replacement route cannot establish acceptance on the old route.
                    change = StatusChange(Status.HANDED_OFF, reason=row.reason)
                    return int(self._write(row, change, Status.HANDED_OFF, "fenced claim"))
                if route is not None and route.source == spec.name:
                    change = StatusChange(row.status, reason="Codex identity retired by operator")
                    return int(self._write(row, change, row.status, "retired Codex route"))
                admit = self._deps.board_signal_admission
                fence = (
                    admit(row.envelope) if signal and admit is not None else nullcontext(not signal)
                )
                with fence as allowed:
                    if signal and self._expire_board_signal(row, row.status):
                        return 1
                    if not allowed:
                        change = StatusChange(
                            row.status,
                            reason=row.reason,
                            next_attempt_at=self._deps.clock.now() + 5,
                        )
                        return int(self._write(row, change, row.status, "Board signal deferred"))
                    if row.status is Status.HANDED_OFF:
                        return self._confirm(roster, adapter, row)
                    return self._deliver(roster, adapter, row)
        except Exception as exc:
            self._defer_faulty(row, exc)
            return 0

    def _deliver(self, roster: Roster, adapter: HarnessAdapter, row: StoredMessage) -> int:
        if (
            row.envelope.source not in {USER_NAME, BOARD_SIGNAL_SOURCE, REQUEST_REMINDER_SOURCE}
            and row.envelope.source not in roster.agents
        ):
            self._drop_orphan(row)
            return 1
        rejection = zone_route_rejection(roster, row)
        if rejection is not None:
            change = StatusChange(Status.DENIED, reason=rejection)
            changed = self._write(row, change, Status.QUEUED, "zone policy")
            if changed:
                log.info("push refused %s to %s: %s", row.envelope.id, row.envelope.to, rejection)
            return int(changed)
        attempt = self._bind(roster, adapter, row)
        if attempt is None:
            return 1
        env = row.envelope
        binding = attempt.binding
        text = render_text(env, roster) if binding is not None else ""
        with roster.fence_for(env.to) as current:
            if current != attempt.attempt_id:
                return 0
            if binding is None:
                change = StatusChange(Status.QUEUED, reason=pull_only_reason(env.to))
                if self._write(row, change, Status.QUEUED, "pull-only parking"):
                    log.info("%s to %s is pull-only: no wake-up channel", env.id, env.to)
                    self._rearm_if_registered(attempt, attempt.registration)
                return 1
            now = self._deps.clock.now()
            if attempt.static_codex and row.created_at + env.ttl_s < now:
                change = StatusChange(Status.EXPIRED, reason=TTL_REASON)
                return int(self._write(row, change, Status.QUEUED, "ttl before Codex claim"))
            claim = StatusChange(
                Status.DELIVERING,
                reason=CODEX_NATIVE_CLAIM if attempt.static_codex else RETRYABLE_CLAIM,
                lease_until=now + CLAIM_S,
                delivery_attempt_id=current,
            )
            if not self._write(row, claim, Status.QUEUED, "claim"):
                return 0
            attempt = replace(attempt, row=replace(row, delivery_attempt_id=current))
        job = DeliveryJob(
            message=row,
            text=text,
            spec=attempt.spec,
            binding=binding,
            now=now,
            attempt_id=current,
            codex_thread_owner=(
                self._deps.store.codex_thread_owner if attempt.static_codex else None
            ),
        )
        if env.source == BOARD_SIGNAL_SOURCE and self._expire_board_signal(row, Status.DELIVERING):
            return 1
        try:
            result = adapter.deliver(job)
        except Exception as exc:
            log.exception("adapter %s raised delivering %s to %s", adapter.via, env.id, env.to)
            outcome = Outcome.HANDED_OFF if attempt.static_codex else Outcome.NOT_CONFIRMED
            result = DeliveryResult(outcome, f"internal: {type(exc).__name__}")
        if env.source == BOARD_SIGNAL_SOURCE and result.outcome is Outcome.NOT_CONFIRMED:
            result = DeliveryResult(Outcome.HANDED_OFF, result.detail)
        self._commit_outcome(roster, attempt, result, Status.DELIVERING)
        return 1

    def _expire_board_signal(self, row: StoredMessage, expected: Status) -> bool:
        if row.created_at + row.envelope.ttl_s >= self._deps.clock.now():
            return False
        self._write(
            row, StatusChange(Status.EXPIRED, reason=TTL_REASON), expected, "Board signal ttl"
        )
        return True

    def _confirm(self, roster: Roster, adapter: HarnessAdapter, row: StoredMessage) -> int:
        if row.envelope.source == REQUEST_REMINDER_SOURCE:
            rejection = zone_route_rejection(roster, row)
            if rejection is not None:
                change = StatusChange(Status.DENIED, reason=rejection)
                return int(self._write(row, change, Status.HANDED_OFF, "zone policy"))
        attempt = self._bind(roster, adapter, row)
        if attempt is None:
            return 1
        env = row.envelope
        with roster.fence_for(env.to) as current:
            if current != attempt.attempt_id:
                self._requeue_stale(row, Status.HANDED_OFF)
                return 1
            if attempt.binding is None:
                self._unreachable(attempt, NO_BINDING_DETAIL, Status.HANDED_OFF)
                return 1
        job = DeliveryJob(
            message=row,
            text=render_text(env, roster),
            spec=attempt.spec,
            binding=attempt.binding,
            now=self._deps.clock.now(),
            attempt_id=current,
        )
        if env.source == BOARD_SIGNAL_SOURCE and self._expire_board_signal(row, Status.HANDED_OFF):
            return 1
        try:
            result = adapter.confirm(job)
        except Exception as exc:
            log.exception("adapter %s raised confirming %s to %s", adapter.via, env.id, env.to)
            outcome = Outcome.HANDED_OFF if attempt.static_codex else Outcome.NOT_CONFIRMED
            result = DeliveryResult(outcome, f"internal: {type(exc).__name__}")
        self._commit_outcome(roster, attempt, result, Status.HANDED_OFF)
        return 1

    def _bind(self, roster: Roster, adapter: HarnessAdapter, row: StoredMessage) -> _Attempt | None:
        """The attempt with its binding; None when a stale stored binding already parked the row."""
        spec = roster.get(row.envelope.to)
        managed = spec.name.startswith(MANAGED_PREFIX)
        if managed and roster.attempt_scope is None:
            return None
        with roster.fence_for(spec.name) as current:
            if managed and row.status is Status.HANDED_OFF and row.delivery_attempt_id != current:
                self._requeue_stale(row, Status.HANDED_OFF)
                return None
            if current != roster.attempts.get(spec.name):
                return None
            reg = self._deps.store.latest_delivery_registration(spec.name, current)
        attempt = _Attempt(row, spec, adapter, reg, None, current)
        if reg is not None and reg.zone != spec.zone:
            return attempt
        route = self._deps.store.codex_cutover_for(spec.name) if attempt.static_codex else None
        if route is not None and route.destination == spec.name:
            if reg is None and row.status is Status.QUEUED:
                return attempt
            binding = adapter.validate_binding(spec, None)
            if binding is not None:
                binding = replace(binding, data={**binding.data, "native_id": route.native_id})
            return replace(attempt, binding=binding)
        if reg is None:
            return (
                attempt
                if managed
                else replace(attempt, binding=adapter.validate_binding(spec, None))
            )
        try:
            return replace(attempt, binding=adapter.validate_binding(spec, reg.binding))
        except BindingError as exc:
            log.info(
                "stored %s binding of %s failed validation for %s: %s",
                reg.delivery_mode,
                spec.name,
                row.envelope.id,
                exc,
            )
            self._commit_outcome(
                roster, attempt, DeliveryResult(Outcome.UNREACHABLE, str(exc)), row.status
            )
            return None

    def _commit_outcome(
        self, roster: Roster, attempt: _Attempt, result: DeliveryResult, expected: Status
    ) -> None:
        with roster.fence_for(attempt.spec.name) as current:
            if current == attempt.attempt_id:
                self._apply(attempt, result, expected)
            elif expected in {Status.DELIVERING, Status.HANDED_OFF}:
                self._requeue_stale(attempt.row, expected)

    def _requeue_stale(self, row: StoredMessage, expected: Status) -> None:
        if row.envelope.source == BOARD_SIGNAL_SOURCE and expected is Status.HANDED_OFF:
            self._defer_board_confirmation(row)
            return
        change = StatusChange(Status.QUEUED, next_attempt_at=self._deps.clock.now())
        if self._write(row, change, expected, "superseded attempt"):
            log.info("requeued %s after delivery attempt changed", row.envelope.id)

    def _apply(self, attempt: _Attempt, result: DeliveryResult, expected: Status) -> None:
        row, now = attempt.row, self._deps.clock.now()
        if (
            row.envelope.source == BOARD_SIGNAL_SOURCE
            and expected is Status.HANDED_OFF
            and result.outcome is not Outcome.CONFIRMED
        ):
            self._defer_board_confirmation(row)
            return
        if row.reason in INTERRUPTED_CLAIMS and result.outcome is not Outcome.CONFIRMED:
            result = DeliveryResult(Outcome.HANDED_OFF, row.reason or "")
        what = f"outcome {result.outcome}"
        key = (row.envelope.source, row.envelope.id)
        deferred_before = key in self._deferred
        if result.outcome is Outcome.DEFERRED:
            self._deferred.add(key)
        else:
            self._deferred.discard(key)
        match result.outcome:
            case Outcome.CONFIRMED:
                change = StatusChange(Status.DELIVERED, via=result.via or attempt.adapter.via)
            case Outcome.HANDED_OFF:
                # A confirm that is still waiting keeps the original hand-off time.
                handed_off_at = now if expected is Status.DELIVERING else None
                reason = None
                if attempt.static_codex:
                    reason = result.detail or (
                        row.reason if expected is Status.HANDED_OFF else None
                    )
                change = StatusChange(
                    Status.HANDED_OFF,
                    reason=reason,
                    next_attempt_at=now + CONFIRM_EVERY_S,
                    handed_off_at=handed_off_at,
                )
            case Outcome.NOT_CONFIRMED:
                change = self._retry(attempt, result.detail, now)
            case Outcome.UNREACHABLE:
                self._unreachable(attempt, result.detail, expected)
                return
            case Outcome.FALLBACK:
                change = StatusChange(Status.FALLBACK)
            case Outcome.PULL_ONLY:
                reason = f"pull-only: {result.detail}; waits for {row.envelope.to} to call inbox"
                change = StatusChange(Status.QUEUED, reason=reason)
            case Outcome.DEFERRED:
                change = StatusChange(Status.QUEUED, next_attempt_at=now + DEFER_S)
            case _:
                assert_never(result.outcome)
        if not self._write(row, change, expected, what):
            if change.via is not None and attempt.attempt_id is not None:
                self._deps.store.record_acked_delivery(
                    row.envelope.source,
                    row.envelope.id,
                    change.via,
                    now,
                    attempt_id=attempt.attempt_id,
                )
            return
        env = row.envelope
        if result.outcome is Outcome.PULL_ONLY:
            self._rearm_if_registered(attempt, attempt.registration)
            log.info("%s to %s parked for inbox: %s", env.id, env.to, result.detail)
            return
        if result.outcome is Outcome.DEFERRED and deferred_before:
            log.debug("%s for %s to %s again: now %s", what, env.id, env.to, change.status)
        elif (
            change.status is attempt.adapter.exhausted_status
            and result.outcome is Outcome.NOT_CONFIRMED
        ):
            log.warning(
                "%s to %s failed %d attempts; now %s", env.id, env.to, MAX_ATTEMPTS, change.status
            )
        else:
            log.info("%s for %s to %s: now %s", what, env.id, env.to, change.status)

    def _retry(self, attempt: _Attempt, detail: str, now: float) -> StatusChange:
        attempts = attempt.row.attempts + 1
        if attempts < MAX_ATTEMPTS:
            return StatusChange(
                Status.QUEUED,
                reason=retry_reason(attempts, detail),
                attempts=attempts,
                next_attempt_at=now + BACKOFF_S[attempts],
            )
        return StatusChange(
            attempt.adapter.exhausted_status, reason=detail or None, attempts=attempts
        )

    def _unreachable(self, attempt: _Attempt, detail: str, expected: Status) -> None:
        row = attempt.row
        if row.envelope.source == BOARD_SIGNAL_SOURCE and expected is Status.HANDED_OFF:
            self._defer_board_confirmation(row)
            return
        if row.reason in INTERRUPTED_CLAIMS:
            self._apply(attempt, DeliveryResult(Outcome.HANDED_OFF), expected)
            return
        store, now = self._deps.store, self._deps.clock.now()
        env = row.envelope
        change = StatusChange(Status.QUEUED, reason=unreachable_reason(env.to, detail))
        if not self._write(attempt.row, change, expected, f"outcome {Outcome.UNREACHABLE}"):
            return
        if attempt.registration is not None:
            store.set_online(
                attempt.registration.token, False, now, current_attempt=attempt.attempt_id
            )
            log.info(
                "%s registration of %s is unreachable; marked offline",
                attempt.registration.delivery_mode,
                env.to,
            )
        log.info("%s to %s unreachable", env.id, env.to)
        self._rearm_if_registered(attempt, None)

    def _defer_board_confirmation(self, row: StoredMessage) -> None:
        change = StatusChange(
            Status.HANDED_OFF,
            reason=row.reason,
            next_attempt_at=self._deps.clock.now() + CONFIRM_EVERY_S,
        )
        self._write(row, change, Status.HANDED_OFF, "Board signal confirmation pending")

    def _rearm_if_registered(self, attempt: _Attempt, seen: Registration | None) -> None:
        # A register that committed before the park woke nothing, since the row was not parked yet.
        row = attempt.row
        env = row.envelope
        latest = self._deps.store.latest_delivery_registration(env.to, attempt.attempt_id)
        if latest is None or (seen is not None and _same_route(latest, seen)):
            return
        change = StatusChange(Status.QUEUED, next_attempt_at=self._deps.clock.now())
        if self._write(row, change, Status.QUEUED, "re-arm after parking"):
            log.info("%s to %s registered while parking; re-armed", env.id, env.to)

    def _drop_orphan(self, row: StoredMessage) -> None:
        # The frame names the sender's role, so no text can be rendered; retrying never helps.
        env = row.envelope
        change = StatusChange(Status.UNDELIVERABLE, reason=sender_gone_reason(env.source))
        if self._write(row, change, Status.QUEUED, "sender left the roster"):
            log.warning("%s to %s is undeliverable: %s left the roster", env.id, env.to, env.source)

    def _defer_faulty(self, row: StoredMessage, exc: Exception) -> None:
        env = row.envelope
        key = (env.source, env.id)
        if key in self._warned:
            log.debug("%s to %s failed again: %s", env.id, env.to, type(exc).__name__)
        else:
            self._warned.add(key)
            log.warning(
                "handling %s to %s raised %s; retrying every %.0f s",
                env.id,
                env.to,
                type(exc).__name__,
                DEFER_S,
                exc_info=exc,
            )
        now = self._deps.clock.now()
        change = StatusChange(row.status, reason=row.reason, next_attempt_at=now + DEFER_S)
        try:
            self._write(row, change, row.status, "deferral")
        except Exception:
            log.exception("cannot defer %s to %s", env.id, env.to)

    def _write(self, row: StoredMessage, change: StatusChange, expected: Status, what: str) -> bool:
        env = row.envelope
        now = self._deps.clock.now()
        store = self._deps.store
        if env.source == BOARD_SIGNAL_SOURCE:
            changed = store.update_board_signal(row, change, self._deps.clock, expected=expected)
        elif row.delivery_attempt_id is not None and expected in {
            Status.DELIVERING,
            Status.HANDED_OFF,
            Status.LEASED,
        }:
            changed = store.update(
                env.source,
                env.id,
                change,
                now,
                expected=expected,
                expected_attempt=row.delivery_attempt_id,
            )
        else:
            changed = store.update(env.source, env.id, change, now, expected=expected)
        if changed:
            return True
        current = self._deps.store.get(env.source, env.id)
        status = current.status if current is not None else "missing"
        log.info("stale %s for %s: row is %s", what, env.id, status)
        return False
