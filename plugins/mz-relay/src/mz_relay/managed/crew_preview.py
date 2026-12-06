"""Read-only crew template tools for managed orchestrators."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter

from mz_relay.errors import RelayError
from mz_relay.extensions import object_schema
from mz_relay.managed.archive_data import worker_definition
from mz_relay.managed.config import (
    ControlSelection,
    HarnessProfile,
    ManagedConfig,
    ManagedConfigError,
    ProfileScope,
)
from mz_relay.managed.contracts import (
    ControlAction,
    GrantSet,
    WorkerSpec,
    WorkspaceMode,
    WorkspaceSpec,
)
from mz_relay.managed.crew_templates import CrewSlot, CrewTemplate, TemplateCatalog, load_catalog
from mz_relay.managed.driver import wire_items, wire_object, wire_text
from mz_relay.managed.records import ManagedProject, ManagedRecords, MutationScope
from mz_relay.managed.workspace import WorkspaceError, resolve_commit
from mz_relay.protocol import MAX_LINE_BYTES
from mz_relay.roster import NAME_RE, Harness, ToolMode

_PAGE = 32
_LIMIT_BYTES = MAX_LINE_BYTES // 4
_MAX_SLOTS = 64
_TEXT = {"type": "string", "minLength": 1}
_OBJECT = {"type": "object"}
_SLOT_FIELDS = {
    "template_id": _TEXT,
    "source_slot": _TEXT,
    "slot_key": _TEXT,
    "profile_id": _TEXT,
    "rationale": {"type": "string", "minLength": 1, "maxLength": 512},
    "after": {"type": "array", "items": _TEXT, "maxItems": _MAX_SLOTS},
    "dependency_bindings": _OBJECT,
}
_SCHEMAS = {
    "crew_template_list": object_schema({"after": _TEXT}),
    "crew_template_get": object_schema({"template_id": _TEXT}, ("template_id",)),
    "crew_template_profiles": object_schema(
        {"project": _TEXT, "template_id": _TEXT, "slot_key": _TEXT, "after": _TEXT},
        ("project", "template_id", "slot_key"),
    ),
    "crew_template_preview": object_schema(
        {
            "project": _TEXT,
            "expected_revision": {"type": "integer", "minimum": 0},
            "template_digests": _OBJECT,
            "slots": {
                "type": "array",
                "minItems": 1,
                "maxItems": _MAX_SLOTS,
                "items": object_schema(
                    _SLOT_FIELDS, ("template_id", "source_slot", "slot_key", "profile_id")
                ),
            },
            "base_ref": _TEXT,
            "existing_slots": _OBJECT,
        },
        ("project", "expected_revision", "template_digests", "slots"),
    ),
}
CREW_TOOLS = frozenset(_SCHEMAS)
_DESCRIPTIONS = {
    "crew_template_list": "List bundled and local crew templates.",
    "crew_template_get": "Read a crew template guide, role requirements and content digest.",
    "crew_template_profiles": "List authorized compatible local profiles for a template role.",
    "crew_template_preview": (
        "Compose roles from one or more templates without saving or starting workers. "
        "Each slot may map source prerequisites to crew slot keys or evidence references."
    ),
}

TASK_ADVISOR = ("task-crew", "advisor")
TASK_WEB_RESEARCHER = ("task-crew", "web-researcher")


def crew_tool_catalog() -> list[dict[str, object]]:
    return [
        {"name": name, "description": _DESCRIPTIONS[name], "inputSchema": schema}
        for name, schema in _SCHEMAS.items()
    ]


def _name(value: object) -> str:
    name = wire_text(value)
    if NAME_RE.fullmatch(name) is None:
        raise ValueError("expected a Relay name")
    return name


def _page(
    items: list[dict[str, object]],
    key: str,
    after: str | None,
) -> dict[str, object]:
    candidates = [item for item in items if after is None or str(item[key]) > after]
    return {
        "items": candidates[:_PAGE],
        "next_cursor": candidates[_PAGE - 1][key] if len(candidates) > _PAGE else None,
    }


def _summary(template: CrewTemplate) -> dict[str, object]:
    return {
        "template_id": template.id,
        "title": template.title,
        "description": template.description,
        "source": template.source,
        "sha256": template.sha256,
    }


def _profile_card(profile: HarnessProfile) -> dict[str, object]:
    return {
        "profile_id": profile.id,
        "harness": profile.harness.value,
        "model": profile.model,
        "scope": profile.scope.value,
        "tools": profile.tools.value,
        "provider": profile.account if profile.harness is Harness.PI else None,
    }


def _compatible(slot: CrewSlot, profile: HarnessProfile) -> bool:
    return (
        (slot.harness is None or slot.harness is profile.harness)
        and (
            slot.provider is None
            or (profile.harness is Harness.PI and slot.provider == profile.account)
        )
        and not (
            (slot.workspace_write or profile.harness is Harness.PI)
            and (profile.scope is ProfileScope.READ_ONLY or profile.tools is ToolMode.READ_ONLY)
        )
    )


def _template(catalog: TemplateCatalog, key: object) -> CrewTemplate:
    template = catalog.templates.get(_name(key))
    if template is None:
        raise RelayError("not_found", "crew template is unavailable")
    return template


def _slot(template: CrewTemplate, key: object) -> CrewSlot:
    slot_id = _name(key)
    for slot in template.slots:
        if slot.slot_key == slot_id:
            return slot
    raise RelayError("not_found", "crew template slot is unavailable")


@dataclass(frozen=True)
class Selection:
    key: str
    template: CrewTemplate
    slot: CrewSlot
    profile_id: str
    after: tuple[str, ...]
    bindings: Mapping[str, object]
    rationale: str | None


def _selection(catalog: TemplateCatalog, row: dict[str, object]) -> Selection:
    if row.keys() - _SLOT_FIELDS.keys():
        raise ValueError("unsupported crew slot fields")
    template = _template(catalog, row["template_id"])
    after = wire_items(row.get("after", []))
    if len(after) > _MAX_SLOTS:
        raise ValueError("too many crew dependencies")
    rationale = wire_text(row["rationale"]) if "rationale" in row else None
    if rationale is not None and (not rationale.strip() or len(rationale) > 512):
        raise ValueError("invalid profile rationale")
    return Selection(
        _name(row["slot_key"]),
        template,
        _slot(template, row["source_slot"]),
        _name(row["profile_id"]),
        tuple(map(_name, after)),
        wire_object(row.get("dependency_bindings", {})),
        rationale,
    )


def _handoffs(selections: tuple[Selection, ...]) -> tuple[dict[str, list[str]], dict[str, object]]:
    keys = {selection.key for selection in selections}
    if len(keys) != len(selections):
        raise ValueError("duplicate crew slot key")
    graph: dict[str, list[str]] = {}
    evidence: dict[str, object] = {}
    for selection in selections:
        parents = list(selection.after)
        references: dict[str, str] = {}
        if selection.bindings.keys() - set(selection.slot.after):
            raise ValueError(f"{selection.key}: unknown source prerequisite")
        for source in selection.slot.after:
            bound = selection.bindings.get(source)
            if isinstance(bound, dict):
                record = wire_object(bound)
                reference = wire_text(record.get("evidence"))
                if record.keys() != {"evidence"} or not reference.strip() or len(reference) > 512:
                    raise ValueError(f"{selection.key}: invalid prerequisite evidence reference")
                references[source] = reference
                continue
            if source in selection.bindings:
                parents.append(_name(bound))
                continue
            matches = [
                other.key
                for other in selections
                if other.template.id == selection.template.id and other.slot.slot_key == source
            ]
            if len(matches) != 1:
                raise ValueError(f"{selection.key}: map missing or ambiguous prerequisite {source}")
            parents.extend(matches)
        if set(parents) - keys:
            raise ValueError(f"{selection.key}: dependency must name a selected crew slot")
        graph[selection.key] = list(dict.fromkeys(parents))
        if references:
            evidence[selection.key] = references
    return graph, evidence


class CrewPreview:
    def __init__(
        self, records: ManagedRecords, config: ManagedConfig, scope: MutationScope
    ) -> None:
        self.records = records
        self.config = config
        self.scope = scope

    def _selection(self, project: ManagedProject, *profiles: str) -> ControlSelection:
        return ControlSelection(
            ControlAction.TEAM_SAVE,
            project.spec.slug,
            project.spec.repo_alias,
            frozenset(profiles),
            zone=project.spec.zone,
        )

    def _project(self, slug: str) -> ManagedProject:
        if not self.config.allows_orchestrator_project(
            self.scope.principal, ControlAction.TEAM_SAVE, slug
        ):
            raise RelayError("not_allowed", "managed project is outside orchestrator scope")
        project = self.records.project(slug)
        if project is None:
            raise RelayError("not_found", "managed project is unavailable")
        self.scope.require(self._selection(project))
        return project

    def query(self, tool: str, args: dict[str, object], *, plan: bool = False) -> dict[str, object]:
        schema = _SCHEMAS.get(tool)
        if schema is None or args.keys() - wire_object(schema["properties"]).keys():
            raise RelayError("invalid_args", "unsupported crew template tool or arguments")
        try:
            result = self._query(tool, args, plan=plan)
            if len(json.dumps(result).encode()) > _LIMIT_BYTES:
                raise ValueError("crew template result exceeds the response size limit")
            return result
        except (ValueError, KeyError) as exc:
            message = "crew dependency cycle" if isinstance(exc, CycleError) else str(exc)
            raise RelayError("invalid_args", message) from None

    def _query(self, tool: str, args: dict[str, object], *, plan: bool) -> dict[str, object]:
        project = (
            self._project(_name(args["project"]))
            if tool in {"crew_template_profiles", "crew_template_preview"}
            else None
        )
        catalog = load_catalog(self.config.template_roots)
        after = _name(args["after"]) if "after" in args else None
        if tool == "crew_template_list":
            cards = [_summary(catalog.templates[key]) for key in sorted(catalog.templates)]
            result = _page(cards, "template_id", after)
            return {
                "templates": result["items"],
                "next_cursor": result["next_cursor"],
                "diagnostics": list(catalog.diagnostics[:_PAGE]),
            }
        if tool == "crew_template_get":
            template = _template(catalog, args["template_id"])
            return {
                **_summary(template),
                "guide": template.guide,
                "slots": [
                    {
                        "slot_key": slot.slot_key,
                        "role": slot.role,
                        "harness": slot.harness,
                        "provider": slot.provider,
                        "after": list(slot.after),
                        "isolation": slot.isolation,
                        "workspace_write": slot.workspace_write,
                    }
                    for slot in template.slots
                ],
            }
        assert project is not None
        if tool == "crew_template_profiles":
            slot = _slot(_template(catalog, args["template_id"]), args["slot_key"])
            profiles = [
                _profile_card(profile)
                for _, profile in sorted(self.config.profiles.items())
                if slot.isolation != "blind"
                and profile.zone == project.spec.zone
                and _compatible(slot, profile)
                and self.scope.permits(self._selection(project, profile.id))
            ]
            result = _page(profiles, "profile_id", after)
            return {
                "profiles": result["items"],
                "next_cursor": result["next_cursor"],
                "blocker": "blind isolation is unavailable" if slot.isolation == "blind" else None,
            }
        return self._preview(project, catalog, args, plan=plan)

    def _preview(
        self,
        project: ManagedProject,
        catalog: TemplateCatalog,
        args: dict[str, object],
        *,
        plan: bool,
    ) -> dict[str, object]:
        revision = args["expected_revision"]
        if type(revision) is not int or revision < 0:
            raise ValueError("expected_revision must be a non-negative integer")
        if revision != project.revision:
            raise RelayError("conflict", "project revision changed")
        rows = wire_items(args["slots"])
        if not 1 <= len(rows) <= _MAX_SLOTS:
            raise ValueError("crew slot count outside supported range")
        selected = tuple(_selection(catalog, wire_object(row)) for row in rows)
        digests = wire_object(args["template_digests"])
        if digests != {entry.template.id: entry.template.sha256 for entry in selected}:
            raise RelayError("conflict", "one or more crew template digests changed")
        graph, evidence = _handoffs(selected)
        order = list(TopologicalSorter(graph).static_order())
        existing = {spec.slot_key: spec for spec in self.records.worker_specs(project.spec.slug)}
        self.scope.require(
            self._selection(project, *(item.profile_id for item in existing.values()))
        )
        decisions = wire_object(args.get("existing_slots", {}))
        collisions = set(existing) & graph.keys()
        if decisions.keys() != collisions or any(
            value not in ("keep", "replace") for value in decisions.values()
        ):
            raise ValueError("each colliding crew slot needs a keep or replace decision")
        if self.records.project(project.spec.slug) != project:
            raise RelayError("conflict", "project revision changed")
        base = self._base_ref(project, args.get("base_ref", "HEAD"))
        cards: list[dict[str, object]] = []
        for entry in selected:
            worker, profile = self._worker(project, entry, base, plan=plan)
            if not plan and decisions.get(entry.key) == "keep" and existing[entry.key] != worker:
                raise ValueError(f"{entry.key}: existing worker does not match the selected role")
            change = str(decisions.get(entry.key, "add"))
            cards.append(
                {
                    "slot_key": entry.key,
                    "source_slot": entry.slot.slot_key,
                    "template_id": entry.template.id,
                    "template_sha256": entry.template.sha256,
                    "profile": _profile_card(profile),
                    "rationale": entry.rationale,
                    "after": graph[entry.key],
                    "change": change,
                    "previous_grants": (
                        worker_definition(existing[entry.key])["grants"]
                        if entry.key in existing
                        else None
                    ),
                    "grants": worker_definition(worker)["grants"],
                }
            )
            existing[entry.key] = worker
        result: dict[str, object] = {
            "project": project.spec.slug,
            "revision": project.revision,
            "base_ref": base,
            "order": order,
            "slots": cards,
            "declared_prerequisite_evidence": evidence,
            "workers": [worker_definition(spec) for spec in existing.values()],
        }
        return result

    def _base_ref(self, project: ManagedProject, ref: object) -> str:
        text = wire_text(ref)
        if not text or len(text) > 255:
            raise ValueError("invalid review base ref")
        try:
            return resolve_commit(self.config.resolve_repository(project.spec), text)
        except (WorkspaceError, ManagedConfigError):
            raise ValueError("base_ref must identify an unambiguous local commit") from None

    def _worker(
        self, project: ManagedProject, entry: Selection, base: str, *, plan: bool
    ) -> tuple[WorkerSpec, HarnessProfile]:
        self.scope.require(self._selection(project, entry.profile_id))
        profile = self.config.profiles.get(entry.profile_id)
        if (
            profile is None
            or profile.zone != project.spec.zone
            or not _compatible(entry.slot, profile)
        ):
            raise ValueError(f"{entry.key}: selected profile is unavailable or incompatible")
        if entry.slot.isolation == "blind":
            raise RelayError("not_allowed", f"{entry.key}: verified blind isolation is unavailable")
        prompt = (
            f"Wait for a Relay assignment from {self.scope.principal} before starting work. "
            f"Send your report directly to {self.scope.principal} through Relay."
        )
        if plan:
            prompt = (
                f"Wait for a Board assignment from {self.scope.principal} "
                f"before starting a ticket. Send your ticket report to "
                f"{self.scope.principal} through Relay."
            )
        if plan and (entry.template.id, entry.slot.slot_key) in (TASK_ADVISOR, TASK_WEB_RESEARCHER):
            prompt = (
                "Wait for a request from an authorized crew peer or the orchestrator. "
                "Reply through Relay to the requester and include any relevant Board ticket."
            )
        worker = WorkerSpec(
            entry.key,
            profile.harness,
            profile.id,
            entry.slot.role,
            GrantSet(send_peers=frozenset({self.scope.principal})),
            WorkspaceSpec(WorkspaceMode.WORKTREE, base),
            f"{prompt}\n\n{entry.slot.brief}",
        )
        try:
            self.config.resolve_profile(worker, zone=project.spec.zone)
        except ManagedConfigError:
            raise ValueError(f"{entry.key}: selected profile executable is unavailable") from None
        return worker, profile
