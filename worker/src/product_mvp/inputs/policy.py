from __future__ import annotations

import csv
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from product_mvp.inputs.contracts import ColumnSelection, SchemaConflict
from product_mvp.inputs.headers import HeaderResolver
from product_mvp.fields.variants.policy import AttributeColumnMapping, VariantPolicy, column_identity


RULE_SHEET = "Правила полів"
GENERAL_RULES_SHEET = "Загальні правила"

RULE_HEADERS: tuple[str, ...] = (
    "№",
    "Група",
    "Поле",
    "Джерело даних",
    "Пріоритет / алгоритм пошуку",
    "Формат",
    "Обов'язковість",
    "Автоматизація",
    "Що система може зробити",
    "Коли потрібна ручна перевірка",
    "Основні перевірки та типові помилки",
    "Підстава",
)

SELECTION_HEADERS: tuple[str, ...] = (
    "selected",
    "columnName",
    "aliases",
    "group",
    "projectCount",
    "headerOccurrences",
    "nonEmptyCells",
    "recommended",
)

UNRESOLVED_POLICY_BY_FIELD: dict[str, tuple[str, ...]] = {
    "Weight": ("weight_basis",),
    "Height": ("dimension_mapping_priority",),
    "Width": ("dimension_mapping_priority",),
    "Length": ("dimension_mapping_priority",),
    "Category": ("taxonomy_version_and_owner",),
    "Google Product Category": ("taxonomy_version_and_owner",),
    "Specification": ("specification_parameter_order",),
}


@dataclass(frozen=True, slots=True)
class WorkbookRule:
    number: Any
    group: str
    field: str
    source: str
    search_priority: str
    format: str
    required: str
    automation_raw: str
    system_action: str
    manual_review: str
    checks_and_errors: str
    basis: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _as_text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _as_nonnegative_int(value: str, column: str, row_number: int) -> int:
    try:
        parsed = int(value or "0")
    except ValueError as exc:
        raise ValueError(f"{column} must be an integer at CSV row {row_number}") from exc
    if parsed < 0:
        raise ValueError(f"{column} must be nonnegative at CSV row {row_number}")
    return parsed


def _split_aliases(value: str) -> tuple[str, ...]:
    if not value.strip():
        return ()
    return tuple(part.strip() for part in re.split(r"[;|]", value) if part.strip())


def read_column_selection(path: Path) -> list[ColumnSelection]:
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        actual_headers = tuple(reader.fieldnames or ())
        missing = [header for header in SELECTION_HEADERS if header not in actual_headers]
        if missing:
            raise ValueError(f"Column selection CSV is missing headers: {missing}")

        selections: list[ColumnSelection] = []
        for row_number, row in enumerate(reader, start=2):
            selected = _as_text(row.get("selected")).casefold()
            if selected not in {"yes", "service"}:
                raise ValueError(
                    f"selected must be yes or service at CSV row {row_number}, got {selected!r}"
                )

            column_name = _as_text(row.get("columnName"))
            if not column_name:
                raise ValueError(f"columnName is empty at CSV row {row_number}")

            selections.append(
                ColumnSelection(
                    selected=selected,
                    column_name=column_name,
                    aliases=_split_aliases(_as_text(row.get("aliases"))),
                    group=_as_text(row.get("group")),
                    project_count=_as_nonnegative_int(
                        _as_text(row.get("projectCount")), "projectCount", row_number
                    ),
                    header_occurrences=_as_nonnegative_int(
                        _as_text(row.get("headerOccurrences")),
                        "headerOccurrences",
                        row_number,
                    ),
                    non_empty_cells=_as_nonnegative_int(
                        _as_text(row.get("nonEmptyCells")), "nonEmptyCells", row_number
                    ),
                    recommended=_as_text(row.get("recommended")),
                )
            )

    if not selections:
        raise ValueError("Column selection CSV contains no policies")
    if not any(item.selected == "yes" and item.column_name == "Part #" for item in selections):
        raise ValueError("Column selection must contain selected=yes for exact Part #")
    return selections


