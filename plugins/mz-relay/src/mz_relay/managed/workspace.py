"""Prepare and inspect Git checkouts without replacing local work."""

from __future__ import annotations

import logging
import os
import re
import selectors
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from mz_relay.errors import RelayError
from mz_relay.managed.contracts import AttemptRef, WorkspaceMode, WorkspaceSpec

log = logging.getLogger(__name__)
_CHANGE_LIMIT = 200
_STATUS_BYTES = 2 * 1024 * 1024
_GIT_TIMEOUT = 20
_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


class WorkspaceError(RelayError):
    def __init__(self, message: str, path: Path | None = None) -> None:
        super().__init__(
            "managed_workspace_invalid", message, {"path": str(path)} if path else None
        )


@dataclass(frozen=True)
class WorkspaceRequest:
    """A resolved repository alias and, for dedicated attempts, an operator worktree root."""

    repository: Path
    spec: WorkspaceSpec
    attempt: AttemptRef | None = None
    worktree_root: Path | None = None


@dataclass(frozen=True)
class PreparedWorkspace:
    path: Path
    common_dir: Path
    base_commit: str
    working_ref: str | None


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str
    previous_path: str | None = None


@dataclass(frozen=True)
class WorkspaceView:
    workspace: PreparedWorkspace
    head_commit: str
    working_ref: str | None
    changed_files: tuple[ChangedFile, ...]
    changes_truncated: bool


def _git(
    path: Path,
    *args: str,
    stdout_limit: int | None = None,
    pass_fds: tuple[int, ...] = (),
) -> subprocess.CompletedProcess[bytes]:
    # Inherited Git overrides can silently redirect commands to another index or repository.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    command = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-C",
        str(path),
        *args,
    ]
    try:
        if stdout_limit is not None:
            with subprocess.Popen(
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            ) as process:
                try:
                    return _read_git_prefix(process, stdout_limit)
                finally:
                    if process.poll() is None:
                        process.kill()
        return subprocess.run(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            pass_fds=pass_fds,
            check=False,
            timeout=_GIT_TIMEOUT,
        )
    except (TimeoutError, subprocess.TimeoutExpired):
        log.warning("Git timed out for managed workspace")
        raise WorkspaceError("Git timed out for the workspace") from None
    except OSError:
        log.warning("could not run Git for managed workspace")
        raise WorkspaceError("could not run Git for the workspace") from None


def _read_git_prefix(
    process: subprocess.Popen[bytes], limit: int
) -> subprocess.CompletedProcess[bytes]:
    assert process.stdout is not None
    deadline = time.monotonic() + _GIT_TIMEOUT
    output = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while len(output) <= limit:
            remaining = max(0.0, deadline - time.monotonic())
            if not selector.select(remaining):
                raise TimeoutError
            chunk = os.read(process.stdout.fileno(), min(65536, limit + 1 - len(output)))
            if not chunk:
                code = process.wait(timeout=max(0.0, deadline - time.monotonic()))
                return subprocess.CompletedProcess(process.args, code, bytes(output), b"")
            output.extend(chunk)
    # The extra byte tells the caller the listing was incomplete.
    return subprocess.CompletedProcess(process.args, 0, bytes(output), b"")


def _output(result: subprocess.CompletedProcess[bytes], message: str) -> str:
    if result.returncode:
        log.debug("managed Git command failed with status %s", result.returncode)
        raise WorkspaceError(message)
    return os.fsdecode(result.stdout.removesuffix(b"\n"))


def _canonical_dir(path: Path, message: str) -> Path:
    try:
        if path.resolve(strict=True) == path and path.is_dir():
            return path
    except (OSError, RuntimeError):
        log.debug("managed workspace directory could not be resolved")
    raise WorkspaceError(message)


def _common_dir(path: Path) -> Path:
    message = "repository path must be a canonical Git root"
    _canonical_dir(path, message)
    actual = _output(_git(path, "rev-parse", "--show-toplevel"), message)
    if Path(actual) != path:
        raise WorkspaceError(message)
    common = _output(
        _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir"),
        "could not read Git common directory",
    )
    try:
        return Path(common).resolve(strict=True)
    except (OSError, RuntimeError):
        raise WorkspaceError("could not resolve Git common directory") from None


def resolve_commit(repo: Path, ref: str) -> str:
    message = "workspace base ref must name an unambiguous commit"
    if not _OBJECT_ID.fullmatch(ref) and (
        ref.startswith("-") or _git(repo, "check-ref-format", "--allow-onelevel", ref).returncode
    ):
        raise WorkspaceError(message)
    result = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    commit = _output(result, message)
    if result.stderr or not _OBJECT_ID.fullmatch(commit):
        raise WorkspaceError(message)
    return commit


