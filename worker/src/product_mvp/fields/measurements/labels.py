"""Weight semantics: unit parentheses are removable, qualifiers are evidence."""
import re
from decimal import Decimal
from product_mvp.fields.measurements.policy import canonical_unit

VERSION = 'WEIGHT_LABELS_V1'


def normalize_label(value):
    def parenthesis(match):
        try:
            canonical_unit(match[1])
            return ' '
        except ValueError:
            if re.fullmatch(r'(?:g|kg|lb)/(?:cm|mm|m|in|ft)[23³²]?|(?:cm|mm|m|in|ft)[23³²]', match[1].strip(), re.I):
                return ' '
            return ' ' + match[1] + ' '
    return re.sub(r'\s+', ' ', re.sub(r'\(([^()]*)\)', parenthesis, str(value))).strip().casefold()


def weight_kind(value):
    key = normalize_label(value)
    if key.startswith(('packaging areal ', 'packaging ancillary ', 'packaging material ')):
        return None
    if not re.search(r'\b(weight|mass)\b', key) or key.startswith(('product mass ', 'component mass ')):
        return None
    if re.search(r'\b(billable|dimensional|volumetric|chargeable)\b', key):
        return 'BILLABLE'
    if re.search(r'\b(tare|packaging material|empty package)\b', key):
        return 'TARE'
    if re.search(r'\b(case|carton|box|pallet|pack)\b', key):
        return 'CASE'
    if re.search(r'\b(set|kit|bundle)\b', key):
        return 'SET'
    if re.search(r'\b(gross|shipping|packaged|package|packaging)\b', key):
        return 'GROSS'
    if key in {'net weight', 'product weight', 'net mass', 'product mass', 'weight net', 'mass net'}:
        return 'NET'
    if key in {'weight', 'mass'}:
        return 'PLAIN'
    return 'QUALIFIED'


def source_label(source, default='Weight'):
    value = source.get('value')
    if isinstance(value, dict) and value.get('parameter'):
        return str(value['parameter'])
    if source.get('sourceLabel'):
        return str(source['sourceLabel'])
    # Legacy scalar adapter rows retain the original semantic label in excerpt.
    if 'semantic_measurement' in str(source.get('method', '')):
        prefix = str(source.get('excerpt', '')).split(':', 1)[0]
        if len(prefix) < 120 and re.search(r'\b(weight|mass)\b', prefix, re.I):
            return prefix
    return default


def source_unit(label, raw):
    candidates = re.findall(r'\(([^()]*)\)', str(label))
    m = re.search(r'([a-zA-Z]+)\.?\s*$', str(raw))
    if m:
        candidates.insert(0, m[1])
    for item in candidates:
        try:
            return canonical_unit(item)
        except ValueError:
            if re.fullmatch(r'(?:g|kg|lb)/(?:cm|mm|m|in|ft)[23³²]?|(?:cm|mm|m|in|ft)[23³²]', item.strip(), re.I):
                return item.strip().casefold()
            continue
    return None


def equivalent_mass(a, b, unit_a=None, unit_b=None):
    """Tiny cross-unit conversion tolerance, not the peer outlier threshold.

    Same-unit distinct numbers remain conflicts. Cross-unit tolerance is bounded
    by BOTH 0.0005 lb and 0.01%; e.g. 7 lb vs integer 3175 g are compatible.
    """
    a, b = Decimal(str(a)), Decimal(str(b))
    if a == b:
        return True
    return bool(unit_a and unit_b and unit_a != unit_b
                and abs(a-b) <= min(Decimal('0.0005'), min(a, b)*Decimal('0.0001')))
