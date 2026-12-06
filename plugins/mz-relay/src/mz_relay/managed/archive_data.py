"""Versioned portable project records and validation."""

from __future__ import annotations

import base64
import binascii
import json
import math
import os
import re
import sqlite3
import subprocess
from collections.abc import Callable, Collection, Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import TypedDict, cast

from mz_relay.errors import RelayError
from mz_relay.ext import board_data, item_links
from mz_relay.ext.notes import reserve_note_ids
from mz_relay.extensions import ExtensionError
from mz_relay.ids import valid_id
from mz_relay.managed.config import ManagedConfig, ManagedConfigError
from mz_relay.managed.contracts import (
    GrantSet,
    ProjectSpec,
    SkillMode,
    SkillRef,
    WorkerAction,
    WorkerSpec,
    WorkspaceMode,
    WorkspaceSpec,
)
from mz_relay.managed.driver import wire_items, wire_object, wire_text
from mz_relay.managed.resources import ResourceError, ResourceRequest, resolve_resources
from mz_relay.managed.team_data import _WORKER_SELECT, ManagedWorker, _launch, _limits, _worker
from mz_relay.managed.workspace import (
    WorkspaceError,
    _common_dir,
    _output,
    _read_git_prefix,
)
from mz_relay.roster import MANAGED_PREFIX, NAME_RE, Harness

ARCHIVE_LIMIT = 512 * 1024
_MAX_REFS = 512
_VERSION = 2
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")

_TICKET_ID = re.compile(r"[a-z][a-z0-9-]{0,62}")

type Row = dict[str, object]
type Predicate = Callable[[object], bool]


class ArchiveData(TypedDict):
    version: int
    project: Row
    workers: list[Row]
    tickets: list[Row]
    dependencies: list[Row]
    reports: list[Row]
    notes: list[Row]
    sessions: list[Row]
    git: Row


@dataclass(frozen=True)
class ArchiveWorker:
    worker_id: str
    slot_key: str
    spec: WorkerSpec | None


@dataclass(frozen=True)
class ParsedArchive:
    project: ProjectSpec
    revision: int
    data: ArchiveData
    workers: tuple[ArchiveWorker, ...]
    refs: tuple[GitRef, ...]


@dataclass(frozen=True)
class GitRef:
    name: str
    commit: str


def _flag(args: Mapping[str, object], field: str, default: bool = False) -> bool:
    value = args.get(field, default)
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be a boolean")
    return value


def decode_worker(value: object) -> WorkerSpec:
    args = wire_object(value)
    if args.keys() - {
        "slot_key",
        "harness",
        "profile_id",
        "role",
        "grants",
        "workspace",
        "initial_prompt",
        "guides",
        "skills",
    }:
        raise ValueError("unsupported worker fields")
    grants = wire_object(args.get("grants", {}))
    workspace = wire_object(args.get("workspace", {}))
    if grants.keys() - {"actions", "send_peers"}:
        raise ValueError("unsupported worker grant fields")
    if workspace.keys() - {"mode", "base_ref"}:
        raise ValueError("unsupported worker workspace fields")
    skills = tuple(
        SkillRef(
            wire_text(skill["skill_id"]),
            _flag(skill, "required", True),
            SkillMode(wire_text(skill.get("mode", "preload"))),
        )
        for skill in map(wire_object, wire_items(args.get("skills", [])))
    )
    prompt = args.get("initial_prompt", "")
    if not isinstance(prompt, str):
        raise ValueError("invalid initial prompt")
    return WorkerSpec(
        slot_key=wire_text(args["slot_key"]),
        harness=Harness(wire_text(args["harness"])),
        profile_id=wire_text(args["profile_id"]),
        role=wire_text(args["role"]),
        grants=GrantSet(
            actions=frozenset(
                WorkerAction(wire_text(item)) for item in wire_items(grants.get("actions", []))
            ),
            send_peers=frozenset(map(wire_text, wire_items(grants.get("send_peers", [])))),
        ),
        workspace=WorkspaceSpec(
            WorkspaceMode(wire_text(workspace.get("mode", "current"))),
            None if workspace.get("base_ref") is None else wire_text(workspace["base_ref"]),
        ),
        initial_prompt=prompt,
        guides=tuple(map(wire_text, wire_items(args.get("guides", [])))),
        skills=skills,
    )


def _text(limit: int, *, empty: bool = False) -> Predicate:
    def check(value: object) -> bool:
        return (
            isinstance(value, str)
            and "\0" not in value
            and len(value) <= limit
            and (empty or bool(value.strip()))
        )

    return check


def _integer(*, low: int = 0, high: int = 2**63 - 1) -> Predicate:
    return lambda value: (
        isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
    )


def _choice(*values: str) -> Predicate:
    return lambda value: isinstance(value, str) and value in values


def _name(value: object) -> bool:
    return isinstance(value, str) and NAME_RE.fullmatch(value) is not None


def _ticket_id(value: object) -> bool:
    return isinstance(value, str) and _TICKET_ID.fullmatch(value) is not None


def _date(value: object) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and 0 <= value <= 2**53
        and math.isfinite(value)
    )


