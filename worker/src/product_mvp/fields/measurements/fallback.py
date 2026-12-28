"""Evidence-bound net-weight fallback. No network, training labels or AI calls.

Inputs are atomic Specification facts in the frozen physical bundle. A formula
result is an estimate, never relabelled manufacturer evidence. Unknown weight
basis must be resolved before fallback. All arithmetic retains source precision.
"""
from __future__ import annotations

import re
from decimal import Decimal, localcontext
from fractions import Fraction

from product_mvp.fields.measurements.projection import LEGACY
from product_mvp.fields.measurements.reconciliation import reconcile
from product_mvp.fields.measurements.policy import parse_quantity, rounded, source_number
from product_mvp.fields.measurements.quantities import decimal_text, digest, interval, add, multiply, subtract, scaled, component
from product_mvp.fields.measurements.packaging import POLICY as PACKAGING_POLICY, estimate_packaging, comment as packaging_comment
from product_mvp.fields.measurements.labels import normalize_label, weight_kind, source_label, source_unit, equivalent_mass
from product_mvp.fields.unit_of_measure import LABELS as SOLD_UNIT_LABELS, digest as uom_digest

POLICY = {'version': 'WEIGHT_FALLBACK_V4_2_CANONICAL_UOM', 'maxComponents': 64,
          'maxRelativeIntervalWidth': '0.4', 'referenceMaxRelativeError': '0.2',
          'referenceMinFit': 3, 'referenceMinValidation': 2,
          'extrapolation': False, 'finalApprovalRequired': True,
          'packagingEstimation': PACKAGING_POLICY}
PI = Fraction('3.1415926535897932384626433832795028841971693993751')


def label(value):
    key = normalize_label(value)
    return {'packaging length': 'package length', 'shipping length': 'package length',
            'packaging width': 'package width', 'shipping width': 'package width',
            'packaging height': 'package height', 'shipping height': 'package height',
            'package type': 'packaging type', 'packing type': 'packaging type',
            'weight with packaging': 'gross weight', 'weight including packaging': 'gross weight'}.get(key, key)


class Missing(ValueError):
    pass


def relevant(key):
    return (re.search(r'\b(weight|mass)\b', key)
            or key.startswith(('product mass ', 'component mass ', 'material density', 'product material density', 'packaging ', 'package '))
            or key in {'product length', 'overall length', 'product width', 'product height',
                       'product outer diameter', 'product inner diameter', 'product wall thickness',
                       'product material volume', 'product material area', 'width', 'height', 'product identity title'})


