from __future__ import annotations

from pathlib import Path

import pytest
from mz_relay.managed.config import ManagedConfigError, load_managed_config
from mz_relay.managed.crew_templates import load_catalog
from mz_relay.paths import Paths
from mz_relay.roster import Harness

MANIFEST = """schema_version = 1
id = "template-fixture"
title = "Test crew"
description = "Checks local crew template discovery"
guide = "guides/workflow.md"

[[slots]]
slot_key = "build"
role = "Builder"
brief = "brief.md"

[[slots]]
slot_key = "review"
role = "Reviewer"
brief = "brief.md"
harness = "pi"
provider = "openrouter"
after = ["build"]
isolation = "blind"
"""


def write_package(root: Path, name: str, manifest: str = MANIFEST) -> Path:
    package = root / name
    (package / "guides").mkdir(parents=True)
    (package / "template.toml").write_text(manifest, encoding="utf-8")
    (package / "guides/workflow.md").write_bytes(b"# Run this crew\r\nThen review")
    (package / "brief.md").write_text("Check the candidate", encoding="utf-8")
    return package


def test_bundled_task_crew_scopes_web_research_to_claude() -> None:
    template = load_catalog(()).templates["task-crew"]
    assert template.source == "bundled"
    assert {slot.slot_key: slot.workspace_write for slot in template.slots} == {
        "advisor": False,
        "analyst": False,
        "producer": True,
        "reviewer": False,
        "web-researcher": False,
    }
    harnesses = {slot.slot_key: slot.harness for slot in template.slots if slot.harness is not None}
    assert harnesses == {"web-researcher": Harness.CLAUDE}
    assert all(slot.provider is None for slot in template.slots)
    assert all(not slot.after and slot.isolation is None for slot in template.slots)


def test_local_discovery_reads_guides_and_digests(tmp_path: Path) -> None:
    package = write_package(tmp_path, "custom-package")
    catalog = load_catalog((tmp_path,))
    assert not catalog.diagnostics
    assert list(catalog.templates) == sorted(catalog.templates)
    template = catalog.templates["template-fixture"]
    assert template.source == "local"
    assert template.guide == "# Run this crew\r\nThen review"
    builder, reviewer = template.slots
    assert builder.harness is None
    assert reviewer.harness is Harness.PI
    assert reviewer.provider == "openrouter"
    assert reviewer.after == ("build",)
    assert reviewer.isolation == "blind"
    assert reviewer.brief == "Check the candidate"
    assert load_catalog((tmp_path,)).templates["template-fixture"].sha256 == template.sha256
    (package / "unused.md").write_text("ignored", encoding="utf-8")
    assert load_catalog((tmp_path,)).templates["template-fixture"].sha256 == template.sha256
    (package / "brief.md").write_text("An amended brief", encoding="utf-8")
    assert load_catalog((tmp_path,)).templates["template-fixture"].sha256 != template.sha256


@pytest.mark.parametrize(
    ("old", "new", "diagnostic"),
    [
        ("schema_version = 1", "schema_version = 2", "schema_version"),
        ("schema_version = 1", "schema_version = true", "schema_version"),
        ('id = "template-fixture"', 'id = "bad/id"', "id"),
        ('guide = "guides/workflow.md"', 'guide = "../workflow.md"', "relative"),
        ('guide = "guides/workflow.md"', 'guide = "absent.md"', "missing"),
        ('guide = "guides/workflow.md"', 'guide = "brief.md"\ncommand = "ignored"', "unknown"),
        ('harness = "pi"', 'harness = "invalid"', "harness"),
        ('provider = "openrouter"', 'provider = "foo/bar"', "provider"),
        ('isolation = "blind"', 'isolation = "preferred"', "isolation"),
        ('slot_key = "review"', 'slot_key = "build"', "duplicate"),
        ('after = ["build"]', 'after = ["missing"]', "unknown dependency"),
        ('after = ["build"]', 'after = ["build", "build"]', "duplicate"),
        ('after = ["build"]', 'after = ["review"]', "cycle"),
        ('role = "Builder"', 'role = "Builder"\nafter = ["review"]', "cycle"),
    ],
)
def test_invalid_packages_leave_other_packages_available(
    tmp_path: Path, old: str, new: str, diagnostic: str
) -> None:
    write_package(tmp_path, "broken", MANIFEST.replace(old, new))
    write_package(tmp_path, "good", MANIFEST.replace('"template-fixture"', '"good-template"'))
    catalog = load_catalog((tmp_path,))
    assert "template-fixture" not in catalog.templates
    assert "good-template" in catalog.templates
    assert any(diagnostic in item for item in catalog.diagnostics)


