"""General packaging estimates; assumptions never become manufacturer facts.

No network, AI, training labels or target-net fitting. Catalog carton masses
are model references, not proof of the product's actual packaging.
"""
from __future__ import annotations

import re
from fractions import Fraction
from decimal import Decimal, ROUND_HALF_UP

from product_mvp.fields.measurements.quantities import interval, add, scaled, multiply, decimal_text, digest, component

POLICY = {
    'version': 'PACKAGING_ESTIMATE_V1',
    'commentField': 'Comment',
    'clearanceIn': '2',
    'cartonMassFactors': ['0.75', '1', '1.25'],
    'ancillaryMassFactors': ['0', '0.1', '0.3'],
    'minAreaRatio': '0.25', 'maxAreaRatio': '4', 'maxGrossLb': '40',
    'maxLengthIn': '60', 'maxTransverseIn': '36',
    'calibration': 'PROVISIONAL_SCENARIOS_NOT_EMPIRICAL_ACCURACY',
    'references': [
        {'id': 'LONG_SINGLE_WALL', 'dimensionsIn': ['48', '6', '6'], 'massLb': '0.97',
         'sourceUrl': 'https://www.thepackagingsupply.com/Shop/P4866-C7143.aspx',
         'quote': 'Weight: Approximately 0.97 lbs per box', 'observedDate': '2026-09-15'},
        {'id': 'COMPACT_HEAVY_SINGLE_WALL', 'dimensionsIn': ['12', '12', '12'], 'massLb': '1.208',
         'sourceUrl': 'https://www.thepackagingsupply.com/Shop/PHD1212-C25.aspx',
         'quote': 'Weight: Approximately 1.208 lbs per box', 'observedDate': '2026-09-15'},
        {'id': 'LARGE_SINGLE_WALL', 'dimensionsIn': ['24', '18', '18'], 'massLb': '2.232',
         'sourceUrl': 'https://www.thepackagingsupply.com/Shop/P241818-C5.aspx',
         'quote': 'Weight: Approximately 2.232 lbs per box', 'observedDate': '2026-09-15'},
    ],
}
START, END = '[Weight estimate]', '[/Weight estimate]'


def _surface(dims):
    a, b, c = dims
    return 2 * (a*b + a*c + b*c)


