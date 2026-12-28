"""Revision-bound review. No customer writeback, evidence promotion or export."""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from product_mvp.operator.source_review import digest
from product_mvp.operator.store import OperatorConflictError, OperatorStoreError
from product_mvp.operator.fallback_resolution import mapping_options, validate_mapping, project_fallback_decisions
from product_mvp.fields.automatic import VERSION as AUTOMATION_VERSION, effective_fields, decisions as automatic_decisions
from product_mvp.fields.box_qty import effective_scope as box_qty_scope
from product_mvp.fields.accessories.resolver import resolve as resolve_accessories, VERSION as ACCESSORIES_VERSION
from product_mvp.fields.text.preparation import build_prepared_texts


def review_envelope(report: dict[str, Any], current_context_hash: str | None, context_fields: dict[str, Any] | None = None, *, variant_object_proof=None) -> dict[str, Any]:
    report = deepcopy(report)
    report.pop("decisions", None)
    report.pop("createdAt", None)
    report.pop('variantResolution', None)
    report.pop('textBrandRules', None)
    report.pop('textBrandRulesBinding', None)
    report.pop('photoSelection', None)
    report.pop('mediaCollectionCompleteness', None)
    report.pop('unresolvedImageRows', None)
    report.pop('raisedRequiredFields', None)
    report.pop('reviewQueue', None)
    report.pop('sourceConflicts', None)
    report.pop('finalSourceBinding', None)
    report.pop('finalSourceOptions', None)
    report.pop('rowResolutionDigest', None)
    report.pop('emptySourceSummary', None)
    # Read-model projections are rebuilt, never part of raw evidence or trusted
    # after a caller edits them. Version changes invalidate previous approvals.
    for row in report.get('rows', []):
        row.pop('unconfirmedInventoryPins', None)
        row.pop('emptySourceRoute', None)
        row.pop('emptySourceFields', None)
        row.pop('rowNotFound', None)
        row.pop('canMarkNotFound', None)
        row.pop('notFoundRevision', None)
        row.pop('rowLeaveEmpty', None)
        row.pop('canLeaveEmpty', None)
        row.pop('leaveEmptyRevision', None)
        row.pop('optionalOmissions', None)
        row.pop('automaticFields', None)
        row.pop('boxQtyInputReview', None)
        row.pop('accessoriesResolution', None)
        row.pop('variantFields', None)
        row.pop('preparedTextFields', None)
    if context_fields is not None:
        context_fields = effective_fields(context_fields)
    context_current = bool(current_context_hash and report.get("context", {}).get("sha256") == current_context_hash)
    from product_mvp.operator.variant_handoff import resolve_current
    if report.get('reportKind') != 'FINAL_REVIEW' and report.get('variantsPolicy'):
        # No review decisions at this stage: revision binds the unvetoed proposal.
        report.pop('currentDecisions', None)
        report.pop('reviewRevision', None)
        report.pop('reviewTargets', None)
        report['variantResolution'] = resolve_current(report, context_current=context_current)
    from product_mvp.operator.variant_object_proof import context_for, identity_fact, VERSION as VARIANT_VERSION, REASON as VARIANT_REASON
    from product_mvp.collection.variant_object import tagged as variant_tagged
    variant_context = context_for(report,variant_object_proof)
    targets: dict[str, Any] = {}

    def add(kind: str, row: str | None, index: int, label: str, value: Any, eligible: bool):
        key = digest([row, kind, index])
        targets[key] = {"kind": kind, "rowId": row, "position": index, "label": label,
                        "value": value, "canApprove": eligible and context_current,
                        "canCorrect": kind in {"FIELD", "PDF_CELL"} and label != "Part #"
                        and not (label == 'Box Qty' and box_qty_scope(report.get('boxQtyPolicy')) != 'FILL')
                        and (context_fields is None or kind == "PDF_CELL" or label in context_fields and context_fields[label]["automation"] != "M"),
                        "approvalBlockReason": None if eligible and context_current else "STALE_CONTEXT" if not context_current else "EVIDENCE_REQUIRES_RESOLUTION"}

    # Run and row targets support STOP/REJECT, never bulk approval of their children.
    add("RUN", None, 0, report["runId"], None, False)
    seen = set()
    for row in report["rows"]:
        row_id = row.get("rowId")
        if not row_id or row_id in seen:
            raise OperatorStoreError("Review requires unique stable row IDs")
        seen.add(row_id)
        add("ROW", row_id, 0, row.get("partNumber", row_id), None, False)
        if row.get('identityStatus') == 'EXACT' and row.get('sourceSha256'):
            add('IDENTITY', row_id, 0, 'Exact Part # / variant', row.get('partNumber'),
                identity_fact(row) is None or variant_context is not None and variant_context.identity(report,row))
            if identity_fact(row) is not None:
                target=targets[digest([row_id,'IDENTITY',0])]
                target.update(variantObjectPolicyVersion=VARIANT_VERSION,variantObjectProofSha256=variant_context.sha256)
                if not target['canApprove']:target['approvalBlockReason']=VARIANT_REASON
        fields = row.get("fields", [])
        for cid, decision in report.get('variantResolution', {}).get('fields', {}).get(row_id, {}).items():
            add('VARIANT_FIELD', row_id, decision['columnIndex'], decision['rawHeader'], decision['value'], False)
            targets[digest([row_id, 'VARIANT_FIELD', decision['columnIndex']])].update(columnId=cid)
        if report.get('reportKind') != 'FINAL_REVIEW' and (
                context_fields and 'Accessories' in context_fields
                or any(f.get('name') == 'Accessories' for f in fields)):
            resolution = resolve_accessories(row, report.get('sourcePolicy'))
            row['accessoriesResolution'] = resolution
            policy = (context_fields or {}).get('Accessories', {})
            columns = [c for c in report.get('inputColumns', []) if c.get('fieldName') == 'Accessories']
            allowed = (policy.get('automation') == 'S' and resolution['status'] == 'RESOLVED'
                       and not any(c.get('selection') != 'yes' or c.get('immutable') for c in columns))
            add('ACCESSORIES', row_id, 0, 'Accessories', resolution['value'], allowed)
            targets[digest([row_id, 'ACCESSORIES', 0])]['proofSha256'] = resolution['proofSha256']
        conflicting_names = {f.get("name") for f in fields if f.get("claimStatus") == "CONFLICT"
                             and not (f.get('name') == 'Box Qty' and box_qty_scope(report.get('boxQtyPolicy')) != 'FILL')}
        if conflicting_names:
            # Derived safety state, not an operator decision or a rewrite of evidence.
            row.setdefault("storedStatus", row.get("status", "REVIEW"))
            row["status"] = "HOLD"
            row["holdReasons"] = ["UNRESOLVED_EVIDENCE_CONFLICT"]
            report["status"] = "HOLD"
        dimensions = {f.get("name") for f in fields if f.get("claimStatus") == "SUPPORTED_CURRENT" and f.get("claimScope") == "EXACT_VARIANT"}
        for i, field in enumerate(fields):
            if report.get('reportKind') == 'FINAL_REVIEW':
                add('FINAL_FIELD', row_id, i, field.get('name', ''), field.get('value'),
                    bool(field.get('finalEligible')) and not field.get('optionalOmission')
                    and not field.get('emptySource') and not field.get('valueNotConfirmed'))
                if field.get('valueNotConfirmed') and field.get('finalEligible'):
                    from product_mvp.operator.unconfirmed import reason_text
                    targets[digest([row_id, 'FINAL_FIELD', i])].update(
                        valueNotConfirmed=True, reasonCode=field['reviewReason'], actorKind='SYSTEM',
                        approvalBlockReason='VALUE_NOT_CONFIRMED', reasonText=reason_text(field['name']))
                if field.get('emptySource'):
                    targets[digest([row_id, 'FINAL_FIELD', i])].update(
                        emptySource=True, reasonCode=field.get('finalProof', {}).get('exception', {}).get('reasonCode'),
                        notices=deepcopy(field.get('finalProof', {}).get('notices', [])))
                final_proof = field.get('finalProof') or {}
                if final_proof.get('method') == 'FINAL_NAME_ONLY_DESCRIPTION':
                    targets[digest([row_id, 'FINAL_FIELD', i])]['nameOnlyDescription'] = True
                from product_mvp.fields.specification import is_owner_pdf_reference as is_owner_reference
                if is_owner_reference((final_proof.get('specificationChoice') or {}).get('specPairsRequestId')):
                    targets[digest([row_id, 'FINAL_FIELD', i])]['ownerSpecification'] = True
                if final_proof.get('method') == 'FINAL_OWNER_PDF_DESCRIPTION':
                    targets[digest([row_id, 'FINAL_FIELD', i])]['ownerDescription'] = True
                estimate = final_proof.get('estimate')
                if final_proof.get('method') == 'FINAL_ESTIMATE' and isinstance(estimate, dict):
                    targets[digest([row_id, 'FINAL_FIELD', i])]['estimate'] = deepcopy(estimate)
                owner_unit = final_proof.get('ownerUnit')
                if final_proof.get('method') == 'FINAL_OWNER_DEFAULT_UOM' and isinstance(owner_unit, dict):
                    targets[digest([row_id, 'FINAL_FIELD', i])]['ownerUnit'] = deepcopy(owner_unit)
                if field.get('columnId'):
                    targets[digest([row_id, 'FINAL_FIELD', i])].update(
                        columnId=field['columnId'], columnIndex=field['columnIndex'], rawHeader=field['rawHeader'])
                continue
            allowed = (field.get("claimStatus") == "SUPPORTED_CURRENT"
                       and field.get("claimScope") == "EXACT_VARIANT"
                       and not field.get("reviewRequired", True)
                       and field.get("value") is not None
                       and field.get("name") != "Part #"
                       and field.get("name") != "Accessories"
                       and not (field.get('name') == 'Box Qty' and box_qty_scope(report.get('boxQtyPolicy')) != 'FILL')
                       and field.get("name") not in conflicting_names
                       and (field.get("name") not in {"Length", "Width", "Height"} or {"Length", "Width", "Height"} <= dimensions)
                       and (context_fields is None or field.get("name") in context_fields and context_fields[field["name"]]["automation"] != "M"))
            variant_field = variant_tagged(field.get('method')) or variant_tagged(field.get('sourceMethod'))
            verified = not variant_field or variant_context is not None and variant_context.permits(report,row,field)
            add("FIELD", row_id, i, field.get("name", ""), field.get("value"), allowed and verified)
            if variant_field:
                target=targets[digest([row_id,'FIELD',i])]
                target.update(variantObjectPolicyVersion=VARIANT_VERSION,
                    variantObjectProofSha256=variant_context.sha256,
                    canCorrect=target['canCorrect'] and verified)
                if not verified:target['approvalBlockReason']=VARIANT_REASON
        for i, asset in enumerate(row.get("assets", [])):
            allowed = asset.get("validationStatus") == "VALID" and bool(asset.get("sha256"))
            if row.get("fallback") and asset.get("sha256") == row["fallback"].get("sourceSha256"):
                allowed = False  # Dedicated exact-PDF applicability target below.
            add("ASSET", row_id, i, asset.get("filename", ""), asset, allowed)
        fallback_eligible = bool(row.get("fallbackGate", {}).get("eligible") and not conflicting_names and row.get("status") != "HOLD")
        if row.get("fallback"):
            add("PDF_SOURCE", row_id, 0, "PDF applies to this exact SKU", row["fallback"].get("sourceUrl"), fallback_eligible)
        for i, cell in enumerate(row.get("fallback", {}).get("scopedTableRow", {}).get("candidateCells", [])):
            options = mapping_options(report, context_fields)
            add("PDF_CELL", row_id, i, cell.get("header", ""), cell.get("value"), fallback_eligible and bool(options))
            target = targets[digest([row_id, "PDF_CELL", i])]
            target.update(mappingOptions=options, sourceCell=cell, canCorrect=False)
    payload = {"report": report, "currentContextSha256": current_context_hash, "contextFields": context_fields, "reviewTargets": targets,
               'automationPolicyVersion': AUTOMATION_VERSION, 'accessoriesPolicyVersion': ACCESSORIES_VERSION}
    if variant_context is not None:
        payload.update(variantObjectPolicyVersion=VARIANT_VERSION,variantObjectProofSha256=variant_context.sha256)
        variant_context.close()
    result={**payload,"revisionSha256":digest(payload)}
    if variant_object_proof is not None:result['_variantObjectProof']=variant_object_proof
    return result


