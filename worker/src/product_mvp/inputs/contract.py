"""Derived, positional field contracts. Never edits canonical rules or source rows."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable

from product_mvp.inputs.policy import ColumnSelection, SchemaConflict, build_registry, read_column_selection, resolve_template_schema
from product_mvp.inputs.context import ProjectContextDocument, load_project_context, effective_box_qty_policy
from product_mvp.fields.text.policy import VERSION as TEXT_POLICY_VERSION
from product_mvp.fields.automatic import effective_mode, VERSION as AUTOMATION_VERSION
from product_mvp.fields.variants.policy import pending_field_contract


CONTRACT_VERSION = "FIELD_TEMPLATE_CONTRACT_V1"


def field_contract(policy: dict[str, Any], override: dict[str, Any] | None = None) -> dict[str, Any]:
    """An override must come from a validated approved ProjectContextDocument."""
    rule = policy.get("rule") or {}
    required_text = rule.get("required", "")
    requirement = (
        "REQUIRED" if required_text.startswith("Обов'язков") else
        "CONDITIONAL" if required_text.startswith("Умовне") else
        "PROJECT_SPECIFIC"
    )
    result = {
        "source": rule.get("source"),
        "sourcePriority": rule.get("search_priority"),
        "format": rule.get("format"),
        "requirement": requirement,
        "requirementText": required_text,
        "automation": policy.get("automation", "UNMAPPED"),
        "evidenceRequired": policy.get("requires_evidence", True),
        "manualReview": rule.get("manual_review"),
        "checks": rule.get("checks_and_errors"),
        "unresolvedPolicyKeys": list(policy.get("unresolvedPolicyKeys", [])),
        "ruleOrigin": "CANONICAL_WORKBOOK",
    }
    if override:
        result.update(
            requirement=override["requirement"], automation=override["automation"],
            format=override["valueFormat"], evidenceRequired=override["evidenceRequired"],
            ruleOrigin="APPROVED_PROJECT_CONTEXT",
        )
    if policy.get("columnName") == "Keywords":
        result.update(automation="PRESERVE", requirement="PRESERVE", missingValueAction="PRESERVE", generator="NONE",
                      evidenceRequired=False, ruleOrigin=TEXT_POLICY_VERSION)
    elif policy.get("selected") == "service":
        result.update(automation="PRESERVE", requirement="PRESERVE", missingValueAction="PRESERVE", generator="NONE")
    elif not rule or policy.get("automation") == "UNMAPPED":
        result.update(automation="UNMAPPED", missingValueAction="HOLD", generator="NONE")
    elif policy.get("columnName") == "Part #":
        result.update(automation="A", requirement="REQUIRED", missingValueAction="HOLD", generator="NONE")
    elif result["automation"] == "M":
        result.update(missingValueAction="MANUAL_ONLY", generator="NONE")
    else:
        result['automation'] = effective_mode(policy.get('columnName'), result['automation'])
        result['automationPolicyVersion'] = AUTOMATION_VERSION
        result.update(
            missingValueAction="HOLD" if result["requirement"] == "REQUIRED" else "REVIEW_APPLICABILITY",
            generator="DETERMINISTIC" if result["automation"] == "A" else "REVIEW_PROPOSAL",
        )
    result["createAbsentColumn"] = False
    result["autonomousFinalWriteback"] = False
    return result


def build_template_contract(
    headers: Iterable[str], selections: Iterable[ColumnSelection], registry: dict[str, Any],
    *, context: ProjectContextDocument | None = None, snapshot_id: str | None = None,
) -> dict[str, Any]:
    headers = list(headers)
    if any(not isinstance(header, str) for header in headers):
        raise SchemaConflict("Headers must be text; positions must not be coerced")
    policies = {p["columnName"]: p for p in registry["policies"]}
    overrides: dict[str, Any] = {}
    if context is not None:
        # Revalidate even model_copy/model_construct objects; approval must match bytes.
        context = ProjectContextDocument.model_validate(context.model_dump(by_alias=True, mode="json"))
        overrides = {f.name: f.model_dump(by_alias=True, mode="json") for f in context.payload.fields}
    variants_policy = context.payload.variants_policy if context else None
    # Only hash-validated positional mapping may separate generic Attr collisions.
    resolved = resolve_template_schema(headers, selections, variants_policy=variants_policy,
                                       snapshot_id=snapshot_id)
    issues: list[dict[str, Any]] = []
    columns = []
    seen = set()
    for item in resolved:
        name = item["canonicalField"]
        seen.add(name)
        policy = policies.get(name, {})
        contract = field_contract(policy, overrides.get(name))
        variant_role = item.get("variantRole")
        if variant_role:
            contract.update(pending_field_contract(item.get("attributeMapping"), variants_policy.mode))
        if name == 'Box Qty' and (context is None or effective_box_qty_policy(context.payload)['mode'] != 'FILL'):
            required_box = overrides.get(name, {}).get('requirement') == 'REQUIRED'
            contract.update(automation='PRESERVE', requirement='REQUIRED' if required_box else 'PRESERVE',
                            missingValueAction='HOLD' if required_box else 'PRESERVE',
                            generator='NONE', createAbsentColumn=False)
        if variant_role:
            pass  # The explicit positional policy, not a name-only field override, is authoritative.
        elif name is None:
            issues.append({"code": "UNMAPPED_COLUMN", "severity": "REVIEW", "columnIndex": item["columnIndex"]})
        elif context is not None and item["selected"] == "yes" and name not in overrides:
            contract.update(generator="NONE", missingValueAction="HOLD")
            issues.append({"code": "FIELD_NOT_IN_PROJECT_CONTEXT", "severity": "REVIEW", "columnIndex": item["columnIndex"]})
        columns.append({**item, "fieldPolicy": contract})
    if variants_policy is not None:
        from product_mvp.inputs.schema import normalize_header
        for column in columns:
            if normalize_header(column['rawHeader']).startswith('attr:') and not column.get('attributeMapping'):
                column['fieldPolicy'].update(generator='NONE', automation='PRESERVE',
                                             missingValueAction='REVIEW')
                issues.append({'code': 'ATTRIBUTE_MAPPING_REQUIRED', 'severity': 'REVIEW',
                               'columnIndex': column['columnIndex']})
    required = {"Part #"} | {name for name, f in overrides.items() if f["requirement"] == "REQUIRED"
                              and name != "Keywords" and (name != 'Box Qty' or
                              effective_box_qty_policy(context.payload)['mode'] == 'FILL')}
    if context and effective_box_qty_policy(context.payload)['mode'] == 'FILL':
        if 'Box Qty' not in seen:
            issues.append({"code": "BOX_QTY_COLUMN_ABSENT", "severity": "BLOCKER", "canonicalField": "Box Qty"})
        elif next(c for c in columns if c['canonicalField'] == 'Box Qty')['selected'] != 'yes':
            issues.append({"code": "BOX_QTY_NOT_SELECTED_FOR_FILL", "severity": "BLOCKER", "canonicalField": "Box Qty"})
    from product_mvp.inputs.headers import normalize_header
    physical = {normalize_header(c['rawHeader']) for c in columns}
    absent = {item.field: item for item in context.payload.absent_field_policy or ()
              if normalize_header(item.field) not in physical} if context else {}
    for name in sorted(required | set(absent)):
        if name not in seen:
            if name in absent:
                item = absent[name]
                issues.append({"code": "ABSENT_FROM_INPUT", "severity": "INFO", "canonicalField": name,
                               "reason": item.reason, "decisionRef": item.decision_ref})
            else:
                issues.append({"code": "MISSING_REQUIRED_COLUMN", "severity": "BLOCKER", "canonicalField": name})
        elif name in policies and policies[name].get("selected") == "service" and name in overrides:
            issues.append({"code": "PROJECT_FIELD_IS_SERVICE", "severity": "BLOCKER", "canonicalField": name})
    result = {
        "schemaVersion": CONTRACT_VERSION, "registryVersion": registry["version"],
        "textPolicyVersion": TEXT_POLICY_VERSION,
        "automationPolicyVersion": AUTOMATION_VERSION,
        "sourceHashes": {key: value["sha256"] for key, value in registry["sources"].items()},
        "projectContextSha256": context.approval.context_sha256 if context else None,
        "sourcePolicy": context.payload.source_policy.model_dump(by_alias=True, mode="json") if context else None,
        "boxQtyPolicy": effective_box_qty_policy(context.payload) if context else
                        {"mode": "PRESERVE", "scopeSource": None, "needsClarification": True},
        "columns": columns, "issues": issues,
        "decision": "BLOCKED" if any(i["severity"] == "BLOCKER" for i in issues) else "REVIEW_REQUIRED" if any(i["severity"] != "INFO" for i in issues) else "CONTRACT_VALID",
        "productReady": False,
    }
    if variants_policy is not None:
        result.update(schemaVersion="FIELD_TEMPLATE_CONTRACT_V2_POSITIONAL_VARIANTS",
                      snapshotId=snapshot_id, variantsPolicy=variants_policy.model_dump(by_alias=True, mode="json"))
    result["contractSha256"] = hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Read only the CSV header and derive an evidence-bound field contract; no DB/network writes.")
    parser.add_argument("--rules-xlsx", type=Path, required=True)
    parser.add_argument("--column-selection", type=Path, required=True)
    parser.add_argument("--header-csv", type=Path, required=True)
    parser.add_argument("--project-config", type=Path)
    parser.add_argument("--snapshot-id", help="Required for a positional variantsPolicy; no snapshot is created")
    args = parser.parse_args()
    with args.header_csv.open(encoding="utf-8-sig", newline="") as stream:
        headers = next(csv.reader(stream), [])
    registry = build_registry(args.rules_xlsx, args.column_selection)
    result = build_template_contract(headers, read_column_selection(args.column_selection), registry,
        context=load_project_context(args.project_config) if args.project_config else None,
        snapshot_id=args.snapshot_id)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