@pytest.mark.parametrize("kind", ["guide-symlink", "package-symlink", "invalid-utf8", "oversized"])
def test_rejects_unsafe_resources(tmp_path: Path, kind: str) -> None:
    root = tmp_path / "root"
    if kind == "package-symlink":
        package = write_package(tmp_path, "elsewhere")
        root.mkdir()
        (root / "linked").symlink_to(package, target_is_directory=True)
    else:
        package = write_package(root, "broken")
        brief = package / "brief.md"
        if kind == "guide-symlink":
            brief.rename(brief.with_suffix(".old"))
            brief.symlink_to(brief.with_suffix(".old"))
        elif kind == "invalid-utf8":
            brief.write_bytes(b"\xff")
        else:
            brief.write_bytes(b"x" * (1024 * 1024 + 1))
    catalog = load_catalog((root,))
    assert "template-fixture" not in catalog.templates
    assert catalog.diagnostics


def test_duplicate_ids_are_unavailable_in_all_root_orders(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    write_package(first, "one")
    write_package(second, "two")
    write_package(second, "unrelated", MANIFEST.replace('"template-fixture"', '"unrelated"'))
    for roots in ((first, second), (second, first)):
        catalog = load_catalog(roots)
        assert "template-fixture" not in catalog.templates
        assert "unrelated" in catalog.templates
        assert any("duplicate template ID" in item for item in catalog.diagnostics)


def test_excessive_root_entries_do_not_hide_unrelated_packages(tmp_path: Path) -> None:
    crowded = tmp_path / "crowded"
    write_package(crowded, "package")
    for index in range(64):
        (crowded / f"entry-{index}").touch()
    other = tmp_path / "other"
    write_package(other, "unrelated", MANIFEST.replace('"template-fixture"', '"unrelated"'))
    catalog = load_catalog((crowded, other))
    assert "template-fixture" not in catalog.templates
    assert "unrelated" in catalog.templates
    assert any("directory entry limit" in item for item in catalog.diagnostics)


def test_caps_diagnostics_for_invalid_packages(tmp_path: Path) -> None:
    for index in range(60):
        (tmp_path / f"package-{index}").mkdir()
    catalog = load_catalog((tmp_path,))
    assert len(catalog.diagnostics) == 32
    assert "omitted" in catalog.diagnostics[-1]


def test_rejects_excessive_combined_guide_size(tmp_path: Path) -> None:
    slots = "".join(
        f'\n[[slots]]\nslot_key = "slot-{index}"\nrole = "Worker"\nbrief = "{index}.md"\n'
        for index in range(16)
    )
    package = write_package(tmp_path, "package", MANIFEST.split("[[slots]]", 1)[0] + slots)
    for index in range(16):
        (package / f"{index}.md").write_text("x" * 8192, encoding="utf-8")
    catalog = load_catalog((tmp_path,))
    assert "template-fixture" not in catalog.templates
    assert any("combined file size limit" in item for item in catalog.diagnostics)


def test_config_template_roots_are_optional_absolute_and_preserve_symlinks(tmp_path: Path) -> None:
    paths = Paths(tmp_path / "state", tmp_path / "runtime", tmp_path, tmp_path)
    config_file = paths.config_dir / "managed.toml"
    config_file.touch(mode=0o600)
    config = load_managed_config(paths)
    assert config is not None
    assert config.template_roots == ()

    target = tmp_path / "target"
    target.mkdir()
    write_package(target, "package")
    symlink = tmp_path / "linked"
    symlink.symlink_to(target, target_is_directory=True)
    config_file.write_text(f'template_roots = ["{symlink}"]', encoding="utf-8")
    config = load_managed_config(paths)
    assert config is not None
    assert config.template_roots == (symlink,)
    catalog = load_catalog(config.template_roots)
    assert "template-fixture" not in catalog.templates
    assert catalog.diagnostics

    config_file.write_text('template_roots = ["relative"]', encoding="utf-8")
    with pytest.raises(ManagedConfigError, match="absolute"):
        load_managed_config(paths)
