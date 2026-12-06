from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest
from mz_relay.managed.config import ControlSelection, ManagedConfigError, load_managed_config
from mz_relay.managed.contracts import (
    AttemptRef,
    ControlAction,
    GrantSet,
    ProjectSpec,
    WorkerSpec,
    WorkspaceMode,
    WorkspaceSpec,
)
from mz_relay.paths import Paths
from mz_relay.roster import Harness, parse_roster
from mz_relay.store import Registration

ORCHESTRATOR_PROOF = "fixture-orchestrator-proof"
OPERATOR_PROOF = "fixture-operator-proof"


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    return Paths(tmp_path / "state", tmp_path / "run", tmp_path, tmp_path)


@pytest.fixture
def config_file(paths: Paths) -> Path:
    root = paths.config_dir
    executable = root / "runner"
    executable.touch(mode=0o700)
    (root / "repo-link").symlink_to(root, target_is_directory=True)
    for name, proof in (("planner.key", ORCHESTRATOR_PROOF), ("operator.key", OPERATOR_PROOF)):
        file = root / name
        file.write_text(proof + "\n")
        file.chmod(0o600)
    file = root / "managed.toml"
    file.write_text(f"""
operator_capability = "operator.key"
executable_roots = ["{root}"]
guide_roots = ["{root}"]
skill_roots = ["{root}"]

[repositories]
main = "{root / "repo-link"}"

[profiles.primary]
harness = "codex"
executable = "{executable}"
account = "personal"
model = "model-a"
label = "personal"
zone = "personal"
environment = ["PATH"]
tools = "read_only"
scope = "workspace"

[profiles.secondary]
harness = "codex"
executable = "{executable}"
account = "work"
model = "model-b"
label = "corporate"
zone = "company-b"
local = true
tools = "full"
scope = "workspace"

[orchestrators.planner]
capability = "planner.key"
projects = ["project", "demo-*"]
profiles = ["primary"]
repositories = ["main"]
actions = ["create", "team_save", "start", "status", "dispatch"]
""")
    file.chmod(0o600)
    return file


def test_missing_config_disables_managed_mode(paths: Paths) -> None:
    assert load_managed_config(paths) is None


def test_resolve_profile_requires_the_project_zone(paths: Paths, config_file: Path) -> None:
    config = load_managed_config(paths)
    assert config is not None
    worker = WorkerSpec("review", Harness.CODEX, "primary", "Reviewer")
    assert config.resolve_profile(worker, zone="personal").zone == "personal"
    with pytest.raises(ManagedConfigError, match="zone"):
        config.resolve_profile(worker, zone="company-b")


