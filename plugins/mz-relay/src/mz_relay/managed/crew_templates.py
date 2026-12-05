"""Load local crew template packages as bounded text snapshots."""

from __future__ import annotations

import hashlib
import logging
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast

from mz_relay.managed.resources import (
    ResourceError,
    open_resource_directory,
    open_resource_root,
    read_resource_text,
)
from mz_relay.roster import NAME_RE, Harness

log = logging.getLogger(__name__)

Source = Literal["bundled", "local"]
_BUNDLED_ROOT = Path(__file__).parent.parent / "crew_templates_data"
_MANIFEST = "template.toml"
_MAX_ROOTS = 8
_MAX_ROOT_ENTRIES = 64
_MAX_DIAGNOSTICS = 32
_MAX_SLOTS = 32
_MAX_MANIFEST_BYTES = 32 * 1024
_MAX_GUIDE_BYTES = 32 * 1024
_MAX_BRIEF_BYTES = 8 * 1024
_MAX_PACKAGE_BYTES = 96 * 1024
_MANIFEST_FIELDS = frozenset(("schema_version", "id", "title", "description", "guide", "slots"))
_SLOT_FIELDS = frozenset(
    ("slot_key", "role", "brief", "harness", "provider", "after", "isolation", "workspace_write")
)


@dataclass(frozen=True)
class CrewSlot:
    slot_key: str
    role: str
    brief: str
    harness: Harness | None
    provider: str | None
    after: tuple[str, ...]
    isolation: str | None
    workspace_write: bool


@dataclass(frozen=True)
class CrewTemplate:
    id: str
    title: str
    description: str
    guide: str
    sha256: str
    source: Source
    slots: tuple[CrewSlot, ...]


@dataclass(frozen=True)
class TemplateCatalog:
    templates: Mapping[str, CrewTemplate]
    diagnostics: tuple[str, ...]


class _InvalidTemplate(ValueError):
    pass


