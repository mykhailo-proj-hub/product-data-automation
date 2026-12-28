"""User-approved CR-002/003 automatic field decisions, never DB approvals.

Recomputed from current evidence at review, final and export boundaries. This
overlay is versioned separately from the immutable workbook/project documents.
"""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from html import escape
import json
import re
from urllib.parse import urlsplit

VERSION = 'AUTOMATIC_FIELDS_V4_SCOPED_FORMAT_DEDUPE'
FIELDS = frozenset({'Model #', 'Brand Name', 'Specification', 'Manuf Link',
                    'Weight', 'Length', 'Width', 'Height', 'Unit of Measure', 'Box Qty'})
PHYSICAL = {'Weight', 'Length', 'Width', 'Height'}


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                             separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def specification_key(field):
    """Format-only key. Preserve all explicit scope qualifiers, not value case."""
    pair = field['value']
    scope = {k: v for k, v in pair.items() if k not in {'parameter', 'value'}}
    scope.update({k: field[k] for k in ('claimScope', 'semanticScope', 'component',
                  'measurementObject', 'basis') if k in field})
    return (' '.join(pair['parameter'].split()).casefold(), digest(scope))


def effective_mode(name, mode, *, preserve=False):
    return 'A' if name in FIELDS and mode not in {'M', 'PRESERVE', 'UNMAPPED'} and not preserve else mode


def effective_fields(fields):
    return {name: {**f, 'automation': effective_mode(name, f.get('automation'),
                     preserve=f.get('immutableInput', False)), 'automationPolicyVersion': VERSION}
            for name, f in fields.items()}


def provenance(f):
    url = urlsplit(str(f.get('sourceUrl') or ''))
    return bool(url.scheme in {'https', 'http'} and url.hostname and not url.username
                and re.fullmatch('[0-9a-f]{64}', str(f.get('sourceSha256') or ''))
                and isinstance(f.get('excerpt'), str) and f['excerpt'].strip()
                and f.get('method'))


def supported(f):
    return (f.get('claimScope') == 'EXACT_VARIANT' and f.get('claimStatus') == 'SUPPORTED_CURRENT'
            and f.get('reviewRequired') is False and provenance(f))


def legacy_weight_quote_matches(source, part_number):
    """Corroborate a legacy claim without treating its MISSING flag as factual proof."""
    excerpt = str(source.get('excerpt') or '').strip()
    method = str(source.get('method') or '')
    value = source.get('value')
    if 'shopify_variant_weight_grams_to_lb' in method:
        from product_mvp.fields.measurements.policy import rounded
        try:
            payload = json.loads(excerpt)
            grams = Decimal(str(payload['weight']))
            if (not isinstance(payload, dict) or payload.get('sku') != part_number
                    or payload.get('weight_unit') not in (None, 'g', 'gram', 'grams')
                    or not grams.is_finite() or grams <= 0):
                return False
            return rounded('Weight', str(grams / Decimal('453.59237'))) == rounded('Weight', str(value))
        except (ValueError, TypeError, KeyError, InvalidOperation):
            return False
    if isinstance(value, dict):
        value = value.get('value')
    if value is None or re.search(r'\b(shipping|gross|packaged|package|carton|pallet)\b', excerpt, re.I):
        return False
    return bool(re.search(r'\b(?:weight|mass)\b', excerpt, re.I)
                and re.search(r'(?<!\d)' + re.escape(str(value).strip()) + r'(?![\d.])', excerpt))


def canonical_legacy_weight_inputs(row):
    """Admit only legacy direct SOURCE inputs selected by the Weight resolver.

    The raw MISSING/review flags remain untouched. No other field inherits this
    compatibility path, and a pending SUPPORTED_CURRENT source is not approved.
    """
    if not any(f.get('claimStatus') == 'MISSING' and f.get('name') in {'Weight', 'Specification'}
               for f in row.get('fields', [])):
        return []
    from product_mvp.fields.measurements.physical import build_measurement_preview
    preview = build_measurement_preview(row)
    decision = preview['weightDecision']
    if (decision.get('status') != 'AUTO_PROPOSED' or decision.get('method') != 'SOURCE_DECLARED'
            or decision.get('route') not in {'DIRECT_NET', 'DIRECT_DECLARED'}):
        return []
    ids = decision.get('inputEvidenceIds', [])
    by_id = {s['evidenceId']: s for s in preview['bundle']['sources']}
    if not ids or len(ids) != len(set(ids)) or any(i not in by_id for i in ids):
        return []
    used = [by_id[i] for i in ids]
    # direct_weight() has already validated the semantic marker, exact scope,
    # number/unit and cross-source agreement. The A-gate adds stricter URL and
    # excerpt checks; it never widens the canonical resolver's admissible set.
    if any(not supported(s) and (s.get('claimStatus') != 'MISSING' or not provenance(s)
                                 or not legacy_weight_quote_matches(s, row.get('partNumber'))) for s in used):
        return []
    return [s for s in used if not supported(s)]