class Evidence:
    def __init__(self, bundle):
        self.items, self.used = {}, []
        self.sold_unit = bundle.get('unitOfMeasure', {})
        self.sold_unit_used = False
        for s in bundle.get('sources', []):
            raw = s.get('value')
            if s.get('name') == 'Specification' and isinstance(raw, dict):
                key, value = label(raw.get('parameter', '')), raw.get('value')
            elif s.get('name') == 'Weight':
                key, value = label(source_label(s)), raw
            elif s.get('name') == 'Name':
                key, value = 'product identity title', raw
            else:
                continue
            if key in SOLD_UNIT_LABELS:
                continue  # Audit evidence lives in unitOfMeasure; never resolve UOM twice.
            if relevant(key):
                self.items.setdefault(key, []).append((s, value))
        self.context = digest({'unitOfMeasure': self.sold_unit.get('contextSha256'),
                              'sources': sorted({digest({k: s.get(k) for k in ('name', 'value', 'sourceUrl',
                         'sourceSha256', 'excerpt', 'claimScope')})
                         for group in self.items.values() for s, _ in group})})

    def use_sold_unit(self):
        """Consume the resolver's decision and proof, not its raw label/value."""
        unit = self.sold_unit
        if (not unit.get('value') or unit.get('status') not in {'REVIEW', 'ACCEPTED'}
                or unit.get('sha256') != uom_digest({k: v for k, v in unit.items() if k != 'sha256'})):
            raise ValueError('CANONICAL_UOM_PROOF_REQUIRED')
        ids = set(unit.get('inputEvidenceIds', []))
        sources = [s for s in unit.get('sources', []) if s.get('evidenceId') in ids]
        if not ids or ids != {s['evidenceId'] for s in sources} or not all(s.get('usable') for s in sources):
            raise ValueError('CANONICAL_UOM_PROVENANCE_REQUIRED')
        self.sold_unit_used = True
        for source in sources:
            if source not in self.used:
                self.used.append(source)

    def all_sources_approved(self):
        unit_ids = set(self.sold_unit.get('inputEvidenceIds', [])) if self.sold_unit_used and self.sold_unit.get('status') == 'ACCEPTED' else set()
        return (all(s.get('reviewRequired') is False or s.get('evidenceId') in unit_ids for s in self.used)
                and (not self.sold_unit_used or self.sold_unit.get('allSourcesApproved') is True))

    def get(self, *names):
        pairs = [p for n in names for p in self.items.get(n, [])]
        if not pairs:
            raise Missing('MISSING_INPUT:' + '|'.join(names))
        if len({digest(v) for _, v in pairs}) != 1:
            raise ValueError('WEIGHT_INPUT_CONFLICT:' + '|'.join(names))
        for s, _ in pairs:
            if (s.get('claimScope') != 'EXACT_VARIANT' or s.get('claimStatus') != 'SUPPORTED_CURRENT'
                    or not s.get('sourceUrl') or not s.get('excerpt')
                    or not re.fullmatch('[0-9a-f]{64}', str(s.get('sourceSha256', '')))):
                raise ValueError('WEIGHT_INPUT_PROVENANCE_REQUIRED')
            if s not in self.used:
                self.used.append(s)
        return pairs[0][1]

    def q(self, kind, *names):
        raw = self.get(*names)
        if not isinstance(raw, dict):
            source = next(self.items[n][0][0] for n in names if n in self.items)
            header = source_label(source)
            unit = source_unit(header, raw)
            if source.get('name') == 'Weight' and 'shopify_variant_weight_grams_to_lb' in str(source.get('method', '')):
                unit = 'lb'
            if unit and not re.search('[a-zA-Z]', str(raw)):
                raw = str(raw) + ' ' + unit
        return interval(raw, kind)


def unit_count(raw):
    n = source_number(raw)
    if n != n.to_integral_value() or n > 100000:
        raise ValueError('INVALID_SOLD_UNIT_COUNT')
    return Fraction(n)


def reference_model(doc, target, x):
    """Fit on current reference data, validate on separate SKUs; never target weight."""
    if not isinstance(doc, dict) or set(doc) != {'family', 'fit', 'validation'} or not doc['family']:
        raise ValueError('INVALID_REFERENCE_MODEL')
    rows, ids = {}, set()
    for group, minimum in (('fit', POLICY['referenceMinFit']), ('validation', POLICY['referenceMinValidation'])):
        data = doc[group]
        if not isinstance(data, list) or not minimum <= len(data) <= 128:
            raise ValueError('INSUFFICIENT_REFERENCE_DATA')
        rows[group] = []
        for r in data:
            if (not isinstance(r, dict) or set(r) != {'sku', 'family', 'length', 'netWeight', 'sourceUrl', 'sourceSha256', 'quote'}
                    or r['family'] != doc['family'] or not isinstance(r['sku'], str)
                    or not r['sku'].strip() or r['sku'].strip().casefold() == str(target).strip().casefold()
                    or r['sku'].strip().casefold() in ids):
                raise ValueError('REFERENCE_LEAKAGE_OR_SCOPE_MISMATCH')
            if (not re.match('https://[^/]+/', str(r['sourceUrl'])) or not r['quote']
                    or not re.fullmatch('[0-9a-f]{64}', str(r['sourceSha256']))):
                raise ValueError('REFERENCE_PROVENANCE_REQUIRED')
            ids.add(r['sku'].strip().casefold())
            a, b = interval(r['length'], 'length'), interval(r['netWeight'], 'mass')
            if a[0] != a[2] or b[0] != b[2]:
                raise ValueError('REFERENCE_POINT_VALUES_REQUIRED')
            rows[group].append((a[1], b[1]))
    fit = rows['fit']; n = Fraction(len(fit))
    mx, my = sum(a for a,b in fit)/n, sum(b for a,b in fit)/n
    denominator = sum((a-mx)**2 for a,b in fit)
    if denominator == 0:
        raise ValueError('REFERENCE_LENGTH_VARIATION_REQUIRED')
    slope = sum((a-mx)*(b-my) for a,b in fit)/denominator
    intercept = my-slope*mx
    if slope <= 0 or intercept < 0 or x[0] < min(a for a,b in fit) or x[2] > max(a for a,b in fit):
        raise ValueError('REFERENCE_EXTRAPOLATION_OR_INVALID_FIT')
    errors = [abs(intercept+slope*a-b) for a,b in rows['validation']]
    if any(e/b > Fraction(POLICY['referenceMaxRelativeError']) for e, (a,b) in zip(errors, rows['validation'])):
        raise ValueError('REFERENCE_VALIDATION_FAILED')
    margin = max(errors)
    mass = (intercept+slope*x[0]-margin, intercept+slope*x[1], intercept+slope*x[2]+margin)
    return mass, {'interceptLb': decimal_text(intercept), 'slopeLbPerIn': decimal_text(slope),
                  'fitCount': len(fit), 'validationCount': len(errors),
                  'maxValidationErrorLb': decimal_text(margin), 'targetExcluded': True,
                  'intervalKind': 'VALIDATION_RESIDUAL_ENVELOPE_NOT_CONFIDENCE_INTERVAL'}


