"""Candidate-local missing market joins over verified canonical captures.

No independent resolver or mutation of raw observations. Caller verifies every
capture and still processes every original assertion, issue and conflict.
"""
from product_mvp.fields.accessories.grammar import MARKET_CODES
from product_mvp.fields.box_qty import digest

VERSION = 'ACCESSORIES_MARKET_FACETS_V1'


def _supported_facets(record):
    base = record.get('baseMarket', '')
    value = record.get('candidateMarket', '')
    scope = record.get('marketScope', '')
    return (base in MARKET_CODES | {''} and scope in {'', 'NEUTRAL', 'SPECIFIC'}
            and (not value or _market(record) is not None))


def _market(record):
    value = record.get('candidateMarket', '')
    scope = record.get('marketScope', '')
    if scope not in {'', 'NEUTRAL', 'SPECIFIC'}:
        return None
    if value.casefold() in {'neutral', 'all markets'}:
        return ('NEUTRAL', 'neutral') if scope != 'SPECIFIC' else None
    if value in MARKET_CODES:
        return ('SPECIFIC', value) if scope != 'NEUTRAL' else None
    if not value and scope == 'NEUTRAL':
        return ('NEUTRAL', 'neutral')
    return None


def _parent(field, record):
    return {'sourceUrl': field['sourceUrl'], 'sourceSha256': field['sourceSha256'],
            'locator': record['locator'], 'recordSha256': digest(record),
            'quote': record['quote']}


def join_markets(original, field, captures, owner):
    """Fill only absent facets, from exact same-base/candidate/authority rows.

    Missing values are distinct from explicit UNKNOWN. Neutrality never follows
    from URL language, token suffix, product type, or lack of restrictions.
    """
    record = dict(original)
    if (record.get('scope', 'EXACT_VARIANT') != 'EXACT_VARIANT'
            or not record.get('candidate', '').strip() or not record.get('base')
            or not _supported_facets(record)):
        return record, []
    authority = owner(field, record.get('candidateManufacturer', ''))
    peers = [(other, source) for source, capture in captures
             if capture.get('status') == 'COMPLETE'
             for other in capture.get('records', [])
             if other.get('scope', 'EXACT_VARIANT') == 'EXACT_VARIANT'
             and _supported_facets(other)
             and other.get('base') == record['base']
             and other.get('candidate', '').strip() == record['candidate'].strip()
             and owner(source, other.get('candidateManufacturer', '')) == authority
             and other.get('locator') and other.get('quote')]
    if not peers:
        return record, []
    base_values = {r.get('baseMarket') for r, _ in peers if r.get('baseMarket') in MARKET_CODES}
    candidate_values = {_market(r) for r, _ in peers} - {None}
    issues = []
    if len(base_values) > 1:
        issues.append('BASE_MARKET_CONFLICT')
    specific = {v for kind, v in candidate_values if kind == 'SPECIFIC'}
    if len(specific) > 1:
        issues.append('CANDIDATE_MARKET_SOURCE_CONFLICT')
    if issues:
        return record, issues
    joined = {}
    parents = []
    if not record.get('baseMarket') and len(base_values) == 1:
        value = next(iter(base_values))
        record['baseMarket'] = value
        joined['baseMarket'] = value
        parents.extend(_parent(f, r) for r, f in peers if r.get('baseMarket') == value)
    if not record.get('candidateMarket') and not record.get('marketScope') and len(candidate_values) == 1:
        kind, value = next(iter(candidate_values))
        record['candidateMarket'], record['marketScope'] = value, kind
        joined.update(candidateMarket=value, marketScope=kind)
        parents.extend(_parent(f, r) for r, f in peers if _market(r) == (kind, value))
    if joined:
        parents = sorted({digest(p): p for p in parents}.values(),
                         key=lambda p: (p['sourceUrl'], p['sourceSha256'], p['locator'], p['recordSha256']))
        record['marketJoinProof'] = {'rule': VERSION, 'status': 'DERIVED',
            'base': record['base'], 'candidate': record['candidate'].strip(),
            'qualifiedAuthority': list(authority), 'original': _parent(field, original),
            'filledFacets': joined, 'parents': parents}
    return record, []
