"""Mass constraints from the frozen exact row. Narrative can veto, never supply a value."""
import operator
import re
from decimal import Decimal
from itertools import combinations

from product_mvp.fields.unit_of_measure import LABELS as SALE_LABELS
from .labels import equivalent_mass, normalize_label, source_label, source_unit, weight_kind
from .policy import decimal_text, parse_quantity, source_number


_RELATIONS = {'<': '<', 'less than': '<', 'under': '<', 'below': '<',
              '<=': '<=', '≤': '<=', 'at most': '<=', 'no more than': '<=', 'up to': '<=',
              '>': '>', 'more than': '>', 'over': '>', 'above': '>',
              '>=': '>=', '≥': '>=', 'at least': '>=', 'no less than': '>='}
_REL = '|'.join(sorted(_RELATIONS, key=len, reverse=True))
_AFTER = r'\s+(?:or (?:less|more)|max(?:imum)?|min(?:imum)?)\b'
_SUFFIX = re.compile(_AFTER + '$', re.I)
_TEST = {'<': operator.lt, '<=': operator.le, '>': operator.gt, '>=': operator.ge}
_PREFIX = re.compile(rf'(?P<op>{_REL})\s*', re.I)
_WEIGHS = re.compile(
    rf'\bweighs?\s+(?P<raw>(?:(?:{_REL})\s*)?(?:a|one|\d+(?:[.,]\d+)?|\d+\s*/\s*\d+|[¼½¾⅛⅜⅝⅞])\s*'
    rf'(?:lbs?|pounds?|oz|ounces?|kg|kilograms?|g|grams?)\b(?:{_AFTER})?)'
    r'(?!\s*(?:/|force\b|[-–]\s*\d))', re.I)
_CELL_MASS = re.compile(
    rf'\b(?:weight|mass)(?:\s*\([a-z]+\))?\s*[:=]?\s*(?:{_REL}|'
    r'(?:\d+(?:[.,]\d+)?)\s*(?:lbs?|pounds?|oz|ounces?|kg|kilograms?|g|grams?)\b)', re.I)
_TABLE_MASS = re.compile(r'<th\b[^>]*>\s*[^<>]*(?:weight|mass)\s*</th>', re.I)
SALE_SOURCES = SALE_LABELS | {'name', 'description', 'sale form', 'product type'}
_NEXT = 'Перевірити технічний паспорт виробника для точного артикула і комплектації, розділ маси та комплектності.'


def _subject(prefix):
    sentence = re.split(r'[.!?;\r\n]', prefix)[-1].casefold()
    nouns = set(re.findall(r'\b[a-z]+\b', sentence))
    matches = [kind for kind, words in (
        ('SHIPMENT', {'shipment', 'shipping', 'package', 'packaged', 'box', 'carton'}),
        ('KIT', {'kit', 'set', 'bundle'}),
        ('DEVICE', {'device', 'instrument', 'tester', 'product', 'unit', 'tool', 'gauge', 'meter'}),
    ) if nouns & words]
    return matches[0] if len(matches) == 1 else 'UNSPECIFIED'


def _observations(source, sold):
    raw = source['value']
    if source['name'] == 'Description' and isinstance(raw, str):
        for match in _WEIGHS.finditer(raw):
            yield _subject(raw[max(0, match.start()-180):match.start()]), '', match['raw'], match[0]
    elif source['name'] in {'Weight', 'Specification'}:
        if source['name'] == 'Specification' and not isinstance(raw, dict):
            return
        label = source_label(source)
        key = normalize_label(label)
        kind = weight_kind(label)
        subject = {'PLAIN': 'UNSPECIFIED', 'NET': sold or 'DEVICE', 'GROSS': 'SHIPMENT',
                   'SET': 'KIT'}.get(kind)
        if re.search(r'\b(gross|shipping|package|packaged|packaging|shipment)\b', key) and kind in {'SET', 'QUALIFIED'}:
            subject = 'SHIPMENT'
        if key in {'device weight', 'device mass', 'instrument weight', 'instrument mass'}:
            subject = 'DEVICE'
        if subject:
            value = str(raw.get('value') if isinstance(raw, dict) else raw).strip()
            yield subject, label, value, value


