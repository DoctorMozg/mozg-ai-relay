from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from mz_relay.managed import workspace as workspace_module
from mz_relay.managed.contracts import (
    AttemptRef,
    SkillMode,
    SkillRef,
    WorkerSpec,
    WorkspaceMode,
    WorkspaceSpec,
)
from mz_relay.managed.resources import ResourceError, ResourceRequest, resolve_resources
from mz_relay.managed.workspace import (
    WorkspaceError,
    WorkspaceRequest,
    inspect_workspace,
    prepare_workspace,
)
from mz_relay.roster import Harness


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", os.fspath(repo), *args], text=True, env={**os.environ, "LC_ALL": "C"}
    ).rstrip("\n")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-b", "main")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "user.name", "Test")
    git(path, "config", "commit.gpgsign", "false")
    (path / "tracked").write_text("base", encoding="utf-8")
    git(path, "add", "tracked")
    git(path, "commit", "-m", "base")
    return path


def worktree_request(repo: Path, base_ref: str = "main") -> WorkspaceRequest:
    return WorkspaceRequest(
        repo,
        WorkspaceSpec(WorkspaceMode.WORKTREE, base_ref),
        AttemptRef("worker", "attempt-01"),
        repo.parent,
    )


def test_current_workspace_keeps_index_head_and_local_files(repo: Path) -> None:
    (repo / "tracked").write_text("staged", encoding="utf-8")
    git(repo, "add", "tracked")
    (repo / "tracked").write_text("unstaged", encoding="utf-8")
    (repo / "local\nfile").write_text("local", encoding="utf-8")
    before = git(repo, "status", "--porcelain=v1", "-z")
    head = git(repo, "rev-parse", "HEAD")
    workspace = prepare_workspace(WorkspaceRequest(repo, WorkspaceSpec()))
    view = inspect_workspace(workspace)

    assert workspace.path == repo
    assert workspace.base_commit == view.head_commit == head
    assert workspace.common_dir == repo / ".git"
    assert view.working_ref == "refs/heads/main"
    assert [(file.path, file.status) for file in view.changed_files] == [
        ("tracked", "MM"),
        ("local\nfile", "??"),
    ]
    assert git(repo, "status", "--porcelain=v1", "-z") == before
    assert git(repo, "show", ":tracked") == "staged"


def test_dedicated_workspace_reuses_matching_attempt_after_worker_commit(repo: Path) -> None:
    (repo / "tracked").write_text("operator changes", encoding="utf-8")
    request = worktree_request(repo)
    workspace = prepare_workspace(request)
    assert workspace.path != repo
    assert workspace.common_dir == repo / ".git"
    assert workspace.base_commit == git(repo, "rev-parse", "HEAD")
    assert workspace.working_ref == git(workspace.path, "symbolic-ref", "HEAD")
    assert workspace.working_ref != git(repo, "symbolic-ref", "HEAD")
    assert (workspace.path / "tracked").read_text(encoding="utf-8") == "base"

    git(workspace.path, "commit", "--allow-empty", "-m", "worker commit")
    (workspace.path / "local").write_text("worker changes", encoding="utf-8")
    assert prepare_workspace(request) == workspace
    assert inspect_workspace(workspace).head_commit != workspace.base_commit
    assert (workspace.path / "local").read_text(encoding="utf-8") == "worker changes"
    assert (repo / "tracked").read_text(encoding="utf-8") == "operator changes"


@pytest.mark.parametrize("branch_created", [False, True])
def test_dedicated_workspace_resumes_recorded_intent(repo: Path, branch_created: bool) -> None:
    request = worktree_request(repo)
    base = git(repo, "rev-parse", "HEAD")
    receipt = "refs/mz-relay/workspace-bases/worker/attempt-01"
    git(repo, "update-ref", receipt, base)
    if branch_created:
        git(repo, "update-ref", "refs/heads/mz-relay/worker/attempt-01", base)
    workspace = prepare_workspace(request)
    assert workspace.base_commit == base
    assert prepare_workspace(request) == workspace


def test_attempt_is_not_reused_until_checkout_finishes(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = worktree_request(repo)
    original = workspace_module._git

    def try_duplicate(
        path: Path,
        *args: str,
        stdout_limit: int | None = None,
        pass_fds: tuple[int, ...] = (),
    ) -> subprocess.CompletedProcess[bytes]:
        result = original(path, *args, stdout_limit=stdout_limit, pass_fds=pass_fds)
        if args[:2] == ("worktree", "add") and result.returncode == 0:
            with pytest.raises(WorkspaceError, match="reserved path or branch conflicts"):
                prepare_workspace(request)
        return result

    monkeypatch.setattr(workspace_module, "_git", try_duplicate)
    completed = prepare_workspace(request)
    assert prepare_workspace(request) == completed


def test_failed_git_checkout_can_retry_same_attempt(repo: Path) -> None:
    git(repo, "config", "filter.example.required", "true")
    git(repo, "config", "filter.example.clean", "cat")
    git(repo, "config", "filter.example.smudge", "false")
    (repo / ".gitattributes").write_text("tracked filter=example\n")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "-m", "configure filter")
    request = worktree_request(repo)

    with pytest.raises(WorkspaceError, match="could not create"):
        prepare_workspace(request)
    git(repo, "config", "filter.example.smudge", "cat")

    workspace = prepare_workspace(request)
    assert (workspace.path / "tracked").read_text() == "base"
    assert prepare_workspace(request) == workspace


