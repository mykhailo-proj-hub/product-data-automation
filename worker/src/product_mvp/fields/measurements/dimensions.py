"""Evidence-bound selection of a repeated axis, not a claimed measurement.

Deterministic product-type rules operate on exact-product titles and original
axis labels. They do not read teacher answers, estimate from images, dispatch AI
or grant approval. Unknown/ambiguous constructions remain exceptions.
"""
from decimal import Decimal
import re

from product_mvp.fields.measurements.policy import rounded

POLICY = {
    'version': 'REPEATED_AXIS_SELECTION_V1',
    'slenderMinRatio': '3',
    'rules': {
        'SLENDER_HYDRANT_TRANSVERSE_V1': 'yard hydrant|heated hydrant|water riser',
        'SLENDER_ROD_TRANSVERSE_V1': 'rod|shaft|dowel|pole|post|straight tube|straight pipe',
        'ROUND_DISC_DIAMETER_V1': 'disc|disk|washer|wheel|pulley|flange',
        'SQUARE_SECTION_TRANSVERSE_V1': 'square (?:tube|bar|rod|post)',
    },
    'titleBlockers': r'\b(?:kit|set|pair|pack|replacement|repair|accessory|adapter|cap|cover|'
                     r'elbow|tee|bracket|bent|curved|angled|irregular|rectangular)\b',
}


def _title_sources(bundle):
    result = []
    for source in bundle['sources']:
        if (source.get('name') != 'Name' or source.get('claimScope') != 'EXACT_VARIANT'
                or source.get('claimStatus') not in {'SUPPORTED_CURRENT', 'MISSING'}
                or not source.get('sourceUrl') or not source.get('excerpt')
                or not re.fullmatch('[0-9a-f]{64}', str(source.get('sourceSha256') or ''))):
            continue
        title = source.get('value')
        if not isinstance(title, str) or not title.strip() or len(title) > 2000:
            continue
        # A copied title may be a review candidate; never use generated text with
        # no source quotation, truncated text or instructions as identity proof.
        if title not in source['excerpt'] or '…' in title or '...' in title:
            continue
        result.append(source)
    return result


