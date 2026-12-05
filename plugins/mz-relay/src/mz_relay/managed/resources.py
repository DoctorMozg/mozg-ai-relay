"""Resolve operator-configured guide and skill roots into launch inputs."""

from __future__ import annotations

import logging
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from mz_relay.errors import RelayError
from mz_relay.managed.contracts import SkillMode, WorkerSpec

log = logging.getLogger(__name__)
_COMPONENT = re.compile(r"[a-zA-Z0-9_.-]+")
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_MAX_RESOURCE_BYTES = 1024 * 1024


class ResourceError(RelayError):
    def __init__(self, message: str) -> None:
        super().__init__("managed_resource_invalid", message)


@dataclass(frozen=True)
class ResourceRequest:
    """A worker spec, operator-configured roots, and a driver capability."""

    worker: WorkerSpec
    guide_roots: tuple[Path, ...]
    skill_roots: tuple[Path, ...]
    supports_native_preload: bool = False


@dataclass(frozen=True)
class ResolvedGuide:
    """Verified text snapshot and its local source path."""

    reference: str
    path: Path = field(repr=False)
    content: str = field(repr=False)


@dataclass(frozen=True)
class ResolvedSkill(ResolvedGuide):
    mode: SkillMode
    required: bool


@dataclass(frozen=True)
class ResourceWarning:
    reference: str
    reason: str


@dataclass(frozen=True)
class ResolvedResources:
    guides: tuple[ResolvedGuide, ...] = ()
    skills: tuple[ResolvedSkill, ...] = ()
    warnings: tuple[ResourceWarning, ...] = ()


def _relative_parts(reference: str, *, skill: bool) -> tuple[str, ...]:
    # Skill IDs resolve to directories containing SKILL.md. A slash names an explicit path.
    if skill and "/" not in reference and not reference.endswith(".md"):
        parts = (*reference.split(":"), "SKILL.md")
        if len(parts) > 3:
            raise ResourceError("skill ID must be a name or namespace:name")
    else:
        parts = tuple(reference.split("/"))
    if any(part in {".", ".."} or not _COMPONENT.fullmatch(part) for part in parts):
        raise ResourceError("resource reference must be a safe relative path or skill ID")
    return parts


@contextmanager
def _descend(parent: int, parts: tuple[str, ...]) -> Iterator[int]:
    # Pin each directory while opening its child so symlink changes cannot redirect the read.
    current = os.dup(parent)
    try:
        for name in parts:
            child = os.open(name, _DIRECTORY_FLAGS, dir_fd=current)
            os.close(current)
            current = child
        yield current
    finally:
        os.close(current)


@contextmanager
def open_resource_root(root: Path) -> Iterator[int]:
    if root.anchor != "/" or ".." in root.parts:
        raise ResourceError("configured resource root must be an absolute local directory")
    fd = os.open("/", _DIRECTORY_FLAGS)
    try:
        with _descend(fd, root.parts[1:]) as parent:
            yield parent
    finally:
        os.close(fd)


@contextmanager
def open_resource_directory(parent: int, reference: str) -> Iterator[int]:
    with _descend(parent, _relative_parts(reference, skill=False)) as directory:
        yield directory


def _read_text(parent: int, parts: tuple[str, ...], limit: int) -> str | None:
    try:
        with _descend(parent, parts[:-1]) as directory:
            fd = os.open(parts[-1], _FILE_FLAGS, dir_fd=directory)
            with os.fdopen(fd, "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    raise ResourceError("resource must be a regular file")
                data = file.read(limit + 1)
    except FileNotFoundError:
        return None
    except OSError:
        log.debug("managed resource could not be opened inside a trusted root")
        raise ResourceError("cannot read resource safely from configured roots") from None
    if len(data) > limit:
        raise ResourceError("resource exceeds the maximum file size")
    try:
        return data.decode("utf-8")
    except UnicodeError:
        raise ResourceError("resource must be UTF-8 text") from None


def read_resource_text(parent: int, reference: str, *, limit: int) -> str | None:
    return _read_text(parent, _relative_parts(reference, skill=False), limit)


def _read_file(root: Path, parts: tuple[str, ...]) -> str | None:
    try:
        with open_resource_root(root) as parent:
            return _read_text(parent, parts, _MAX_RESOURCE_BYTES)
    except FileNotFoundError:
        return None
    except OSError:
        log.debug("managed resource root could not be opened safely")
        raise ResourceError("cannot read resource safely from configured roots") from None


def _find(roots: tuple[Path, ...], parts: tuple[str, ...], reference: str) -> ResolvedGuide | None:
    for root in roots:
        content = _read_file(root, parts)
        if content is not None:
            return ResolvedGuide(reference, root.joinpath(*parts), content)
    return None


def resolve_resources(request: ResourceRequest) -> ResolvedResources:
    """Plan native preloads and prompt requests using only configured local roots."""
    guides: list[ResolvedGuide] = []
    for index, reference in enumerate(request.worker.guides, start=1):
        parts = _relative_parts(reference, skill=False)
        guide = _find(request.guide_roots, parts, reference)
        if guide is None:
            raise ResourceError(f"guide #{index} is missing from configured guide roots")
        guides.append(guide)

    skills: list[ResolvedSkill] = []
    warnings: list[ResourceWarning] = []
    for index, skill in enumerate(request.worker.skills, start=1):
        parts = _relative_parts(skill.skill_id, skill=True)
        resolved = _find(request.skill_roots, parts, skill.skill_id)
        if resolved is None:
            reason = "is missing from configured skill roots"
        elif skill.mode is SkillMode.PRELOAD and not request.supports_native_preload:
            reason = "cannot be preloaded because the driver does not support native preload"
        else:
            skills.append(
                ResolvedSkill(
                    resolved.reference, resolved.path, resolved.content, skill.mode, skill.required
                )
            )
            continue
        if skill.required:
            raise ResourceError(f"required skill #{index} {reason}")
        log.warning("optional managed skill #%d %s", index, reason)
        warnings.append(ResourceWarning(skill.skill_id, reason))
    return ResolvedResources(tuple(guides), tuple(skills), tuple(warnings))