def test_invalid_refs_and_non_roots_leave_git_unchanged(repo: Path) -> None:
    nested = repo / "nested"
    nested.mkdir()
    before = git(repo, "show-ref")
    for invalid in ("HEAD^{commit}", "main@{0}", "does-not-exist"):
        with pytest.raises(WorkspaceError, match="base ref"):
            prepare_workspace(worktree_request(repo, invalid))
    with pytest.raises(WorkspaceError, match="Git root"):
        prepare_workspace(WorkspaceRequest(nested, WorkspaceSpec()))
    assert git(repo, "show-ref") == before


def test_conflicting_path_or_base_preserves_files(repo: Path) -> None:
    request = worktree_request(repo)
    workspace = prepare_workspace(request)
    (workspace.path / "local").write_text("keep", encoding="utf-8")
    git(repo, "commit", "--allow-empty", "-m", "new base")
    with pytest.raises(WorkspaceError, match="base"):
        prepare_workspace(request)
    assert (workspace.path / "local").read_text(encoding="utf-8") == "keep"
    assert inspect_workspace(workspace).changed_files[0].path == "local"

    other_root = repo.parent / "other"
    other_root.mkdir()
    other = WorkspaceRequest(repo, request.spec, request.attempt, other_root)
    with pytest.raises(WorkspaceError, match="reserved"):
        prepare_workspace(other)
    assert git(repo, "symbolic-ref", "HEAD") == "refs/heads/main"


def test_unreserved_matching_git_worktree_is_not_adopted(repo: Path) -> None:
    request = worktree_request(repo)
    path = repo.parent / "worker.attempt-01"
    branch = "mz-relay/worker/attempt-01"
    git(repo, "worktree", "add", "-b", branch, str(path), "main")
    local = path / "local"
    local.write_text("keep", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="reserved"):
        prepare_workspace(request)
    assert local.read_text(encoding="utf-8") == "keep"
    assert git(path, "symbolic-ref", "HEAD") == f"refs/heads/{branch}"


def test_occupied_target_and_nested_root_leave_checkout_unchanged(repo: Path) -> None:
    request = worktree_request(repo)
    target = repo.parent / "worker.attempt-01"
    target.mkdir()
    (target / "local").write_text("keep", encoding="utf-8")
    before = git(repo, "show-ref")
    with pytest.raises(WorkspaceError, match="reserved"):
        prepare_workspace(request)
    with pytest.raises(WorkspaceError, match="outside"):
        prepare_workspace(WorkspaceRequest(repo, request.spec, request.attempt, repo))
    assert (target / "local").read_text(encoding="utf-8") == "keep"
    assert git(repo, "show-ref") == before


