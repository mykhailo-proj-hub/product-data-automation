"""Revision-aware projection of human PDF decisions, not a final export gate."""
from decimal import Decimal, InvalidOperation
import re

from product_mvp.operator.store import OperatorStoreError
from product_mvp.fields.measurements.policy import convert, rounded, source_number, decimal_text, POLICY as MEASUREMENT_POLICY
from product_mvp.fields.box_qty import effective_scope as box_qty_scope


PDF_FIELDS = {"Specification", "Weight", "Length", "Width", "Height", "Model #", "Unit of Measure", "Box Qty"}
DIMENSIONS = {"Length", "Width", "Height"}
UNITS = {"Weight": {"lb", "kg", "g"}, "Length": {"in", "cm", "mm"},
         "Width": {"in", "cm", "mm"}, "Height": {"in", "cm", "mm"}}


def mapping_options(report, fields):
    return [{"columnIndex": c["columnIndex"], "fieldName": c["fieldName"]}
            for c in report.get("inputColumns", [])
            if c.get("selection") == "yes" and c.get("automation") not in {"M", "PRESERVE", "UNMAPPED"}
            and c.get("canPropose") is True and c.get("immutable") is not True
            and c.get("fieldName") in PDF_FIELDS and c.get("fieldName") in (fields or {})
            and (c.get('fieldName') != 'Box Qty' or box_qty_scope(report.get('boxQtyPolicy')) == 'FILL')
            and fields[c["fieldName"]]["automation"] != "M"]


def validate_mapping(target, mapping):
    if not isinstance(mapping, dict) or set(mapping) != {"fieldName", "columnIndex", "unit", "basis"}:
        raise OperatorStoreError("PDF approval needs fieldName, columnIndex, unit and basis")
    if mapping["basis"] != "PRODUCT" or type(mapping["columnIndex"]) is not int:
        raise OperatorStoreError("Only explicitly confirmed product facts may be mapped")
    if {k: mapping[k] for k in ("columnIndex", "fieldName")} not in target.get("mappingOptions", []):
        raise OperatorStoreError("PDF destination is absent, manual, service or unknown")
    field = mapping["fieldName"]
    if not isinstance(mapping["unit"], str) or mapping["unit"] not in UNITS.get(field, {""}):
        raise OperatorStoreError("Explicit supported source unit required; do not guess units")


def normalized_value(field, raw, unit):
    if field not in UNITS and field != "Box Qty":
        return raw
    # Parse the complete number; never erase qualifiers or ranges.
    try:
        number = source_number(raw)
        if field == "Box Qty":
            return str(int(number)) if number == number.to_integral_value() else None
        result = convert(decimal_text(number), unit)
        if result['unit'] != ('lb' if field == 'Weight' else 'in'):
            return None
        return result['value']
    except (InvalidOperation, KeyError, ValueError):
        return None