def read_workbook(path: Path) -> tuple[list[WorkbookRule], list[list[Any]]]:
    # Imported lazily so pure policy tests can run without optional workbook tooling.
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=False)
    try:
        missing_sheets = [
            name for name in (RULE_SHEET, GENERAL_RULES_SHEET) if name not in workbook.sheetnames
        ]
        if missing_sheets:
            raise ValueError(f"Rules workbook is missing sheets: {missing_sheets}")

        rule_sheet = workbook[RULE_SHEET]
        row_iter = rule_sheet.iter_rows(values_only=True)
        try:
            raw_headers = next(row_iter)
        except StopIteration as exc:
            raise ValueError(f"Sheet {RULE_SHEET!r} is empty") from exc

        actual_headers = tuple(_as_text(value) for value in raw_headers)
        header_index = {header: index for index, header in enumerate(actual_headers)}
        missing_headers = [header for header in RULE_HEADERS if header not in header_index]
        if missing_headers:
            raise ValueError(f"Rules workbook is missing headers: {missing_headers}")

        rules: list[WorkbookRule] = []
        for values in row_iter:
            if not any(value is not None and _as_text(value) for value in values):
                continue

            def cell(header: str) -> Any:
                index = header_index[header]
                return values[index] if index < len(values) else None

            field = _as_text(cell("Поле"))
            if not field:
                continue
            rules.append(
                WorkbookRule(
                    number=cell("№"),
                    group=_as_text(cell("Група")),
                    field=field,
                    source=_as_text(cell("Джерело даних")),
                    search_priority=_as_text(cell("Пріоритет / алгоритм пошуку")),
                    format=_as_text(cell("Формат")),
                    required=_as_text(cell("Обов'язковість")),
                    automation_raw=_as_text(cell("Автоматизація")),
                    system_action=_as_text(cell("Що система може зробити")),
                    manual_review=_as_text(cell("Коли потрібна ручна перевірка")),
                    checks_and_errors=_as_text(
                        cell("Основні перевірки та типові помилки")
                    ),
                    basis=_as_text(cell("Підстава")),
                )
            )

        general_sheet = workbook[GENERAL_RULES_SHEET]
        general_rules = [
            [value for value in row]
            for row in general_sheet.iter_rows(values_only=True)
            if any(value is not None and _as_text(value) for value in row)
        ]
    finally:
        workbook.close()

    if not rules:
        raise ValueError(f"Sheet {RULE_SHEET!r} contains no field rules")
    return rules, general_rules


def normalize_automation(value: str) -> str:
    compact = (
        value.upper()
        .replace(" ", "")
        .replace("\\", "/")
        .replace("＋", "+")
    )
    mapping = {
        "A": "A",
        "S": "S",
        "M": "M",
        "A/S": "A/S",
        "S/A": "A/S",
        "A+S": "A/S",
        "S+A": "S+A",
    }
    try:
        return mapping[compact]
    except KeyError as exc:
        raise ValueError(f"Unsupported A/S/M classification: {value!r}") from exc


def find_rule(selection: ColumnSelection, rules: Iterable[WorkbookRule]) -> WorkbookRule | None:
    rules_list = list(rules)
    for rule in rules_list:
        if rule.field == selection.column_name:
            return rule

    if selection.column_name.startswith("Attr:"):
        for rule in rules_list:
            if rule.field in {"Attr:", "Attr:*"}:
                return rule
    return None