def validate_request(envelope: dict[str, Any], request: dict[str, Any], *, review_events=()) -> None:
    if request["expected_revision"] != envelope["revisionSha256"]:
        raise OperatorConflictError("Evidence or project rules changed; reload and review again")
    target = envelope["reviewTargets"].get(request["target_key"])
    if target is None:
        raise OperatorStoreError("Target does not belong to this run/row/revision")
    action = request["action"]
    if action == "APPROVE" and target["kind"] == "PDF_CELL":
        validate_mapping(target, request.get("pdf_mapping"))
    elif request.get("pdf_mapping") is not None:
        raise OperatorStoreError("PDF mapping is only valid for a PDF cell approval")
    if action == "APPROVE" and not target["canApprove"]:
        raise OperatorStoreError("Target cannot be approved: " + target["approvalBlockReason"])
    if action == 'APPROVE' and target.get('nameOnlyDescription') and request.get('actor_kind') != 'AI_AGENT':
        # Guard marker: task 1054 preserves HUMAN authority with the same dependency proof.
        from product_mvp.operator.name_only_description import approved_name
        final = decorate(envelope, review_events)
        row = next(r for r in final['rows'] if r['rowId'] == target['rowId'])
        field = row['fields'][target['position']]
        if not approved_name(final, target, field, envelope.get('_retainedApprovalBase')):
            raise OperatorStoreError('Name-only Description requires a current approved FINAL Name')
    if target['kind'] == 'SOURCE_APPLICABILITY' and action == 'APPROVE' and not request.get('source_applicability'):
        raise OperatorStoreError('Source applicability requires explicit exact-item proof')
    if request.get('source_applicability') and (target['kind'] != 'SOURCE_APPLICABILITY' or action != 'APPROVE'):
        raise OperatorStoreError('Source applicability proof belongs only to source approval')
    if action == "CORRECT":
        if not target["canCorrect"]:
            raise OperatorStoreError("This target cannot be corrected")
        if "corrected_value" not in request or request["corrected_value"] is None:
            raise OperatorStoreError("Correction requires an explicit value")
        from product_mvp.operator.corrections import validate_proposal
        validate_proposal(envelope, target, request)
    elif request.get("corrected_value") is not None:
        raise OperatorStoreError("Only CORRECT may supply a corrected value")
    if action != 'CORRECT' and request.get('correction_proof') is not None:
        raise OperatorStoreError('Only CORRECT may supply correction evidence proof')
    if action == "FAMILY_ONLY" and target["kind"] not in {"ASSET", "PDF_CELL", "PDF_SOURCE"}:
        raise OperatorStoreError("Family applicability requires a media/PDF target")