def estimate_packaging(e, gross, count, bundle):
    # Shared exact arithmetic retains the existing units and source precision.
    keys, assumptions = e.items, []
    if 'packaging components' in keys:
        parts = e.get('packaging components')
        if str(e.get('packaging components complete')).casefold() != 'true':
            raise ValueError('PACKAGING_COMPONENTS_INCOMPLETE')
        if (not isinstance(parts, list) or not 1 <= len(parts) <= 64
                or len({p.get('id') for p in parts if isinstance(p, dict)}) != len(parts)):
            raise ValueError('INVALID_PACKAGING_COMPONENTS')
        tare = scaled(add(*(component(p) for p in parts)), 1/count)
        details = {'formula': 'gross_per_unit - sum(packaging_components) / count',
                   'assumptions': ['Packaging component quantities/masses describe the whole gross unit.'],
                   'packagingModel': 'COMPONENTS', 'reference': None}
    elif 'packaging reference tare' in keys:
        # Applies to any packaging type; exact applicability must be reviewed.
        reason = e.get('packaging reference applicability')
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('PACKAGING_REFERENCE_APPLICABILITY_REQUIRED')
        tare = scaled(e.q('mass', 'packaging reference tare'), 1/count)
        details = {'formula': 'gross_per_unit - reference_tare / count',
                   'assumptions': [reason], 'packagingModel': 'REFERENCE_TARE', 'reference': None}
    elif 'packaging areal mass' in keys:
        # Bag/sheet/crate skins etc. Explicit total area; no guessed thickness.
        shell = multiply(e.q('areal', 'packaging areal mass'), e.q('area', 'packaging material area'))
        extra = e.q('mass', 'packaging ancillary mass')
        tare = scaled(add(shell, extra), 1/count)
        details = {'formula': 'gross_per_unit - (packaging_area * areal_mass + ancillary_mass) / count',
                   'assumptions': ['Supplied material area and ancillary mass cover all packaging.'],
                   'packagingModel': 'AREA_MASS', 'reference': None}
    else:
        packing = str(e.get('packaging type')).strip().casefold() if 'packaging type' in keys else ''
        if packing and packing not in {'box', 'carton', 'corrugated box', 'cardboard box', 'коробка'}:
            raise ValueError('PACKAGING_REFERENCE_OR_COMPONENTS_REQUIRED')
        if gross[2] * count > Fraction(POLICY['maxGrossLb']):
            raise ValueError('PACKAGING_HEAVY_UNIT_REQUIRES_PROFILE')
        package_axes = ['package length', 'package width', 'package height']
        if any(n in keys for n in package_axes):
            dims = [e.q('length', n) for n in package_axes]
            assumptions.append('Package dimensions are used as an approximate carton envelope.')
        else:
            if count != 1:
                raise ValueError('CASE_PACKAGE_DIMENSIONS_REQUIRED')
            axes = (('product length', 'overall length'), ('product width', 'width'), ('product height', 'height'))
            if all(any(n in keys for n in names) for names in axes):
                dims = [e.q('length', *names) for names in axes]
            else:
                from product_mvp.fields.measurements.dimensions import select_repeated_axis
                inferred = select_repeated_axis(bundle, bundle.get('candidates', []))
                if inferred['status'] != 'AUTO_PROPOSED':
                    raise ValueError('PACKAGING_PRODUCT_ENVELOPE_REQUIRED')
                proof = inferred['derivation']
                ids = set(proof['inputEvidenceIds'] + proof['typeEvidenceIds'])
                for s in bundle['sources']:
                    if s['evidenceId'] in ids:
                        if s.get('claimStatus') != 'SUPPORTED_CURRENT' or s.get('claimScope') != 'EXACT_VARIANT':
                            raise ValueError('PACKAGING_PRODUCT_ENVELOPE_PROVENANCE_REQUIRED')
                        if s not in e.used:
                            e.used.append(s)
                dims = [(Fraction(inferred['proposedDimensions'][n]['unroundedValue']),)*3
                        for n in ('Length','Width','Height')]
                assumptions.append('One product axis is derived by '+proof['ruleId']+'; not a measured axis.')
            gap = Fraction(POLICY['clearanceIn'])
            dims = [tuple(x + gap for x in axis) for axis in dims]
            assumptions.append('Carton envelope assumed: each product axis plus 2 in total clearance.')
        ordered = sorted(dims, key=lambda x: x[1], reverse=True)
        if ordered[0][2] > Fraction(POLICY['maxLengthIn']) or ordered[1][2] > Fraction(POLICY['maxTransverseIn']):
            raise ValueError('PACKAGING_SIZE_OUTSIDE_PROFILE')
        if not packing:
            assumptions.append('Corrugated carton assumed; actual packaging type is not confirmed.')
        points = [d[1] for d in ordered]
        if points[0] / points[1] >= 3:
            ref = POLICY['references'][0]
        elif points[0] <= 16:
            ref = POLICY['references'][1]
        else:
            ref = POLICY['references'][2]
        area_ref = _surface([Fraction(x) for x in ref['dimensionsIn']])
        ratios = tuple(_surface([d[i] for d in ordered]) / area_ref for i in range(3))
        if ratios[0] < Fraction(POLICY['minAreaRatio']) or ratios[2] > Fraction(POLICY['maxAreaRatio']):
            raise ValueError('PACKAGING_SIZE_OUTSIDE_PROFILE')
        base = Fraction(ref['massLb'])
        tare = tuple(base * ratios[i] * (Fraction(POLICY['cartonMassFactors'][i])
                      + Fraction(POLICY['ancillaryMassFactors'][i])) / count for i in range(3))
        assumptions.extend(['Carton mass scaled by envelope surface area; board grade is a model assumption.',
                            'Ancillary packaging assumed at 10% of carton mass (scenario 0–30%).',
                            'Carton variation scenario ±25%; bounds are not a statistical confidence interval.'])
        details = {'formula': 'gross_per_unit - reference_carton_mass * area_ratio * (carton_factor + ancillary_factor) / count',
                   'packagingModel': ref['id'], 'reference': ref, 'assumptions': assumptions,
                   'envelopeIn': [decimal_text(x) for x in points],
                   'surfaceAreaRatio': decimal_text(ratios[1])}
    details.update(packagingPolicy=POLICY, packagingPolicySha256=digest(POLICY),
                   grossLb=decimal_text(gross[1]), soldUnitCount=decimal_text(count),
                   estimatedTareLb=decimal_text(tare[1]),
                   tareIntervalLb={'min': decimal_text(tare[0]), 'max': decimal_text(tare[2])},
                   coefficient=decimal_text(1-tare[1]/gross[1]), commentRequired=True,
                   intervalKind='PACKAGING_SCENARIOS_NOT_CONFIDENCE_INTERVAL')
    return tare, details


def comment(decision):
    """Bound to the actual calculated output, not an independently editable fact."""
    if decision.get('status') != 'AUTO_PROPOSED' or not decision.get('calculation', {}).get('commentRequired'):
        return None
    d = decision['calculation']
    tare = Decimal(d['estimatedTareLb']).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    tare_text = format(tare, 'f') if tare else d['estimatedTareLb']
    coefficient = Decimal(d['coefficient']).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
    return (f"{START} З ваги з пакуванням {d['grossLb']} lb віднято приблизну вагу пакування "
            f"{tare_text} lb. Орієнтовна вага без пакування: "
            f"{decision['value']['value']} lb. Коефіцієнт: {coefficient}. "
            f"Профіль {d['packagingModel']}; фактичне пакування не зважувалось. {END}")


def merge_comment(existing, note):
    if not isinstance(existing, str):
        raise ValueError('COMMENT_MUST_BE_TEXT')
    if existing.count(START) != existing.count(END) or existing.count(START) > 1:
        raise ValueError('WEIGHT_COMMENT_MARKERS_AMBIGUOUS')
    if START in existing:
        if existing.index(END) < existing.index(START):
            raise ValueError('WEIGHT_COMMENT_MARKERS_AMBIGUOUS')
        return re.sub(re.escape(START) + r'.*?' + re.escape(END), lambda _: note, existing, flags=re.S)
    return existing + ('\n' if existing else '') + note