def conflict_fields(report, row):
    return {name for names in report.get('sourceConflicts', {}).get(row['rowId'], {}).values()
            for name in names}


def vetoes(report, row):
    """Manual STOP/REJECT/CORRECT wins; never turn a correction into approval."""
    blocked, all_blocked = set(), False
    for key, event in report.get('currentDecisions', {}).items():
        t = report.get('reviewTargets', {}).get(key, {})
        if t.get('rowId') not in (None, row['rowId']) or event.get('action') not in {'STOP', 'REJECT', 'CORRECT', 'FAMILY_ONLY'}:
            continue
        if t.get('kind') in {'RUN', 'ROW', 'IDENTITY', 'PDF_SOURCE'}:
            all_blocked = True
        elif t.get('kind') in {'FIELD', 'FINAL_FIELD'}:
            blocked.add(t.get('label'))
    return blocked, all_blocked


def decisions(report, row, policies, *, html_boundary_proof=None, html_boundary_context=None, variant_object_context=None):
    """Pure field-level projection. Accepted != ready row or permission to publish."""
    from product_mvp.fields.measurements.physical import build_reviewed_measurements
    from product_mvp.fields.unit_of_measure import build_unit_of_measure_preview
    from product_mvp.fields.text.policy import text_issues
    policies = effective_fields(policies)
    raw = row.get('fields', [])
    blocked, stopped = vetoes(report, row)
    held = conflict_fields(report, row)
    current = report.get('automaticContextCurrent') is True
    identity = (row.get('identityStatus') == 'EXACT'
                and bool(re.fullmatch('[0-9a-f]{64}', str(row.get('sourceSha256') or '')))
                and row.get('rowRunStatus') == 'SUCCEEDED')
    from product_mvp.operator.variant_object_proof import _VerifiedContext as VariantContext, identity_fact, REASON as VARIANT_REASON, VERSION as VARIANT_VERSION
    if variant_object_context is not None:
        if not isinstance(variant_object_context,VariantContext):
            from product_mvp.operator.store import OperatorStoreError
            raise OperatorStoreError('EXACT_VARIANT_OBJECT_PROOF_INVALID')
        variant_object_context.assert_row(report,row)
    if identity_fact(row) is not None:
        identity = identity and variant_object_context is not None and variant_object_context.identity(report,row)
    conflict = row.get('status') == 'HOLD' or any(f.get('claimStatus') == 'CONFLICT'
        and not (f.get('name') == 'Box Qty' and report.get('boxQtyPolicy', {}).get('mode') != 'FILL') for f in raw)
    # Quantity fields do not feed the UOM resolver. Keep raw full context for
    # conflicts/staleness even when a source cannot be accepted as an input.
    accepted = [f for f in raw if supported(f) and f.get('name') not in blocked]
    if not stopped and not (blocked & {'Weight', 'Specification'}):
        accepted.extend(canonical_legacy_weight_inputs(row))
    physical = build_reviewed_measurements(row, accepted, identity_approved=identity)
    unit = build_unit_of_measure_preview(row)
    semantic = {k: row.get(k) for k in ('rowId', 'partNumber', 'identityStatus', 'sourceSha256',
                                       'rowRunStatus', 'status', 'fields', 'fallback', 'fallbackResolution',
                                       'inputBoxQty', 'boxQtyCapture')}
    fingerprint = digest({'version': VERSION, 'row': semantic,
                          'reviewRevision': report.get('reviewRevision'),
                          'context': report.get('context'), 'boxQtyPolicy': report.get('boxQtyPolicy'),
                          'sourcePolicy': report.get('sourcePolicy'),
                          'blocked': sorted(blocked), 'stopped': stopped})
    result = {}
    for name, policy in policies.items():
        if name not in FIELDS or policy.get('automation') != 'A' or policy.get('immutableInput'):
            continue
        if name == 'Box Qty':
            from product_mvp.fields.box_qty import blank_input, effective_scope
            if effective_scope(report.get('boxQtyPolicy')) != 'FILL':
                continue
            cell = row.get('inputBoxQty')
            if isinstance(cell, dict) and not blank_input(row, cell):
                continue  # Customer input is immutable; validation is separate.
        selected = [c for c in report.get('inputColumns', []) if c.get('fieldName') == name]
        if report.get('inputColumns') and not selected:
            continue
        if selected and any(c.get('selection') != 'yes' or c.get('immutable') for c in selected):
            continue
        status, reason, value, sources, detail = 'REVIEW', 'EVIDENCE_REQUIRED', None, [], {}
        direct = [f for f in raw if f.get('name') == name]
        exact = [f for f in direct if f.get('claimScope') == 'EXACT_VARIANT']
        if name in held:
            status, reason = 'HOLD', 'SOURCE_CONFLICT'
        elif not current:
            reason = 'STALE_OR_MISSING_CONTEXT'
        elif conflict or not identity or stopped or name in blocked:
            status, reason = 'HOLD', (VARIANT_REASON if identity_fact(row) is not None and not identity else 'CONFLICT_IDENTITY_OR_OPERATOR_VETO')
        elif any(not provenance(f) for f in exact if f.get('claimStatus') in {'SUPPORTED_CURRENT', 'MISSING'}):
            status, reason = 'HOLD', 'INVALID_PROVENANCE'
        elif name == 'Manuf Link' and any('EXACT_VARIANT_OBJECT_' in str(f.get('method','')) for f in direct):
            if (direct and all(supported(f) and variant_object_context is not None
                    and variant_object_context.permits(report,row,f) for f in direct)
                    and len({digest(f.get('value')) for f in direct}) == 1):
                value,sources=direct[0]['value'],direct
                detail={'variantObjectPolicyVersion':VARIANT_VERSION,
                    'variantObjectProofSha256':variant_object_context.sha256}
            else:status,reason='HOLD',VARIANT_REASON
        elif name == 'Unit of Measure':
            unit_inputs = {f.get('name') for f in raw if f.get('name') in {'Name', 'Description', 'UOM', 'Sold as',
                           'Product mass sold unit', 'Unit of Measure'}}
            if blocked & unit_inputs:
                status, reason = 'HOLD', 'SALE_UNIT_EVIDENCE_REJECTED'
            elif 'Specification' in blocked and any(f.get('name') == 'Specification' and isinstance(f.get('value'), dict)
                    and str(f['value'].get('parameter', '')).casefold() in {'uom', 'sold as', 'unit of measure', 'product mass sold unit'}
                    for f in raw):
                status, reason = 'HOLD', 'SALE_UNIT_EVIDENCE_REJECTED'
            elif unit['status'] == 'ACCEPTED':
                value = unit['value']
                sources = [{k: s.get(k) for k in ('name', 'label', 'rawValue', 'sourceUrl',
                           'sourceSha256', 'excerpt', 'method', 'claimScope', 'claimStatus', 'evidenceId')}
                           for s in unit['sources'] if s.get('evidenceId') in unit['inputEvidenceIds']]
                detail = {'unitOfMeasure': {k: unit.get(k) for k in ('version', 'value', 'status',
                           'origin', 'method', 'contextSha256', 'sha256', 'inputEvidenceIds',
                           'allSourcesApproved')}}
            else:
                status, reason = unit['status'], unit['reason']
        elif name in PHYSICAL:
            item = physical['values'][name]
            if physical['status'] == 'HOLD':
                status, reason = 'HOLD', 'PHYSICAL_SOURCE_CONFLICT'
            elif blocked & {'Specification', 'Unit of Measure', 'Name', *PHYSICAL}:
                reason = 'PHYSICAL_INPUT_REJECTED'
            elif (item and item.get('method') == 'DERIVED_BY_RULE'
                    and (physical['derivation'] or {}).get('basis') == 'PRODUCT_TYPE_BUSINESS_ESTIMATE'):
                reason = 'DIMENSION_ESTIMATE_REQUIRES_FINAL_REVIEW'
            elif item and item.get('method') != 'ENGINEERING_ESTIMATE':
                value, sources = item['value'], accepted
                detail = {'physicalMeasurement': item, 'physicalSourceContextSha256': physical['sourceContextSha256'],
                          'physicalBundleSha256': physical['bundleSha256'], 'derivation': physical['derivation'],
                          'weightDecision': physical['weightDecision'] if name == 'Weight' else None}
            else:
                reason = 'PHYSICAL_INPUT_OR_APPLICABILITY_REVIEW'
        elif name == 'Specification':
            pairs = {}
            brands = tuple(str(f.get('value')) for f in raw if f.get('name') == 'Brand Name'
                           and supported(f) and isinstance(f.get('value'), str))
            for f in direct:
                pair = f.get('value')
                if (not supported(f) or not isinstance(pair, dict) or not isinstance(pair.get('parameter'), str)
                        or not pair['parameter'].strip() or pair.get('value') in (None, '')):
                    reason = 'SPECIFICATION_EXACT_ATOMIC_FACTS_REQUIRED'
                    break
                parameter, val = pair['parameter'].strip(), str(pair['value']).strip()
                if re.search(r'\b(?:price|cart|login|contact|warning|disclaimer)\b', parameter, re.I) or '…' in val or '...' in val:
                    reason = 'SPECIFICATION_NOISE_OR_TRUNCATION'
                    break
                key = specification_key(f)
                if key in pairs and pairs[key][1] != val:
                    status, reason = 'HOLD', 'SPECIFICATION_PARAMETER_CONFLICT'
                    break
                pairs.setdefault(key, (parameter, val))
                sources.append(f)
            else:
                if pairs:
                    value = '<table>' + ''.join('<tr><th>' + escape(p) + '</th><td>' + escape(v) + '</td></tr>'
                                                for p,v in pairs.values()) + '</table>'
                    detail = {'renderer': VERSION, 'atomicFactCount': len(pairs)}
                    if text_issues(name, value, brands):
                        value, reason = None, 'SPECIFICATION_TEXT_POLICY_REVIEW'
        elif name == 'Box Qty':
            from product_mvp.fields.box_qty import blank_input, resolve
            cell = row.get('inputBoxQty')
            if not isinstance(cell, dict):
                reason = 'BOX_QTY_INPUT_CELL_NOT_VERIFIED'
            elif not blank_input(row, cell):
                reason = 'BOX_QTY_CUSTOMER_VALUE_PRESERVED'
            elif blocked & {'Unit of Measure', 'Name', 'Description', 'Specification'}:
                status, reason = 'HOLD', 'BOX_QTY_EVIDENCE_REJECTED'
            else:
                box = resolve(row, unit, report.get('boxQtyPolicy'), report.get('sourcePolicy'))
                status = 'ACCEPTED' if box['status'] == 'RESOLVED' else box['status']
                reason = box['reason']
                value, sources = box['value'], box['sources']
                detail = {'boxQty': box['proof'], 'boxQtyProofSha256': box['proofSha256']}
        else:
            good = [f for f in direct if supported(f)]
            values = {digest(f.get('value')) for f in exact if f.get('claimStatus') == 'SUPPORTED_CURRENT'}
            if len(values) > 1:
                status, reason = 'HOLD', 'MULTIPLE_EXACT_SOURCE_VALUES'
            elif good and len(good) == len(direct):
                candidate = good[0].get('value')
                if name == 'Manuf Link':
                    valid = all(f.get('method') == 'DETERMINISTIC_EXACT_IDENTITY'
                        and f.get('value') == f.get('sourceUrl') and f.get('sourceSha256') == row.get('sourceSha256') for f in good)
                else:
                    valid = isinstance(candidate, str) and bool(candidate.strip())
                if valid:
                    value, sources = candidate, good
            # Empty is permitted only by the field's approved business contract
            # and a completed exact capture, never as an invented default of 1.
        if (value is None and status == 'REVIEW' and reason == 'EVIDENCE_REQUIRED' and not direct
                and current and identity and not stopped and policy.get('requirement') == 'CONDITIONAL'
                and name not in PHYSICAL | {'Unit of Measure', 'Box Qty'}):
            value, detail = '', {'emptyReason': 'ABSENT_IN_COMPLETED_EXACT_CAPTURE'}
        if value is not None:
            status, reason = 'ACCEPTED', 'AUTOMATIC_VALIDATED_VALUE' if value != '' else 'VALID_OPTIONAL_ABSENCE'
        proof = {'method': 'AUTOMATIC_FIELD', 'automationPolicyVersion': VERSION,
                 'sourceContextSha256': digest({'evidence': fingerprint, 'automation': policy.get('automation'),
                                                'requirement': policy.get('requirement')}), 'field': name, 'value': value,
                 'sources': deepcopy(sources), **detail}
        result[name] = {'field': name, 'automation': 'A', 'status': status, 'value': value,
                        'reason': reason, 'proof': proof, 'proofSha256': digest(proof),
                        'requiresOperatorApproval': status != 'ACCEPTED', 'readyForExport': False}
    if html_boundary_context is not None:
        from product_mvp.operator.html_boundary_proof import _VerifiedContext,fence_automatic,INVALID
        from product_mvp.operator.store import OperatorStoreError
        if html_boundary_proof is not None or not isinstance(html_boundary_context,_VerifiedContext):
            raise OperatorStoreError(INVALID)
        html_boundary_context.assert_row(report,row,current=True)
        return fence_automatic(result,html_boundary_context,row['rowId'])
    if html_boundary_proof is not None:
        from product_mvp.operator.html_boundary_proof import verified_context,fence_automatic
        with verified_context(report,html_boundary_proof) as boundary:
            boundary.assert_row(report,row,current=True)
            return fence_automatic(result,boundary,row['rowId'])
    return result