def require_retained_approval(target, storage_root, *, envelope=None, connection=None):
    from product_mvp.evidence.archive import ArchiveIntegrityError
    from product_mvp.evidence.retained import retained_archive_read_scope, resolve_retained_document
    from product_mvp.operator.approval_evidence import identity_source, read_accessories, read_asset, read_final

    try:
        kind = target['kind']
        with retained_archive_read_scope():
            if kind == 'ASSET':
                read_asset(storage_root, target['value'])
            elif kind == 'SOURCE_FACT':
                resolve_retained_document(storage_root, target['fact'])
            elif kind in {'FIELD', 'IDENTITY', 'FINAL_FIELD', 'ACCESSORIES', 'PDF_SOURCE', 'PDF_CELL'}:
                report = envelope['report']
                row = next(r for r in report['rows'] if r['rowId'] == target['rowId'])
                if kind == 'FIELD':
                    resolve_retained_document(storage_root, row['fields'][target['position']])
                elif kind == 'IDENTITY':
                    resolve_retained_document(storage_root, identity_source(connection, report, row))
                elif kind == 'ACCESSORIES':
                    read_accessories(storage_root, row, report.get('sourcePolicy'))
                elif kind in {'PDF_SOURCE', 'PDF_CELL'}:
                    asset, = row['fallbackCapture']['payload']['row']['assets']
                    read_asset(storage_root, asset)
                else:
                    base = envelope['_retainedApprovalBase']
                    base_row = next(r for r in base['rows'] if r['rowId'] == target['rowId'])
                    read_final(storage_root, base_row, row['fields'][target['position']],
                               identity=lambda: identity_source(connection, base, base_row),
                               source_policy=base.get('sourcePolicy'))
    except (ArchiveIntegrityError, OSError, KeyError, TypeError, ValueError, StopIteration) as exc:
        raise OperatorConflictError('Retained evidence is unavailable or changed; reload before approving') from exc


