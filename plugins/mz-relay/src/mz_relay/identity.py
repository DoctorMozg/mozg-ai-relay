"""Which roster agent a registering session is: by name, else by harness, config dir and cwd."""

from __future__ import annotations

import logging
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from types import MappingProxyType

from mz_relay.errors import AuthError, IdentityError
from mz_relay.ext.board_data import project_zone, transaction
from mz_relay.extensions import ManagedAccess
from mz_relay.managed.config import ControlSelection, HarnessProfile, ManagedConfig
from mz_relay.managed.contracts import AttemptRef, ControlAction, ProcessState, WorkerSpec
from mz_relay.managed.records import ManagedRecords
from mz_relay.managed.team_data import CurrentAttempt, current_attempt, project_peers, worker_record
from mz_relay.roster import MANAGED_PREFIX, NAME_RE, AgentSpec, Harness, Roster

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class IdentityQuery:
    harness: Harness
    cwd: Path
    name: str | None = None
    config_dir: Path | None = None


def resolve_identity(roster: Roster, query: IdentityQuery) -> AgentSpec:
    """The one agent the query names or matches; IdentityError when there is not exactly one."""
    if not query.cwd.is_absolute():
        raise IdentityError("identity_unresolved", f"cwd must be absolute, got {query.cwd}")
    if query.name is not None:
        if query.name.startswith(MANAGED_PREFIX):
            raise AuthError("managed registration requires an authenticated attempt")
        return _by_name(roster, query.name, query.harness)
    candidates = [
        spec
        for spec in roster.agents.values()
        if spec.harness is query.harness and not spec.name.startswith(MANAGED_PREFIX)
    ]
    if query.harness is Harness.CLAUDE:
        candidates = _by_config_dir(candidates, query.config_dir)
    return _by_cwd(candidates, query)


def _by_name(roster: Roster, name: str, harness: Harness) -> AgentSpec:
    spec = roster.get(name)
    if spec.harness is not harness:
        raise IdentityError(
            "harness_mismatch", f"{spec.name!r} is a {spec.harness} agent, not {harness}"
        )
    log.info("identity %s resolved by name", spec.name)
    return spec


def _by_config_dir(candidates: list[AgentSpec], config_dir: Path | None) -> list[AgentSpec]:
    if config_dir is None:
        raise IdentityError(
            "identity_unresolved", "a claude session without a config dir matches no agent"
        )
    # Symlinked config dirs are common (~/.claude -> dotfiles); roster paths are already real.
    real = _real(config_dir)
    return [spec for spec in candidates if spec.claude_config_dir == real]


def _by_cwd(candidates: list[AgentSpec], query: IdentityQuery) -> AgentSpec:
    # An agent without a cwd is a zero-length prefix: it matches anywhere but loses to any match.
    # The roster resolves its cwds at load, so only the session side needs resolving here.
    real = _real(query.cwd)
    scored: list[tuple[int, AgentSpec]] = []
    for spec in candidates:
        if spec.cwd is None:
            scored.append((0, spec))
        elif real.is_relative_to(spec.cwd):
            scored.append((len(spec.cwd.parts), spec))
    if not scored:
        where = f" with config dir {query.config_dir}" if query.config_dir else ""
        raise IdentityError(
            "identity_unresolved",
            f"no {query.harness} agent{where} matches cwd {query.cwd}",
        )
    best = max(score for score, _ in scored)
    winners = sorted(spec.name for score, spec in scored if score == best)
    if len(winners) > 1:
        log.info("identity ambiguous in %s: %s", query.cwd, ", ".join(winners))
        raise IdentityError(
            "identity_ambiguous",
            f"cwd {query.cwd} matches {', '.join(winners)} equally; "
            "set MZ_RELAY_NAME or give each a distinct cwd",
        )
    spec = next(spec for score, spec in scored if score == best)
    log.info("identity %s resolved from cwd %s", spec.name, query.cwd)
    return spec


def _real(path: Path) -> Path:
    try:
        return path.resolve()
    except (RuntimeError, OSError) as exc:
        raise IdentityError("identity_unresolved", f"cannot resolve {path}: {exc}") from exc


def _live(db: sqlite3.Connection, name: str) -> CurrentAttempt | None:
    attempt = current_attempt(db, name)
    if attempt is not None and attempt.process_state in {
        ProcessState.STARTING,
        ProcessState.RUNNING,
    }:
        return attempt
    return None