def _oid(value: object) -> bool:
    return isinstance(value, str) and _COMMIT.fullmatch(value) is not None


def _bool(value: object) -> bool:
    return isinstance(value, bool)


def _optional(check: Predicate) -> Predicate:
    return lambda value: value is None or check(value)


def _ref(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(("refs/heads/", "refs/tags/"))
        and len(value) <= 512
        and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
    )


_PROJECT_FIELDS = {
    "slug": _name,
    "title": _text(ARCHIVE_LIMIT),
    "repo_alias": _name,
    "revision": _integer(),
    "archived": _integer(high=1),
    "created_at": _date,
    "zone": _name,
}
_TICKET_FIELDS = {
    "id": _ticket_id,
    "n": _integer(low=1),
    "title": _text(board_data.LIMITS["title"]),
    "body": _text(board_data.LIMITS["body"]),
    "acceptance": _text(board_data.LIMITS["acceptance"]),
    "state": _choice(*board_data.STATES),
    "priority": _integer(low=board_data.PRIORITY_MIN, high=board_data.PRIORITY_MAX),
    "creator": _name,
    "designated_worker": _optional(_name),
    "version": _integer(low=1),
    "created_at": _date,
    "updated_at": _date,
    "archived": _integer(high=1),
}
_DEPENDENCY_FIELDS = {"task": _ticket_id, "depends_on": _ticket_id}
_REPORT_FIELDS = {
    "task": _ticket_id,
    "actor": _name,
    "at": _date,
    "kind": _text(64),
    "note": _optional(_text(8_000, empty=True)),
}
_NOTE_FIELDS = {
    "id": _integer(low=1, high=item_links.MAX_NOTE_ID),
    "author": _name,
    "kind": _choice("decision", "note"),
    "title": _text(200),
    "body": _text(8_000),
    "created_at": _date,
}
_SESSION_FIELDS = {
    "worker_id": _name,
    "attempt_id": valid_id,
    "native_session_id": _optional(_text(1024)),
    "revision": _integer(),
    "is_current": _integer(high=1),
}
_GIT_FIELDS = {
    "head": _oid,
    "head_ref": _optional(_ref),
    "dirty": _bool,
    "untracked": _bool,
    "truncated": _bool,
    "refs": lambda value: isinstance(value, list),
}
_ARCHIVE_FIELDS = frozenset(ArchiveData.__required_keys__)


def _row(raw: object, fields: Mapping[str, Predicate]) -> Row:
    row = wire_object(raw)
    if row.keys() != fields.keys() or any(not check(row[key]) for key, check in fields.items()):
        raise ValueError("archive record does not match its schema")
    return row


def _rows(raw: object, fields: Mapping[str, Predicate]) -> list[Row]:
    return [_row(row, fields) for row in wire_items(raw)]


def _linked_row(raw: object, fields: Mapping[str, Predicate]) -> Row:
    record = wire_object(raw)
    row = _row({key: value for key, value in record.items() if key != "links"}, fields)
    try:
        links = item_links.parse_links(record.get("links", []))
    except ExtensionError as exc:
        raise ValueError("invalid project item links") from exc
    if links:
        row["links"] = links
    return row


def _archive_ticket(raw: object) -> Row:
    ticket = _linked_row(raw, _TICKET_FIELDS)
    if ticket["archived"] == 1 and ticket["state"] not in ("done", "cancelled"):
        raise ValueError("archived ticket must be done or cancelled")
    return ticket


def _archive_worker(value: object) -> ArchiveWorker:
    data = wire_object(value)
    worker = wire_text(data["worker_id"])
    slot = wire_text(data["slot_key"])
    if not _name(worker) or not worker.startswith(MANAGED_PREFIX) or worker == MANAGED_PREFIX:
        raise ValueError("invalid archived worker ID")
    if not _name(slot):
        raise ValueError("invalid archived slot")
    if data.get("retired") is True:
        if data.keys() != {"worker_id", "slot_key", "retired"}:
            raise ValueError("unexpected retired worker fields")
        return ArchiveWorker(worker, slot, None)
    return ArchiveWorker(
        worker, slot, decode_worker({k: v for k, v in data.items() if k != "worker_id"})
    )


def _unique(rows: list[Row], *keys: str) -> None:
    if len({tuple(row[key] for key in keys) for row in rows}) != len(rows):
        raise ValueError("duplicate archive record")


