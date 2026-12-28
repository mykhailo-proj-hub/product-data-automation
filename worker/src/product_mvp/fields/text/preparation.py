"""Deterministic review-only text projection; never mutates or approves evidence.

The P025 profile removes explicit manufacturer aliases, not material identities.
No material mapping is shipped: a future mapping must have structured verified
exact-applicability proof and a new policy version. Unsupported HTML fails closed;
supported markup retains structure but never attributes or hyperlink targets.
"""
from bisect import bisect_right
from copy import deepcopy
from collections import Counter
from hashlib import sha256
from html import escape, unescape
from html.parser import HTMLParser
import json
import re
import unicodedata

from product_mvp.fields.text.policy import normalize_name_draft
from product_mvp.fields.text.branding_guard import FIXED_GUARDS, normalized_name, technical_alias

VERSION = 'TEXT_PREPARATION_V2'
PROFILES = {'P025': {'version': 'P025_BRAND_CLEANUP_V1',
                     'aliases': ['Merrill Manufacturing', 'Any Temp', 'Merrill'],
                     'unmappedMaterials': ['Zytel', 'Delrin', 'Ethafoam', 'Chromalox', 'DuPont']}}
TEXT_FIELDS = frozenset({'Name', 'Description', 'Specification'})
_TAGS = frozenset({'p', 'br', 'strong', 'em', 'b', 'i', 'ul', 'ol', 'li',
                   'table', 'thead', 'tbody', 'tr', 'th', 'td', 'a'})