def _locate(excerpt, label, quote):
    """An exact cell must include the complete quantity and its own label."""
    if not isinstance(excerpt, str) or not quote:
        return None
    start = excerpt.find(quote)
    if start < 0 or excerpt.find(quote, start + 1) >= 0:
        return None
    end = start + len(quote)
    if label:
        left = re.sub(r'</?[a-zA-Z][^>]*>', ' ', excerpt[:start]).strip().rstrip(':').strip()
        right = re.sub(r'</?[a-zA-Z][^>]*>', ' ', excerpt[end:]).strip()
        if left.casefold() != label.strip().casefold() or right not in ('', '.'):
            return None
    return [start, end]


def _parse(label, raw):
    prefix = _PREFIX.match(raw)
    op = _RELATIONS[prefix['op'].lower()] if prefix else '='
    text = raw[prefix.end():] if prefix else raw
    suffix = _SUFFIX.search(text)
    if suffix and not prefix:
        text = text[:suffix.start()]
        op = '<=' if suffix[0].lstrip().lower().startswith(('or less', 'max')) else '>='
    text = re.sub(r'^(?:a|one)\s+', '1 ', text, flags=re.I)
    parsed = parse_quantity(label, text)
    if not parsed or parsed['unit'] != 'lb':
        return None
    unit = source_unit(label, text)
    if not unit:
        return None
    value = source_number(re.sub(r'[a-z]+\.?$', '', text, flags=re.I).strip())
    return op, decimal_text(value), 'lb' if unit == 'lbs' else unit, parsed['value']


def _compatible(group):
    exact = [c for c in group if c['operator'] == '=']
    for a, b in combinations(exact, 2):
        if not equivalent_mass(a['pounds'], b['pounds'], a['unit'], b['unit']):
            return False
    lower, upper = [], []
    for c in group:
        op, limit = c['operator'], Decimal(c['pounds'])
        if op == '=':
            continue
        if any(not _TEST[op](Decimal(e['pounds']), limit) for e in exact):
            return False
        (lower if op.startswith('>') else upper).append((limit, len(op) == 1))
    if not lower or not upper:
        return True
    lo, open_lo = max(lower)
    hi, open_hi = min(upper, key=lambda v: (v[0], not v[1]))
    return lo < hi or (lo == hi and not open_lo and not open_hi)


