"""Pure M01 manual context cards. Applying a card never approves product facts.

This module deliberately has no AI client or dispatch path. Its optional projection
is data for a separately authorized caller, not permission to send that data.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit, urlunsplit


class ContextCardError(ValueError):
    """A sanitized context validation or freshness failure."""


SOURCES = frozenset({"SNAPSHOT", "REQUIREMENT", "RULE", "PREVIOUS_CONTEXT"})
KINDS = frozenset({"PROVIDED", "RULE", "UNKNOWN", "AI_ASSUMPTION"})
REQUIRED = frozenset({"Part #", "Name", "Description", "Google Product Category",
                      "Manuf Link", "Unit of Measure", "Image", "Length", "Width",
                      "Height", "Weight"})
OPTIONAL = frozenset({"Brand", "Model #", "Brand Name", "Specification", "Images",
                      "Datasheets", "Box Qty", "Accessories", "Attributes", "Variants"})
PROTECTED = frozenset({"Part #", "Category", "Keywords", "Product Code", "First Model # (Different)",
                       "Comment", "Price", "Cost", "MSRP", "Stock", "Inventory", "Email",
                       "Phone", "Contact"})
FIELDS = frozenset({"manufacturer", "brands", "sourceUrls", "sourceUnits", "targetUnits",
                    "targetMarket", "marketHint", "searchHints", "requirements",
                    "columnMappings", "roleOverrides", "boxQtyPermission",
                    "manufacturerResolution", "sourceSearchAllowed"})


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ContextCardError("Context object keys must be strings")
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if value is None or type(value) in (str, bool):
        return value
    if type(value) in (int, float):
        try:
            json.dumps(value, allow_nan=False)
        except ValueError:
            raise ContextCardError("Context values must be finite JSON data") from None
        return value
    raise ContextCardError("Context values must be JSON data")


def _freeze(value: Any) -> Any:
    value = _plain(value)
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(_plain(value), sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _basis(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ContextCardError("Context basis and rules must be SHA-256 fingerprints")
    return value


@dataclass(frozen=True, slots=True)
class ContextProvenance:
    source: str
    reference: str

    def __post_init__(self) -> None:
        if self.source not in SOURCES or not isinstance(self.reference, str) or not self.reference.strip():
            raise ContextCardError("Context provenance must identify an allowed source")

    def to_payload(self) -> dict[str, Any]:
        return {"source": self.source, "reference": self.reference}


@dataclass(frozen=True, slots=True)
class ContextValue:
    value: Any
    provenance: tuple[ContextProvenance, ...] = ()
    kind: str = "PROVIDED"

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", _freeze(self.value))
        object.__setattr__(self, "provenance", tuple(self.provenance))
        if self.kind not in KINDS or any(not isinstance(ref, ContextProvenance) for ref in self.provenance):
            raise ContextCardError("Invalid context value provenance")
        if self.kind != "UNKNOWN" and not self.provenance:
            raise ContextCardError("Known context values require provenance")
        if self.kind == "UNKNOWN" and self.value is not None and self.value != () and self.value != {}:
            raise ContextCardError("Unknown values cannot carry unproven settings")

    def to_payload(self) -> dict[str, Any]:
        return {"value": _plain(self.value), "kind": self.kind,
                "provenance": [item.to_payload() for item in self.provenance]}

    @classmethod
    def from_payload(cls, value: Mapping[str, Any]) -> ContextValue:
        if (not isinstance(value, Mapping) or set(value) != {"value", "kind", "provenance"}
                or not isinstance(value["provenance"], (list, tuple))
                or any(not isinstance(ref, Mapping) or set(ref) != {"source", "reference"}
                       for ref in value["provenance"])):
            raise ContextCardError("Invalid persisted context value")
        return cls(value["value"], tuple(ContextProvenance(**ref) for ref in value["provenance"]), value["kind"])


def provided_value(value: Any, reference: str) -> ContextValue:
    return ContextValue(value, (ContextProvenance("REQUIREMENT", reference),))


def _rule(value: Any, reference: str) -> ContextValue:
    return ContextValue(value, (ContextProvenance("RULE", reference),), "RULE")


@dataclass(frozen=True, slots=True)
class ContextColumn:
    column_index: int
    raw_header: str
    canonical_field: str | None
    base_role: str
    effective_role: str

    def to_payload(self) -> dict[str, Any]:
        return {"columnIndex": self.column_index, "rawHeader": self.raw_header,
                "canonicalField": self.canonical_field, "baseRole": self.base_role,
                "effectiveRole": self.effective_role}


@dataclass(frozen=True, slots=True)
class ContextCardDraft:
    project_id: str
    input_basis: str
    rules_hash: str
    fields: Mapping[str, ContextValue]
    columns: tuple[ContextColumn, ...]
    input_summary: Mapping[str, Any]
    manual_fields: tuple[str, ...] = ()
    history: tuple[Mapping[str, Any], ...] = ()
    revision: int = 1
    # Every field above is deeply frozen, so its fingerprint is computed once.
    _version: str | None = field(default=None, init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        _basis(self.input_basis)
        _basis(self.rules_hash)
        if set(self.fields) != FIELDS or any(not isinstance(value, ContextValue) for value in self.fields.values()):
            raise ContextCardError("A context card must have the exact allowed fields")
        if type(self.revision) is not int or self.revision < 1 or not set(self.manual_fields) <= FIELDS:
            raise ContextCardError("Invalid context revision or manual field flags")
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "input_summary", _freeze(self.input_summary))
        object.__setattr__(self, "manual_fields", tuple(sorted(set(self.manual_fields))))
        object.__setattr__(self, "history", tuple(_freeze(item) for item in self.history))
        if (set(self.input_summary) != {"rowCount", "manufacturers", "brands", "analysisComplete", "examples"}
                or type(self.input_summary["rowCount"]) is not int or self.input_summary["rowCount"] < 0
                or self.input_summary["analysisComplete"] is not True
                or not isinstance(self.input_summary["examples"], tuple)):
            raise ContextCardError("Invalid complete-input context summary")
        for key in ("manufacturers", "brands"):
            entries = self.input_summary[key]
            if not isinstance(entries, Mapping) or any(
                    not isinstance(value, tuple) or any(not isinstance(ref, str) for ref in value)
                    for value in entries.values()):
                raise ContextCardError("Invalid explicit identity summary")
        if any(not isinstance(example, Mapping) or not set(example) <= {
                "sourceRow", "Manufacturer", "Brand", "Brand Name", "Part #"}
                or any(not isinstance(value, str) for value in example.values())
                for example in self.input_summary["examples"]):
            raise ContextCardError("Invalid allowlisted context examples")
        _validate_fields(self.fields)
        if self.columns != _columns(self.columns, self.fields):
            raise ContextCardError("Persisted column policy does not match the context")

    @property
    def draft_version(self) -> str:
        if self._version is None:
            object.__setattr__(self, "_version", _hash(self._payload()))
        return self._version

    @property
    def questions(self) -> tuple[str, ...]:
        questions = []
        resolution = self.fields["manufacturerResolution"].value
        resolution_valid = _resolution_valid(self)
        if resolution is not None and not resolution_valid:
            questions.append("MANUFACTURER_RESOLUTION_STALE")
        if len(_manufacturer_inputs(self)) > 1 and not resolution_valid:
            questions.append("MANUFACTURER_CONFLICT")
        if not _manufacturer(self):
            questions.append("MANUFACTURER_REQUIRED")
        if len([column for column in self.columns if column.canonical_field == "Part #"]) != 1:
            questions.append("PART_COLUMN_MAPPING_REQUIRED")
        if self.fields["manufacturer"].kind == "AI_ASSUMPTION":
            questions.append("MANUFACTURER_REQUIRES_EXPLICIT_SOURCE")
        if self.fields["requirements"].value.get("conflicts"):
            questions.append("REQUIREMENTS_CONFLICT")
        return tuple(questions)

    def _payload(self) -> dict[str, Any]:
        return {"format": "M01_CONTEXT_CARD_V1", "projectId": self.project_id,
                "inputBasis": self.input_basis, "rulesHash": self.rules_hash,
                "fields": {key: value.to_payload() for key, value in self.fields.items()},
                "columns": [column.to_payload() for column in self.columns],
                "inputSummary": _plain(self.input_summary), "manualFields": list(self.manual_fields),
                "history": _plain(self.history), "revision": self.revision}

    def to_payload(self) -> dict[str, Any]:
        return {**self._payload(), "draftVersion": self.draft_version, "questions": list(self.questions),
                "productApproved": False}

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> ContextCardDraft:
        expected = {"format", "projectId", "inputBasis", "rulesHash", "fields", "columns",
                    "inputSummary", "manualFields", "history", "revision", "draftVersion",
                    "questions", "productApproved"}
        if (not isinstance(payload, Mapping) or set(payload) != expected
                or payload["format"] != "M01_CONTEXT_CARD_V1" or payload["productApproved"] is not False
                or not isinstance(payload["fields"], Mapping)
                or not isinstance(payload["columns"], (list, tuple))
                or not isinstance(payload["manualFields"], (list, tuple))
                or any(not isinstance(field, str) for field in payload["manualFields"])
                or not isinstance(payload["history"], (list, tuple))
                or any(not isinstance(c, Mapping) or set(c) != {
                    "columnIndex", "rawHeader", "canonicalField", "baseRole", "effectiveRole"}
                       for c in payload["columns"])):
            raise ContextCardError("Invalid persisted context card")
        columns = tuple(ContextColumn(c["columnIndex"], c["rawHeader"], c["canonicalField"], c["baseRole"], c["effectiveRole"])
                        for c in payload["columns"])
        result = cls(payload["projectId"], payload["inputBasis"], payload["rulesHash"],
                     {key: ContextValue.from_payload(value) for key, value in payload["fields"].items()},
                     columns, payload["inputSummary"], tuple(payload["manualFields"]),
                     tuple(payload["history"]), payload["revision"])
        if result.draft_version != payload["draftVersion"] or list(result.questions) != payload["questions"]:
            raise ContextCardError("Persisted context card fingerprint does not verify")
        return result


def _validate_fields(fields: Mapping[str, ContextValue]) -> None:
    for key in ("manufacturer", "targetMarket", "marketHint"):
        if fields[key].value is not None and not isinstance(fields[key].value, str):
            raise ContextCardError("Context scalar fields must be text or unknown")
    for key in ("brands", "sourceUrls", "searchHints"):
        if not isinstance(fields[key].value, tuple) or any(not isinstance(item, str) for item in fields[key].value):
            raise ContextCardError("Context list fields require text lists")
    for key in ("sourceUnits", "targetUnits", "requirements", "columnMappings", "roleOverrides"):
        if not isinstance(fields[key].value, Mapping):
            raise ContextCardError("Context settings require objects")
    for key in ("sourceUnits", "targetUnits"):
        if not set(fields[key].value) <= {"weight", "length", "width", "height", "dimensions"} or any(
                value is not None and not isinstance(value, str) for value in fields[key].value.values()):
            raise ContextCardError("Units require explicit known measurement fields")
    if type(fields["sourceSearchAllowed"].value) is not bool:
        raise ContextCardError("Search permission must be explicit")
    if fields["sourceSearchAllowed"].value and not any(
            ref.source in {"REQUIREMENT", "PREVIOUS_CONTEXT", "RULE"}
            for ref in fields["sourceSearchAllowed"].provenance):
        raise ContextCardError("Search permission cannot originate from a table value")
    for key in ("roleOverrides", "columnMappings"):
        if fields[key].value and not any(ref.source in {"REQUIREMENT", "PREVIOUS_CONTEXT", "RULE"}
                                         for ref in fields[key].provenance):
            raise ContextCardError("Column decisions require a direct requirement or existing rule")
    resolution = fields["manufacturerResolution"]
    if resolution.value is not None:
        if (not isinstance(resolution.value, Mapping) or set(resolution.value) != {"manufacturer", "observedManufacturers"}
                or not isinstance(resolution.value["manufacturer"], str) or not resolution.value["manufacturer"].strip()
                or not isinstance(resolution.value["observedManufacturers"], tuple)
                or any(not isinstance(value, str) for value in resolution.value["observedManufacturers"])
                or resolution.kind != "PROVIDED" or not any(ref.source in {"REQUIREMENT", "PREVIOUS_CONTEXT"} for ref in resolution.provenance)):
            raise ContextCardError("Manufacturer conflicts need an explicit complete resolution")
    permission = fields["boxQtyPermission"]
    if permission.value not in ("PRESERVE", "FILL"):
        raise ContextCardError("Invalid Box Qty permission")
    if permission.value == "FILL" and (permission.kind != "PROVIDED" or not any(ref.source == "REQUIREMENT" for ref in permission.provenance)):
        raise ContextCardError("Box Qty FILL requires a direct project requirement")
    # AI assumptions can only be advisory search text; never requirements or grants.
    if any(value.kind == "AI_ASSUMPTION" and key != "searchHints" for key, value in fields.items()):
        raise ContextCardError("AI assumptions are limited to advisory search hints")
    for key in ("manufacturerResolution", "targetMarket", "sourceSearchAllowed", "roleOverrides", "columnMappings"):
        value = fields[key]
        if value.kind == "PROVIDED" and not any(ref.source in {"REQUIREMENT", "SNAPSHOT", "PREVIOUS_CONTEXT"} for ref in value.provenance):
            raise ContextCardError("Explicit context values require direct data provenance")


def _columns(columns: Sequence[Any], fields: Mapping[str, ContextValue]) -> tuple[ContextColumn, ...]:
    mappings = fields["columnMappings"].value
    overrides = fields["roleOverrides"].value
    result = []
    for column in columns:
        index = column.column_index if isinstance(column, ContextColumn) else column["columnIndex"]
        header = column.raw_header if isinstance(column, ContextColumn) else column["rawHeader"]
        original = column.canonical_field if isinstance(column, ContextColumn) else column.get("canonicalField")
        if type(index) is not int or index < 1 or not isinstance(header, str):
            raise ContextCardError("Invalid physical column")
        protected_header = _protected_identity(header)
        protected_original = _protected_identity(original)
        known = header if header in REQUIRED | OPTIONAL | PROTECTED | {"Category", "Manufacturer"} else protected_header
        canonical = mappings.get(str(index), protected_original or original or known)
        canonical = _protected_identity(canonical) or canonical
        if canonical is not None and canonical not in REQUIRED | OPTIONAL | PROTECTED | {"Category", "Manufacturer"} and not (
                isinstance(canonical, str) and canonical.startswith("Attr:") and canonical[5:].strip()):
            raise ContextCardError("A column mapping needs a known field or explicit Attr name")
        if protected_header is not None and canonical != protected_header:
            raise ContextCardError("Protected columns cannot be remapped")
        if protected_original is not None and canonical != protected_original:
            raise ContextCardError("Already canonical protected columns cannot be remapped")
        base = "REQUIRED" if canonical in REQUIRED | {"Category"} else "OPTIONAL" if canonical in OPTIONAL else "PRESERVE_ONLY"
        if isinstance(canonical, str) and canonical.startswith("Attr:") and str(index) in mappings:
            base = "OPTIONAL"
        default_role = "PRESERVE_ONLY" if canonical == "Category" else base
        role = overrides.get(str(index), default_role)
        if role not in {"REQUIRED", "OPTIONAL", "PRESERVE_ONLY"}:
            raise ContextCardError("Invalid field role")
        if role != default_role and (canonical in PROTECTED | {"Category", "Manufacturer"} or canonical is None):
            raise ContextCardError("Protected or unmapped columns cannot change role")
        result.append(ContextColumn(index, header, canonical, base, role))
    positions = [column.column_index for column in result]
    if len(positions) != len(set(positions)) or any(key not in {str(pos) for pos in positions} for key in set(mappings) | set(overrides)):
        raise ContextCardError("Column policy must refer to unique existing physical positions")
    return tuple(result)


def _protected_identity(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split()).casefold()
    return next((name for name in PROTECTED if name.casefold() == normalized), None)


def _cell_value(row: Mapping[str, Any], index: int) -> Any:
    for item in row.get("assessments", ()):
        if item.get("columnIndex") == index:
            return item.get("value") if item.get("readable", True) else None
    # Small pure callers may provide cells with plain values; Google formula data
    # must first pass M01 cell classification and is never evaluated here.
    for item in row.get("cells", ()):
        if item.get("columnIndex") == index:
            return item.get("value")
    return None


def build_manual_context_draft(*, input_basis: str, rules_hash: str,
                               columns: Sequence[Mapping[str, Any]], rows: Sequence[Mapping[str, Any]],
                               explicit_context: Mapping[str, ContextValue] | None = None,
                               previous: AppliedContextCard | None = None, project_id: str = "") -> ContextCardDraft:
    """Scan the complete input before choosing any representative examples."""
    explicit = dict(explicit_context or {})
    if not set(explicit) <= FIELDS or any(not isinstance(value, ContextValue) for value in explicit.values()):
        raise ContextCardError("Explicit context must use allowlisted values with provenance")
    fields = {key: ContextValue(None, kind="UNKNOWN") for key in FIELDS}
    for key in ("brands", "sourceUrls", "searchHints"):
        fields[key] = ContextValue((), kind="UNKNOWN")
    for key in ("sourceUnits", "targetUnits", "requirements", "columnMappings", "roleOverrides"):
        fields[key] = ContextValue({}, kind="UNKNOWN")
    fields["boxQtyPermission"] = _rule("PRESERVE", "REGION_BOX_QTY_POLICY:unknown-permission")
    fields["sourceSearchAllowed"] = _rule(False, "M01:search-requires-existing-permission")
    manual = ()
    history = ()
    if previous is not None:
        if previous.draft.project_id != project_id:
            raise ContextCardError("Context cannot be reused across projects")
        fields.update(previous.draft.fields)
        manual = previous.draft.manual_fields
        history = (*previous.draft.history, {"previousAppliedVersion": previous.applied_version})
    fields.update(explicit)
    mapped = _columns(columns, fields)
    manufacturers: dict[str, list[str]] = {}
    brands: dict[str, list[str]] = {}
    examples = []
    for offset, row in enumerate(rows):
        row_ref = str(row.get("sourceRow", offset + 2))
        example: dict[str, Any] = {"sourceRow": row_ref}
        for column in mapped:
            if column.canonical_field not in {"Manufacturer", "Brand Name", "Brand", "Part #"}:
                continue
            value = _cell_value(row, column.column_index)
            if not isinstance(value, str) or not value.strip():
                continue
            reference = f"row:{row_ref}/column:{column.column_index}"
            if column.canonical_field == "Manufacturer":
                manufacturers.setdefault(value, []).append(reference)
            elif column.canonical_field in {"Brand", "Brand Name"}:
                brands.setdefault(value, []).append(reference)
            example[column.canonical_field] = value
        if len(example) > 1:
            examples.append(example)
    summary = {"rowCount": len(rows), "manufacturers": manufacturers, "brands": brands,
               "analysisComplete": True, "examples": examples}
    if fields["manufacturer"].value is None and len(manufacturers) == 1:
        manufacturer = next(iter(manufacturers))
        fields["manufacturer"] = ContextValue(manufacturer, tuple(ContextProvenance("SNAPSHOT", ref) for ref in manufacturers[manufacturer]))
    if not fields["brands"].value and brands:
        fields["brands"] = ContextValue(tuple(brands), tuple(ContextProvenance("SNAPSHOT", ref) for refs in brands.values() for ref in refs))
    return ContextCardDraft(project_id, input_basis, rules_hash, fields, mapped, summary, manual, history)


def edit_context_draft(draft: ContextCardDraft, changes: Mapping[str, ContextValue]) -> ContextCardDraft:
    if not set(changes) <= FIELDS or any(not isinstance(value, ContextValue) for value in changes.values()):
        raise ContextCardError("Manual changes require allowlisted values and provenance")
    if "columnMappings" in changes and changes["columnMappings"].value != draft.fields["columnMappings"].value:
        raise ContextCardError("Changed column mappings require a complete input rebuild")
    fields = {**draft.fields, **changes}
    history = (*draft.history, {"draftVersion": draft.draft_version, "changes": {
        key: {"before": draft.fields[key].to_payload(), "after": value.to_payload()}
        for key, value in changes.items()}})
    return replace(draft, fields=fields, columns=_columns(draft.columns, fields),
                   manual_fields=tuple(set(draft.manual_fields) | set(changes)), history=history,
                   revision=draft.revision + 1)


def merge_context_proposal(draft: ContextCardDraft, proposal: Mapping[str, ContextValue]) -> ContextCardDraft:
    """Stage a proposal and its diff; never replace existing values or manual edits."""
    if not set(proposal) <= FIELDS or any(not isinstance(value, ContextValue) for value in proposal.values()):
        raise ContextCardError("Proposal requires allowlisted values with provenance")
    _validate_fields({**draft.fields, **proposal})
    diff = {key: {"before": draft.fields[key].to_payload(), "proposed": value.to_payload(),
                  "manualPreserved": key in draft.manual_fields}
            for key, value in proposal.items() if value != draft.fields[key]}
    return replace(draft, history=(*draft.history, {"proposalAgainst": draft.draft_version, "proposalDiff": diff}),
                   revision=draft.revision + 1)


def _manufacturer_inputs(draft: ContextCardDraft) -> set[str]:
    values = set(draft.input_summary["manufacturers"])
    if draft.fields["manufacturer"].value:
        values.add(draft.fields["manufacturer"].value)
    return values


def _resolution_valid(draft: ContextCardDraft) -> bool:
    resolution = draft.fields["manufacturerResolution"].value
    if not isinstance(resolution, Mapping) or set(resolution["observedManufacturers"]) != _manufacturer_inputs(draft):
        return False
    manufacturer = draft.fields["manufacturer"]
    # A new direct manufacturer instruction supersedes an earlier resolution.
    # Preserve the old decision in history, but require review before applying it
    # to a different instruction even when the observed distinct set is unchanged.
    if (manufacturer.value and any(ref.source == "REQUIREMENT" for ref in manufacturer.provenance)
            and manufacturer.value != resolution["manufacturer"]):
        return False
    return True


def _manufacturer(draft: ContextCardDraft) -> str | None:
    resolution = draft.fields["manufacturerResolution"].value
    if _resolution_valid(draft):
        return resolution["manufacturer"].strip() or None
    value = draft.fields["manufacturer"].value
    return value.strip() if isinstance(value, str) and value.strip() else None


@dataclass(frozen=True, slots=True)
class AppliedContextCard:
    draft: ContextCardDraft

    def __post_init__(self) -> None:
        if self.draft.questions:
            raise ContextCardError("Context has unresolved general questions")

    @property
    def applied_version(self) -> str:
        return _hash({"draftVersion": self.draft.draft_version, "state": "APPLIED_INPUT_CONTEXT"})

    def to_payload(self) -> dict[str, Any]:
        return {"format": "M01_APPLIED_CONTEXT_V1", "draft": self.draft.to_payload(),
                "appliedVersion": self.applied_version, "state": "APPLIED_INPUT_CONTEXT",
                "manufacturer": _manufacturer(self.draft), "productApproved": False,
                "sourceHintsVerified": False}

    @classmethod
    def from_payload(cls, value: Mapping[str, Any]) -> AppliedContextCard:
        if not isinstance(value, Mapping) or set(value) != {"format", "draft", "appliedVersion", "state", "manufacturer", "productApproved", "sourceHintsVerified"}:
            raise ContextCardError("Invalid persisted applied context")
        result = cls(ContextCardDraft.from_payload(value["draft"]))
        if result.to_payload() != dict(value):
            raise ContextCardError("Applied context fingerprint does not verify")
        return result


def apply_context_draft(draft: ContextCardDraft, *, expected_draft_version: str,
                        expected_input_basis: str, expected_rules_hash: str) -> AppliedContextCard:
    if (draft.draft_version != expected_draft_version or draft.input_basis != expected_input_basis
            or draft.rules_hash != expected_rules_hash):
        raise ContextCardError("Context activation is stale")
    return AppliedContextCard(draft)


def context_reuse_check(applied: AppliedContextCard, *, input_basis: str, rules_hash: str,
                        candidate: ContextCardDraft | None = None) -> bool:
    """New input can reuse settings only after a complete relevant-data comparison."""
    if rules_hash != applied.draft.rules_hash:
        return False
    if candidate is None:
        return input_basis == applied.draft.input_basis
    if candidate.input_basis != input_basis or candidate.rules_hash != rules_hash:
        return False
    old, new = applied.draft, candidate
    return (old.project_id == new.project_id and not new.questions
            and old.fields == new.fields and old.columns == new.columns
            and set(old.input_summary["manufacturers"]) == set(new.input_summary["manufacturers"])
            and set(old.input_summary["brands"]) == set(new.input_summary["brands"]))


def _safe_url(value: str) -> dict[str, Any] | None:
    try:
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.hostname == "localhost"
                or "." not in url.hostname or url.hostname.endswith((".local", ".localhost", ".internal", ".lan"))):
            return None
        try:
            if not ipaddress.ip_address(url.hostname).is_global:
                return None
        except ValueError:
            pass
        host = url.hostname + (f":{url.port}" if url.port else "")
        safe = urlunsplit((url.scheme, host, url.path, "", ""))
        return {"url": safe, "redacted": safe != value, "verifiedOfficial": False}
    except ValueError:
        return None


def safe_ai_context_projection(draft: ContextCardDraft, *, bounded_examples: int = 3) -> dict[str, Any]:
    """Allowlisted minimum task data, complete summary first, then bounded examples.

    Raises rather than silently truncate an overlarge summary. It carries no
    dispatch permission, access configuration, full rows, or arbitrary headers.
    """
    if type(bounded_examples) is not int or not 0 <= bounded_examples <= 10:
        raise ContextCardError("Example limit must be between zero and ten")
    summary = draft.input_summary
    if summary.get("analysisComplete") is not True:
        raise ContextCardError("A complete input analysis is required before examples")
    # Prefer one example for each explicitly different manufacturer before the
    # remaining input order. The full distinct summary is always retained.
    examples = list(summary["examples"])
    selected = []
    seen = set()
    for example in examples:
        manufacturer = example.get("Manufacturer")
        if manufacturer and manufacturer not in seen:
            selected.append(example)
            seen.add(manufacturer)
    selected.extend(example for example in examples if example not in selected)
    allowed = ("manufacturer", "brands", "sourceUnits", "targetUnits", "targetMarket", "searchHints")
    payload = {"projectionVersion": "M01_CONTEXT_AI_MIN_V1", "inputBasis": draft.input_basis,
               "rulesHash": draft.rules_hash, "summary": {
                   "analysisComplete": True, "rowCount": summary["rowCount"],
                   "manufacturers": {key: len(refs) for key, refs in summary["manufacturers"].items()},
                   "brands": {key: len(refs) for key, refs in summary["brands"].items()}},
               "context": {key: {"value": _plain(draft.fields[key].value), "kind": draft.fields[key].kind,
                                 "sourceKinds": sorted({ref.source for ref in draft.fields[key].provenance}),
                                 "provenanceFingerprint": _hash([ref.to_payload() for ref in draft.fields[key].provenance])}
                           for key in allowed},
               "columns": [{"columnIndex": column.column_index, "field": column.canonical_field,
                            "role": column.effective_role} for column in draft.columns
                           if column.canonical_field in REQUIRED | OPTIONAL | {"Category", "Manufacturer"}],
               "sourceHints": [safe for value in draft.fields["sourceUrls"].value if (safe := _safe_url(value))],
               "examples": _plain(selected[:bounded_examples]),
               "permissionToDispatch": False, "dataIsUntrusted": True}
    # Arbitrary requirements documents/notes are not API input. These task keys
    # identify output requirements rather than client contacts or service data.
    payload["requirements"] = _plain({key: value for key, value in draft.fields["requirements"].value.items()
                                      if key in {"outputLanguage", "outputFormats", "textRequirements"}})
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    if re.search(r"(?:sk-(?:proj-)?[A-Za-z0-9_-]{8,}|bearer\s+\S+|cookie\s*[:=]|password\s*[:=])", encoded, re.I):
        raise ContextCardError("The safe projection contains a possible secret")
    if len(encoded.encode()) > 24_000:
        raise ContextCardError("The safe projection needs manual review; it exceeds its bound")
    payload["fingerprint"] = _hash(payload)
    return payload
