"""Pure validation of independently reviewed imported AI_TEXT for one exact row.

The caller supplies the trusted review digest and an authoritative, current
source/fact resolver. Neither approval nor resolver authority comes from JSON.
This module does not mutate sources or invoke the existing runtime AI path.
"""
from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
from html.parser import HTMLParser
import json
import re

VERSION = 'IMPORTED_AI_TEXT_V1'
NAME_VERSION = 'IMPORTED_AI_NAME_V1'
SHA = re.compile(r'[0-9a-f]{64}\Z')
MAX_TEXT = 32_768
MAX_ITEMS = 512
CLAIM_KEYS = {'claimId', 'projectId', 'rowId', 'sourceBinding', 'sourceId',
              'factId', 'locator', 'quote', 'sourceSha256'}
UNIT_KEYS = {'unitId', 'blockId', 'start', 'end', 'text', 'claimIds'}
PAYLOAD_KEYS = {'version', 'projectId', 'rowId', 'sourceBinding', 'modelNumber',
                'values', 'claims', 'units'}
TERM_KEYS = {'abbreviation', 'expansion', 'quote', 'sourceUrl', 'sourceSha256', 'archiveManifest'}


class AgentTextError(ValueError):
    """Imported text must remain on review when any required proof fails."""


def digest(value):
    """Canonical SHA for a *caller-trusted* independent review of this payload."""
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False).encode()).hexdigest()