def resolve_template_header(
    raw_header: str,
    selections: Iterable[ColumnSelection],
) -> ColumnSelection | None:
    """Resolve one existing header; exact registry rows always beat aliases/wildcards."""

    selection_list = list(selections)
    exact = [item for item in selection_list if item.column_name == raw_header]
    if len(exact) > 1:
        raise SchemaConflict(f"Duplicate registry definition for header {raw_header!r}")
    if exact:
        return exact[0]

    alias_matches = [item for item in selection_list if raw_header in item.aliases]
    if len(alias_matches) > 1:
        raise SchemaConflict(
            f"Header alias {raw_header!r} maps to multiple fields: "
            f"{sorted(item.column_name for item in alias_matches)}"
        )
    if alias_matches:
        return alias_matches[0]

    if raw_header.startswith("Attr:"):
        wildcard = [item for item in selection_list if item.column_name == "Attr:"]
        if len(wildcard) > 1:
            raise SchemaConflict("Multiple generic Attr: policies exist")
        if wildcard:
            return wildcard[0]
    return None


def resolve_template_schema(
    headers: Iterable[str],
    selections: Iterable[ColumnSelection],
    *, variants_policy: VariantPolicy | None = None, snapshot_id: str | None = None,
    intake_attributes: Iterable[Any] = (),
) -> list[dict[str, Any]]:
    """Map columns without writes. Explicit Attr mappings are positional only.

    A policy here describes schema, not authorization. The field-contract caller
    must validate its containing ProjectContextDocument before applying it.
    Legacy callers retain all collision guards and output keys.
    """

    headers = list(headers)
    selection_list = list(selections)
    mapped_attributes = {}
    # Intake may describe positional Attr columns before a DB snapshot ID exists.
    # These hints grant no FILL/A authority; that still needs a signed runtime policy.
    intake = [AttributeColumnMapping.model_validate(a.model_dump(by_alias=True) if isinstance(a, AttributeColumnMapping) else a)
              for a in intake_attributes]
    if intake:
        if variants_policy is not None or len({a.column_index for a in intake}) != len(intake):
            raise SchemaConflict('Ambiguous positional intake mappings')
        if any(a.column_index > len(headers) or headers[a.column_index - 1] != a.raw_header for a in intake):
            raise SchemaConflict('Intake Attr column missing or changed')
        mapped_attributes = {a.column_index: a for a in intake}
    if variants_policy is not None:
        try:
            variants_policy = VariantPolicy.model_validate(variants_policy.model_dump(by_alias=True))
            variants_policy.validate_headers(headers, snapshot_id)
        except (ValueError, AttributeError) as exc:
            raise SchemaConflict(str(exc)) from exc
        mapped_attributes = {a.column_index: a for a in variants_policy.attributes}
    resolved: list[dict[str, Any]] = []
    # Same conservative normalization as Google intake; no fuzzy auto-mapping.

    resolver = HeaderResolver(selection_list)
    canonical_positions: dict[str, list[int]] = {}
    for column_index, raw_header in enumerate(headers, start=1):
        match = resolver.resolve(raw_header)
        canonical = match.canonical_field if match else None
        attribute = mapped_attributes.get(column_index)
        if attribute is not None and canonical is not None and not canonical.startswith("Attr:"):
            raise SchemaConflict("An Attr mapping cannot override a non-Attr registry field")
        if (variants_policy is not None and column_index == variants_policy.variants_column_index
                and canonical not in (None, "Variants")):
            raise SchemaConflict("Variants mapping cannot override another registry field")
        if canonical is not None and attribute is None:
            canonical_positions.setdefault(canonical, []).append(column_index)
        resolved.append(
            {
                "columnIndex": column_index,
                "rawHeader": raw_header,
                "canonicalField": canonical,
                "selected": match.selection_mode if match else "unmapped",
            }
        )
        if attribute is not None and intake:
            resolved[-1]['canonicalField'] = canonical or 'Attr:'
            resolved[-1]['intakeAttributeMapping'] = attribute.model_dump(by_alias=True, mode='json')
        if variants_policy is not None:
            resolved[-1]["columnId"] = column_identity(snapshot_id, column_index, raw_header)
            resolved[-1]["attributeMapping"] = attribute.model_dump(by_alias=True) if attribute else None
            resolved[-1]["variantRole"] = ("ATTRIBUTE" if attribute else "ANCHOR_LIST"
                if column_index == variants_policy.variants_column_index else None)
            if attribute is not None:
                # This is a positional contract, NOT a new name-keyed runtime field.
                resolved[-1]["canonicalField"] = canonical or "Attr:"

    collisions = {
        field: positions
        for field, positions in canonical_positions.items()
        if len(positions) > 1
    }
    if collisions:
        raise SchemaConflict(
            f"Duplicate or alias-colliding template columns require manual mapping: {collisions}"
        )
    return resolved