def estimate(e, part_number):
    keys = e.items
    if 'product mass components' in keys:
        if str(e.get('product mass components complete')).casefold() != 'true':
            raise ValueError('COMPONENT_LIST_INCOMPLETE')
        parts = e.get('product mass components')
        if (not isinstance(parts, list) or not 1 <= len(parts) <= POLICY['maxComponents']
                or len({p.get('id') for p in parts if isinstance(p, dict)}) != len(parts)):
            raise ValueError('INVALID_OR_DUPLICATE_COMPONENTS')
        return add(*(component(p) for p in parts)), 'COMPONENT_SUM_V1', {'formula': 'sum(quantity * component_mass)'}
    if 'product mass reference model' in keys:
        doc = e.get('product mass reference model')
        if not isinstance(doc, dict) or e.get('product mass family') != doc.get('family'):
            raise ValueError('REFERENCE_FAMILY_MISMATCH')
        mass, proof = reference_model(doc, part_number, e.q('length', 'product length', 'overall length'))
        return mass, 'SERIES_LINEAR_V1', proof
    if 'product mass per length' in keys:
        return multiply(e.q('linear', 'product mass per length'), e.q('length', 'product length', 'overall length')), 'LINEAR_MASS_V1', {'formula': 'mass_per_length * length'}
    if 'product mass per area' in keys:
        return multiply(e.q('areal', 'product mass per area'), e.q('area', 'product material area')), 'AREAL_MASS_V1', {'formula': 'mass_per_area * area'}
    density = e.q('density', 'material density', 'product material density')
    if 'product material volume' in keys:
        volume = e.q('volume', 'product material volume')
        profile, formula = 'MATERIAL_VOLUME_V1', 'density * material_volume'
    else:
        geometry = str(e.get('product mass geometry')).strip().casefold()
        length = e.q('length', 'product length', 'overall length')
        if geometry == 'solid rectangular prism':
            volume = multiply(multiply(length, e.q('length', 'product width')), e.q('length', 'product height'))
        elif geometry in {'solid cylinder', 'hollow cylinder'}:
            outer = e.q('length', 'product outer diameter')
            area = multiply(outer, outer)
            if geometry == 'hollow cylinder':
                if 'product inner diameter' in keys:
                    inner = e.q('length', 'product inner diameter')
                    if 'product wall thickness' in keys:
                        calculated = subtract(outer, scaled(e.q('length', 'product wall thickness'), Fraction(2)))
                        if calculated != inner:
                            raise ValueError('WEIGHT_INPUT_CONFLICT:inner_diameter_vs_wall')
                else:
                    inner = subtract(outer, scaled(e.q('length', 'product wall thickness'), Fraction(2)))
                if inner[0] <= 0 or inner[2] >= outer[0]:
                    raise ValueError('INVALID_HOLLOW_GEOMETRY')
                area = subtract(area, multiply(inner, inner))
            volume = scaled(multiply(area, length), PI/4)
        else:
            raise ValueError('UNSUPPORTED_MASS_GEOMETRY')
        profile, formula = geometry.upper().replace(' ', '_') + '_V1', 'density * material_geometry_volume'
    return multiply(volume, density), profile, {'formula': formula}


