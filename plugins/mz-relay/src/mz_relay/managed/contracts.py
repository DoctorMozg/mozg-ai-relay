"""Managed team inputs and independent lifecycle states."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from mz_relay.ids import new_id, valid_id
from mz_relay.roster import NAME_RE, Harness


class WorkspaceMode(StrEnum):
    CURRENT = "current"
    WORKTREE = "worktree"


class SkillMode(StrEnum):
    PRELOAD = "preload"
    REQUEST = "request"


class WorkerAction(StrEnum):
    CLAIM = "claim"
    UPDATE = "update"
    REVIEW = "review"
    NOTE = "note"


class ControlAction(StrEnum):
    CREATE = "create"
    TEAM_SAVE = "team_save"
    START = "start"
    POOL_SCALE = "pool_scale"
    STATUS = "status"
    DISPATCH = "dispatch"
    SAVE = "save"
    EXPORT = "export"
    SET_ACCESS = "set_access"
    RESTART = "restart"


class ControlResult(StrEnum):
    ACCEPTED = "accepted"
    DENIED = "denied"
    CONFLICT = "conflict"


class ProcessState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    EXITED = "exited"
    LOST = "lost"


class NativeSessionState(StrEnum):
    UNBOUND = "unbound"
    BOUND = "bound"


class PresenceState(StrEnum):
    OFFLINE = "offline"
    ONLINE = "online"


class JobState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RELEASED = "released"
    STOPPED = "stopped"


class TicketState(StrEnum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    REVIEW = "review"
    DONE = "done"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class ProjectSpec:
    slug: str
    title: str
    repo_alias: str

    def __post_init__(self) -> None:
        if not _is_name(self.slug):
            raise ValueError("invalid project slug")
        if not _is_text(self.title):
            raise ValueError("project title must be non-empty")
        if not _is_name(self.repo_alias):
            raise ValueError("invalid repository alias")


@dataclass(frozen=True)
class WorkspaceSpec:
    mode: WorkspaceMode = WorkspaceMode.CURRENT
    base_ref: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.mode, WorkspaceMode):
            raise ValueError("invalid workspace mode")
        ref = self.base_ref
        if ref is not None and (
            self.mode is WorkspaceMode.CURRENT
            or not isinstance(ref, str)
            or not ref
            or ref.startswith("-")
            or any(char.isspace() or char == "\0" for char in ref)
        ):
            raise ValueError("invalid workspace base_ref")


@dataclass(frozen=True)
class SkillRef:
    skill_id: str
    required: bool = True
    mode: SkillMode = SkillMode.PRELOAD

    def __post_init__(self) -> None:
        if not _is_text(self.skill_id):
            raise ValueError("invalid skill ID")
        if type(self.required) is not bool or not isinstance(self.mode, SkillMode):
            raise ValueError("invalid skill requirement or mode")


@dataclass(frozen=True)
class GrantSet:
    board_read: bool = False
    board_write: bool = False
    actions: frozenset[WorkerAction] = frozenset()
    send_peers: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if type(self.board_read) is not bool or type(self.board_write) is not bool:
            raise ValueError("board grants must be booleans")
        if not isinstance(self.actions, frozenset) or not all(
            isinstance(action, WorkerAction) for action in self.actions
        ):
            raise ValueError("invalid worker actions")
        if not isinstance(self.send_peers, frozenset) or not all(map(_is_name, self.send_peers)):
            raise ValueError("invalid send peers")


@dataclass(frozen=True)
class WorkerSpec:
    slot_key: str
    harness: Harness
    profile_id: str
    role: str
    grants: GrantSet = field(default_factory=GrantSet)
    workspace: WorkspaceSpec = field(default_factory=WorkspaceSpec)
    initial_prompt: str = ""
    guides: tuple[str, ...] = ()
    skills: tuple[SkillRef, ...] = ()

    def __post_init__(self) -> None:
        if not _is_name(self.slot_key) or not _is_name(self.profile_id):
            raise ValueError("invalid worker slot key or profile ID")
        if not isinstance(self.harness, Harness) or not _is_text(self.role):
            raise ValueError("worker requires a harness and role")
        if not isinstance(self.grants, GrantSet) or not isinstance(self.workspace, WorkspaceSpec):
            raise ValueError("invalid worker grants or workspace")
        if not isinstance(self.initial_prompt, str):
            raise ValueError("initial prompt must be text")
        if not isinstance(self.guides, tuple) or not all(map(_is_text, self.guides)):
            raise ValueError("invalid worker guide references")
        if not isinstance(self.skills, tuple) or not all(
            isinstance(skill, SkillRef) for skill in self.skills
        ):
            raise ValueError("invalid worker skill references")


@dataclass(frozen=True)
class AttemptRef:
    worker_id: str
    attempt_id: str

    def __post_init__(self) -> None:
        if not _is_name(self.worker_id) or not valid_id(self.attempt_id):
            raise ValueError("invalid worker or attempt ID")

    @classmethod
    def fresh(cls, worker_id: str) -> AttemptRef:
        return cls(worker_id, new_id())


def _is_name(value: object) -> bool:
    return isinstance(value, str) and NAME_RE.fullmatch(value) is not None


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value