def select_repeated_axis(bundle, candidates, *, conflict=False):
    result = {'version': POLICY['version'], 'status': 'REVIEW', 'reason': None,
              'proposedDimensions': {}, 'readyForExport': False, 'derivation': None,
              'allSourcesApproved': False}
    if conflict or bundle.get('sourceRowStatus') == 'HOLD':
        return dict(result, status='HOLD', reason='SOURCE_CONFLICT')
    if bundle.get('identityStatus') != 'EXACT':
        return dict(result, reason='EXACT_IDENTITY_REQUIRED')
    if bundle.get('sourceRowStatus') in {'REJECTED', 'STOPPED'}:
        return dict(result, reason='OPERATOR_STOP_OR_REJECTION')
    groups = {}
    sources = {s['evidenceId']: s for s in bundle['sources']}
    # A third incomplete candidate must not be overwritten by an inference.
    all_axes = {c['axis'] for c in candidates if c.get('axis') and c['axis'] != 'weight'}
    if len(all_axes) != 2:
        return dict(result, status='NOT_NEEDED' if len(all_axes) == 3 else 'REVIEW',
                    reason='THREE_AXES_PRESENT' if len(all_axes) == 3 else 'EXACTLY_TWO_AXES_REQUIRED')
    for c in candidates:
        source = sources.get(c.get('evidenceId'), {})
        if source.get('claimStatus') not in {'SUPPORTED_CURRENT', 'MISSING'}:
            continue
        if re.search(r'TRUNCATED|MIXED_VARIANT', str(source.get('method', ''))):
            return dict(result, status='HOLD', reason='UNSAFE_SOURCE_CONTENT')
        if c.get('axis') not in all_axes or c.get('objectKind') != 'PRODUCT' or c.get('origin') != 'PARSER':
            continue
        if not c.get('quantity') or c['quantity']['unit'] != 'in':
            continue
        if set(c.get('reasons', [])) - {'SOURCE_APPROVAL_REQUIRED'}:
            continue
        groups.setdefault(c['axis'], []).append(c)
    if set(groups) != all_axes:
        return dict(result, reason='TWO_EXACT_PRODUCT_DIMENSIONS_REQUIRED')
    for group in groups.values():
        if len({Decimal(c['quantity']['value']) for c in group}) != 1:
            return dict(result, status='HOLD', reason='DIMENSION_SOURCE_CONFLICT')
    titles = _title_sources(bundle)
    if not titles:
        return dict(result, reason='EXACT_PRODUCT_TYPE_REQUIRED')
    matches = set()
    matched_sources = []
    for source in titles:
        title = source['value'].casefold()
        if (re.search(POLICY['titleBlockers'], title) or re.search(r'\b(?:fits|compatible with|non-round)\b', title)
                or re.search(r'\b\d+\s*(?:pcs?|pack)\b', title)
                or re.search(r'\bfor\s+(?:a\s+|an\s+)?(?:hydrant|pipe|shaft|rod|wheel|pump)\b', title)):
            return dict(result, reason='COMPLEX_OR_ACCESSORY_PRODUCT')
        found = {rule for rule, pattern in POLICY['rules'].items()
                 if re.search(r'\b(?:' + pattern + r')\b', title)}
        # Square-section is more specific than the rod family.
        if 'SQUARE_SECTION_TRANSVERSE_V1' in found:
            found.discard('SLENDER_ROD_TRANSVERSE_V1')
        if 'SLENDER_HYDRANT_TRANSVERSE_V1' in found:
            found.discard('SLENDER_ROD_TRANSVERSE_V1')
        matches.update(found)
        if found:
            matched_sources.append(source)
    if len(matches) != 1:
        return dict(result, reason='AMBIGUOUS_PRODUCT_TYPE' if matches else 'NO_PRODUCT_RULE')
    rule = next(iter(matches))
    axis_names = set(groups)
    repeat = None
    basis = 'GEOMETRIC_RULE'
    if rule == 'ROUND_DISC_DIAMETER_V1':
        if 'diameter' in axis_names and len(axis_names & {'length', 'height', 'thickness'}) == 1:
            repeat = 'diameter'
    else:
        longitudinal = axis_names & {'length', 'height'}
        transverse = axis_names & {'width', 'diameter'}
        if len(longitudinal) == len(transverse) == 1:
            long_axis, cross_axis = next(iter(longitudinal)), next(iter(transverse))
            if rule == 'SQUARE_SECTION_TRANSVERSE_V1':
                repeat = cross_axis
            elif (Decimal(groups[long_axis][0]['quantity']['value']) /
                  Decimal(groups[cross_axis][0]['quantity']['value'])) >= Decimal(POLICY['slenderMinRatio']):
                repeat = cross_axis
                basis = 'PRODUCT_TYPE_BUSINESS_ESTIMATE'
    if repeat is None:
        return dict(result, reason='AXIS_LABELS_OR_PROPORTIONS_AMBIGUOUS')
    # All original source references remain attached; numbers are never invented
    # independently of the two inputs. This is a proxy envelope, not metrology.
    entries = [(axis, group[0], False) for axis, group in groups.items()]
    entries.append((repeat, groups[repeat][0], True))
    entries.sort(key=lambda e: Decimal(e[1]['quantity']['value']), reverse=True)
    values = {}
    try:
        for field, (axis, c, is_derived) in zip(('Length', 'Width', 'Height'), entries, strict=True):
            values[field] = {'value': rounded(field, c['quantity']['value']), 'unit': 'in',
                             'unroundedValue': c['quantity']['value'], 'manufacturerAxis': axis,
                             'method': 'DERIVED_BY_RULE' if is_derived else 'OBSERVED'}
    except ValueError as exc:
        return dict(result, reason=str(exc))
    derivation = {'method': 'DERIVED_BY_RULE', 'basis': basis, 'ruleId': rule,
                  'repeatedAxis': repeat,
                  'inputValues': {a: g[0]['quantity'] for a, g in groups.items()},
                  'inputEvidenceIds': sorted({c['evidenceId'] for g in groups.values() for c in g}),
                  'typeEvidenceIds': sorted({s['evidenceId'] for s in matched_sources}),
                  'explanation': 'Repeat the transverse dimension of this product type; not an independently measured third axis.',
                  'measuredThirdAxis': False}
    approved = (all(not c['reasons'] for g in groups.values() for c in g)
                and all(s.get('claimStatus') == 'SUPPORTED_CURRENT' and s.get('reviewRequired') is False
                        for s in matched_sources))
    return dict(result, status='AUTO_PROPOSED', reason='PRODUCT_TYPE_AND_AXIS_RULE',
                proposedDimensions=values, derivation=derivation, allSourcesApproved=approved)