class _Blocks(HTMLParser):
    """Versioned visible p/li blocks; inline markup never creates evidence gaps."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []
        self.active = None
        self.stack = []

    def handle_starttag(self, tag, attrs):
        if attrs or tag not in {'p', 'strong', 'em', 'ul', 'ol', 'li', 'br'}:
            raise AgentTextError('AI_TEXT_HTML_INVALID')
        parent = self.stack[-1] if self.stack else None
        if tag in {'p', 'li'}:
            if self.active is not None or (tag == 'p' and parent is not None) or (tag == 'li' and parent not in {'ul', 'ol'}):
                raise AgentTextError('AI_TEXT_HTML_INVALID')
            self.active = []
        elif tag in {'strong', 'em', 'br'}:
            if self.active is None:
                raise AgentTextError('AI_TEXT_HTML_INVALID')
            if tag == 'br':
                self.active.append('\n')
                return
        elif self.active is not None or parent not in {None, 'ul', 'ol'}:
            raise AgentTextError('AI_TEXT_HTML_INVALID')
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag == 'br':
            return
        if not self.stack or self.stack.pop() != tag:
            raise AgentTextError('AI_TEXT_HTML_INVALID')
        if tag in {'p', 'li'}:
            self.blocks.append(''.join(self.active))
            self.active = None

    def handle_data(self, data):
        if self.active is not None:
            self.active.append(data)
        elif data.strip():
            raise AgentTextError('AI_TEXT_BLOCK_COVERAGE_INVALID')

    def handle_comment(self, data):
        raise AgentTextError('AI_TEXT_HTML_INVALID')

    handle_decl = handle_comment
    handle_pi = handle_comment
    unknown_decl = handle_comment


def visible_blocks(values):
    """Return exact decoded visible blocks and Unicode codepoint offsets for v1.

    Name is Name:0; Description p/li blocks are Description:0, :1, ... in
    document order. A br contributes a newline. No whitespace is normalized.
    All substantive text must occur inside these legal blocks.
    """
    if (not isinstance(values, dict) or set(values) != {'Name', 'Description'}
            or any(not isinstance(v, str) or not v.strip() or len(v) > MAX_TEXT for v in values.values())):
        raise AgentTextError('AI_TEXT_VALUES_INVALID')
    from product_mvp.fields.product_html import validate_content
    from product_mvp.fields.value_format import ExportBlocked
    try:
        validate_content(values)
    except (ExportBlocked, ValueError, TypeError) as exc:
        raise AgentTextError('AI_TEXT_CONTENT_INVALID: ' + str(exc)) from exc
    parser = _Blocks()
    parser.feed(values['Description'])
    parser.close()
    if parser.stack or not parser.blocks or parser.blocks[0] != values['Name']:
        raise AgentTextError('AI_TEXT_HEADER_NAME_MISMATCH')
    return {'Name:0': values['Name'], **{'Description:'+str(i): value for i, value in enumerate(parser.blocks)}}


def _name_blocks(values):
    if (not isinstance(values, dict) or set(values) != {'Name'}
            or any(not isinstance(v, str) or not v.strip() or len(v) > MAX_TEXT for v in values.values())):
        raise AgentTextError('AI_TEXT_VALUES_INVALID')
    from product_mvp.fields.product_html import validate_content
    from product_mvp.fields.value_format import ExportBlocked
    try:
        validate_content(values)
    except (ExportBlocked, ValueError, TypeError) as exc:
        raise AgentTextError('AI_TEXT_CONTENT_INVALID: ' + str(exc)) from exc
    return {'Name:0': values['Name']}


def _string(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= MAX_TEXT


# Guard marker: task 1048, owner 21.12 «З іншої сторінки виробника». Claude review pending.
def _check_terminology(terms, blocks, units, claims, source_urls, resolve):
    if not isinstance(terms, list) or not 1 <= len(terms) <= MAX_ITEMS or not callable(resolve):
        raise AgentTextError('AI_TEXT_TERMINOLOGY_INVALID')
    seen = set()
    for term in terms:
        if not isinstance(term, dict) or set(term) != TERM_KEYS or not all(_string(v) for v in term.values()):
            raise AgentTextError('AI_TEXT_TERMINOLOGY_INVALID')
        abbreviation, expansion = term['abbreviation'], term['expansion']
        if (not re.fullmatch(r'[A-Z][A-Z0-9]{1,15}', abbreviation)
                or not re.fullmatch(r'[A-Za-z][A-Za-z -]{1,119}[A-Za-z]', expansion)
                or ' ' not in expansion or abbreviation in seen or not SHA.fullmatch(term['sourceSha256'])):
            raise AgentTextError('AI_TEXT_TERMINOLOGY_INVALID')
        seen.add(abbreviation)
        short, long = map(re.escape, (abbreviation, expansion))
        if not re.fullmatch(rf'(?:{short} \({long}(?: - [^()]+)?\)|{long} \({short}\))', term['quote']):
            raise AgentTextError('AI_TEXT_TERMINOLOGY_PAIR_REQUIRED')
        occurrences = [(key, match.start(), match.end()) for key, text in blocks.items()
                       for match in re.finditer(rf'(?<!\w){long}(?!\w)', text)]
        if not occurrences:
            raise AgentTextError('AI_TEXT_TERMINOLOGY_UNUSED')
        for key, start, end in occurrences:
            ids = (cid for unit in units if unit['blockId'] == key and unit['start'] <= start and unit['end'] >= end
                   for cid in unit['claimIds'] if re.search(rf'(?<!\w){short}(?!\w)', claims[cid]['quote']))
            if not any(resolve(deepcopy(term), source_urls[cid]) is True for cid in ids):
                raise AgentTextError('AI_TEXT_TERMINOLOGY_NOT_PROVEN')


def validate_agent_text(payload, *, project_id, row_id, source_binding,
                        reviewed_sha256, resolve_claim, part_number,
                        model_number=None, resolve_terminology=None):
    """Return a validated detached payload, or raise AgentTextError.

    reviewed_sha256 must come from the caller's independent review authority;
    digesting unreviewed imported JSON at the call site grants no review. The
    review binds exact values, every segment's text/offsets and ordered claim
    IDs, and complete evidence metadata. Empty support or uncovered text fails.

    resolve_claim(claim) must resolve live approved exact-row source/fact refs
    from authoritative state. It returns every CLAIM_KEYS value unchanged plus
    current=True, quoteVerified=True, sourceBytes (retained capture bytes), and
    retainedText (authoritative extraction). The caller owns applicability,
    conflict and fact approval checks as well as the positive locator/quote
    check. We require that positive result, recompute capture SHA, and check
    the exact quote in retained text again. The resolver receives a copy.

    This proof alone neither authorizes an actor nor persists an approval.
    """
    if (not isinstance(payload, dict) or set(payload) not in (PAYLOAD_KEYS, PAYLOAD_KEYS | {'terminology'})
            or payload.get('version') not in (VERSION, NAME_VERSION) or not callable(resolve_claim)
            or not all(_string(v) for v in (project_id, row_id, source_binding, part_number))):
        raise AgentTextError('AI_TEXT_PAYLOAD_INVALID')
    if any(payload[key] != value for key, value in (
            ('projectId', project_id), ('rowId', row_id), ('sourceBinding', source_binding))):
        raise AgentTextError('AI_TEXT_ROW_BINDING_INVALID')
    if (model_number is not None and not _string(model_number)) or payload['modelNumber'] != model_number:
        raise AgentTextError('AI_TEXT_MODEL_NUMBER_INVALID')
    try:
        reviewed = isinstance(reviewed_sha256, str) and SHA.fullmatch(reviewed_sha256) and digest(payload) == reviewed_sha256
    except (ValueError, TypeError, RecursionError):
        reviewed = False
    if not reviewed:
        raise AgentTextError('AI_TEXT_INDEPENDENT_REVIEW_REQUIRED')
    blocks = (_name_blocks(payload['values']) if payload['version'] == NAME_VERSION
              else visible_blocks(payload['values']))
    name = payload['values']['Name'].lstrip()
    if model_number is None and (name == part_number or
            (name.startswith(part_number) and len(name) > len(part_number) and
             not (name[len(part_number)].isalnum() or name[len(part_number)] in '_-'))):
        raise AgentTextError('AI_TEXT_MODEL_NUMBER_PART_SUBSTITUTION')
    claims, units = payload['claims'], payload['units']
    if any(not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS for items in (claims, units)):
        raise AgentTextError('AI_TEXT_EVIDENCE_REQUIRED')
    by_id = {}
    for claim in claims:
        if (not isinstance(claim, dict) or set(claim) != CLAIM_KEYS
                or not all(_string(value) for value in claim.values())
                or not SHA.fullmatch(claim['sourceSha256'])
                or claim['claimId'] in by_id
                or any(claim[key] != payload[key] for key in ('projectId', 'rowId', 'sourceBinding'))):
            raise AgentTextError('AI_TEXT_CLAIM_BINDING_INVALID')
        by_id[claim['claimId']] = claim
    covered = {key: [] for key in blocks}
    seen_units, used = set(), set()
    for unit in units:
        if (not isinstance(unit, dict) or set(unit) != UNIT_KEYS or not _string(unit['unitId'])
                or unit['unitId'] in seen_units or not isinstance(unit['blockId'], str)
                or unit['blockId'] not in blocks or type(unit['start']) is not int or type(unit['end']) is not int
                or not _string(unit['text']) or not isinstance(unit['claimIds'], list)
                or not unit['claimIds'] or not all(_string(c) for c in unit['claimIds'])
                or len(unit['claimIds']) != len(set(unit['claimIds']))
                or any(c not in by_id for c in unit['claimIds'])):
            raise AgentTextError('AI_TEXT_UNIT_INVALID')
        text = blocks[unit['blockId']]
        start, end = unit['start'], unit['end']
        if not 0 <= start < end <= len(text) or text[start:end] != unit['text']:
            raise AgentTextError('AI_TEXT_UNIT_COVERAGE_INVALID')
        covered[unit['blockId']].append((start, end))
        seen_units.add(unit['unitId']); used.update(unit['claimIds'])
    for key, spans in covered.items():
        position = 0
        for start, end in sorted(spans):
            if start < position or blocks[key][position:start].strip():
                raise AgentTextError('AI_TEXT_UNIT_COVERAGE_INVALID')
            position = end
        if blocks[key][position:].strip():
            raise AgentTextError('AI_TEXT_UNIT_COVERAGE_INVALID')
    if used != set(by_id):
        raise AgentTextError('AI_TEXT_UNUSED_CLAIM')
    source_urls = {}
    for claim in claims:
        try:
            live = resolve_claim(deepcopy(claim))
            if (not isinstance(live, dict) or live.get('current') is not True or live.get('quoteVerified') is not True
                    or any(live.get(key) != value for key, value in claim.items())
                    or not isinstance(live.get('sourceBytes'), bytes)
                    or sha256(live['sourceBytes']).hexdigest() != claim['sourceSha256']
                    or not isinstance(live.get('retainedText'), str) or claim['quote'] not in live['retainedText']):
                raise AgentTextError('AI_TEXT_LIVE_CLAIM_INVALID')
            if 'terminology' in payload:
                source_urls[claim['claimId']] = (live.get('source') or {}).get('sourceUrl')
        except AgentTextError:
            raise
        except Exception as exc:
            raise AgentTextError('AI_TEXT_LIVE_CLAIM_UNAVAILABLE') from exc
    if 'terminology' in payload:
        _check_terminology(payload['terminology'], blocks, units, by_id, source_urls, resolve_terminology)
    return deepcopy(payload)