def direct_weight(e, selected=None):
    """Choose explicit net, then unqualified declared mass, keeping every proof."""
    items = []
    for key, pairs in e.items.items():
        if selected is None and weight_kind(key) not in {'NET', 'PLAIN'}:
            continue
        for source, raw in pairs:
            if selected is not None and source['evidenceId'] not in selected:
                continue
            header = source_label(source)
            if source.get('name') == 'Weight' and 'shopify_variant_weight_grams_to_lb' in str(source.get('method', '')):
                header = 'Weight (lb)'
            q = parse_quantity(header, raw)
            if not q or q['unit'] != 'lb':
                raise ValueError('WEIGHT_NUMBER_OR_UNIT_UNVERIFIED')
            legacy_plain = (weight_kind(key) == 'PLAIN' and source.get('claimStatus') == 'MISSING'
                            and any(marker in str(source.get('method', '')) for marker in
                                ('review=PRODUCT_VS_SHIPPING_WEIGHT_UNVERIFIED',
                                 'official_pdf_scoped_v1:')))
            if (source.get('claimScope') != 'EXACT_VARIANT'
                    or source.get('claimStatus') != 'SUPPORTED_CURRENT' and not legacy_plain
                    or not source.get('sourceUrl') or not source.get('excerpt')
                    or not re.fullmatch('[0-9a-f]{64}', str(source.get('sourceSha256', '')))):
                raise ValueError('WEIGHT_INPUT_PROVENANCE_REQUIRED')
            items.append((source, q, source_unit(header, raw), weight_kind(key)))
    if not items or (selected is not None and {s['evidenceId'] for s, *_ in items} != selected):
        raise ValueError('WEIGHT_INPUT_PROVENANCE_REQUIRED')
    for i, (_, q, unit, _) in enumerate(items):
        for _, other, other_unit, _ in items[i+1:]:
            if not equivalent_mass(q['value'], other['value'], unit, other_unit):
                raise ValueError('WEIGHT_SOURCE_CONFLICT')
    items.sort(key=lambda t: (t[3] != 'NET', len(t[1]['value']), t[0]['evidenceId']))
    s, q, unit, kind = items[0]
    return q, kind, [i[0] for i in items]


def resolve(bundle):
    """Deterministic decision. Raw preview may compute, approval is separate."""
    with localcontext() as ctx:
        ctx.prec = 60
        return _resolve(bundle)