def _working_ref(path: Path) -> str | None:
    result = _git(path, "symbolic-ref", "--quiet", "HEAD")
    return None if result.returncode == 1 else _output(result, "could not read workspace HEAD ref")


def _read_ref(repo: Path, ref: str) -> str | None:
    result = _git(repo, "show-ref", "--verify", "--hash", ref)
    if result.returncode == 128 and result.stderr.endswith(b" - not a valid ref\n"):
        return None
    return _output(result, "could not read workspace reservation")


def _registered(repo: Path, path: Path, ref: str) -> bool:
    listing = _output(
        _git(repo, "worktree", "list", "--porcelain", "-z"), "could not list Git worktrees"
    )
    for entry in listing.split("\0\0"):
        fields = entry.split("\0")
        if fields[0] == f"worktree {path}" and f"branch {ref}" in fields:
            return True
    return False


def _matches_worktree(repo: Path, workspace: PreparedWorkspace, ref: str) -> bool:
    path = workspace.path
    try:
        return (
            _registered(repo, path, ref)
            and _common_dir(path) == workspace.common_dir
            and _working_ref(path) == ref
        )
    except WorkspaceError:
        log.debug("registered managed worktree failed checkout verification")
        return False


def _discard_empty_checkout(root_fd: int, name: str, checkout_fd: int) -> None:
    try:
        reserved = os.fstat(checkout_fd)
        current = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if os.path.samestat(reserved, current):
            os.rmdir(name, dir_fd=root_fd)
    except OSError:
        log.debug("failed managed checkout left no safely removable directory")


def prepare_workspace(request: WorkspaceRequest) -> PreparedWorkspace:
    """Snapshot the current checkout or prepare an attempt-specific worktree."""
    repo = request.repository
    common = _common_dir(repo)
    base = resolve_commit(repo, request.spec.base_ref or "HEAD")
    if request.spec.mode is WorkspaceMode.CURRENT:
        return PreparedWorkspace(repo, common, base, _working_ref(repo))

    attempt = request.attempt
    if attempt is None or request.worktree_root is None:
        raise WorkspaceError("dedicated workspace requires an attempt and a local worktree root")
    root = _canonical_dir(request.worktree_root, "worktree root must be a canonical directory")
    path = root / f"{attempt.worker_id}.{attempt.attempt_id}"
    if path.is_relative_to(repo) or path.is_relative_to(common):
        raise WorkspaceError("dedicated worktree must be outside the source checkout and Git store")
    suffix = f"{attempt.worker_id}/{attempt.attempt_id}"
    branch = f"mz-relay/{suffix}"
    ref = f"refs/heads/{branch}"
    receipt = f"refs/mz-relay/workspace-bases/{suffix}"
    completion = f"refs/mz-relay/workspace-ready/{suffix}"
    workspace = PreparedWorkspace(path, common, base, ref)
    recorded = _read_ref(repo, receipt)
    if recorded is not None and recorded != base:
        raise WorkspaceError("reserved worktree base differs; local work retained", path)
    completed = _read_ref(repo, completion)
    if (
        recorded == base
        and completed == base
        and _matches_worktree(repo, workspace, ref)
        and _git(path, "merge-base", "--is-ancestor", base, "HEAD").returncode == 0
    ):
        log.debug("reusing managed worktree reservation")
        return workspace
    branch_tip = _read_ref(repo, ref)
    branch_conflicts = branch_tip is not None and (recorded is None or branch_tip != base)
    if completed is not None or path.exists() or path.is_symlink() or branch_conflicts:
        raise WorkspaceError("reserved path or branch conflicts; local work retained", path)

    # Record intent first so an interruption before creation can be retried.
    if recorded is None:
        reservation = _git(repo, "update-ref", "--no-deref", receipt, base, "0" * len(base))
        if reservation.returncode:
            log.warning("could not record managed worktree base")
            raise WorkspaceError("could not record worktree base; local work retained", path)
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise WorkspaceError("could not open reserved worktree root", path) from None
    try:
        # Pin the directory while Git creates the checkout so a renamed root cannot redirect it.
        pinned_root = Path(f"/proc/self/fd/{root_fd}")
        _canonical_dir(root, "worktree root changed during preparation")
        if not pinned_root.samefile(root):
            raise WorkspaceError("worktree root changed during preparation", path)
        # A checkout may use an empty directory. Only reserve a name we created ourselves.
        os.mkdir(path.name, mode=0o700, dir_fd=root_fd)
        reserved = os.stat(path.name, dir_fd=root_fd, follow_symlinks=False)
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        checkout_fd = os.open(path.name, directory_flags, dir_fd=root_fd)
        try:
            if not os.path.samestat(reserved, os.fstat(checkout_fd)):
                raise WorkspaceError("reserved checkout changed; local work retained", path)
            destination = f"/proc/self/fd/{checkout_fd}"
            # A failed Git checkout can leave the attempt branch at the reserved base.
            add: tuple[str, ...]
            if branch_tip is not None:
                add = ("--", destination, branch)
            else:
                add = ("-b", branch, "--", destination, base)
            try:
                result = _git(repo, "worktree", "add", *add, pass_fds=(checkout_fd,))
            except WorkspaceError:
                _discard_empty_checkout(root_fd, path.name, checkout_fd)
                raise
            if result.returncode:
                _discard_empty_checkout(root_fd, path.name, checkout_fd)
        finally:
            os.close(checkout_fd)
    except OSError:
        raise WorkspaceError("could not verify reserved worktree root", path) from None
    finally:
        os.close(root_fd)
    if result.returncode:
        log.warning("Git declined managed worktree creation")
        raise WorkspaceError("could not create reserved Git worktree; local work retained", path)
    if not _matches_worktree(repo, workspace, ref) or resolve_commit(path, "HEAD") != base:
        raise WorkspaceError("could not verify created worktree; local work retained", path)
    # A registered path and HEAD may appear before Git has checked out the files.
    ready = _git(repo, "update-ref", "--no-deref", completion, base, "0" * len(base))
    if ready.returncode:
        log.warning("could not record managed checkout completion")
        raise WorkspaceError("could not record checkout completion; local work retained", path)
    log.info("created managed worktree reservation")
    return workspace