def decorate(envelope: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
    report = deepcopy(envelope["report"])
    if '_al30Handoff' in envelope:
        report['_al30Handoff'] = deepcopy(envelope['_al30Handoff'])
    from product_mvp.operator.variant_object_proof import context_for
    variant_context=context_for(report,envelope.get('_variantObjectProof'))
    if 'emptySourceSummary' in envelope:
        report['emptySourceSummary'] = deepcopy(envelope['emptySourceSummary'])
    if 'mediaCollectionCompleteness' in envelope:
        report['mediaCollectionCompleteness'] = deepcopy(envelope['mediaCollectionCompleteness'])
    for key in ('unresolvedImageRows', 'raisedRequiredFields'):
        if envelope.get('_' + key):
            report[key] = list(envelope['_' + key])
    if 'textBrandRules' in envelope:
        report['textBrandRules'] = deepcopy(envelope['textBrandRules'])
    from product_mvp.operator.corrections import project, evidence_options, TEXT_FIELDS
    targets, _ = project(envelope, events)
    latest = {event["targetKey"]: event["decisionId"] for event in events}
    history = []
    current = {}
    for event in events:
        target = targets.get(event['targetKey'], {})
        revision = target.get('revisionSha256', envelope['revisionSha256'])
        evidence_current = (event['revisionSha256'] == revision
                            and (target.get('kind') != 'CORRECTION' or target.get('parentCurrent')
                                 and (event['action'] != 'APPROVE' or target.get('canApprove')))
                            and (target.get('kind') not in {'SOURCE_FACT', 'SOURCE_FACT_SPAN'} or target.get('canApprove')))
        fresh = (evidence_current
                 and latest[event["targetKey"]] == event["decisionId"])
        item = {**event, "current": fresh,
                "state": "STALE_EVIDENCE" if not evidence_current else "CURRENT" if fresh else "SUPERSEDED"}
        history.append(item)
        if fresh:
            current[event["targetKey"]] = item
    report.update(reviewRevision=envelope["revisionSha256"], reviewTargets=targets,
                  decisions=history, currentDecisions=current, decisionBackend="POSTGRESQL",
                  latestDecisionIds=latest, readyForExport=False)
    report.pop('sourceConflicts', None)
    if envelope.get('_sourceConflictNotes'):
        from product_mvp.operator.source_conflicts import source_conflicts, veto_final_fields
        conflicts = source_conflicts(report, envelope['_sourceConflictNotes'])
        if conflicts:
            report['sourceConflicts'] = conflicts
            if report.get('reportKind') == 'FINAL_REVIEW':
                for row in report['rows']:
                    veto_final_fields(report, row)
    report['correctionEvidenceOptions'] = {r['rowId']: evidence_options(envelope, r) for r in report['rows']}
    for target in targets.values():
        if target['kind'] == 'FIELD' and target['label'] not in TEXT_FIELDS:
            target['correctionBlockReason'] = 'CORRECTION_CANONICAL_PROOF_REQUIRED'
    from product_mvp.operator.row_not_found import project as project_row_resolution
    if report.get('reportKind') != 'FINAL_REVIEW':
        project_row_resolution(report, envelope.get('_rowNotFoundAuthority', {}))
    else:
        for row in report['rows']:
            if row['rowId'] in envelope.get('_rowNotFoundProjection', {}):
                row['rowNotFound'] = deepcopy(envelope['_rowNotFoundProjection'][row['rowId']])
            if row['rowId'] in envelope.get('_rowLeaveEmptyProjection', {}):
                row['rowLeaveEmpty'] = deepcopy(envelope['_rowLeaveEmptyProjection'][row['rowId']])
    report = project_fallback_decisions(report)
    report['automaticContextCurrent'] = bool(envelope['currentContextSha256'] and envelope['currentContextSha256'] == report.get('context', {}).get('sha256'))
    report['automaticFieldPolicies'] = envelope.get('contextFields') or {}
    report['automationPolicyVersion'] = AUTOMATION_VERSION
    from product_mvp.operator.photo_selection import project as project_photos
    project_photos(report, envelope.get('_photoSelectionEvents', []))
    if report.get('reportKind') != 'FINAL_REVIEW':
        if report.get('variantsPolicy'):
            from product_mvp.operator.variant_handoff import resolve_current
            report['variantResolution'] = resolve_current(report, context_current=report['automaticContextCurrent'])
        for row in report['rows']:
            # Editorial projection, not evidence or an approval target. Rebuild
            # from the source each time; never trust caller-supplied candidates.
            row['preparedTextFields'] = build_prepared_texts(row, project_id=report.get('projectId', ''),
                brand_rules=report.get('textBrandRules'))
            if report.get('variantsPolicy'):
                row['variantFields'] = report['variantResolution']['fields'].get(row['rowId'], {})
            row['automaticFields'] = automatic_decisions(report, row, report['automaticFieldPolicies'],
                **({'variant_object_context':variant_context} if variant_context is not None else {}))
            from product_mvp.fields.box_qty import inspect_customer_input
            from product_mvp.fields.unit_of_measure import build_unit_of_measure_preview
            row['boxQtyInputReview'] = inspect_customer_input(
                row, build_unit_of_measure_preview(row), report.get('boxQtyPolicy'), report.get('sourcePolicy'))
            from product_mvp.fields.optional_absence import decisions as optional_absences
            row['optionalOmissions'] = optional_absences(report, row, report['automaticFieldPolicies'])
            from product_mvp.operator.photo_selection import images_omission
            gallery = images_omission(report, row, report['automaticFieldPolicies'])
            if gallery:
                row['optionalOmissions']['Images'] = gallery
    else:
        for row in report['rows']:
            row['optionalOmissions'] = {f['name']: {
                'status': 'OMITTED', 'value': '',
                'reason': f['finalProof'].get('reasonCode', 'OPTIONAL_NO_OBSERVED_DATA'),
                'requiresOperatorApproval': False,
                'proof': {k: v for k, v in f['finalProof'].items() if k != 'sourceBinding'},
                'proofSha256': digest({k: v for k, v in f['finalProof'].items() if k != 'sourceBinding'})}
                for f in row.get('fields', []) if f.get('optionalOmission') and f.get('finalEligible')}
    for t in report['reviewTargets'].values():
        row = next((r for r in report['rows'] if r['rowId'] == t.get('rowId')), {})
        if t['kind'] == 'VARIANT_FIELD':
            accepted = row.get('variantFields', {}).get(t['columnId'], {}).get('status') == 'ACCEPTED'
        elif t['kind'] == 'SOURCE_FACT' and 'descriptionNode' in t['fact']:
            accepted = False  # Approval of a field never covers a separate paragraph or item.
        elif t['kind'] in {'FIELD', 'SOURCE_FACT'}:
            accepted = row.get('automaticFields', {}).get(t['label'], {}).get('status') == 'ACCEPTED'
        elif t['kind'] == 'FINAL_FIELD':
            accepted = bool(row['fields'][t['position']].get('automaticAccepted'))
        else:
            accepted = False
        t['automaticAccepted'] = accepted
        t['requiresOperatorApproval'] = not accepted
        if (t['kind'] == 'FINAL_FIELD' and (t.get('valueNotConfirmed') or row['fields'][t['position']].get('emptySource') is True)
                and row['fields'][t['position']].get('finalEligible') is True):
            t['requiresOperatorApproval'] = False
        omitted = (t['kind'] in {'FIELD', 'ACCESSORIES', 'SOURCE_FACT', 'FINAL_FIELD'}
                   and t['label'] in row.get('optionalOmissions', {}))
        if omitted:
            t.update(optionalOmission=True, requiresOperatorApproval=False,
                     automaticAccepted=False, canApprove=False, canCorrect=False,
                     canApproveInGroup=False, approvalBlockReason='OPTIONAL_NO_OBSERVED_DATA')
    from product_mvp.operator.source_applicability import decorate as decorate_sources
    from product_mvp.operator.review_queue import project as project_queue
    decorate_sources(report)
    report['reviewQueue'] = project_queue(report, envelope.get('_photoSelectionEvents', []))
    from product_mvp.operator.row_leave_empty import project as project_empty, compose_digest
    if report.get('reportKind') != 'FINAL_REVIEW':
        project_empty(report, envelope.get('_rowLeaveEmptyAuthority', {}))
    else:
        compose_digest(report)
    from product_mvp.operator.empty_source import project as project_empty_source
    if report.get('reportKind') != 'FINAL_REVIEW':
        from product_mvp.operator.unconfirmed import verified_job
        authority = envelope.get('_emptySourceAuthority', {})
        project_empty_source(report, authority)
        for row in report['rows']:
            row.pop('unconfirmedInventoryPins', None)
            route = row.get('emptySourceRoute') or {}
            if any(v is False for v in (route.get('mediaInventory') or {}).values()):
                pins = verified_job(authority.get(row['rowId'], {}), row)
                if pins:
                    row['unconfirmedInventoryPins'] = pins
    if variant_context is not None:variant_context.close()
    return report