def _effective_flags(selection: ColumnSelection, rule: WorkbookRule | None) -> dict[str, Any]:
    if selection.selected == "service" or selection.column_name == "Keywords":
        return {
            "automation": "PRESERVE",
            "effective_action": "READ_PRESERVE_NO_AI_WRITE",
            "can_read": True,
            "can_propose": False,
            "ai_write_allowed": False,
            "human_write_allowed": False,
            "copy_on_snapshot": True,
            "promotion_requires_approval": False,
            "requires_review": False,
            "can_write_after_approval": False,
            "immutable": True,
            "requires_evidence": False,
            "hold": False,
        }

    if rule is None:
        return {
            "automation": "UNMAPPED",
            "effective_action": "UNMAPPED_HOLD",
            "can_read": True,
            "can_propose": False,
            "ai_write_allowed": False,
            "human_write_allowed": False,
            "copy_on_snapshot": True,
            "promotion_requires_approval": True,
            "requires_review": True,
            "can_write_after_approval": False,
            "immutable": True,
            "requires_evidence": True,
            "hold": True,
        }

    automation = normalize_automation(rule.automation_raw)
    if selection.column_name == "Part #":
        return {
            "automation": "A",
            "effective_action": "IMMUTABLE_INPUT",
            "can_read": True,
            "can_propose": False,
            "ai_write_allowed": False,
            "human_write_allowed": False,
            "copy_on_snapshot": True,
            "promotion_requires_approval": False,
            "requires_review": False,
            "can_write_after_approval": False,
            "immutable": True,
            "requires_evidence": False,
            "hold": False,
        }

    if automation == "A":
        return {
            "automation": automation,
            "effective_action": "AUTOMATIC_DRAFT_AFTER_PREREQUISITES",
            "can_read": True,
            "can_propose": True,
            "ai_write_allowed": True,
            "human_write_allowed": True,
            "copy_on_snapshot": True,
            "promotion_requires_approval": True,
            "requires_review": False,
            "can_write_after_approval": True,
            "immutable": False,
            "requires_evidence": True,
            "hold": False,
        }
    if automation == "S":
        return {
            "automation": automation,
            "effective_action": "REVIEW_PROPOSAL",
            "can_read": True,
            "can_propose": True,
            "ai_write_allowed": True,
            "human_write_allowed": True,
            "copy_on_snapshot": True,
            "promotion_requires_approval": True,
            "requires_review": True,
            "can_write_after_approval": True,
            "immutable": False,
            "requires_evidence": True,
            "hold": False,
        }
    if automation == "M":
        return {
            "automation": automation,
            "effective_action": "MANUAL_ONLY",
            "can_read": True,
            "can_propose": False,
            "ai_write_allowed": False,
            "human_write_allowed": True,
            "copy_on_snapshot": True,
            "promotion_requires_approval": True,
            "requires_review": True,
            "can_write_after_approval": False,
            "immutable": False,
            "requires_evidence": True,
            "hold": False,
        }
    if automation == "A/S":
        return {
            "automation": automation,
            "effective_action": "AUTOMATIC_WITH_REVIEW",
            "can_read": True,
            "can_propose": True,
            "ai_write_allowed": True,
            "human_write_allowed": True,
            "copy_on_snapshot": True,
            "promotion_requires_approval": True,
            "requires_review": True,
            "can_write_after_approval": True,
            "immutable": False,
            "requires_evidence": True,
            "hold": False,
        }
    if automation == "S+A":
        return {
            "automation": automation,
            "effective_action": "MEDIA_WITH_HUMAN_MATCH_APPROVAL",
            "can_read": True,
            "can_propose": True,
            "ai_write_allowed": True,
            "human_write_allowed": True,
            "copy_on_snapshot": True,
            "promotion_requires_approval": True,
            "requires_review": True,
            "can_write_after_approval": True,
            "immutable": False,
            "requires_evidence": True,
            "hold": False,
        }
    raise AssertionError(f"Unhandled automation mode {automation}")