def _validate_links(archive: ArchiveData, workers: tuple[ArchiveWorker, ...]) -> None:
    if len({w.worker_id for w in workers}) != len(workers) or len(
        {w.slot_key for w in workers}
    ) != len(workers):
        raise ValueError("duplicate archive worker or slot")
    _unique(archive["tickets"], "id")
    _unique(archive["tickets"], "n")
    _unique(archive["notes"], "id")
    _unique(archive["sessions"], "attempt_id")
    _unique([row for row in archive["sessions"] if row["is_current"] == 1], "worker_id")
    _unique(archive["dependencies"], "task", "depends_on")
    slug = archive["project"]["slug"]
    if any(ticket["id"] != f"{slug}-{ticket['n']}" for ticket in archive["tickets"]):
        raise ValueError("ticket ID does not match its project and number")
    ids = {t["id"] for t in archive["tickets"]}
    workers_by_id = {w.worker_id: w for w in workers}
    if any(
        item["task"] not in ids
        or item["depends_on"] not in ids
        or item["task"] == item["depends_on"]
        for item in archive["dependencies"]
    ) or any(report["task"] not in ids for report in archive["reports"]):
        raise ValueError("archive record refers to an unknown ticket")
    if any(link["kind"] == "ticket" and link["id"] not in ids for link in _item_links(archive)):
        raise ValueError("archive item link refers to a ticket outside this project")
    if any(
        t["designated_worker"] is not None and t["designated_worker"] not in workers_by_id
        for t in archive["tickets"]
    ) or any(s["worker_id"] not in workers_by_id for s in archive["sessions"]):
        raise ValueError("archive record refers to an unknown worker")


def _parse_payload(raw: object) -> ParsedArchive:
    top = wire_object(raw)
    if (
        top.keys() != _ARCHIVE_FIELDS
        or type(top["version"]) is not int
        or top["version"] != _VERSION
    ):
        raise ValueError("unsupported archive schema or version")
    project = _row(top["project"], _PROJECT_FIELDS)
    git = _row(top["git"], _GIT_FIELDS)
    refs = _rows(git["refs"], {"name": _ref, "commit": _oid})
    _unique(refs, "name")
    _check_ref_count(len(refs), detached=git["head_ref"] is None)
    if git["head_ref"] is not None and not any(
        ref["name"] == git["head_ref"] and ref["commit"] == git["head"] for ref in refs
    ):
        raise ValueError("archive HEAD does not match its named ref")
    portable: ArchiveData = {
        "version": _VERSION,
        "project": project,
        "workers": list(map(wire_object, wire_items(top["workers"]))),
        "tickets": [_archive_ticket(ticket) for ticket in wire_items(top["tickets"])],
        "dependencies": _rows(top["dependencies"], _DEPENDENCY_FIELDS),
        "reports": _rows(top["reports"], _REPORT_FIELDS),
        "notes": [_linked_row(note, _NOTE_FIELDS) for note in wire_items(top["notes"])],
        "sessions": _rows(top["sessions"], _SESSION_FIELDS),
        "git": git,
    }
    workers = tuple(map(_archive_worker, portable["workers"]))
    _validate_links(portable, workers)
    spec = ProjectSpec(
        wire_text(project["slug"]),
        wire_text(project["title"]),
        wire_text(project["repo_alias"]),
        wire_text(project["zone"]),
    )
    return ParsedArchive(
        spec,
        cast(int, project["revision"]),
        portable,
        workers,
        tuple(GitRef(wire_text(ref["name"]), wire_text(ref["commit"])) for ref in refs),
    )


def _distinct_json_object(pairs: list[tuple[str, object]]) -> Row:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON keys")
    return result