# Retain the accepted markup policy. Only supported block tags create a
# boundary in the comparison view; inline tags never create whitespace.
_BLOCK_TAGS = _TAGS.intersection({'p', 'br', 'li', 'ul', 'ol', 'div', 'table',
                                  'tr', 'td', 'th', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'})
_MARKERS = re.compile(r'[®™℠]')
_MARKER_JOIN = re.compile(r'(?<=\w)[®™℠](?=\w)')
_URL = re.compile(r'(?:https?://|www\.)[^\s<>]+', re.I)
_EMAIL = re.compile(r'(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}')
_PHONE_LABEL = re.compile(r'\b(?:phone|telephone|tel|fax)\s*:', re.I)
_AMBIGUOUS_CONTACT = re.compile(r'\b(?:call|contact|phone|telephone|tel|fax)\b'
                                r'(?:\s+(?:us|at|on))*\s*[:#]?\s*\+?\(?\d', re.I)
_PHONE = re.compile(r'\b(?:phone|telephone|tel|fax)\s*:\s*'
                    r'((?:\+?1[ -]?)?(?:\(\d{3}\)[ -]?|\d{3}[ -])\d{3}[ -]\d{4}|\+?\d{7,15})'
                    r'(?![\w/-]|\s+\d)', re.I)


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def policy_sha256(project_id, brand_rules=None):
    if brand_rules and brand_rules.get('provenance') == 'OPERATOR_CONFIRMED':
        return _digest({'version': VERSION, 'projectId': project_id,
                        'brandRulesSha256': brand_rules['policySha256'],
                        'revision': brand_rules['revision'],
                        'contextCurrent': brand_rules.get('contextCurrent', False),
                        'markup': sorted(_TAGS), 'nameNormalizer': 'MECHANICAL_TEXT_DRAFT_V1'})
    return _digest({'version': VERSION, 'projectId': project_id,
                    'profile': PROFILES.get(project_id), 'markup': sorted(_TAGS),
                    'nameNormalizer': 'MECHANICAL_TEXT_DRAFT_V1'})


def row_identifiers(row):
    values = [row.get('partNumber')]
    values.extend(f.get('value') for f in row.get('fields', [])
                  if f.get('name') in {'Part #', 'Model #'})
    return tuple(sorted({v for v in values if isinstance(v, str) and v}))


def _word_pattern(words):
    return re.compile(r'(?<!\w)(?:' + '|'.join(re.escape(w) for w in
                      sorted(words, key=len, reverse=True)) + r')(?!\w)', re.I)


def _markup_views(tokens):
    """Keep raw concatenation and a block-separated comparison view."""
    raw, blocked, boundaries = [], [], []
    offset = 0
    for kind, token in tokens:
        if kind == 'text':
            if raw:
                boundaries.append(offset)
            raw.append(token)
            blocked.append(token)
            offset += len(token)
        elif kind == 'tag' and token[1:-1].lstrip('/') in _BLOCK_TAGS:
            blocked.append('\n')
    return ''.join(raw), ''.join(blocked), boundaries


def _crosses_token_boundary(matches, boundaries):
    for match in matches:
        index = bisect_right(boundaries, match.start())
        if index < len(boundaries) and boundaries[index] < match.end():
            return True
    return False


def _mask_protected_spans(value, protected_spans):
    """Separate protected SKUs without shifting Unicode/token-boundary offsets."""
    chunks, offset = [], 0
    for start, end in protected_spans:
        chunks.extend((value[offset:start], ' ' * (end - start)))
        offset = end
    chunks.append(value[offset:])
    return ''.join(chunks)


def _has_unprotected_match(matches, protected_spans):
    """Retain the guard against aliases assembled across several whole IDs."""
    spans = iter(protected_spans)
    span = next(spans, None)
    for match in matches:
        while span is not None and span[1] <= match.start():
            span = next(spans, None)
        if span is None or match.start() < span[0] or match.end() > span[1]:
            return True
    return False


class _SafeMarkup(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tokens = []
        self.stack = []
        self.issues = []
        self.transformations = []

    def handle_starttag(self, tag, attrs):
        if tag not in _TAGS:
            self.issues.append('UNSUPPORTED_OR_UNSAFE_HTML')
        if attrs:
            if tag == 'a' and all(k == 'href' and v and
                    re.match(r'^(?:https?://|mailto:|tel:)', v, re.I) for k, v in attrs):
                self.transformations.append('REMOVE_LINK_TARGET')
            else:
                self.issues.append('UNSUPPORTED_HTML_ATTRIBUTES')
        if tag != 'br':
            self.stack.append(tag)
        if tag != 'a':
            self.tokens.append(('tag', '<' + tag + '>'))
        else:
            self.transformations.append('UNWRAP_LINK')

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag != 'br':
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.issues.append('MALFORMED_HTML')
        else:
            self.stack.pop()
        if tag != 'a':
            self.tokens.append(('tag', '</' + tag + '>'))

    def handle_data(self, value):
        self.tokens.append(('text', value))

    def handle_comment(self, data):
        self.transformations.append('REMOVE_HTML_COMMENT')

    def handle_decl(self, decl):
        self.issues.append('UNSUPPORTED_OR_UNSAFE_HTML')

    def handle_pi(self, data):
        self.issues.append('UNSUPPORTED_OR_UNSAFE_HTML')


def _clean_plain(value, *, aliases, materials, identifiers, issues, transformations,
                 _protected_spans=None):
    # A brand can be a scope-bearing fact, not merely marketing. Explicit
    # compatibility/replacement targets require review instead of deletion.
    if aliases:
        alias = r'(?:' + '|'.join(re.escape(a) for a in sorted(aliases, key=len, reverse=True)) + r')'
        dependent = (r'(?<!\w)' + alias + r'(?:[’\']s)?\s+(?:compatible|compatibility)\b|'
                     r'\b(?:compatible|compatibility|fits?|replacement|replace)\s+'
                     r'(?:(?:with|for|of)\s+)?(?:(?:a|the)\s+)?' + alias + r'(?!\w)|'
                     r'\b(?:only|except|excluding|not\s+for|for\s+use\s+with)\s+'
                     r'(?:the\s+)?' + alias + r'(?!\w)')
        if re.search(dependent, value, re.I):
            issues.append('BRAND_DEPENDENT_TECHNICAL_CLAUSE')
        # Arbitrary operator aliases may themselves carry material/construction
        # identity. Never silently erase a scope-bearing technical noun phrase.
        material = (r'\b(?:made\s+(?:of|from)|material|construction|constructed\s+(?:of|from)|'
                    r'coated\s+with|molded\s+(?:of|from)|manufactured\s+from)\b[^.;\n]{0,80}' + alias +
                    r'|' + alias + r'(?:[®™℠])?\s+(?:resin|polymer|nylon|plastic|foam|rubber|'
                    r'coating|material|insulation|alloy|composite)\b')
        if re.search(material, value, re.I):
            issues.append('BRAND_DEPENDENT_MATERIAL_CLAUSE')
    if re.search(r'\b(?:made|manufactured|supplied)\s+by\s+[A-Za-z]', value, re.I):
        issues.append('SCOPE_BEARING_MANUFACTURER_CLAUSE')
    # Unknown marked names must be inspected before deleting their markers.
    for match in re.finditer(r'([\w-]+(?:\s+[\w-]+){0,2})\s*[®™℠]', value):
        if not any(re.search(re.escape(a) + r'\s*$', match[1], re.I)
                   for a in (*aliases, *materials)):
            issues.append('UNKNOWN_MARKED_TRADE_NAME')
    if materials and (_word_pattern(materials).search(value) or any(
            normalized_name(m) in normalized_name(value) for m in materials)):
        issues.append('UNVERIFIED_MATERIAL_TRADE_NAME_MAPPING')
    if aliases and _word_pattern(aliases).search(unicodedata.normalize('NFKC', value)) and not _word_pattern(aliases).search(value):
        issues.append('AMBIGUOUS_NORMALIZED_BRAND_ALIAS')
    protected = sorted(set(identifiers), key=len, reverse=True)
    pattern = '|'.join(r'(?<![\w-])' + re.escape(i) + r'(?![\w-])' for i in protected)
    parts = re.split('(' + pattern + ')', value) if pattern else [value]
    for i in range(0, len(parts), 2):
        text = parts[i]
        if aliases:
            text, count = _word_pattern(aliases).subn('', text)
            if count: transformations.append('REMOVE_PROJECT_BRAND_ALIAS')
        text, count = _MARKERS.subn('', text)
        if count: transformations.append('REMOVE_TRADEMARK_MARKER')
        for regex, action in ((_URL, 'REMOVE_URL'), (_EMAIL, 'REMOVE_EMAIL')):
            text, count = regex.subn('', text)
            if count: transformations.append(action)
        def phone(match):
            digits = re.sub(r'\D', '', match[1])
            if 7 <= len(digits) <= 15:
                transformations.append('REMOVE_LABELLED_PHONE')
                return ''
            return match[0]
        text = _PHONE.sub(phone, text)
        if _PHONE_LABEL.search(text) or _AMBIGUOUS_CONTACT.search(text):
            issues.append('AMBIGUOUS_PHONE_CONTACT')
        parts[i] = text
    if _protected_spans is not None:
        # Odd slices were whole identifiers in THIS original text token. Edits
        # to preceding unprotected slices shift their final local positions.
        offset = 0
        for index, part in enumerate(parts):
            if index % 2:
                _protected_spans.append((offset, offset + len(part)))
            offset += len(part)
    return ''.join(parts)


def prepare_text(field, value, *, project_id, identifiers=(), brand_rules=None):
    """Return a fingerprinted candidate, never an export-ready value."""
    identifiers = tuple(sorted({i for i in identifiers if isinstance(i, str) and i}))
    policy = policy_sha256(project_id, brand_rules)
    issues, transformations = [], []
    profile = PROFILES.get(project_id, {})
    aliases = tuple(profile.get('aliases', ()))
    materials = tuple(FIXED_GUARDS)
    if brand_rules is not None:
        if brand_rules.get('projectId') != project_id:
            issues.append('BRAND_POLICY_PROJECT_MISMATCH')
        if brand_rules.get('provenance') == 'OPERATOR_CONFIRMED':
            profile = brand_rules
            aliases = tuple(brand_rules.get('aliases', ()))
            materials = tuple(dict.fromkeys((*FIXED_GUARDS, *brand_rules.get('guardedNames', ()))))
            if brand_rules.get('contextCurrent') is not True:
                issues.append('STALE_BRAND_POLICY_CONTEXT')
        elif brand_rules.get('provenance') == 'UNCONFIGURED':
            issues.append('BRAND_PROFILE_NOT_CONFIGURED')
            aliases = ()
            profile = {}
        elif brand_rules.get('provenance') != 'LEGACY_P025' or project_id != 'P025':
            issues.append('INVALID_BRAND_POLICY')
    if any(normalized_name(a) in normalized_name(g) or normalized_name(g) in normalized_name(a)
           for a in aliases for g in materials):
        issues.append('REMOVABLE_ALIAS_OVERLAPS_GUARD')
        aliases = ()
    if any(technical_alias(a) for a in aliases):
        issues.append('TECHNICAL_NAME_AS_BRAND_ALIAS')
        aliases = ()

    def clean(item):
        if isinstance(item, dict):
            if aliases and isinstance(item.get('parameter'), str):
                if re.search(r'\b(?:material|construction|compatibility|compatible|fits?|replacement)\b', item['parameter'], re.I):
                    if _word_pattern(aliases).search(str(item.get('value', ''))):
                        issues.append('BRAND_DEPENDENT_TECHNICAL_PARAMETER')
            return {key: clean(val) for key, val in item.items()}
        if isinstance(item, list):
            return [clean(val) for val in item]
        if not isinstance(item, str):
            return deepcopy(item)
        decoded = unescape(item)
        if not profile and _word_pattern(a for p in PROFILES.values()
                for a in (*p['aliases'], *p['unmappedMaterials'])).search(decoded):
            issues.append('BRAND_PROFILE_NOT_CONFIGURED')
        markup = bool(re.search(r'<[!/?A-Za-z]', decoded))
        if markup:
            parser = _SafeMarkup()
            parser.feed(decoded)
            parser.close()
            if parser.stack: parser.issues.append('MALFORMED_HTML')
            if re.search(r'<[!/?A-Za-z][^>]*$', decoded):
                parser.issues.append('MALFORMED_HTML')
            issues.extend(parser.issues)
            transformations.extend(parser.transformations)
            visible, blocked_visible, boundaries = _markup_views(parser.tokens)
            if _MARKER_JOIN.search(blocked_visible):
                issues.append('MARKER_JOIN')
            # Block boundaries separate complete words. Raw spans still detect
            # a literal identifier assembled across any text-token boundary.
            identifier_pattern = '|'.join(r'(?<![\w-])' + re.escape(i) + r'(?![\w-])'
                                          for i in sorted(identifiers, key=len, reverse=True))
            if identifier_pattern:
                full_ids = Counter(m[0] for m in re.finditer(identifier_pattern, blocked_visible))
                token_ids = Counter(m[0] for kind, t in parser.tokens if kind == 'text'
                                    for m in re.finditer(identifier_pattern, t))
                if (full_ids != token_ids or _crosses_token_boundary(
                        re.finditer(identifier_pattern, visible), boundaries)):
                    issues.append('IDENTIFIER_SPLIT_ACROSS_MARKUP')
            # A brand split across tags cannot safely be removed by a local token edit.
            if aliases:
                # Mask only whole IDs found inside original text tokens. A
                # separator also exposes an outside split alias next to a SKU.
                brand_tokens = [(kind, _mask_protected_spans(token,
                    (m.span() for m in re.finditer(identifier_pattern, token)))
                    if kind == 'text' and identifier_pattern else token)
                    for kind, token in parser.tokens]
                # Keep the existing unmasked split defense as well: an alias
                # assembled across several distinct protected IDs is unsafe.
                for checked_tokens in (parser.tokens, brand_tokens):
                    brand_visible, brand_blocked, _ = _markup_views(checked_tokens)
                    all_matches = Counter(m[0].casefold() for m in _word_pattern(aliases).finditer(brand_blocked))
                    token_matches = Counter(m[0].casefold() for kind, t in checked_tokens if kind == 'text'
                                            for m in _word_pattern(aliases).finditer(t))
                    if (all_matches != token_matches or _crosses_token_boundary(
                            _word_pattern(aliases).finditer(brand_visible), boundaries)):
                        issues.append('BRAND_SPLIT_ACROSS_MARKUP')
                        break
            _clean_plain(visible, aliases=aliases, materials=materials, identifiers=identifiers,
                         issues=issues, transformations=[])
            rendered, raw_protected, blocked_protected = [], [], []
            raw_offset = blocked_offset = 0
            for kind, token in parser.tokens:
                if kind == 'tag':
                    rendered.append(token)
                    if token[1:-1].lstrip('/') in _BLOCK_TAGS:
                        blocked_offset += 1
                    continue
                local_spans = []
                cleaned_token = _clean_plain(token, aliases=aliases, materials=materials,
                    identifiers=identifiers, issues=issues, transformations=transformations,
                    _protected_spans=local_spans)
                raw_protected.extend((raw_offset + start, raw_offset + end)
                                     for start, end in local_spans)
                blocked_protected.extend((blocked_offset + start, blocked_offset + end)
                                         for start, end in local_spans)
                raw_offset += len(cleaned_token)
                blocked_offset += len(cleaned_token)
                rendered.append(escape(cleaned_token, quote=False))
            result = ''.join(rendered)
            final_parser = _SafeMarkup()
            final_parser.feed(result)
            final_parser.close()
            final_visible, final_blocked, _ = _markup_views(final_parser.tokens)
            # Use positional IDs selected inside original tokens, never IDs
            # re-discovered in either merged view. Whitespace masking restores
            # alias word boundaries on BOTH sides of each whole protected SKU.
            if aliases and (any(_word_pattern(aliases).search(masked) for masked in (
                    _mask_protected_spans(final_visible, raw_protected),
                    _mask_protected_spans(final_blocked, blocked_protected)))
                    or _has_unprotected_match(_word_pattern(aliases).finditer(final_visible), raw_protected)):
                issues.append('RESIDUAL_BRAND_AFTER_PREPARATION')
        else:
            if _MARKER_JOIN.search(decoded):
                issues.append('MARKER_JOIN')
            result = _clean_plain(decoded, aliases=aliases, materials=materials,
                identifiers=identifiers, issues=issues, transformations=transformations)
        if field == 'Name':
            if markup:
                issues.append('NAME_MARKUP_UNSUPPORTED')
            normalized = normalize_name_draft(result, identifiers=identifiers)
            if normalized != result: transformations.append('NORMALIZE_NAME_DRAFT')
            result = normalized
            if len(result) > 150: issues.append('NAME_OVER_150_CHARACTERS')
        else:
            result = re.sub(r'[ \t]+', ' ', result).strip()
        if not result or (markup and not re.sub(r'<[^>]*>', '', result).strip()):
            issues.append('EMPTY_AFTER_PREPARATION')
        return result

    if field in TEXT_FIELDS and value is None:
        issues.append('EMPTY_SOURCE_VALUE')
    # Exception/non-text fields are immutable, not even normalized or branded.
    if field not in TEXT_FIELDS:
        issues = []
    cleaned = clean(value) if field in TEXT_FIELDS else deepcopy(value)
    issues = list(dict.fromkeys(issues))
    blocked = any(i != 'NAME_OVER_150_CHARACTERS' for i in issues)
    return {'version': VERSION, 'policySha256': policy,
            'sha256': _digest({'field': field, 'original': value, 'policySha256': policy,
                               'identifiers': identifiers}),
            'value': None if blocked else cleaned,
            'preparationStatus': 'BLOCKED' if blocked else ('CLEANED' if cleaned != value else 'UNCHANGED'),
            'issues': issues, 'transformations': list(dict.fromkeys(transformations)),
            'readyForExport': False, 'aiUsed': False}


def build_prepared_texts(row, *, project_id, brand_rules=None):
    """Recompute from raw fields only; preserve duplicate fields and positions."""
    entries = []
    for position, field in enumerate(row.get('fields', [])):
        if field.get('name') not in TEXT_FIELDS:
            continue
        binding = deepcopy(field)
        prepared = prepare_text(field['name'], field.get('value'), project_id=project_id,
                                identifiers=row_identifiers(row), brand_rules=brand_rules)
        prepared['sha256'] = _digest({'preparationSha256': prepared['sha256'],
                                    'sourceBinding': binding, 'position': position,
                                    'rowStatus': row.get('status')})
        prepared.update(field=field['name'], position=position,
                        sourceStatus=field.get('status', field.get('claimStatus')),
                        sourceReviewRequired=field.get('reviewRequired', True),
                        sourceBinding=binding)
        if row.get('status') == 'HOLD' or field.get('claimStatus') == 'CONFLICT':
            prepared.update(value=None, preparationStatus='BLOCKED')
            prepared['issues'].append('SOURCE_HOLD_OR_CONFLICT')
        entries.append(prepared)
    return {'version': VERSION, 'policySha256': policy_sha256(project_id, brand_rules), 'entries': entries}
