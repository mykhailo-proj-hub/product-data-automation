"""Versioned, bounded manufacturer statements; never infer missing assertions.

The parser supplies a verified physical scope. Matching this grammar alone is
not proof of identity, visibility, applicability, completeness or approval.
"""
import re

VERSION = 'ACCESSORY_CONDITIONS_V2'
QUALIFIER_COLUMNS = {'compatibility notes', 'market', 'applies to'}
MARKET_CODES = frozenset({'US', 'EU', 'UK', 'CA', 'AU'})
SECTION_GROUPS = {
    'accessories': 'accessory', 'compatible accessories': 'accessory',
    'consumables': 'consumable', 'spare parts': 'spare part',
    'wear parts': 'wear part', 'replacement parts': 'replacement part',
    'service parts': 'service part', 'related products': 'related',
    'variants': 'variant',
}


def relation_heading(text):
    match = re.fullmatch(r'(.+?)(?: for (.+))?', text, re.I)
    if not match:
        return None
    name, base = match.group(1).casefold(), match.group(2) or ''
    if name in SECTION_GROUPS:
        return {'group': SECTION_GROUPS[name], 'base': base, 'enumeration': SECTION_GROUPS[name] == 'accessory'}
    parts = re.split(r'\s+(?:and|&)\s+|\s*/\s*', name)
    if len(parts) == 2 and all(p in SECTION_GROUPS for p in parts):
        return {'group': 'unknown', 'base': base, 'enumeration': any(SECTION_GROUPS[p] == 'accessory' for p in parts)}
    return None
PART_LABEL = re.compile(
    r'(?:Item\s*#|Part\s*(?:#|No\.?|number)|Manufacturer\s+(?:Part\s*(?:#|No\.?|number)|article\s+number)|Order\s+No\.?)\s*:\s*(.+)',
    re.I,
)

INCLUSION_RULES = (
    ('EXACT_NOT_INCLUDED', r'not included with', 'NOT_INCLUDED'),
    ('EXACT_SOLD_SEPARATELY', r'sold separately for', 'NOT_INCLUDED'),
    ('EXACT_INCLUDED', r'included with', 'INCLUDED'),
)


def inclusion_statement(text: str, base: str, *, shared=False):
    """Return a statement for exactly the requested base, no suffix/prefix match.

    Shared scope means the *next* closed list, not all later descendants, another
    section, or all accessories of a family. The DOM compiler binds that list.
    """
    prefix = r'(?:items|accessories) listed below are\s+' if shared else ''
    for rule, predicate, state in INCLUSION_RULES:
        # Only statement words are case-insensitive; preserve exact SKU case,
        # including a trailing dot that is part of the manufacturer's token.
        if re.fullmatch('(?i:' + prefix + predicate + r'\s+)' + re.escape(base) + r'\.?', text):
            return {'grammarVersion': VERSION, 'rule': rule,
                    'subjectScope': 'NEXT_CLOSED_LIST' if shared else 'ENTRY',
                    'base': base, 'state': state, 'quote': text}
    return None


def table_conditions(data):
    """Compile only closed, explicitly bound row qualifiers; None = unresolved.

    A scope narrowing may name only members already enumerated by Base Part #.
    Unknown prose, references/footnotes and market hierarchies are not guessed.
    Every accepted clause retains its original column and text.
    """
    members = [s.strip() for s in data.get('base part #', '').split(',')]
    conditions = []
    for column in sorted(QUALIFIER_COLUMNS):
        text = data.get(column, '').strip()
        if not text:
            continue
        for clause in text.split(';'):
            clause = clause.strip()
            parsed = None
            if column == 'applies to':
                selected = [s.strip() for s in clause.split(',')]
                if selected and all(s and s in members for s in selected):
                    parsed = {'kind': 'APPLIES_TO', 'members': list(dict.fromkeys(selected)), 'rule': 'EXACT_ENUMERATION_SUBSET'}
            elif column == 'market':
                only = re.fullmatch(r'([A-Z ,]+)\s+(?i:only)', clause)
                except_ = re.fullmatch(r'(?i:All markets except)\s+([A-Z ,]+)', clause)
                match = only or except_
                if match:
                    markets = [s.strip() for s in match.group(1).split(',')]
                    if markets and all(m in MARKET_CODES for m in markets):
                        parsed = {'kind': 'MARKET_ONLY' if only else 'MARKET_EXCEPT',
                                  'markets': list(dict.fromkeys(markets)), 'rule': 'EXPLICIT_MARKET_SET'}
            elif column == 'compatibility notes':
                for member in members:
                    inc = inclusion_statement(clause, member)
                    if inc:
                        parsed = {**inc, 'kind': 'INCLUSION'}
                        break
                    for prefix, compatible in [('compatible with', True), ('not compatible with', False), ('incompatible with', False)]:
                        if re.fullmatch('(?i:' + prefix + r'\s+)' + re.escape(member) + r'\.?', clause):
                            parsed = {'kind': 'COMPATIBILITY', 'compatible': compatible,
                                      'base': member, 'rule': 'EXACT_COMPATIBILITY_STATEMENT'}
                            break
                    if parsed:
                        break
            if parsed is None:
                return None
            conditions.append({**parsed, 'grammarVersion': VERSION, 'column': column, 'quote': clause})
    return conditions


def entry_condition(text, base):
    """Native equivalent of bounded row conditions; caller binds entry scope."""
    inc = inclusion_statement(text, base)
    if inc:
        return {**inc, 'kind': 'INCLUSION'}
    for prefix, compatible in [('compatible with', True), ('not compatible with', False), ('incompatible with', False)]:
        if re.fullmatch('(?i:' + prefix + r'\s+)' + re.escape(base) + r'\.?', text):
            return {'grammarVersion': VERSION, 'kind': 'COMPATIBILITY', 'base': base,
                    'compatible': compatible, 'rule': 'EXACT_COMPATIBILITY_STATEMENT', 'quote': text}
    market = re.fullmatch(r'(?i:Market)\s*:\s*(.+)', text)
    if market:
        values = table_conditions({'base part #': base, 'market': market.group(1)})
        if values and len(values) == 1:
            return {**values[0], 'quote': text}
    group = re.fullmatch(r'(?i:Product type|Item class)\s*:\s*(.+)', text)
    groups = set(SECTION_GROUPS.values())
    if group and group.group(1).casefold() in groups:
        return {'grammarVersion': VERSION, 'kind': 'PRODUCT_GROUP', 'group': group.group(1).casefold(),
                'rule': 'EXPLICIT_ENTRY_CLASS', 'quote': text}
    return None
