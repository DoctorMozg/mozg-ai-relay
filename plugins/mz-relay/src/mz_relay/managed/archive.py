"""Durable project checkpoints, exports and resumable restore."""

from __future__ import annotations

import base64
import json
import logging
import os
import stat
import tempfile
from collections.abc import Callable, Collection
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TypedDict

from mz_relay.errors import RelayError
from mz_relay.ext.board_data import transaction
from mz_relay.ids import new_id, valid_id
from mz_relay.managed.archive_data import (
    ARCHIVE_LIMIT,
    GitReplay,
    ParsedArchive,
    RefOutcome,
    RefResult,
    RestoreIdentity,
    bind_repository,
    capture_board,
    capture_git,
    capture_notes,
    check_collisions,
    decode_archive,
    decode_upload,
    encode_archive,
    migrate_archive,
    parse_ref_plan,
    plan_git,
    restore_board,
    restore_notes,
    validate_local,
    worst_ref_result,
)
from mz_relay.managed.config import ManagedConfig
from mz_relay.managed.contracts import ControlAction
from mz_relay.managed.driver import wire_object, wire_text
from mz_relay.managed.records import ManagedRecords, _Mutation, project_record
from mz_relay.protocol import MAX_LINE_BYTES, Response, encode
from mz_relay.service import ManagedControlCall

log = logging.getLogger(__name__)
RESTORE_INTENT = Path("archives", "restore-pending.json")
_JOURNAL_LIMIT = 2 * ARCHIVE_LIMIT
_RESTORE_REPLY_LIMIT = MAX_LINE_BYTES - 8192
_NEXT = {"board": "notes", "notes": "refs", "refs": "publish"}


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _private_directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        log.debug("using existing archive storage directory")
    else:
        _sync_directory(path.parent)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RelayError("invalid_args", "archive storage must be a private directory")


def _read(path: Path, limit: int) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RelayError("invalid_args", "archive storage must be a private file")
        if info.st_size > limit:
            raise RelayError("invalid_args", "archive exceeds the size limit")
        content = file.read(limit + 1)
    if len(content) > limit:
        raise RelayError("invalid_args", "archive exceeds the size limit")
    return content


def _atomic_write(
    path: Path,
    raw: bytes,
    boundary: Callable[[str], None] | None = None,
) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".archive-", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            if boundary is not None:
                boundary("before")
            os.replace(temporary, path)
            _sync_directory(path.parent)
            if boundary is not None:
                boundary("after")
        finally:
            temporary.unlink(missing_ok=True)


def _read_document(path: Path) -> dict[str, object] | None:
    raw = _read(path, _JOURNAL_LIMIT)
    if raw is None:
        return None
    try:
        return wire_object(json.loads(raw))
    except (ValueError, RecursionError) as exc:
        raise RelayError("restore_pending", "invalid project restore journal or receipt") from exc