def _text(value: object, label: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise _InvalidTemplate(f"{label} must be non-empty text")
    if len(value.encode("utf-8")) > limit:
        raise _InvalidTemplate(f"{label} exceeds its maximum size")
    return value


def _name(value: object, label: str) -> str:
    if not isinstance(value, str) or not NAME_RE.fullmatch(value):
        raise _InvalidTemplate(f"{label} must be a Relay name")
    return value


def _table(value: object, label: str, allowed: frozenset[str]) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise _InvalidTemplate(f"{label} must be a table")
    fields = cast(dict[str, object], value)
    if fields.keys() - allowed:
        raise _InvalidTemplate(f"{label} contains unknown fields")
    return fields


def _dependencies(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > _MAX_SLOTS:
        raise _InvalidTemplate("after must be a bounded array of slot keys")
    dependencies = tuple(_name(item, "dependency") for item in cast(list[object], value))
    if len(set(dependencies)) != len(dependencies):
        raise _InvalidTemplate("after contains a duplicate dependency")
    return dependencies


def _validate_graph(slots: tuple[CrewSlot, ...]) -> None:
    pending = {slot.slot_key: set(slot.after) for slot in slots}
    if len(pending) != len(slots):
        raise _InvalidTemplate("duplicate slot key")
    if any(dependencies - pending.keys() for dependencies in pending.values()):
        raise _InvalidTemplate("unknown dependency slot")
    while pending:
        ready = {slot for slot, dependencies in pending.items() if not dependencies}
        if not ready:
            raise _InvalidTemplate("slot dependency cycle")
        pending = {slot: deps - ready for slot, deps in pending.items() if slot not in ready}


class _Package:
    def __init__(self, directory: int) -> None:
        self.directory = directory
        self.files: dict[str, bytes] = {}
        self.size = 0

    def read(self, path: str, limit: int) -> str:
        cached = self.files.get(path)
        if cached is not None:
            return _text(cached.decode("utf-8"), "resource", limit)
        text = read_resource_text(self.directory, path, limit=limit)
        if text is None:
            raise _InvalidTemplate("manifest or referenced Markdown is missing")
        text = _text(text, "resource", limit)
        data = text.encode("utf-8")
        self.size += len(data)
        if self.size > _MAX_PACKAGE_BYTES:
            raise _InvalidTemplate("template exceeds its combined file size limit")
        self.files[path] = data
        return text

    def markdown(self, value: object, limit: int) -> str:
        reference = _text(value, "Markdown reference", 256)
        if not reference.endswith(".md"):
            raise _InvalidTemplate("template guides and briefs must use .md files")
        return self.read(reference, limit)

    def manifest(self) -> Mapping[str, object]:
        raw = self.read(_MANIFEST, _MAX_MANIFEST_BYTES)
        try:
            return tomllib.loads(raw)
        except (tomllib.TOMLDecodeError, RecursionError):
            raise _InvalidTemplate("template manifest is not valid TOML") from None

    def digest(self) -> str:
        digest = hashlib.sha256()
        for path, content in sorted(self.files.items()):
            name = path.encode("utf-8")
            digest.update(len(name).to_bytes(4, "big"))
            digest.update(name)
            digest.update(len(content).to_bytes(8, "big"))
            digest.update(content)
        return digest.hexdigest()

    def slot(self, value: object) -> CrewSlot:
        slot = _table(value, "slot", _SLOT_FIELDS)
        try:
            harness = Harness(_text(slot["harness"], "harness", 32)) if "harness" in slot else None
        except ValueError:
            raise _InvalidTemplate("unsupported harness") from None
        provider = _name(slot["provider"], "provider") if "provider" in slot else None
        isolation = _text(slot["isolation"], "isolation", 32) if "isolation" in slot else None
        if isolation not in (None, "blind"):
            raise _InvalidTemplate("unsupported isolation")
        workspace_write = slot.get("workspace_write", False)
        if not isinstance(workspace_write, bool):
            raise _InvalidTemplate("workspace_write must be a boolean")
        return CrewSlot(
            slot_key=_name(slot.get("slot_key"), "slot_key"),
            role=_text(slot.get("role"), "role", 100),
            brief=self.markdown(slot.get("brief"), _MAX_BRIEF_BYTES),
            harness=harness,
            provider=provider,
            after=_dependencies(slot.get("after", [])),
            isolation=isolation,
            workspace_write=workspace_write,
        )

    def template(
        self, manifest: Mapping[str, object], identity: str, source: Source
    ) -> CrewTemplate:
        table = _table(manifest, "manifest", _MANIFEST_FIELDS)
        version = table.get("schema_version")
        if type(version) is not int or version != 1:
            raise _InvalidTemplate("schema_version must be 1")
        values = table.get("slots")
        if not isinstance(values, list) or not 1 <= len(values) <= _MAX_SLOTS:
            raise _InvalidTemplate(f"slots must contain 1 to {_MAX_SLOTS} entries")
        slots = tuple(self.slot(slot) for slot in cast(list[object], values))
        _validate_graph(slots)
        title = _text(table.get("title"), "title", 100)
        description = _text(table.get("description"), "description", 400)
        guide = self.markdown(table.get("guide"), _MAX_GUIDE_BYTES)
        return CrewTemplate(identity, title, description, guide, self.digest(), source, slots)


class _Discovery:
    def __init__(self) -> None:
        self.templates: dict[str, CrewTemplate] = {}
        self.diagnostics: list[str] = []
        self.seen: set[str] = set()

    def report(self, message: str) -> None:
        if len(self.diagnostics) < _MAX_DIAGNOSTICS - 1:
            self.diagnostics.append(message)
            log.debug("crew template: %s", message)
        elif len(self.diagnostics) == _MAX_DIAGNOSTICS - 1:
            self.diagnostics.append("Additional crew template diagnostics omitted")

    def package(self, source: Source, label: str, parent: int, name: str) -> None:
        try:
            with open_resource_directory(parent, name) as directory:
                package = _Package(directory)
                manifest = package.manifest()
                identity = _name(manifest.get("id"), "id")
                if identity in self.seen:
                    self.templates.pop(identity, None)
                    self.report(f"{label}: duplicate template ID {identity}")
                    return
                self.seen.add(identity)
                self.templates[identity] = package.template(manifest, identity, source)
        except (ResourceError, _InvalidTemplate) as exc:
            self.report(f"{label}: {exc}")
        except OSError:
            self.report(f"{label}: unable to open package directory safely")

    def root(self, root: Path, source: Source, index: int) -> None:
        label = f"{source} root #{index}"
        try:
            with open_resource_root(root) as parent, os.scandir(parent) as entries:
                first = list(islice(entries, _MAX_ROOT_ENTRIES + 1))
                if len(first) > _MAX_ROOT_ENTRIES:
                    self.report(f"{label}: directory entry limit exceeded")
                    return
                names = sorted(
                    entry.name
                    for entry in first
                    if entry.is_dir(follow_symlinks=False) or entry.is_symlink()
                )
                for name in names:
                    self.package(source, f"{label}, package {name[:48]!a}", parent, name)
        except (OSError, ResourceError):
            self.report(f"{label}: unable to open template root safely")


def load_catalog(roots: tuple[Path, ...]) -> TemplateCatalog:
    discovery = _Discovery()
    discovery.root(_BUNDLED_ROOT, "bundled", 1)
    if len(roots) > _MAX_ROOTS:
        discovery.report(f"Configured template roots exceed the limit of {_MAX_ROOTS}")
    else:
        for index, root in enumerate(dict.fromkeys(roots), start=1):
            discovery.root(root, "local", index)
    ordered = dict(sorted(discovery.templates.items()))
    return TemplateCatalog(MappingProxyType(ordered), tuple(discovery.diagnostics))