def alias_collisions(selections: Iterable[ColumnSelection]) -> dict[str, list[str]]:
    owners: dict[str, set[str]] = {}
    for selection in selections:
        for name in (selection.column_name, *selection.aliases):
            owners.setdefault(name.casefold(), set()).add(selection.column_name)
    return {
        alias: sorted(fields)
        for alias, fields in owners.items()
        if len(fields) > 1
    }


def build_registry(
    rules_path: Path,
    selection_path: Path,
    *,
    strict: bool = True,
) -> dict[str, Any]:
    rules_sha256 = sha256_file(rules_path)
    selection_sha256 = sha256_file(selection_path)
    rules, general_rules = read_workbook(rules_path)
    selections = read_column_selection(selection_path)
    collisions = alias_collisions(selections)

    policies: list[dict[str, Any]] = []
    unmatched_yes: list[str] = []
    for selection in selections:
        rule = find_rule(selection, rules) if selection.selected == "yes" else None
        if selection.selected == "yes" and rule is None:
            unmatched_yes.append(selection.column_name)
        policies.append(
            {
                "selected": selection.selected,
                "columnName": selection.column_name,
                "aliases": list(selection.aliases),
                "group": selection.group,
                "projectCount": selection.project_count,
                "headerOccurrences": selection.header_occurrences,
                "nonEmptyCells": selection.non_empty_cells,
                "recommended": selection.recommended,
                "canonicalField": rule.field if rule else None,
                "unresolvedPolicyKeys": list(
                    UNRESOLVED_POLICY_BY_FIELD.get(selection.column_name, ())
                ),
                **_effective_flags(selection, rule),
                "rule": rule.to_dict() if rule else None,
            }
        )

    if strict and unmatched_yes:
        raise ValueError(f"Selected yes fields are missing canonical rules: {unmatched_yes}")
    if strict and collisions:
        raise ValueError(f"Alias collisions require manual schema confirmation: {collisions}")

    version = f"rules-{rules_sha256[:12]}-selection-{selection_sha256[:12]}"
    return {
        "version": version,
        "sources": {
            "rules": {"path": str(rules_path), "sha256": rules_sha256},
            "columnSelection": {
                "path": str(selection_path),
                "sha256": selection_sha256,
            },
        },
        "sheets": {
            "fieldRules": RULE_SHEET,
            "generalRules": GENERAL_RULES_SHEET,
        },
        "summary": {
            "workbookRuleCount": len(rules),
            "selectionRowCount": len(selections),
            "yesCount": sum(item.selected == "yes" for item in selections),
            "serviceCount": sum(item.selected == "service" for item in selections),
            "unmatchedYes": unmatched_yes,
            "aliasCollisions": collisions,
        },
        "globalSafety": {
            "explicitProjectInstructionOverridesCanonicalRules": True,
            "serviceWriteAllowed": False,
            "manualGenerationAllowed": False,
            "createAbsentColumns": False,
            "autonomousFinalWriteback": False,
            "unsupportedFactsAllowed": False,
            "partNumberImmutable": True,
            "customerPlaceholderPhysicalAssetRequired": False,
            "readyRequiresAllEightGates": True,
            "unresolvedPoliciesRequireHoldOrApprovedWaiver": sorted(
                {
                    policy
                    for policies_for_field in UNRESOLVED_POLICY_BY_FIELD.values()
                    for policy in policies_for_field
                }
            ),
        },
        "generalRules": general_rules,
        "policies": policies,
    }


def write_registry(path: Path, registry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    temporary_path.write_text(
        json.dumps(registry, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(path)