def reconcile(bundle):
    """Explain multiple scopes, bounds and conflicting values before any fallback.

    Only a structured exact source can be selected. Source approval, sale-unit
    proof, positive quantity and provenance checks still run in the resolver.
    """
    sale = bundle.get('unitOfMeasure', {}).get('value')
    sold = {'Kit': 'KIT', 'Set': 'KIT', 'Each': 'DEVICE'}.get(sale)
    part = bundle.get('partNumber')
    variant = bundle.get('variantId', bundle.get('rowId'))
    claims, structured, scopes = [], set(), set()
    invalid = needs_scope = False
    for source in bundle.get('sources', []):
        if source.get('claimScope') != 'EXACT_VARIANT':
            if source.get('name') in ('Weight', 'Specification') and any(_observations(source, sold)):
                invalid = True
            continue
        value = source['value']
        scope = value if isinstance(value, dict) else {}
        foreign = any(obj.get('partNumber', part) != part or obj.get('variantId', variant) != variant
                      for obj in (source, scope))
        if foreign and str(scope.get('parameter', source['name'])).strip().casefold() in SALE_SOURCES:
            invalid = True
            needs_scope = True
        for subject, label, raw, quote in _observations(source, sold):
            scopes.add(subject)
            excerpt = source.get('excerpt') or ''
            parsed = _parse(label, raw)
            locator = _locate(excerpt, label, quote)
            kind = weight_kind(label)
            # Legacy scalar adapters can supply non-cell excerpts. A printed
            # measurement and its qualifiers, however, must match as a whole.
            printed = _CELL_MASS.search(str(excerpt)) or _TABLE_MASS.search(str(excerpt))
            needs_scope |= (foreign or not label or bool(_PREFIX.match(raw) or _SUFFIX.search(raw))
                            or kind == 'QUALIFIED'
                            or kind == 'SET' and subject == 'SHIPMENT'
                            or bool(printed and not locator and parsed))
            if label and printed and parsed and not locator and isinstance(excerpt, str):
                # The projection disagrees with a printed cell. Keep the actual
                # operand for the reviewer, never use it to repair the candidate.
                invalid = True
                cell = re.fullmatch(r'\s*' + re.escape(label) + r'(?:\s*[:=]\s*|\s+)([^\r\n]+)', excerpt, re.I)
                if cell:
                    quote = cell[1].strip()
                    parsed = _parse(label, quote)
                    locator = _locate(excerpt, label, quote)
            if (not parsed or not locator or foreign or not source.get('sourceUrl')
                    or not re.fullmatch('[0-9a-f]{64}', str(source.get('sourceSha256')))):
                invalid = True
                continue
            op, number, unit, pounds = parsed
            claims.append(dict(partNumber=part, variant=variant, quantity='mass', object=subject,
                               operator=op, value=number, unit=unit, pounds=pounds, quote=quote,
                               sourceUrl=source['sourceUrl'], sourceSha256=source['sourceSha256'],
                               evidenceId=source['evidenceId'], locator=locator))
            if label and op == '=' and quote == raw:
                structured.add(source['evidenceId'])
    subjects = {c['object'] for c in claims}
    conflict = any(not _compatible([c for c in claims if c['object'] == key]) for key in subjects)
    if not scopes or (not needs_scope and not conflict and len(scopes) < 2):
        return None  # Existing single-scope, case, tare and estimation rules.
    record = {'claims': claims, 'selectedIds': [], 'bundleSha256': bundle['sha256']}

    def hold(reason, question):
        return dict(record, reason=reason, question=question, nextSource=_NEXT)

    if (bundle.get('sourceRowStatus') == 'HOLD' or
            any(s.get('claimStatus') == 'CONFLICT' for s in bundle['sources'])):
        return hold('WEIGHT_SOURCE_CONFLICT', 'Який доказ усуває зафіксовану суперечність для цього товару?')
    if invalid or not part or not variant:
        return hold('WEIGHT_EVIDENCE_INCOMPLETE', 'Які точні значення і межі підтверджені для цього артикула та варіанта?')
    if conflict:
        return hold('WEIGHT_SOURCE_CONFLICT', 'Яке значення маси для того самого об’єкта правильне за даними виробника?')
    if 'UNSPECIFIED' in subjects:
        return hold('WEIGHT_SCOPE_UNRESOLVED', 'Що саме зважено у полі Weight — прилад, комплект чи відправлення? Яка маса товару без пакування?')
    if (sale and not sold) or (not sale and 'KIT' in subjects and 'DEVICE' in subjects):
        return hold('WEIGHT_SCOPE_UNRESOLVED', 'Що продається за цим артикулом — окремий прилад чи комплект?')
    target = sold or 'DEVICE'
    chosen = {c['evidenceId'] for c in claims if c['object'] == target and c['evidenceId'] in structured}
    if not chosen:
        return hold('WEIGHT_EXACT_REQUIRED', 'Яка точна маса одиниці продажу без пакування?')
    if not sold and not any(weight_kind(source_label(s)) == 'NET' for s in bundle['sources']
                            if s['evidenceId'] in chosen):
        return hold('WEIGHT_SCOPE_UNRESOLVED', 'Чи продається прилад окремо і яка його маса без пакування?')
    return dict(record, selectedIds=sorted(chosen), object=target)
