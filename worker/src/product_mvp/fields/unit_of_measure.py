"""Resolve the sold unit before physical measurements; never infer it from Box Qty.

CR-002: validated sale-unit semantics is automatically accepted, not a DB approval.
No AI, external requests, customer writes or default Each.
"""
import hashlib
import json
import re
from product_mvp.fields.sale_form import classify, VERSION as SALE_FORM_VERSION

VERSION = 'SOLD_UNIT_V5_EXPLICIT_ALIASES'
ALIASES = {
    'each': 'Each', 'ea': 'Each', 'piece': 'Each', 'pc': 'Each',
    'ea.': 'Each', 'pc.': 'Each', 'pcs': 'Each', 'pieces': 'Each',
    'kit': 'Kit', 'roll': 'Roll', 'set': 'Set', 'pack': 'Pack',
    'case': 'Case', 'pair': 'Pair',
}
LABELS = {'unit of measure', 'uom', 'sold as', 'product mass sold unit'}


def normalize_explicit_unit(value):
    """Whole explicit sale-unit value only; never extract from prose/quantity."""
    return ALIASES.get(value.strip().casefold()) if isinstance(value, str) else None


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    allow_nan=False).encode()).hexdigest()


def build_unit_of_measure_preview(row):
    sources, packaging, context = [], [], []
    for field in row.get('fields', []):
        label, raw = field.get('name', ''), field.get('value')
        if label == 'Specification' and isinstance(raw, dict):
            label, raw = raw.get('parameter', ''), raw.get('value')
        key = str(label).strip().casefold()
        if key not in LABELS | {'name', 'description', 'product type', 'sale form',
                                'box qty', 'box quantity', 'case quantity',
                                'product mass case quantity'}:
            continue
        source = {k: field.get(k) for k in ('name', 'value', 'sourceUrl', 'sourceSha256',
                  'excerpt', 'method', 'claimScope', 'claimStatus', 'reviewRequired')}
        source['label'], source['rawValue'] = label, raw
        source['evidenceId'] = digest(source)
        source['normalizedValue'] = normalize_explicit_unit(raw)
        source['usable'] = (field.get('claimScope') == 'EXACT_VARIANT'
                            and field.get('claimStatus') == 'SUPPORTED_CURRENT'
                            and bool(field.get('sourceUrl')) and bool(field.get('excerpt'))
                            and bool(re.fullmatch('[0-9a-f]{64}', str(field.get('sourceSha256') or ''))))
        if key in {'name', 'description', 'product type', 'sale form'}:
            # Copied exact titles can await editorial approval without losing
            # their identity meaning. This exception never promotes their specs.
            copied_title = (key == 'name' and source['claimStatus'] == 'MISSING'
                            and str(source.get('method') or '').split(';')[0] == 'http_get:embedded_product_json')
            source['usable'] = bool((source['usable'] or copied_title
                and source['claimScope'] == 'EXACT_VARIANT' and source['sourceUrl']
                and re.fullmatch('[0-9a-f]{64}', str(source['sourceSha256'] or '')))
                and isinstance(raw, str) and raw.strip() and len(raw) <= 10000
                and raw in (source['excerpt'] or '') and '…' not in raw and '...' not in raw)
            source['normalizedValue'], source['inferenceMethod'] = classify(
                raw if isinstance(raw, str) else '', title=key in {'name', 'product type'})
            source['saleUnitSemanticOnly'] = bool(copied_title and source['usable'])
            context.append(source)
        else:
            (sources if key in LABELS else packaging).append(source)
    exact = [s for s in sources if s['claimScope'] == 'EXACT_VARIANT'
             and s['claimStatus'] in {'SUPPORTED_CURRENT', 'CONFLICT'}]
    values = {s['normalizedValue'] for s in exact if s['normalizedValue']}
    conflict = (any(s['claimStatus'] == 'CONFLICT' for s in exact) or len(values) > 1
                or any(s['claimStatus'] == 'CONFLICT' and s['claimScope'] == 'EXACT_VARIANT' for s in context))
    usable = [s for s in sources if s['usable'] and s['normalizedValue']]
    unresolved = any(not s['usable'] or not s['normalizedValue'] for s in exact)
    blocked = row.get('identityStatus') != 'EXACT' or row.get('status') == 'HOLD'
    value = usable[0]['normalizedValue'] if usable and not (conflict or unresolved or blocked) else None
    origin, method = 'SOURCE', 'EXPLICIT_SOURCE_UOM'
    inference_reason = None
    # Explicit unresolved evidence cannot be bypassed by inference. All context
    # remains in the fingerprint, including evidence against the chosen form.
    if not sources and not blocked:
        usable_context = [s for s in context if s['usable']]
        inferred = {s['normalizedValue'] for s in usable_context if s['normalizedValue']}
        conflict = any(s['claimStatus'] == 'CONFLICT' and s['claimScope'] == 'EXACT_VARIANT' for s in context)
        ambiguous = any(s['inferenceMethod'] in {'AMBIGUOUS_SALE_FORM', 'MULTI_UNIT_SIGNAL',
                       'ACCESSORY_OR_BUNDLE_UNRESOLVED'} for s in usable_context)
        invalid = any(s['claimScope'] == 'EXACT_VARIANT' and not s['usable']
                      and s['claimStatus'] == 'SUPPORTED_CURRENT' for s in context)
        # Each is lower priority than a positive commercial-form statement.
        specific = inferred - {'Each'}
        selected = next(iter(specific or inferred)) if len(specific or inferred) == 1 else None
        if selected and not (conflict or ambiguous or invalid):
            value, origin = selected, 'INFERRED'
            method = 'INFERRED_SINGLE_PRODUCT' if value == 'Each' else 'INFERRED_COMMERCIAL_FORM'
            usable = [s for s in usable_context if s['normalizedValue'] == selected]
        else:
            inference_reason = ('SOLD_UNIT_SOURCE_UNRESOLVED' if invalid else
                                'AMBIGUOUS_SALE_FORM' if ambiguous or len(specific) > 1 else None)
    reason = ('SOLD_UNIT_CONFLICT' if conflict else 'EXACT_IDENTITY_REQUIRED' if blocked
              else 'SOLD_UNIT_SOURCE_UNRESOLVED' if unresolved else 'SOURCE_BACKED_PROPOSAL' if value
              else inference_reason or 'SOLD_UNIT_SOURCE_REQUIRED')
    if value and origin == 'INFERRED':
        reason = method
    sources += context
    automatic = bool(value) and all(s.get('reviewRequired') is False or s.get('saleUnitSemanticOnly') for s in usable)
    result = {'version': VERSION, 'field': 'Unit of Measure', 'automation': 'A',
              'status': 'HOLD' if conflict or row.get('status') == 'HOLD' or unresolved else 'ACCEPTED' if automatic else 'REVIEW',
              'value': value, 'reason': reason, 'sources': sources, 'packagingSources': packaging,
              'allSourcesApproved': automatic,
              'acceptanceKind': 'AUTOMATIC_POLICY' if automatic else None,
              'readyForExport': False}
    result.update(origin=origin if value else None, method=method if value else None,
                  inferencePolicyVersion=SALE_FORM_VERSION)
    result['inputEvidenceIds'] = sorted({s['evidenceId'] for s in usable}) if value else []
    # Semantic/source context is stable when DB review decorates the same facts.
    # Decision sha256 below ALSO binds approval state; neither hash drops provenance.
    result['contextSha256'] = digest({
        'version': VERSION, 'inferencePolicyVersion': SALE_FORM_VERSION, 'value': value,
        'sources': sorted({digest({k: s.get(k) for k in (
            'name', 'value', 'sourceUrl', 'sourceSha256', 'excerpt', 'method',
            'claimScope', 'claimStatus')}) for s in sources}),
    })
    result['sha256'] = digest(result)
    return result