def decode_archive(raw: bytes) -> ParsedArchive:
    if not raw or len(raw) > ARCHIVE_LIMIT:
        raise RelayError("invalid_args", "archive size exceeds the decoded limit")
    try:
        decoded: object = json.loads(raw.decode("utf-8"), object_pairs_hook=_distinct_json_object)
        # Escaped surrogates can parse as JSON but cannot be committed as SQLite UTF-8 text.
        json.dumps(decoded, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return _parse_payload(decoded)
    except (KeyError, ValueError, RecursionError) as exc:
        raise RelayError("invalid_args", "invalid portable project archive") from exc


def decode_upload(content: str) -> bytes:
    if len(content) > 4 * ((ARCHIVE_LIMIT + 2) // 3):
        raise RelayError("invalid_args", "archive size exceeds the decoded limit")
    try:
        raw = base64.b64decode(content, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RelayError("invalid_args", "archive must be base64") from exc
    if len(raw) > ARCHIVE_LIMIT:
        raise RelayError("invalid_args", "archive size exceeds the decoded limit")
    return raw


def _budget_error() -> RelayError:
    return RelayError("invalid_args", "portable project exceeds the archive size limit")


def encode_archive(data: ArchiveData) -> bytes:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > ARCHIVE_LIMIT:
        raise _budget_error()
    return raw


def _select(db: sqlite3.Connection, statement: str, project: str) -> list[Row]:
    result: list[Row] = []
    size = 0
    for row in db.execute(statement, (project,)):
        item: Row = dict(row)
        size += len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode())
        if size > ARCHIVE_LIMIT:
            raise _budget_error()
        result.append(item)
    return result


def _linked_rows(rows: list[Row]) -> list[Row]:
    for row in rows:
        links = item_links.load_links(wire_text(row.pop("links")))
        if links:
            row["links"] = links
    return rows


def _item_links(archive: ArchiveData) -> list[item_links.ItemLink]:
    return [
        link
        for row in (*archive["tickets"], *archive["notes"])
        for link in item_links.parse_links(row.get("links", []))
    ]


def _stored_item_links(row: Row) -> str:
    return item_links.dump_links(item_links.parse_links(row.get("links", [])))


def worker_definition(spec: WorkerSpec) -> Row:
    return {
        **asdict(spec),
        "grants": {
            "actions": sorted(spec.grants.actions),
            "send_peers": sorted(spec.grants.send_peers),
        },
    }


def _worker_wire(worker: ManagedWorker) -> Row:
    if worker.spec is None:
        return {"worker_id": worker.worker_id, "slot_key": worker.slot_key, "retired": True}
    return {"worker_id": worker.worker_id, **worker_definition(worker.spec)}


def capture_board(db: sqlite3.Connection, project: str) -> ArchiveData:
    spec = db.execute(
        "SELECT p.name AS slug, p.title, m.repo_alias, m.revision, p.archived,"
        " p.created_at, p.zone FROM managed_projects m"
        " JOIN projects p ON p.name=m.project WHERE m.project=?",
        (project,),
    ).fetchone()
    if spec is None:
        raise RelayError("not_found", "no managed project")
    workers: list[Row] = []
    size = 0
    # Restore inserts the slots in this order, preserving their display name ordinals.
    for row in db.execute(f"{_WORKER_SELECT} WHERE w.project=? ORDER BY w.rowid", (project,)):
        worker = _worker_wire(_worker(row))
        size += len(json.dumps(worker, ensure_ascii=False).encode())
        if size > ARCHIVE_LIMIT:
            raise _budget_error()
        workers.append(worker)
    tickets = _linked_rows(
        _select(
            db,
            "SELECT id,n,title,body,acceptance,state,priority,creator,designated_worker,"
            "version,created_at,updated_at,archived,links FROM tasks WHERE project=? ORDER BY n",
            project,
        )
    )
    for ticket in tickets:
        if ticket["state"] == "in_progress":
            ticket["state"] = "open"
    if db.execute(
        "SELECT 1 FROM task_deps d JOIN tasks t ON t.id=d.task"
        " JOIN tasks p ON p.id=d.depends_on WHERE t.project=? AND p.project<>t.project LIMIT 1",
        (project,),
    ).fetchone():
        raise RelayError("invalid_args", "project has a Board dependency on another project")
    dependencies = _select(
        db,
        "SELECT d.task,d.depends_on FROM task_deps d JOIN tasks t ON t.id=d.task"
        " JOIN tasks p ON p.id=d.depends_on AND p.project=t.project WHERE t.project=?"
        " ORDER BY d.task,d.depends_on",
        project,
    )
    return {
        "version": _VERSION,
        "project": dict(spec),
        "workers": workers,
        "tickets": tickets,
        "dependencies": dependencies,
        "reports": _select(
            db,
            "SELECT e.task,e.actor,e.at,e.kind,e.note FROM task_events e"
            " JOIN tasks t ON t.id=e.task WHERE t.project=? ORDER BY e.id",
            project,
        ),
        "sessions": _select(
            db,
            "SELECT a.worker_id,a.attempt_id,coalesce(s.native_session_id,a.native_session_id)"
            " AS native_session_id,a.revision,a.is_current FROM managed_attempts a"
            " JOIN managed_workers w ON w.worker_id=a.worker_id"
            " LEFT JOIN managed_archive_sessions s ON s.attempt_id=a.attempt_id"
            " WHERE w.project=?"
            " ORDER BY a.worker_id,a.revision,a.attempt_id",
            project,
        ),
        "notes": [],
        "git": {},
    }


def capture_notes(db: sqlite3.Connection, project: str) -> list[Row]:
    return _linked_rows(
        _select(
            db,
            "SELECT id,author,kind,title,body,created_at,links "
            "FROM notes WHERE project=? ORDER BY id",
            project,
        )
    )


def _offline_git(
    repo: Path, *args: str, stdout_limit: int = ARCHIVE_LIMIT
) -> subprocess.CompletedProcess[bytes]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    # The empty transport allowlist also prevents subprocess fetches on older Git.
    env.update(
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_REPLACE_OBJECTS="1",
        LC_ALL="C",
    )
    command = [
        "git",
        "-C",
        str(repo),
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.fsync=reference",
        "-c",
        "core.fsyncMethod=fsync",
        *args,
    ]
    try:
        with subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process:
            try:
                result = _read_git_prefix(process, stdout_limit)
            finally:
                if process.poll() is None:
                    process.kill()
    except (OSError, TimeoutError, subprocess.TimeoutExpired) as exc:
        raise WorkspaceError("local Git operation failed for the project archive") from exc
    return result


def capture_git(repo: Path, board: sqlite3.Connection, project: str) -> Row:
    _common_dir(repo)
    listed = _offline_git(
        repo,
        "for-each-ref",
        "--format=%(refname)%09%(objecttype)%09%(objectname)%09%(*objecttype)%09%(*objectname)",
        "refs/heads/",
        "refs/tags/",
    )
    if len(listed.stdout) > ARCHIVE_LIMIT:
        raise _budget_error()
    refs: dict[str, str] = {}
    for line in _output(listed, "could not list portable Git refs").splitlines():
        name, kind, obj, target_kind, target = line.split("\t")
        if kind == "commit":
            refs[name] = obj
        elif target_kind == "commit":
            refs[name] = target
    imported = board.execute(
        "SELECT document FROM managed_archive_git WHERE project=?", (project,)
    ).fetchone()
    if imported is None:
        head = _output(
            _offline_git(repo, "rev-parse", "--verify", "HEAD^{commit}"),
            "could not read portable Git HEAD",
        )
        symbolic = _offline_git(repo, "symbolic-ref", "-q", "HEAD")
        head_ref = (
            None if symbolic.returncode == 1 else _output(symbolic, "could not read Git HEAD ref")
        )
    else:
        origin = wire_object(json.loads(imported["document"]))
        head, head_ref = wire_text(origin["head"]), cast(str | None, origin["head_ref"])
        # Original names and commit pointers win over coincident destination branches.
        for ref in _rows(origin["refs"], {"name": _ref, "commit": _oid}):
            refs[wire_text(ref["name"])] = wire_text(ref["commit"])
    _check_ref_count(len(refs), detached=head_ref is None)
    if head_ref is not None and refs.get(head_ref) != head:
        raise RelayError("conflict", "Git HEAD does not match the portable ref listing")
    result = _offline_git(
        repo, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"
    )
    status = _output(result, "could not read portable Git status")
    truncated = len(result.stdout) > ARCHIVE_LIMIT
    if truncated:
        status = status.rpartition("\0")[0]
    entries = [entry for entry in status.split("\0") if entry]
    return {
        "head": head,
        "head_ref": head_ref,
        "dirty": any(not change.startswith("??") for change in entries),
        "untracked": any(change.startswith("??") for change in entries),
        "truncated": truncated,
        "refs": [{"name": name, "commit": commit} for name, commit in sorted(refs.items())],
    }


def _desired_refs(archive: ParsedArchive) -> tuple[GitRef, ...]:
    git = archive.data["git"]
    if git["head_ref"] is None:
        return (*archive.refs, GitRef("HEAD", wire_text(git["head"])))
    return archive.refs


def _check_ref_count(count: int, *, detached: bool) -> None:
    if count + int(detached) > _MAX_REFS:
        raise RelayError("invalid_args", "project exceeds the portable Git reference limit")


@dataclass(frozen=True)
class RepositoryBinding:
    path: Path
    common: Path
    device: int
    inode: int
    ref_storage: str = "files"

    def document(self) -> Row:
        return {
            "path": str(self.path),
            "common": str(self.common),
            "device": self.device,
            "inode": self.inode,
        }


def bind_repository(repo: Path) -> RepositoryBinding:
    common = _common_dir(repo)
    info = common.stat()
    storage = _offline_git(repo, "config", "--local", "--get", "extensions.refStorage")
    ref_storage = (
        "files" if storage.returncode == 1 else _output(storage, "cannot read Git ref storage")
    )
    if ref_storage not in {"files", "reftable"}:
        raise WorkspaceError("unknown Git reference storage")
    return RepositoryBinding(repo, common, info.st_dev, info.st_ino, ref_storage)


class RefOutcome(StrEnum):
    PENDING = "pending"
    RESTORED = "restored"
    MISSING = "object_missing"
    CONFLICT = "ref_conflict"
    UNAVAILABLE = "ref_unavailable"


class RefResult(TypedDict):
    restored_refs: list[Row]
    unresolved_refs: list[Row]


def _restore_ref_name(project: str, ref: GitRef) -> str:
    return f"refs/mz-relay/restored/{project}/{sha256(ref.name.encode()).hexdigest()}"


def _ref_value(repo: Path, name: str) -> str | None:
    if _offline_git(repo, "symbolic-ref", "-q", name).returncode == 0:
        raise RelayError("conflict", "portable Git ref collides with a local symbolic ref")
    result = _offline_git(repo, "show-ref", "--hash", "--verify", name)
    return _output(result, "could not read portable Git ref") if result.returncode == 0 else None


def _namespace(repo: Path) -> dict[str, tuple[str, str]]:
    result = _offline_git(
        repo, "for-each-ref", "--format=%(refname)%09%(objectname)%09%(symref)", "refs/mz-relay"
    )
    if len(result.stdout) > ARCHIVE_LIMIT:
        raise _budget_error()
    refs: dict[str, tuple[str, str]] = {}
    for line in _output(result, "could not inspect local Git reference namespace").splitlines():
        name, oid, symbolic = line.split("\t")
        refs[name] = (oid, symbolic)
    return refs


def _namespace_conflict(name: str, commit: str, local: Mapping[str, tuple[str, str]]) -> bool:
    if name in local and local[name] != (commit, ""):
        return True
    return any(
        existing.startswith(f"{name}/") or name.startswith(f"{existing}/") for existing in local
    )


def _safe_ref_location(binding: RepositoryBinding, name: str) -> bool:
    target = binding.common / name
    # Git's no-deref protects the leaf, while this check protects its parent directories.
    try:
        return not target.is_symlink() and target.parent.resolve() == target.parent
    except (OSError, RuntimeError):
        return False


def plan_git(binding: RepositoryBinding, archive: ParsedArchive) -> list[RefOutcome]:
    local = _namespace(binding.path)
    outcomes: list[RefOutcome] = []
    available: dict[str, bool] = {}
    for ref in _desired_refs(archive):
        if (
            ref.name != "HEAD"
            and _offline_git(binding.path, "check-ref-format", ref.name).returncode != 0
        ):
            raise RelayError("invalid_args", "archive contains an invalid Git ref")
        name = _restore_ref_name(archive.project.slug, ref)
        if _namespace_conflict(name, ref.commit, local) or not _safe_ref_location(binding, name):
            outcomes.append(RefOutcome.CONFLICT)
            continue
        if ref.commit not in available:
            kind = _offline_git(binding.path, "cat-file", "-t", ref.commit)
            available[ref.commit] = kind.returncode == 0 and kind.stdout.strip() == b"commit"
        outcomes.append(RefOutcome.PENDING if available[ref.commit] else RefOutcome.MISSING)
    return outcomes


def _sync_path(path: Path, *, directory: bool = False) -> None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_DIRECTORY if directory else 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_reftable(common: Path) -> None:
    directory = common / "reftable"
    if directory.resolve() != directory:
        raise OSError("indirect Git reftable directory")
    pointer = directory / "tables.list"
    fd = os.open(pointer, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as listing:
        raw = listing.read(ARCHIVE_LIMIT + 1)
        names = raw.splitlines()
        if len(raw) > ARCHIVE_LIMIT or not names:
            raise OSError("invalid Git reftable list")
        for name in names:
            if re.fullmatch(rb"[a-zA-Z0-9_-]+\.(ref|log)", name) is None:
                raise OSError("invalid Git reftable name")
            _sync_path(directory / name.decode("ascii"))
        os.fsync(listing.fileno())
        if not os.path.samestat(os.fstat(listing.fileno()), pointer.lstat()):
            raise OSError("Git reftable list changed during sync")
    _sync_path(directory, directory=True)
    _sync_path(common, directory=True)


def _sync_ref(binding: RepositoryBinding, name: str) -> None:
    common = binding.common
    if binding.ref_storage == "reftable":
        _sync_reftable(common)
        return
    target = common / name
    try:
        _sync_path(target)
    except FileNotFoundError:
        # A concurrent pack-refs may move an otherwise unchanged ref into this file.
        _sync_path(common / "packed-refs")
        _sync_path(common, directory=True)
        return
    parent = target.parent
    while parent != common:
        _sync_path(parent, directory=True)
        parent = parent.parent
    _sync_path(common, directory=True)


def _late_ref_conflict(repo: Path, name: str) -> bool:
    parent = str(Path(name).parent)
    while parent != "refs":
        if _ref_value(repo, parent) is not None:
            return True
        parent = str(Path(parent).parent)
    descendants = _offline_git(repo, "for-each-ref", "--count=1", "--format=%(refname)", name)
    return bool(_output(descendants, "could not inspect local Git reference descendants"))


def _apply_ref(binding: RepositoryBinding, project: str, ref: GitRef) -> RefOutcome:
    name = _restore_ref_name(project, ref)
    repo = binding.path
    if not _safe_ref_location(binding, name):
        return RefOutcome.CONFLICT
    try:
        current = _ref_value(repo, name)
        if current is None:
            _offline_git(repo, "update-ref", "--no-deref", name, ref.commit, "0" * len(ref.commit))
            current = _ref_value(repo, name)
        if current != ref.commit:
            if current is not None or _late_ref_conflict(repo, name):
                return RefOutcome.CONFLICT
            return RefOutcome.UNAVAILABLE
        _sync_ref(binding, name)
        if _ref_value(repo, name) != ref.commit:
            return RefOutcome.CONFLICT
    except RelayError as exc:
        if exc.code == "conflict":
            return RefOutcome.CONFLICT
        if not isinstance(exc, WorkspaceError):
            raise
        return RefOutcome.UNAVAILABLE
    except OSError:
        return RefOutcome.UNAVAILABLE
    return RefOutcome.RESTORED


def ref_result(archive: ParsedArchive, outcomes: list[RefOutcome]) -> RefResult:
    result: RefResult = {"restored_refs": [], "unresolved_refs": []}
    for ref, outcome in zip(_desired_refs(archive), outcomes, strict=True):
        card: Row = {"name": ref.name, "commit": ref.commit}
        if outcome is RefOutcome.RESTORED:
            target = _restore_ref_name(archive.project.slug, ref)
            result["restored_refs"].append({**card, "restored_ref": target})
        else:
            result["unresolved_refs"].append({**card, "reason": outcome.value})
    return result


def worst_ref_result(archive: ParsedArchive) -> RefResult:
    # A successful card has the longest possible fields for the same archived ref.
    return ref_result(archive, [RefOutcome.RESTORED] * len(_desired_refs(archive)))


def parse_ref_plan(archive: ParsedArchive, value: object) -> list[RefOutcome]:
    plan = [RefOutcome(wire_text(item)) for item in wire_items(value)]
    if len(plan) != len(_desired_refs(archive)) or any(
        item not in {RefOutcome.PENDING, RefOutcome.MISSING, RefOutcome.CONFLICT} for item in plan
    ):
        raise ValueError("invalid archived Git ref plan")
    return plan


@dataclass(frozen=True)
class GitReplay:
    binding: RepositoryBinding | None
    archive: ParsedArchive
    identity: RestoreIdentity
    plan: list[RefOutcome]

    def _outcomes(self, db: sqlite3.Connection) -> list[RefOutcome]:
        outcomes = self.plan.copy()
        for row in db.execute(
            "SELECT ordinal,outcome FROM managed_archive_ref_effects WHERE operation_id=?",
            (self.identity.operation,),
        ):
            offset: int = row["ordinal"]
            if not 0 <= offset < len(outcomes) or outcomes[offset] is not RefOutcome.PENDING:
                raise RelayError("restore_pending", "invalid Git restore progress")
            outcome = RefOutcome(row["outcome"])
            if outcome in {RefOutcome.PENDING, RefOutcome.MISSING}:
                raise RelayError("restore_pending", "invalid saved Git restore outcome")
            outcomes[offset] = outcome
        return outcomes

    def apply(self, db: sqlite3.Connection) -> None:
        if self.binding is None:
            raise RelayError("restore_pending", "Git restore requires its repository binding")
        db.execute("PRAGMA synchronous=FULL")
        for offset, (ref, outcome) in enumerate(
            zip(_desired_refs(self.archive), self._outcomes(db), strict=True)
        ):
            if outcome is RefOutcome.PENDING:
                observed = _apply_ref(self.binding, self.archive.project.slug, ref)
                # Persist the terminal result of each effect before trying the next ref.
                db.execute(
                    "INSERT INTO managed_archive_ref_effects VALUES (?,?,?)",
                    (self.identity.operation, offset, observed),
                )

    def result(self, db: sqlite3.Connection) -> RefResult:
        outcomes = self._outcomes(db)
        if RefOutcome.PENDING in outcomes:
            raise RelayError("restore_pending", "Git restore has unfinished reference effects")
        return ref_result(self.archive, outcomes)


def validate_local(
    archive: ParsedArchive, config: ManagedConfig, principals: Collection[str]
) -> RepositoryBinding:
    known = set(principals) | {worker.worker_id for worker in archive.workers}
    try:
        binding = bind_repository(config.resolve_repository(archive.project))
        for worker in archive.workers:
            spec = worker.spec
            if spec is None:
                continue
            if spec.grants.send_peers - known:
                raise RelayError("not_allowed", "archive peer grant names an unavailable principal")
            config.resolve_profile(spec, zone=archive.project.zone)
            resolve_resources(ResourceRequest(spec, config.guide_roots, config.skill_roots, True))
    except (ManagedConfigError, WorkspaceError, ResourceError, ValueError) as exc:
        raise RelayError("invalid_args", "archive has an invalid local mapping or grant") from exc
    return binding


def check_collisions(
    board: sqlite3.Connection, notes: sqlite3.Connection, archive: ParsedArchive
) -> None:
    project = archive.project.slug
    if board.execute("SELECT 1 FROM projects WHERE name=?", (project,)).fetchone():
        raise RelayError("conflict", "archive project already exists")
    if notes.execute("SELECT 1 FROM notes WHERE project=?", (project,)).fetchone():
        raise RelayError("conflict", "archive project already has local notes")
    for db, statement, identities in (
        (
            board,
            "SELECT 1 FROM managed_workers WHERE worker_id=?",
            (w.worker_id for w in archive.workers),
        ),
        (board, "SELECT 1 FROM tasks WHERE id=?", (t["id"] for t in archive.data["tickets"])),
        (
            board,
            "SELECT 1 FROM managed_attempts WHERE attempt_id=?",
            (s["attempt_id"] for s in archive.data["sessions"]),
        ),
        (notes, "SELECT 1 FROM notes WHERE id=?", (n["id"] for n in archive.data["notes"])),
    ):
        if any(db.execute(statement, (value,)).fetchone() for value in identities):
            raise RelayError("conflict", "archive record ID is already in use")


def migrate_archive(board: sqlite3.Connection, notes: sqlite3.Connection) -> None:
    for db in (board, notes):
        db.execute("""CREATE TABLE IF NOT EXISTS managed_archive_applied(
            operation_id TEXT PRIMARY KEY, input_hash TEXT NOT NULL)""")
    board.execute("""CREATE TABLE IF NOT EXISTS managed_archive_ref_effects(
        operation_id TEXT NOT NULL REFERENCES managed_archive_applied(operation_id),
        ordinal INTEGER NOT NULL, outcome TEXT NOT NULL, PRIMARY KEY(operation_id, ordinal))""")
    board.execute("""CREATE TABLE IF NOT EXISTS managed_archive_git(
        project TEXT PRIMARY KEY REFERENCES managed_projects(project), document TEXT NOT NULL)""")
    board.execute("""CREATE TABLE IF NOT EXISTS managed_archive_sessions(
        attempt_id TEXT PRIMARY KEY REFERENCES managed_attempts(attempt_id),
        native_session_id TEXT)""")
    board.execute("""CREATE TABLE IF NOT EXISTS managed_archive_artifacts(
        principal TEXT NOT NULL, operation_id TEXT NOT NULL, artifact_id TEXT NOT NULL UNIQUE,
        pending BLOB,
        PRIMARY KEY(principal, operation_id),
        FOREIGN KEY(principal, operation_id)
        REFERENCES managed_mutations(principal, operation_id))""")


@dataclass(frozen=True)
class RestoreIdentity:
    operation: str
    digest: str

    def applied(self, db: sqlite3.Connection) -> bool:
        row = db.execute(
            "SELECT input_hash FROM managed_archive_applied WHERE operation_id=?",
            (self.operation,),
        ).fetchone()
        if row is None:
            return False
        if row["input_hash"] != self.digest:
            raise RelayError("conflict", "restore operation ID was already applied")
        return True

    def record(self, db: sqlite3.Connection) -> None:
        db.execute(
            "INSERT INTO managed_archive_applied VALUES (?, ?)",
            (self.operation, self.digest),
        )


def _values(record: Row, fields: Mapping[str, Predicate]) -> tuple[object, ...]:
    return tuple(record[key] for key in fields)


def _insert_workers(
    db: sqlite3.Connection,
    project: str,
    workers: tuple[ArchiveWorker, ...],
) -> None:
    for worker in workers:
        spec = worker.spec
        db.execute(
            "INSERT INTO managed_workers(worker_id,project,slot_key,profile_id,launch_spec,limits)"
            " VALUES (?,?,?,?,?,?)",
            (
                worker.worker_id,
                project,
                worker.slot_key,
                None if spec is None else spec.profile_id,
                None if spec is None else json.dumps(_launch(spec)),
                None if spec is None else json.dumps(_limits(spec.grants)),
            ),
        )


def _insert_sessions(db: sqlite3.Connection, sessions: list[Row]) -> None:
    for row in sessions:
        worker = row["worker_id"]
        attempt = row["attempt_id"]
        db.execute(
            "INSERT INTO managed_attempts(attempt_id,worker_id,revision,is_current,process_state)"
            " VALUES (?,?,?,?,'lost')",
            (attempt, worker, row["revision"], row["is_current"]),
        )
        db.execute(
            "INSERT INTO managed_archive_sessions VALUES (?,?)", (attempt, row["native_session_id"])
        )


def restore_board(
    db: sqlite3.Connection,
    archive: ParsedArchive,
    restore: RestoreIdentity,
) -> None:
    db.execute("PRAGMA synchronous=FULL")
    with board_data.transaction(db):
        if restore.applied(db):
            return
        slug = archive.project.slug
        project = archive.data["project"]
        db.execute(
            "INSERT INTO projects(name,title,zone,archived,created_at) VALUES (?,?,?,?,?)",
            (
                slug,
                project["title"],
                archive.project.zone,
                project["archived"],
                project["created_at"],
            ),
        )
        db.execute(
            "INSERT INTO managed_projects(project,repo_alias,revision) VALUES (?,?,?)",
            (slug, archive.project.repo_alias, archive.revision),
        )
        db.execute(
            "INSERT INTO managed_archive_git VALUES (?,?)",
            (slug, json.dumps(archive.data["git"], separators=(",", ":"))),
        )
        _insert_workers(db, slug, archive.workers)
        for row in archive.data["tickets"]:
            clean = {**row, "state": "open"} if row["state"] == "in_progress" else row
            db.execute(
                "INSERT INTO tasks(project,id,n,title,body,acceptance,state,priority,creator,"
                " designated_worker,version,created_at,updated_at,archived,links)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (slug, *_values(clean, _TICKET_FIELDS), _stored_item_links(clean)),
            )
        db.executemany(
            "INSERT INTO task_deps(task,depends_on) VALUES (?,?)",
            (_values(row, _DEPENDENCY_FIELDS) for row in archive.data["dependencies"]),
        )
        db.executemany(
            "INSERT INTO task_events(task,actor,at,kind,note) VALUES (?,?,?,?,?)",
            (_values(row, _REPORT_FIELDS) for row in archive.data["reports"]),
        )
        _insert_sessions(db, archive.data["sessions"])
        restore.record(db)


def restore_notes(
    db: sqlite3.Connection,
    archive: ParsedArchive,
    restore: RestoreIdentity,
) -> None:
    db.execute("PRAGMA synchronous=FULL")
    with board_data.transaction(db):
        if restore.applied(db):
            return
        db.executemany(
            "INSERT INTO notes(project,id,author,kind,title,body,created_at,links)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                (archive.project.slug, *_values(row, _NOTE_FIELDS), _stored_item_links(row))
                for row in archive.data["notes"]
            ),
        )
        # Keep dangling references from binding to a new note after restore.
        highest_target = max(
            (link["id"] for link in _item_links(archive.data) if link["kind"] == "note"),
            default=0,
        )
        if highest_target:
            reserve_note_ids(db, highest_target)
        restore.record(db)