@pytest.mark.parametrize("kind", ["public", "symlink", "fifo", "directory", "foreign-owner"])
@pytest.mark.parametrize("target", ["managed.toml", "planner.key"])
def test_unsafe_owner_files(
    paths: Paths, config_file: Path, target: str, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = config_file.with_name(target)
    match = "owner-only"
    if kind == "public":
        file.chmod(0o640)
    elif kind == "foreign-owner":
        original_fstat = os.fstat
        target_inode = file.stat().st_ino

        def foreign_fstat(fd: int) -> os.stat_result:
            info = original_fstat(fd)
            if info.st_ino == target_inode:
                return os.stat_result((*info[:4], info.st_uid + 1, *info[5:]))
            return info

        monkeypatch.setattr(os, "fstat", foreign_fstat)
    else:
        renamed = file.rename(file.with_suffix(".old"))
        if kind == "symlink":
            file.symlink_to(renamed)
            match = "cannot read"
        elif kind == "fifo":
            os.mkfifo(file, mode=0o600)
        else:
            file.mkdir()
    with pytest.raises(ManagedConfigError, match=match):
        load_managed_config(paths)


@pytest.mark.parametrize(
    ("original", "replacement", "error"),
    [
        ('model = "model-a"', 'model = "redacted-value', "TOML"),
        ('model = "model-a"', "model = " + "9" * 5000, "TOML"),
        ('model = "model-a"', "model = " + "[" * 1500 + "0" + "]" * 1500, "TOML"),
        ('model = "model-a"', "model = 3", "model"),
        ('zone = "personal"', "", "zone"),
        ('zone = "personal"', 'zone = "Company A"', "zone"),
        ("local = true", 'local = "true"', "local"),
        ('tools = "read_only"', 'tools = "unrestricted"', "tools"),
        ('environment = ["PATH"]', 'environment = ["SECRET=value"]', "environment"),
        (
            'environment = ["PATH"]',
            'environment = ["MZ_RELAY_ORCHESTRATOR_AUTH_FILE"]',
            "environment",
        ),
        ('profiles = ["primary"]', 'profiles = ["missing"]', "profiles"),
        ('repositories = ["main"]', 'repositories = ["missing"]', "repositories"),
        (
            'actions = ["create", "team_save", "start", "status", "dispatch"]',
            'actions = ["restart"]',
            "actions",
        ),
        ("[orchestrators.planner]", "[orchestrators.mzr-planner]", "orchestrators"),
        ('model = "model-a"', 'argv = ["redacted-value"]', "profiles"),
        ('capability = "planner.key"', 'capability = "operator.key"', "distinct"),
        ('executable = "', 'executable = "/untrusted/../', "executable"),
    ],
)
def test_bad_local_config(
    paths: Paths, config_file: Path, original: str, replacement: str, error: str
) -> None:
    config_file.write_text(config_file.read_text().replace(original, replacement, 1))
    with pytest.raises(ManagedConfigError, match=error) as failure:
        load_managed_config(paths)
    assert "redacted-value" not in str(failure.value)


def test_duplicate_proof_cannot_cross_authority_boundaries(paths: Paths, config_file: Path) -> None:
    config_file.with_name("planner.key").write_text(OPERATOR_PROOF)
    with pytest.raises(ManagedConfigError, match="distinct"):
        load_managed_config(paths)


def test_local_aliases_and_harnesses(paths: Paths, config_file: Path) -> None:
    config = load_managed_config(paths)
    assert config is not None
    assert (
        config.resolve_repository(ProjectSpec("demo-a", "Demo", "main", "personal"))
        == config_file.parent
    )
    with pytest.raises(ManagedConfigError, match="repository"):
        config.resolve_repository(ProjectSpec("demo-a", "Demo", "missing", "personal"))
    worker = WorkerSpec("reviewer", Harness.CODEX, "primary", "reviewer")
    primary = config.resolve_profile(worker, zone="personal")
    assert (primary.model, primary.zone, primary.local) == ("model-a", "personal", False)
    secondary = config.resolve_profile(replace(worker, profile_id="secondary"), zone="company-b")
    assert (secondary.account, secondary.zone, secondary.local) == ("work", "company-b", True)
    with pytest.raises(ManagedConfigError, match="profile"):
        config.resolve_profile(replace(worker, profile_id="missing"), zone="personal")
    with pytest.raises(ManagedConfigError, match="harness"):
        config.resolve_profile(replace(worker, harness=Harness.PI), zone="personal")


@pytest.mark.parametrize("resource", ["executable", "repository"])
@pytest.mark.parametrize("symlink_loop", [False, True])
def test_unavailable_resource_preserves_operator_access(
    paths: Paths, config_file: Path, resource: str, symlink_loop: bool
) -> None:
    config = load_managed_config(paths)
    assert config is not None
    target = config_file.with_name("runner" if resource == "executable" else "repo-link")
    target.unlink()
    if symlink_loop:
        target.symlink_to(target.name)

    authorized = config.authorize_operator(OPERATOR_PROOF)
    assert authorized is not None
    if resource == "executable":
        with pytest.raises(ManagedConfigError, match=resource):
            authorized.resolve_profile(
                WorkerSpec("reviewer", Harness.CODEX, "primary", "reviewer"), zone="personal"
            )
    else:
        with pytest.raises(ManagedConfigError, match=resource):
            authorized.resolve_repository(ProjectSpec("demo-a", "Demo", "main", "personal"))


def test_broken_external_alias_preserves_operator_access(paths: Paths, config_file: Path) -> None:
    root = config_file.parent
    executable_root = root / "bin"
    executable_root.mkdir()
    executable = executable_root / "runner"
    executable.touch(mode=0o700)
    alias = root / "runner"
    alias.unlink()
    alias.symlink_to(executable)
    config_file.write_text(
        config_file.read_text().replace(
            f'executable_roots = ["{root}"]', f'executable_roots = ["{executable_root}"]'
        )
    )
    config = load_managed_config(paths)
    assert config is not None
    worker = WorkerSpec("reviewer", Harness.CODEX, "primary", "reviewer")
    assert config.resolve_profile(worker, zone="personal").executable == executable

    alias.unlink()
    authorized = config.authorize_operator(OPERATOR_PROOF)
    assert authorized is not None
    with pytest.raises(ManagedConfigError, match="executable"):
        authorized.resolve_profile(worker, zone="personal")

    alias.touch(mode=0o700)
    authorized = config.authorize_operator(OPERATOR_PROOF)
    assert authorized is not None
    with pytest.raises(ManagedConfigError, match="executable root"):
        authorized.resolve_profile(worker, zone="personal")


def test_spec_rejects_invalid_identifiers_and_defaults_to_no_grants() -> None:
    with pytest.raises(ValueError, match="slug"):
        ProjectSpec("../board", "Title", "main", "personal")
    with pytest.raises(ValueError, match="base_ref"):
        WorkspaceSpec(WorkspaceMode.CURRENT, "main")
    worker = WorkerSpec("reviewer", Harness.CODEX, "primary", "orchestrator")
    assert worker.grants == GrantSet()
    assert not worker.grants.actions
    assert not worker.grants.send_peers
    assert AttemptRef.fresh("mzr-reviewer") != AttemptRef.fresh("mzr-reviewer")


def test_authority_rechecks_registered_identity_scope_and_proof(
    paths: Paths, config_file: Path
) -> None:
    roster = parse_roster(
        """
version = 1
[agents.planner]
harness = "pi"
role = "reviewer"
label = "local"
zone = "personal"
description = "Planner"
[agents.impostor]
harness = "pi"
role = "orchestrator"
label = "local"
zone = "personal"
description = "Impostor"
""",
        pw_home=paths.pw_home,
    )
    config = load_managed_config(paths)
    assert config is not None
    registration = Registration(
        "relay-token", "planner", Harness.PI, "mcp", None, None, 1, 0.0, 0.0, True
    )
    request = ControlSelection(
        ControlAction.CREATE, "demo-one", "main", frozenset({"primary"}), zone="personal"
    )
    assert config.authorize_orchestrator(registration, roster, request, ORCHESTRATOR_PROOF)
    for wrong in (
        replace(request, project="other"),
        replace(request, repo_alias="missing"),
        replace(request, zone="company-b"),
        replace(request, profile_ids=frozenset({"primary", "secondary"})),
        replace(request, action=ControlAction.RESTART),
    ):
        assert not config.authorize_orchestrator(registration, roster, wrong, ORCHESTRATOR_PROOF)
    for wrong_registration in (
        replace(registration, name="impostor"),
        replace(registration, online=False),
        replace(registration, harness=Harness.CODEX),
    ):
        assert not config.authorize_orchestrator(
            wrong_registration, roster, request, ORCHESTRATOR_PROOF
        )
    assert not config.authorize_orchestrator(registration, roster, request, OPERATOR_PROOF)
    assert config.authorize_operator(OPERATOR_PROOF)
    assert not config.authorize_operator(ORCHESTRATOR_PROOF)
    assert ORCHESTRATOR_PROOF not in repr(config)
    assert "planner.key" not in repr(config)

    source = config_file.read_text()
    config_file.write_text(source.replace('"demo-*"', '"demo-exact"'))
    assert not config.authorize_orchestrator(registration, roster, request, ORCHESTRATOR_PROOF)
    config_file.write_text(source.replace("model-a", "model-new"))
    authorized = config.authorize_orchestrator(registration, roster, request, ORCHESTRATOR_PROOF)
    assert authorized is not None
    assert authorized.profiles["primary"].model == "model-new"
    key = paths.config_dir / "planner.key"
    key.write_text("rotated-fixture-proof\n")
    assert not config.authorize_orchestrator(registration, roster, request, ORCHESTRATOR_PROOF)
    assert config.authorize_orchestrator(registration, roster, request, "rotated-fixture-proof")
    key.unlink()
    assert not config.authorize_orchestrator(registration, roster, request, "rotated-fixture-proof")
    assert config.authorize_operator(OPERATOR_PROOF)