def test_checkout_rejects_an_empty_target_created_during_reservation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = os.mkdir
    request = worktree_request(repo)
    target = repo.parent / "worker.attempt-01"

    def competing_mkdir(path: str, mode: int, *, dir_fd: int) -> None:
        original(target)
        original(path, mode=mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", competing_mkdir)
    with pytest.raises(WorkspaceError):
        prepare_workspace(request)
    assert target.is_dir()
    assert list(target.iterdir()) == []


def test_checkout_rejects_replaced_destination(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = os.open
    request = worktree_request(repo)
    target = repo.parent / "worker.attempt-01"

    def replace_target(path: str | Path, flags: int, *, dir_fd: int | None = None) -> int:
        if path == target.name and dir_fd is not None:
            target.rename(repo.parent / "reserved")
            target.mkdir()
        return original(path, flags, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", replace_target)
    with pytest.raises(WorkspaceError, match="reserved checkout changed"):
        prepare_workspace(request)
    assert list(target.iterdir()) == []


def test_checkout_does_not_write_into_replaced_worktree_root(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = repo.parent / "worktrees"
    moved = repo.parent / "moved"
    root.mkdir()
    original = workspace_module._git

    def move_root(
        path: Path,
        *args: str,
        stdout_limit: int | None = None,
        pass_fds: tuple[int, ...] = (),
    ) -> subprocess.CompletedProcess[bytes]:
        if args[:2] == ("worktree", "add"):
            root.rename(moved)
            root.mkdir()
            (root / "keep").write_text("operator file")
        return original(path, *args, stdout_limit=stdout_limit, pass_fds=pass_fds)

    monkeypatch.setattr(workspace_module, "_git", move_root)
    request = WorkspaceRequest(
        repo, WorkspaceSpec(WorkspaceMode.WORKTREE), AttemptRef("worker", "attempt-01"), root
    )
    with pytest.raises(WorkspaceError, match="local work retained"):
        prepare_workspace(request)
    assert list(root.iterdir()) == [root / "keep"]
    assert (root / "keep").read_text() == "operator file"


def test_inspection_bounds_changes_and_parses_staged_renames(repo: Path) -> None:
    workspace = prepare_workspace(WorkspaceRequest(repo, WorkspaceSpec()))
    git(repo, "mv", "tracked", "renamed")
    for index in range(250):
        (repo / f"new-{index:03d}").touch()
    view = inspect_workspace(workspace)
    assert view.changes_truncated
    assert len(view.changed_files) == 200
    renamed = view.changed_files[0]
    assert (renamed.path, renamed.status, renamed.previous_path) == ("renamed", "R ", "tracked")


def test_inspection_truncates_partial_status_entry(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = prepare_workspace(WorkspaceRequest(repo, WorkspaceSpec()))
    (repo / "first").touch()
    (repo / ("second-" + "a" * 100)).touch()
    monkeypatch.setattr(workspace_module, "_STATUS_BYTES", 20)
    view = inspect_workspace(workspace)

    assert view.changes_truncated
    assert [file.path for file in view.changed_files] == ["first"]


def worker(*skills: SkillRef, guides: tuple[str, ...] = ()) -> WorkerSpec:
    return WorkerSpec("worker", Harness.CODEX, "local", "builder", guides=guides, skills=skills)


def test_resources_preserve_content_and_distinguish_modes(tmp_path: Path) -> None:
    guides = tmp_path / "guides"
    guides.mkdir()
    guide = guides / "guide.md"
    guide.write_bytes(b"Guide\r\n")
    skills = tmp_path / "skills"
    skill = skills / "plugin" / "build" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("Build instructions\n", encoding="utf-8")
    request = ResourceRequest(
        worker(
            SkillRef("plugin:build"),
            SkillRef("plugin/build/SKILL.md", required=False, mode=SkillMode.REQUEST),
            SkillRef("optional", required=False),
            guides=("guide.md",),
        ),
        (guides,),
        (skills,),
        supports_native_preload=True,
    )
    resources = resolve_resources(request)

    assert (resources.guides[0].path, resources.guides[0].content) == (guide, "Guide\r\n")
    assert [(item.mode, item.path, item.content) for item in resources.skills] == [
        (SkillMode.PRELOAD, skill, "Build instructions\n"),
        (SkillMode.REQUEST, skill, "Build instructions\n"),
    ]
    assert len(resources.warnings) == 1
    assert resources.warnings[0].reference == "optional"
    assert [item.required for item in resources.skills] == [True, False]


def test_resources_reject_traversal_absolute_paths_and_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "trusted"
    root.mkdir()
    secret = tmp_path / "secret.md"
    secret.write_text("secret", encoding="utf-8")
    (root / "escape.md").symlink_to(secret)
    (root / "external").symlink_to(tmp_path, target_is_directory=True)
    for unsafe in (str(secret), "../secret.md", "escape.md", "external/secret.md"):
        with pytest.raises(ResourceError) as error:
            resolve_resources(ResourceRequest(worker(guides=(unsafe,)), (root,), (root,)))
        assert str(secret) not in str(error.value)
        with pytest.raises(ResourceError):
            resolve_resources(ResourceRequest(worker(SkillRef(unsafe)), (root,), (root,), True))


def test_required_and_optional_preload_failures(tmp_path: Path) -> None:
    skill = tmp_path / "build" / "SKILL.md"
    skill.parent.mkdir()
    skill.write_text("build", encoding="utf-8")
    with pytest.raises(ResourceError, match="does not support native preload"):
        resolve_resources(ResourceRequest(worker(SkillRef("build")), (), (tmp_path,)))
    with pytest.raises(ResourceError, match="missing"):
        resolve_resources(ResourceRequest(worker(SkillRef("missing")), (), (tmp_path,), True))
    resources = resolve_resources(
        ResourceRequest(
            worker(SkillRef("build", required=False), SkillRef("build", mode=SkillMode.REQUEST)),
            (),
            (tmp_path,),
        )
    )
    assert [item.mode for item in resources.skills] == [SkillMode.REQUEST]
    assert [warning.reference for warning in resources.warnings] == ["build"]