def project_fallback_decisions(report):
    """Use only current sealed decisions. Rejection/staleness withdraws projection."""
    targets = report.get("reviewTargets", {})
    current = report.get("currentDecisions", {})
    for row in report["rows"]:
        if "fallback" not in row:
            continue
        result = {"status": "REVIEW", "approvedClaims": [], "approvedMeasurements": [], "fieldCandidates": [],
                  "readyForExport": False, "reviewRevision": report["reviewRevision"]}
        row["fallbackResolution"] = result
        if any(f.get("claimStatus") == "CONFLICT" for f in row.get("fields", [])) or row.get("status") == "HOLD":
            result.update(status="HOLD", reason="UNRESOLVED_SOURCE_CONFLICT")
            row["status"] = "HOLD"
            continue
        if not row.get("fallbackGate", {}).get("eligible"):
            result["reason"] = "FALLBACK_CAPTURE_NOT_CURRENT"
            continue
        blocked = any(e["action"] in {"STOP", "REJECT"} and targets[k]["kind"] in {"RUN", "ROW"}
                      and targets[k]["rowId"] in (None, row["rowId"]) for k, e in current.items())
        if blocked:
            result["reason"] = "OPERATOR_STOP_OR_REJECTION"
            continue
        source_key = next((k for k, t in targets.items() if t["kind"] == "PDF_SOURCE" and t["rowId"] == row["rowId"]), None)
        source = current.get(source_key, {})
        if source.get("action") != "APPROVE" or not targets[source_key]["canApprove"]:
            result["reason"] = "EXACT_PDF_APPLICABILITY_NOT_APPROVED"
            continue
        claims, candidates = [], []
        conflicts = False
        for key, target in targets.items():
            event = current.get(key, {})
            if target["kind"] != "PDF_CELL" or target["rowId"] != row["rowId"] or event.get("action") != "APPROVE" or not target["canApprove"]:
                continue
            mapping = event.get("pdfMapping")
            try:
                validate_mapping(target, mapping)
            except OperatorStoreError:
                continue
            cell = row["fallback"]["scopedTableRow"]["candidateCells"][target["position"]]
            field, raw = mapping["fieldName"], cell["value"]
            value = normalized_value(field, raw, mapping["unit"])
            if field in UNITS and re.search(r"\b(approx|approximate|shipping|package|packaged|carton)\b", cell["header"], re.I):
                value = None  # Header qualifiers are evidence too; never silently erase them.
            proof = {"runId": report["runId"], "sourceSha256": row["fallback"]["sourceSha256"],
                     "sourceUrl": row["fallback"]["sourceUrl"], "page": cell["page"],
                     "table": cell["table"], "row": cell["row"], "column": cell["column"],
                     "header": cell["header"], "rawValue": raw, "mapping": mapping,
                     "sourceDecisionId": source["decisionId"], "cellDecisionId": event["decisionId"],
                     "reviewRevision": report["reviewRevision"]}
            claim = {"name": field, "columnIndex": mapping["columnIndex"], "value": raw,
                     "sourceUnit": mapping["unit"], "claimScope": "EXACT_VARIANT",
                     "claimStatus": "SUPPORTED_CURRENT", "provenance": proof}
            claims.append(claim)
            for other in row.get("fields", []):
                if other.get("name") == field:
                    same = str(other.get('value')) == str(value)
                    if field in UNITS and value is not None:
                        try:
                            same = Decimal(str(other.get('value'))) == Decimal(value)
                        except InvalidOperation:
                            same = False
                    if not same:
                        conflicts = True
            same_destination = [c for c in candidates if c["columnIndex"] == mapping["columnIndex"]]
            if same_destination and field != "Specification":
                conflicts = True  # Multiple PDF columns do not silently overwrite.
            if field == "Specification" and any(c["parameter"] == cell["header"] and c["value"] != value for c in same_destination):
                conflicts = True
            candidates.append({"name": field, "columnIndex": mapping["columnIndex"],
                               "parameter": cell["header"] if field == "Specification" else None,
                               "value": value, "rawValue": raw, "provenance": proof,
                               "status": "REVIEW" if value is None else "APPROVED_EVIDENCE_CANDIDATE",
                               "reviewRequired": True})
        if conflicts:
            result.update(status="HOLD", reason="UNRESOLVED_SOURCE_CONFLICT")
            row["status"] = "HOLD"
            continue
        dimensions = [c for c in candidates if c["name"] in DIMENSIONS]
        # Preserve approved partial measurements as atomic source evidence, NOT
        # as ready Length/Width/Height. Original PDF axis labels must remain
        # explicit; the PHYSICAL path later chooses a supported product rule.
        partial_measurements = []
        if 0 < len(dimensions) < 3:
            for c in dimensions:
                if c['value'] is None:
                    continue
                proof = c['provenance']
                partial_measurements.append({
                    'name': 'Specification',
                    'value': {'parameter': proof['header'], 'value': c['value'] + ' in'},
                    'claimScope': 'EXACT_VARIANT', 'claimStatus': 'SUPPORTED_CURRENT', 'reviewRequired': False,
                    'method': 'APPROVED_PARTIAL_PDF_MEASUREMENT',
                    'sourceUrl': proof['sourceUrl'], 'sourceSha256': proof['sourceSha256'],
                    'excerpt': f"page={proof['page']};table={proof['table']};row={proof['row']};column={proof['column']}: {proof['header']}: {c['rawValue']}",
                    'provenance': proof})
        if dimensions:
            if len(dimensions) != 3 or {c["name"] for c in dimensions} != DIMENSIONS or any(c["value"] is None for c in dimensions):
                for c in dimensions:
                    c.update(value=None, status="REVIEW", reason="THREE_PRODUCT_DIMENSIONS_REQUIRED")
            else:
                sorted_dimensions = sorted(dimensions, key=lambda c: Decimal(c["value"]), reverse=True)
                destinations = {c["name"]: c["columnIndex"] for c in dimensions}
                # Copy first: output order must retain the original cell provenance.
                ordered = [dict(c) for c in sorted_dimensions]
                for name, original in zip(("Length", "Width", "Height"), ordered):
                    destination = next(c for c in dimensions if c["name"] == name)
                    destination.update(value=original["value"], rawValue=original["rawValue"],
                                       provenance={**original["provenance"], "transformation": "SORT_DESCENDING_PRODUCT_INCHES"},
                                       columnIndex=destinations[name])
        # Only normalized, complete values enter the downstream claim projection.
        # Raw approval of one source dimension is not yet approval of Length.
        for c in candidates:
            if c['name'] in UNITS and c['value'] is not None:
                c['provenance'] = {**c['provenance'], 'unroundedValue': c['value'],
                                   'measurementPolicy': MEASUREMENT_POLICY.copy()}
                try:
                    c['value'] = rounded(c['name'], c['value'])
                except ValueError as exc:
                    c.update(value=None, status='REVIEW', reason=str(exc))
        if dimensions and any(c['value'] is None for c in dimensions):
            for c in dimensions:
                c.update(value=None, status='REVIEW', reason=c.get('reason', 'THREE_PRODUCT_DIMENSIONS_REQUIRED'))
        approved = [{"name": c["name"], "columnIndex": c["columnIndex"], "value": c["value"],
                     "parameter": c["parameter"], "claimScope": "EXACT_VARIANT", "claimStatus": "SUPPORTED_CURRENT",
                     "provenance": c["provenance"]} for c in candidates if c["value"] is not None]
        result.update(status="PARTIAL_APPROVED" if approved else "REVIEW", approvedClaims=approved,
                      approvedMeasurements=partial_measurements,
                      reviewedCells=claims, fieldCandidates=candidates,
                      reason="OTHER_ROW_GATES_REMAIN" if approved else "PDF_MAPPING_OR_NORMALIZATION_REQUIRES_REVIEW")
    if any(row.get("status") == "HOLD" for row in report["rows"]):
        report["status"] = "HOLD"
    return report