def _document_bytes(data: object) -> bytes:
    raw = json.dumps(data, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > _JOURNAL_LIMIT:
        raise RelayError("invalid_args", "restore journal or receipt exceeds the size limit")
    return raw


def _write_document(path: Path, data: object) -> None:
    _atomic_write(path, _document_bytes(data))


def _check_reply(result: dict[str, object]) -> dict[str, object]:
    if len(encode(Response(0, True, result=result))) > _RESTORE_REPLY_LIMIT:
        raise RelayError("invalid_args", "restore reply exceeds the size limit")
    return result


def _restore_result(archive: ParsedArchive, refs: RefResult) -> dict[str, object]:
    return _check_reply({"project_id": archive.project.slug, "revision": archive.revision, **refs})


@dataclass(frozen=True)
class ArchiveDeps:
    state_dir: Path
    records: ManagedRecords
    config: Callable[[], ManagedConfig]
    principals: Callable[[], Collection[str]]
    stage: Callable[[str, str], None]


class Journal(TypedDict):
    operation_id: str
    archive_sha256: str
    archive: str
    repository: dict[str, object]
    next_stage: str
    ref_plan: list[RefOutcome]


class ProjectArchive:
    def __init__(self, deps: ArchiveDeps) -> None:
        self.deps = deps
        self.board = deps.records
        self.notes = ManagedRecords(deps.state_dir / "ext" / "notes.db")
        self.root = deps.state_dir / "archives"
        self.exports = self.root / "exports"
        self.checkpoints = self.root / "checkpoints"
        self.restores = self.root / "restores"
        self.intent = deps.state_dir / RESTORE_INTENT
        self._epoch = 0
        for directory in (self.root, self.exports, self.checkpoints, self.restores):
            _private_directory(directory)
        with self.board.connect() as board, self.notes.connect() as notes:
            migrate_archive(board, notes)

    @property
    def pending(self) -> bool:
        return self.intent.exists()

    def read_epoch(self) -> int:
        epoch = self._epoch
        if epoch % 2 or self.pending:
            raise RelayError("restore_pending", "project restore requires recovery")
        return epoch

    def save(self, call: ManagedControlCall, operation: str) -> dict[str, object]:
        selection, scope = call.selection, call.scope
        action, project = selection.action, selection.project
        if action not in {ControlAction.SAVE, ControlAction.EXPORT}:
            raise RelayError("invalid_args", "invalid project archive action")
        mutation = _Mutation.from_input(scope, operation, (action, project))
        key = (scope.principal, operation)
        with self.board.connect() as board:
            board.execute("PRAGMA synchronous=FULL")
            with transaction(board):
                scope.require(selection)
                revision = mutation.replay(board)
                if revision is None:
                    if (
                        board.execute(
                            "SELECT 1 FROM managed_plan_tickets m JOIN tasks t ON t.id=m.ticket "
                            "WHERE t.project=? LIMIT 1",
                            (project,),
                        ).fetchone()
                        is not None
                    ):
                        raise RelayError(
                            "conflict", "this archive format cannot preserve plan handoff evidence"
                        )
                    data = capture_board(board, project)
                    self.deps.stage("snapshot_board", "after")
                    with self.notes.connect() as notes:
                        data["notes"] = capture_notes(notes, project)
                    spec = project_record(board, project)
                    assert spec is not None
                    data["git"] = capture_git(
                        self.deps.config().resolve_repository(spec.spec), board, project
                    )
                    pending = encode_archive(data)
                    identifier = new_id()
                    revision = spec.revision
                    mutation.record(board, selection, revision)
                    board.execute(
                        "INSERT INTO managed_archive_artifacts VALUES (?,?,?,?)",
                        (*key, identifier, pending),
                    )
                else:
                    row = board.execute(
                        "SELECT artifact_id,pending FROM managed_archive_artifacts"
                        " WHERE principal=? AND operation_id=?",
                        key,
                    ).fetchone()
                    if row is None:
                        raise RelayError("conflict", "operation ID already used")
                    identifier, pending = row["artifact_id"], row["pending"]
            scope.require(selection)
            is_export = action is ControlAction.EXPORT
            folder = self.exports if is_export else self.checkpoints
            path = folder / f"{identifier}.json"
            if pending is not None:
                _atomic_write(path, pending, lambda when: self.deps.stage("archive_replace", when))
                board.execute(
                    "UPDATE managed_archive_artifacts SET pending=NULL"
                    " WHERE principal=? AND operation_id=?",
                    key,
                )
                log.info("published managed %s for %s", action, project)
            elif _read(path, ARCHIVE_LIMIT) is None:
                raise RelayError("not_found", "saved project artifact is unavailable")
        key_name = "export_id" if is_export else "checkpoint_id"
        return {"project_id": project, "revision": revision, key_name: identifier}

    def download(self, identifier: str) -> dict[str, object]:
        if not valid_id(identifier):
            raise RelayError("invalid_args", "invalid export ID")
        raw = _read(self.exports / f"{identifier}.json", ARCHIVE_LIMIT)
        if raw is None:
            raise RelayError("not_found", "project export is unavailable")
        try:
            decode_archive(raw)
        except RelayError as exc:
            log.warning("stored project export %s failed archive validation", identifier)
            raise RelayError("invalid_request", "stored project export is invalid") from exc
        return {
            "export_id": identifier,
            "archive": base64.b64encode(raw).decode("ascii"),
            "archive_sha256": sha256(raw).hexdigest(),
        }

    def restore(self, content: str, operation: str) -> dict[str, object]:
        if not valid_id(operation):
            raise RelayError("invalid_args", "invalid restore operation ID")
        raw = decode_upload(content)
        identity = RestoreIdentity(operation, sha256(raw).hexdigest())
        archive = decode_archive(raw)
        if (previous := self._receipt(identity)) is not None:
            return previous
        if self.pending:
            raise RelayError("restore_pending", "a project restore requires recovery")
        binding = validate_local(archive, self.deps.config(), self.deps.principals())
        plan = plan_git(binding, archive)
        with self.board.connect() as board, self.notes.connect() as notes:
            check_collisions(board, notes, archive)
        journal: Journal = {
            "operation_id": operation,
            "archive_sha256": identity.digest,
            "archive": base64.b64encode(raw).decode("ascii"),
            "repository": binding.document(),
            "next_stage": "board",
            "ref_plan": plan,
        }
        # Check the longest cursor and result before any project store is modified.
        _document_bytes({**journal, "next_stage": "publish"})
        maximum = _restore_result(archive, worst_ref_result(archive))
        _document_bytes({"archive_sha256": identity.digest, "result": maximum})
        self._epoch += 1
        try:
            self.deps.stage("journal", "before")
            _write_document(self.intent, journal)
            self.deps.stage("journal", "after")
            return self._finish(journal, GitReplay(binding, archive, identity, plan))
        finally:
            self._epoch += 1

    def recover(self) -> None:
        document = _read_document(self.intent)
        if document is None:
            return
        try:
            operation = wire_text(document["operation_id"])
            digest = wire_text(document["archive_sha256"])
            content = wire_text(document["archive"])
            repository = wire_object(document["repository"])
            stage = wire_text(document["next_stage"])
            raw = decode_upload(content)
            if (
                not valid_id(operation)
                or sha256(raw).hexdigest() != digest
                or stage not in {*_NEXT, "publish"}
            ):
                raise ValueError("invalid restore journal identity")
        except (KeyError, ValueError) as exc:
            raise RelayError("restore_pending", "invalid project restore journal") from exc
        identity = RestoreIdentity(operation, digest)
        if self._receipt(identity) is not None:
            if stage != "publish":
                raise RelayError("restore_pending", "restore receipt does not match its cursor")
            self._retire_intent()
            return
        archive = decode_archive(raw)
        try:
            plan = parse_ref_plan(archive, document["ref_plan"])
            # Publication uses the durable per-ref results and has no Git effects left.
            binding = (
                None
                if stage == "publish"
                else bind_repository(self.deps.config().resolve_repository(archive.project))
            )
        except (KeyError, ValueError, RelayError, OSError) as exc:
            raise RelayError(
                "restore_pending", "cannot verify the pending restore binding"
            ) from exc
        if binding is not None and binding.document() != repository:
            raise RelayError(
                "restore_pending", "restore repository mapping changed during recovery"
            )
        journal: Journal = {
            "operation_id": operation,
            "archive_sha256": digest,
            "archive": content,
            "repository": repository,
            "next_stage": stage,
            "ref_plan": plan,
        }
        log.info("recovering project restore for %s from %s", archive.project.slug, stage)
        self._finish(journal, GitReplay(binding, archive, identity, plan))

    def _receipt(self, identity: RestoreIdentity) -> dict[str, object] | None:
        previous = _read_document(self.restores / f"{identity.operation}.json")
        if previous is None:
            return None
        if previous.get("archive_sha256") != identity.digest:
            raise RelayError("conflict", "restore operation ID already used with different input")
        try:
            return _check_reply(wire_object(previous.get("result")))
        except ValueError as exc:
            raise RelayError("restore_pending", "invalid saved restore result") from exc

    def _finish(self, journal: Journal, replay: GitReplay) -> dict[str, object]:
        archive, identity = replay.archive, replay.identity
        while (stage := journal["next_stage"]) != "publish":
            self.deps.stage(stage, "before")
            if stage == "board":
                with self.board.connect() as board:
                    restore_board(board, archive, identity)
            elif stage == "notes":
                with self.notes.connect() as notes:
                    restore_notes(notes, archive, identity)
            else:
                with self.board.connect() as board:
                    replay.apply(board)
            self.deps.stage(stage, "effect")
            journal["next_stage"] = _NEXT[stage]
            _write_document(self.intent, journal)
            self.deps.stage(stage, "after")
        self.deps.stage("publish", "before")
        with self.board.connect() as board:
            receipt = _restore_result(archive, replay.result(board))
        _write_document(
            self.restores / f"{identity.operation}.json",
            {"archive_sha256": identity.digest, "result": receipt},
        )
        self.deps.stage("publish", "effect")
        self._retire_intent()
        self.deps.stage("publish", "after")
        log.info("published restored managed project %s", archive.project.slug)
        return receipt

    def _retire_intent(self) -> None:
        self.intent.unlink()
        _sync_directory(self.root)