def _configured_profile(
    config: ManagedConfig | None, spec: WorkerSpec, zone: str | None
) -> HarnessProfile | None:
    profile = None if config is None else config.profiles.get(spec.profile_id)
    if profile is None or profile.harness is not spec.harness or profile.zone != zone:
        return None
    return profile


class ManagedIdentity:
    """Projects supply stable identities; the board serializes all current-attempt fences."""

    def __init__(self, records: ManagedRecords, config: Callable[[], ManagedConfig | None]) -> None:
        self.records = records
        self.config = config
        with records.connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS managed_registration_proofs("
                "attempt_id TEXT PRIMARY KEY REFERENCES managed_attempts(attempt_id) "
                "ON DELETE CASCADE,"
                "digest BLOB NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS managed_registration_zones("
                "attempt_id TEXT PRIMARY KEY REFERENCES managed_registration_proofs(attempt_id) "
                "ON DELETE CASCADE,"
                "zone TEXT NOT NULL)"
            )

    def set_credential(self, ref: AttemptRef, proof: str, *, zone: str) -> None:
        """Bind the launcher's proof and zone before handing the attempt to the harness."""
        if not isinstance(proof, str) or not (1 <= len(proof) <= 4096 and proof.isascii()):
            raise ValueError("invalid managed registration credential")
        if not isinstance(zone, str) or not NAME_RE.fullmatch(zone):
            raise ValueError("invalid managed registration zone")
        digest = sha256(proof.encode()).digest()
        with self.records.connect() as db, transaction(db):
            attempt = _live(db, ref.worker_id)
            if attempt is None or attempt.ref != ref:
                raise AuthError("managed attempt is no longer active")
            worker = worker_record(db, ref.worker_id)
            if worker is None or project_zone(db, worker.project) != zone:
                raise AuthError("launch zone does not match project zone")
            db.execute(
                "INSERT INTO managed_registration_proofs VALUES (?, ?) "
                "ON CONFLICT(attempt_id) DO NOTHING",
                (ref.attempt_id, digest),
            )
            self._require_proof(db, ref, proof)
            db.execute(
                "INSERT INTO managed_registration_zones VALUES (?, ?) "
                "ON CONFLICT(attempt_id) DO NOTHING",
                (ref.attempt_id, zone),
            )
            if not self._zone_matches(db, attempt, zone):
                raise AuthError("managed attempt already belongs to a different zone")

    @staticmethod
    def _zone_matches(
        db: sqlite3.Connection, attempt: CurrentAttempt, zone: str, *, allow_starting: bool = False
    ) -> bool:
        row = db.execute(
            "SELECT z.zone FROM managed_registration_proofs p "
            "LEFT JOIN managed_registration_zones z USING (attempt_id) WHERE p.attempt_id = ?",
            (attempt.ref.attempt_id,),
        ).fetchone()
        if row is None:
            # An attempt may receive queued work before its launch facts are committed.
            return allow_starting and attempt.process_state is ProcessState.STARTING
        bound_zone: object = row[0]
        return isinstance(bound_zone, str) and bound_zone == zone

    def _authorized_zone(
        self, db: sqlite3.Connection, attempt: CurrentAttempt, spec: WorkerSpec, project: str
    ) -> bool:
        profile = _configured_profile(self.config(), spec, project_zone(db, project))
        return profile is not None and self._zone_matches(db, attempt, profile.zone)

    @contextmanager
    def fence(self, worker: str) -> Iterator[str | None]:
        """Serialize with board attempt transitions until the relay Store write commits."""
        with self.records.connect() as db, transaction(db):
            attempt = _live(db, worker)
            member = worker_record(db, worker) if attempt is not None else None
            profile = (
                _configured_profile(self.config(), member.spec, project_zone(db, member.project))
                if member is not None and member.spec is not None
                else None
            )
            yield (
                attempt.ref.attempt_id
                if attempt is not None
                and profile is not None
                and self._zone_matches(db, attempt, profile.zone, allow_starting=True)
                else None
            )

    @staticmethod
    def _require_proof(db: sqlite3.Connection, ref: AttemptRef, proof: str) -> None:
        row = db.execute(
            "SELECT digest FROM managed_registration_proofs WHERE attempt_id = ?",
            (ref.attempt_id,),
        ).fetchone()
        if row is None or not secrets.compare_digest(row[0], sha256(proof.encode()).digest()):
            raise AuthError("invalid managed registration credential")

    def authenticate(self, query: IdentityQuery, ref: AttemptRef, proof: str) -> ManagedAccess:
        if not (1 <= len(proof) <= 4096 and proof.isascii()):
            raise AuthError("invalid managed registration credential")
        if query.name != ref.worker_id:
            raise AuthError("managed registration requires the exact worker name")
        with self.records.connect() as db:
            db.execute("BEGIN")
            attempt = _live(db, ref.worker_id)
            if attempt is None or attempt.ref != ref:
                raise AuthError("managed attempt is no longer active")
            self._require_proof(db, ref, proof)
            worker = worker_record(db, ref.worker_id)
            if worker is None or worker.spec is None or worker.spec.harness is not query.harness:
                raise AuthError("managed registration harness does not match")
            if not self._authorized_zone(db, attempt, worker.spec, worker.project):
                raise AuthError("managed attempt zone is no longer authorized")
            if (
                attempt.workspace_path is None
                or not query.cwd.is_absolute()
                or _real(query.cwd) != _real(Path(attempt.workspace_path))
            ):
                raise AuthError("managed registration workspace does not match")
            return ManagedAccess(worker.project, ref, worker.spec.grants)

    def access(self, ref: AttemptRef, harness: Harness) -> ManagedAccess:
        with self.records.connect() as db:
            db.execute("BEGIN")
            worker = worker_record(db, ref.worker_id)
            attempt = _live(db, ref.worker_id)
            if (
                attempt is None
                or attempt.ref != ref
                or worker is None
                or worker.spec is None
                or worker.spec.harness is not harness
                or not self._authorized_zone(db, attempt, worker.spec, worker.project)
            ):
                raise AuthError("managed attempt is no longer active")
            return ManagedAccess(worker.project, ref, worker.spec.grants)

    def roster(self, static: Roster, *, config: ManagedConfig | None = None) -> Roster:
        if config is None:
            config = self.config()
        if config is None:
            return replace(static, attempt_scope=self.fence)
        agents = dict(static.agents)
        attempts: dict[str, str] = {}
        projects: dict[str, str] = {}
        with self.records.connect() as db:
            db.execute("BEGIN")
            for row in db.execute(
                "SELECT m.project,m.repo_alias,p.zone FROM managed_projects m "
                "JOIN projects p ON p.name=m.project"
            ):
                project, repo_alias, zone = row
                team = project_peers(db, project)
                routable: dict[str, tuple[HarnessProfile, CurrentAttempt | None]] = {}
                for worker in team:
                    if worker.spec is None:
                        continue
                    profile = _configured_profile(config, worker.spec, zone)
                    if profile is None:
                        continue
                    attempt = _live(db, worker.worker_id)
                    if attempt is not None and not self._zone_matches(
                        db, attempt, profile.zone, allow_starting=True
                    ):
                        continue
                    routable[worker.worker_id] = profile, attempt
                peer_ids = static.agents.keys() | routable.keys()
                for worker in team:
                    spec = worker.spec
                    route = routable.get(worker.worker_id)
                    if spec is None or route is None:
                        continue
                    profile, attempt = route
                    if attempt is not None:
                        attempts[worker.worker_id] = attempt.ref.attempt_id
                    projects[worker.worker_id] = project
                    selection = ControlSelection(
                        ControlAction.DISPATCH,
                        project,
                        repo_alias,
                        frozenset({profile.id}),
                        zone=zone,
                    )
                    for name, static_agent in static.agents.items():
                        if static_agent.zone == zone and config.allows_orchestrator(
                            name, selection
                        ):
                            agent = agents[name]
                            agents[name] = replace(
                                agent, may_send_to=agent.may_send_to | {worker.worker_id}
                            )
                    agents[worker.worker_id] = AgentSpec(
                        name=worker.worker_id,
                        harness=spec.harness,
                        label=profile.label,
                        zone=profile.zone,
                        role=spec.role,
                        description=f"{worker.project}/{worker.slot_key}",
                        may_send_to=frozenset(
                            spec.grants.send_peers & peer_ids - {worker.worker_id}
                        ),
                        tools=profile.tools,
                        cwd=None
                        if attempt is None or attempt.workspace_path is None
                        else Path(attempt.workspace_path),
                        claude_config_dir=None,
                        codex_home=None,
                        codex_thread=None,
                        codex_bin="codex",
                        local=profile.local,
                    )
        return replace(
            static,
            agents=MappingProxyType(agents),
            attempts=MappingProxyType(attempts),
            projects=MappingProxyType(projects),
            attempt_scope=self.fence,
        )