def _resolve(bundle):
    e = Evidence(bundle)
    result = {'version': POLICY['version'], 'status': 'REVIEW', 'route': 'MISSING',
              'reason': None, 'value': None, 'profileId': None, 'method': None,
              'inputEvidenceIds': [], 'allSourcesApproved': False, 'netVerified': False,
              'modelContextSha256': e.context, 'readyForExport': False, 'aiCalled': False, 'aiEligible': False}
    result['unitOfMeasureProof'] = {k: e.sold_unit.get(k) for k in
        ('value', 'status', 'allSourcesApproved', 'inputEvidenceIds', 'contextSha256', 'sha256')}
    try:
        if bundle.get('identityStatus') != 'EXACT':
            raise ValueError('EXACT_IDENTITY_REQUIRED')
        sold_unit = bundle.get('unitOfMeasure', {})
        resolution = None if bundle.get('version') == LEGACY else reconcile(bundle)
        if resolution:
            result['reconciliation'] = resolution
            if not resolution['selectedIds']:
                result.update(status='HOLD', reason=resolution['reason'])
                result['decisionSha256'] = digest(result)
                return result
        if sold_unit.get('status') == 'HOLD':
            raise ValueError('SOLD_UNIT_CONFLICT')
        if bundle.get('sourceRowStatus') == 'HOLD' or any(s.get('claimStatus') == 'CONFLICT' for g in e.items.values() for s,v in g):
            raise ValueError('WEIGHT_SOURCE_CONFLICT')
        kinds = {weight_kind(k) for k in e.items} - {None}
        if resolution or kinds & {'NET', 'PLAIN'}:
            q, kind, used = direct_weight(e, set(resolution['selectedIds']) if resolution else None)
            if resolution and sold_unit.get('value'):
                e.use_sold_unit()
            route = 'DIRECT_NET' if kind == 'NET' else 'DIRECT_DECLARED'
            basis = 'EXPLICIT_NET' if kind == 'NET' else 'DECLARED_UNQUALIFIED'
            if kind == 'SET':
                route, basis = 'SET', 'SOLD_SET'
            ids = [s['evidenceId'] for s in used + e.used]
            result.update(route=route,
                          status='AUTO_PROPOSED', reason='DECLARED_WEIGHT_ACCEPTED', method='SOURCE_DECLARED',
                          value={**q, 'value':rounded('Weight',q['value']), 'unroundedValue':q['value'],
                                 'method':'SOURCE_DECLARED', 'basis':basis,
                                 'netVerified': kind == 'NET'}, netVerified=kind == 'NET',
                          inputEvidenceIds=sorted(set(ids) if resolution else ids),
                          allSourcesApproved=e.all_sources_approved() and all(
                              s.get('reviewRequired') is False for s in used))
            result['decisionSha256'] = digest(result)
            return result
        if 'QUALIFIED' in kinds:
            result['route'] = 'QUALIFIED'
            raise Missing('QUALIFIED_WEIGHT_REQUIRES_INTERPRETATION')
        if 'SET' in kinds:
            result['route'] = 'SET'
            if sold_unit.get('value') not in {'Set', 'Kit'}:
                raise Missing('SET_MEMBER_WEIGHT_REQUIRED')
            e.use_sold_unit()
            total = e.q('mass', *(k for k in e.items if weight_kind(k) == 'SET'))
            if any(re.search(r'\b(gross|shipping|packag\w*)\b', k) for k in e.items if weight_kind(k) == 'SET'):
                raise Missing('SET_GROSS_REQUIRES_TARE')
            result.update(status='AUTO_PROPOSED',reason='SOLD_SET_WEIGHT_ACCEPTED',method='SOURCE_DECLARED',
                value={'value':rounded('Weight',decimal_text(total[1])),'unit':'lb','unroundedValue':decimal_text(total[1]),
                       'method':'SOURCE_DECLARED','basis':'SOLD_SET','netVerified':False},
                inputEvidenceIds=sorted(s['evidenceId'] for s in e.used),
                allSourcesApproved=e.all_sources_approved())
            result['decisionSha256'] = digest(result)
            return result
        gross, count, mass = None, Fraction(1), None
        if 'CASE' in kinds:
            result['route'] = 'CASE'
            if 'product mass case quantity' not in e.items:
                raise Missing('CASE_UNIT_BASIS_REQUIRES_MAPPING')
            if sold_unit.get('value') != 'Each':
                raise ValueError('CASE_PER_UNIT_REQUIRES_EACH_UOM')
            e.use_sold_unit()
            count = unit_count(e.get('product mass case quantity'))
            if str(e.get('product mass case identical units')).casefold() != 'true':
                raise Missing('CASE_IDENTICAL_UNITS_REQUIRED')
            case_names = [k for k in e.items if weight_kind(k) == 'CASE']
            gross_names = [k for k in case_names if re.search(r'\b(gross|shipping|packaged|packaging)\b', k)]
            net_names = [k for k in case_names if k not in gross_names]
            if net_names:
                mass = scaled(e.q('mass', *net_names), 1/count)
                profile, details, method = 'NET_CASE_PER_UNIT_V1', {'formula':'net_case / count', 'basis':'AVERAGE_SOLD_UNIT'}, 'DERIVED_NET'
            if gross_names:
                gross = scaled(e.q('mass', *gross_names), 1/count)
        if 'GROSS' in kinds:
            if 'CASE' in kinds:
                raise Missing('MIXED_CASE_AND_UNIT_GROSS_REQUIRES_MAPPING')
            result['route'] = 'GROSS'
            raw = e.get(*(k for k in e.items if weight_kind(k) == 'GROSS'))
            # Scalar table values may carry the unit in the original label.
            try:
                gross = interval(raw, 'mass')
            except ValueError:
                source = e.used[-1]
                q = parse_quantity(source['value']['parameter'], raw)
                if not q or q['unit'] != 'lb':
                    raise ValueError('GROSS_UNIT_UNVERIFIED')
                gross = (Fraction(q['value']),)*3
        elif 'BILLABLE' in kinds:
            result['route'] = 'BILLABLE_ONLY'
        if mass is not None:
            pass
        elif gross and 'TARE' in kinds:
            if str(e.get('product mass tare complete')).casefold() != 'true':
                raise ValueError('TARE_COMPLETENESS_REQUIRED')
            tare = scaled(e.q('mass', *(k for k in e.items if weight_kind(k) == 'TARE')), 1/count)
            mass, profile, details = subtract(gross, tare), 'GROSS_MINUS_TARE_V1', {'formula': 'gross - complete_tare'}
            method = 'DERIVED_NET'
        elif gross and not any(k in e.items for k in ('product mass components', 'product mass reference model',
                'product mass per length', 'product mass per area', 'product mass geometry', 'product material volume')):
            tare, details = estimate_packaging(e, gross, count, bundle)
            mass, profile, method = subtract(gross, tare), 'GROSS_MINUS_ESTIMATED_PACKAGING_V1', 'ENGINEERING_ESTIMATE'
        else:
            mass, profile, details = estimate(e, bundle.get('partNumber'))
            method = 'ENGINEERING_ESTIMATE'
        if mass[0] <= 0:
            raise ValueError('INVALID_MASS_BALANCE')
        if gross and mass[2] > gross[0]:
            raise ValueError('ESTIMATE_EXCEEDS_OR_OVERLAPS_GROSS')
        if (mass[2]-mass[0])/mass[1] > Fraction(POLICY['maxRelativeIntervalWidth']):
            raise ValueError('ESTIMATE_INTERVAL_TOO_WIDE')
        result.update(status='AUTO_PROPOSED', reason='FINAL_APPROVAL_REQUIRED', profileId=profile, method=method,
            value={'value': rounded('Weight', decimal_text(mass[1])), 'unit': 'lb',
                   'unroundedValue': decimal_text(mass[1]), 'method': method, 'netVerified': False,
                   'interval': {'min': decimal_text(mass[0]), 'max': decimal_text(mass[2]), 'unit': 'lb'},
                   'intervalKind': details.get('intervalKind', 'INPUT_SCENARIO_BOUNDS_NOT_CONFIDENCE_INTERVAL')},
            calculation=details, inputEvidenceIds=sorted({s['evidenceId'] for s in e.used}),
            allSourcesApproved=e.all_sources_approved())
        if result['calculation'].get('commentRequired'):
            result['comment'] = packaging_comment(result)
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
        result.update(reason=str(exc), status='HOLD' if 'CONFLICT' in str(exc) else 'REVIEW')
        if 'reconciliation' in result:
            result.update(status='HOLD', value=None)
            result['reconciliation'].update(selectedIds=[], reason=str(exc),
                question='Яке джерело підтверджує точну масу та одиницю продажу саме цього товару?',
                nextSource='Звірити позначення маси й артикул у технічному паспорті виробника.')
        result['aiEligible'] = (isinstance(exc, Missing) and result['status'] != 'HOLD'
                                and bool(bundle.get('unitOfMeasure', {}).get('value')))
    result['decisionSha256'] = digest(result)
    return result
