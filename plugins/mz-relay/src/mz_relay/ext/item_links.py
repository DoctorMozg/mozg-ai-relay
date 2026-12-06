"""Structured references shared by Board tickets and Notes."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import closing
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast
from urllib.parse import urlsplit

from mz_relay.extensions import ExtensionError

MAX_LINKS = 16
MAX_NOTE_ID = (1 << 53) - 1
_MAX_LINK_BYTES = 8192
_MAX_LINE = (1 << 31) - 1
_TICKET = re.compile(r"[a-z][a-z0-9-]{0,31}-[1-9][0-9]{0,18}")
_REVISION = re.compile(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?")
_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f]")


class _Label(TypedDict):
    label: NotRequired[str]


class FileLink(_Label):
    kind: Literal["file"]
    path: str
    line: NotRequired[int]
    revision: NotRequired[str]


class TicketLink(_Label):
    kind: Literal["ticket"]
    id: str


class NoteLink(_Label):
    kind: Literal["note"]
    id: int


class UrlLink(_Label):
    kind: Literal["url"]
    url: str


type ItemLink = FileLink | TicketLink | NoteLink | UrlLink


def _schema(
    kind: str, required: set[str], fields: dict[str, dict[str, object]]
) -> dict[str, object]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "kind": {"type": "string", "const": kind},
            "label": {"type": "string", "maxLength": 120},
            **fields,
        },
        "required": ["kind", *sorted(required)],
    }


LINKS_SCHEMA: dict[str, object] = {
    "type": "array",
    "description": (
        "Project links: a repository-relative file path (optional 1-based line and full Git "
        "revision), a ticket or note in this project, or an HTTPS URL."
    ),
    "maxItems": MAX_LINKS,
    "items": {
        "oneOf": [
            _schema(
                "file",
                {"path"},
                {
                    "path": {"type": "string", "maxLength": 512},
                    "line": {"type": "integer", "minimum": 1, "maximum": _MAX_LINE},
                    "revision": {"type": "string", "pattern": f"^{_REVISION.pattern}$"},
                },
            ),
            _schema(
                "ticket", {"id"}, {"id": {"type": "string", "pattern": f"^{_TICKET.pattern}$"}}
            ),
            _schema(
                "note", {"id"}, {"id": {"type": "integer", "minimum": 1, "maximum": MAX_NOTE_ID}}
            ),
            _schema("url", {"url"}, {"url": {"type": "string", "maxLength": 2048}}),
        ]
    },
}


def _text(link: Mapping[str, object], field: str, limit: int) -> str:
    value = link.get(field)
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= limit
        or value != value.strip()
        or _UNPRINTABLE.search(value)
    ):
        raise ExtensionError("invalid_args", f"link {field} must be non-empty text")
    try:
        value.encode()
    except UnicodeError as exc:
        raise ExtensionError("invalid_args", f"link {field} is not valid UTF-8") from exc
    return value


def _number(link: Mapping[str, object], field: str, limit: int) -> int:
    value = link.get(field)
    if type(value) is not int or not 1 <= value <= limit:
        raise ExtensionError("invalid_args", f"link {field} must be an integer from 1 to {limit}")
    return value


def _fields(link: Mapping[str, object], *allowed: str) -> None:
    if link.keys() - {"kind", "label", *allowed}:
        raise ExtensionError("invalid_args", "link contains fields for a different link type")


def _file(link: Mapping[str, object]) -> FileLink:
    _fields(link, "path", "line", "revision")
    path = _text(link, "path", 512)
    if "\\" in path or ":" in path or any(part in ("", ".", "..") for part in path.split("/")):
        raise ExtensionError("invalid_args", "file links require a repository-relative path")
    result: FileLink = {"kind": "file", "path": path}
    if "line" in link:
        result["line"] = _number(link, "line", _MAX_LINE)
    if "revision" in link:
        revision = _text(link, "revision", 64)
        if _REVISION.fullmatch(revision) is None:
            raise ExtensionError("invalid_args", "file revision must be a full Git commit ID")
        result["revision"] = revision.lower()
    return result


def _url(link: Mapping[str, object]) -> UrlLink:
    _fields(link, "url")
    url = _text(link, "url", 2048)
    error = ExtensionError("invalid_args", "URL links require HTTPS without embedded credentials")
    if "\\" in url or any(c.isspace() for c in url):
        raise error
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise error from exc
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or port == 0:
        raise error
    return {"kind": "url", "url": f"https:{url.split(':', 1)[1]}"}


def _parse_link(value: object) -> ItemLink:
    if not isinstance(value, dict):
        raise ExtensionError("invalid_args", "each link must be an object")
    link = cast(Mapping[str, object], value)
    kind = link.get("kind")
    result: ItemLink
    match kind:
        case "file":
            result = _file(link)
        case "ticket":
            _fields(link, "id")
            ticket = _text(link, "id", 52)
            if _TICKET.fullmatch(ticket) is None:
                raise ExtensionError("invalid_args", "link id must be a Board ticket ID")
            result = {"kind": "ticket", "id": ticket}
        case "note":
            _fields(link, "id")
            result = {"kind": "note", "id": _number(link, "id", MAX_NOTE_ID)}
        case "url":
            result = _url(link)
        case _:
            raise ExtensionError("invalid_args", "link kind must be file, ticket, note, or url")
    if "label" in link:
        result["label"] = _text(link, "label", 120)
    return result


def parse_links(value: object) -> list[ItemLink]:
    if not isinstance(value, list) or len(value) > MAX_LINKS:
        raise ExtensionError("invalid_args", f"links must be an array of at most {MAX_LINKS} items")
    links: list[ItemLink] = []
    for item in value:
        link = _parse_link(item)
        if link not in links:
            links.append(link)
    _check_budget(links)
    return links


def dump_links(links: Sequence[ItemLink]) -> str:
    return json.dumps(links, ensure_ascii=False, separators=(",", ":"))


def _check_budget(links: Sequence[ItemLink]) -> None:
    if len(links) > MAX_LINKS:
        raise ExtensionError("invalid_args", f"an item can have at most {MAX_LINKS} links")
    if len(dump_links(links).encode()) > _MAX_LINK_BYTES:
        raise ExtensionError("invalid_args", "links exceed the 8 KiB size limit")


def load_links(stored: str) -> list[ItemLink]:
    return parse_links(json.loads(stored))


def merge_links(stored: str, new: Sequence[ItemLink]) -> list[ItemLink]:
    links = load_links(stored)
    for link in new:
        if link not in links:
            links.append(link)
    _check_budget(links)
    return links


def _local_targets(
    db: sqlite3.Connection,
    schema: str,
    table: str,
    project: str,
    ids: Sequence[str | int],
) -> set[str | int] | None:
    if not db.execute(
        f"SELECT 1 FROM {schema}.sqlite_schema WHERE type='table' AND name=?", (table,)
    ).fetchone():
        return None
    placeholders = ",".join("?" for _ in ids)
    return {
        row[0]
        for row in db.execute(
            f"SELECT id FROM {schema}.{table} WHERE project=? AND id IN ({placeholders})",
            (project, *ids),
        )
    }


def _targets(
    db: sqlite3.Connection, table: str, project: str, ids: Sequence[str | int]
) -> set[str | int]:
    main = _local_targets(db, "main", table, project, ids)
    if main is not None:
        return main
    schema = "notes" if table == "notes" else "board"
    attached = {name: filename for _, name, filename in db.execute("PRAGMA database_list")}
    if schema in attached:
        return _local_targets(db, schema, table, project, ids) or set()
    if not attached["main"]:
        return set()
    # Board writes should not lock Notes for writing. Deleted note IDs are never reused,
    # so a concurrent deletion can only leave a missing target.
    sibling = Path(attached["main"]).with_name(f"{schema}.db")
    if not sibling.is_file():
        return set()
    with closing(sqlite3.connect(f"{sibling.as_uri()}?mode=ro", uri=True)) as reader:
        return _local_targets(reader, "main", table, project, ids) or set()


def ensure_targets(db: sqlite3.Connection, project: str, links: Sequence[ItemLink]) -> None:
    """Check only new targets, so an old deleted note does not block future additions."""
    targets: tuple[tuple[str, str, Sequence[str | int]], ...] = (
        ("note", "notes", [link["id"] for link in links if link["kind"] == "note"]),
        ("ticket", "tasks", [link["id"] for link in links if link["kind"] == "ticket"]),
    )
    for kind, table, ids in targets:
        if ids and set(ids) - _targets(db, table, project, ids):
            raise ExtensionError("not_found", f"linked {kind} not found in {project}")