def verify_prepared_workspace(request: WorkspaceRequest, workspace: PreparedWorkspace) -> None:
    """Verify the prepared checkout against its source without changing any Git state."""
    repo = request.repository
    if (
        _common_dir(repo) != workspace.common_dir
        or resolve_commit(repo, request.spec.base_ref or "HEAD") != workspace.base_commit
    ):
        raise WorkspaceError("prepared repository binding changed", workspace.path)
    if request.spec.mode is WorkspaceMode.CURRENT:
        if workspace.path != repo or _working_ref(repo) != workspace.working_ref:
            raise WorkspaceError("prepared checkout changed", workspace.path)
        return
    attempt, root = request.attempt, request.worktree_root
    if attempt is None or root is None:
        raise WorkspaceError("prepared worktree has no attempt or configured root", workspace.path)
    ref = f"refs/heads/mz-relay/{attempt.worker_id}/{attempt.attempt_id}"
    if (
        workspace.path != root / f"{attempt.worker_id}.{attempt.attempt_id}"
        or workspace.working_ref != ref
        or not _matches_worktree(repo, workspace, ref)
        or resolve_commit(workspace.path, "HEAD") != workspace.base_commit
    ):
        raise WorkspaceError("prepared worktree changed", workspace.path)


def inspect_workspace(workspace: PreparedWorkspace) -> WorkspaceView:
    """Read live state and return a bounded list of Git status entries."""
    path = workspace.path
    if _common_dir(path) != workspace.common_dir:
        raise WorkspaceError("workspace Git common directory changed", path)
    head = resolve_commit(path, "HEAD")
    ref = _working_ref(path)
    result = _git(
        path,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=all",
        "--renames",
        stdout_limit=_STATUS_BYTES,
    )
    status = _output(result, "could not read workspace status")
    truncated = len(result.stdout) > _STATUS_BYTES
    if truncated:
        status = os.fsdecode(result.stdout[:_STATUS_BYTES]).rpartition("\0")[0]
    entries = iter(status.split("\0", 2 * _CHANGE_LIMIT + 1))
    files: list[ChangedFile] = []
    for entry in entries:
        if not entry:
            break
        if len(files) == _CHANGE_LIMIT:
            return WorkspaceView(workspace, head, ref, tuple(files), changes_truncated=True)
        code = entry[:2]
        previous = None
        if "R" in code or "C" in code:
            previous = next(entries, None)
            if not previous and truncated:
                break
        files.append(ChangedFile(entry[3:], code, previous))
    return WorkspaceView(workspace, head, ref, tuple(files), changes_truncated=truncated)
