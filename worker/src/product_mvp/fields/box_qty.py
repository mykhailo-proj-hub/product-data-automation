"""CR-005 commercial sales multiplier; no UOM inference or default-from-absence.

Only a signed project scope may enable FILL. Upstream claim statuses and the
project's existing source policy decide which sources are usable; this module
does not introduce another source hierarchy.
"""
from __future__ import annotations

from hashlib import sha256
import json
import re
from urllib.parse import urlsplit

VERSION = 'BOX_QTY_CR005_V1'
SHA = re.compile(r'[0-9a-f]{64}\Z')
POSITIVE = re.compile(r'[1-9][0-9]*\Z')
UNITS = {'Each': r'(?:pcs?|pieces?|ea|each)', 'Pack': r'packs?',
         'Case': r'cases?', 'Kit': r'kits?', 'Set': r'sets?',
         'Pair': r'pairs?', 'Roll': r'rolls?'}
COMMERCIAL = re.compile(r'\b(?:pack(?:age)?\s+of|sold\s+in\s+packs?\s+of|sales?\s+pack\s+of)\s+([1-9][0-9]*)\s+([a-z]+)\b', re.I)
UNSAFE = re.compile(r'\b(?:case\s+qty|master\s+carton|shipping\s+carton|pallet|\bmoq\b|minimum\s+order|order\s+multiple|kit\s+of|set\s+of)\b', re.I)
PACKAGING = re.compile(r'\b(?:pack(?:age)?\s+qty|box\s+qty|pack\s+of|sales?\s+pack|sold\s+in\s+pack)\b', re.I)
UNCERTAIN = re.compile(r'\b(?:not|no|never|unverified|example|sample|illustrative|optional|alternative|possible|may|might|could|up\s+to|at\s+most)\b', re.I)
UNCERTAIN_AFTER = re.compile(r'\b(?:optional|available\s+separately|sold\s+separately|not\s+(?:included|available)|may|might|could|varies|illustration\s+only)\b', re.I)


def _uncertain_statement(text, match):
    # Review a short local clause rather than converting a negated or merely
    # illustrative pack phrase into an accepted commercial multiplier.
    prefix = text[max(0, match.start() - 48):match.start()]
    prefix = re.split(r'[.;\n]', prefix)[-1]
    suffix = text[match.end():match.end() + 64]
    suffix = re.split(r'[.;\n]', suffix)[0]
    return bool(UNCERTAIN.search(prefix) or UNCERTAIN_AFTER.search(suffix))


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                             separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def effective_scope(policy):
    """A missing, malformed or unauthorised project setting is PRESERVE."""
    if isinstance(policy, dict) and policy.get('mode') == 'FILL' and policy.get('scopeSource'):
        return 'FILL'
    return 'PRESERVE'


def _allowed_url(value, source_policy):
    try:
        url = urlsplit(str(value or ''))
        from product_mvp.integrations.http import DomainPolicy
        tiers = source_policy.get('tiers', []) if isinstance(source_policy, dict) else []
        port = url.port
        # Fallback tiers need their separate NO_SOURCE and human applicability
        # decisions. A bare allowed fallback hostname cannot satisfy those
        # gates, so direct automatic evidence stays in the official tier.
        allowed = any(t.get('enabled') and t.get('tier') == 'OFFICIAL' and DomainPolicy(
            frozenset(t.get('domains') or []), frozenset(t.get('domains') or []),
            bool(t.get('includeSubdomains'))).host_allowed(url.hostname or '') for t in tiers)
    except (TypeError, ValueError):
        return False
    return url.scheme == 'https' and bool(url.hostname) and not url.username and not url.password \
        and port in (None, 443) and allowed


def source_valid(f, source_policy, *, part_number=None, primary_source_sha=None):
    valid = (f.get('claimScope') == 'EXACT_VARIANT'
            and f.get('claimStatus') == 'SUPPORTED_CURRENT'
            and f.get('reviewRequired') is False
            and _allowed_url(f.get('sourceUrl'), source_policy)
            and bool(SHA.fullmatch(str(f.get('sourceSha256') or '')))
            and isinstance(f.get('excerpt'), str) and bool(f['excerpt'].strip())
            and bool(f.get('method')))
    if not valid:
        return False
    # The Merrill structured-name route contains a SKU-bound JSON quote from
    # the primary frozen HTML. Recheck both links at the final resolver gate;
    # a stale or misbound report must not turn another variant's pack into N.
    if ':exact_commercial_packaging:' in str(f['method']):
        try:
            from product_mvp.adapter_contract import part_numbers_match
            quoted = json.loads(f['excerpt'])
            if (not isinstance(quoted, dict) or not part_numbers_match(
                    str(quoted.get('sku') or ''), str(part_number or ''))
                    or f['sourceSha256'] != primary_source_sha):
                return False
        except (TypeError, ValueError):
            return False
    return True


def _text(f):
    value = f.get('value')
    if f.get('name') == 'Specification' and isinstance(value, dict):
        return str(value.get('parameter') or '') + ': ' + str(value.get('value') or '')
    return str(value or '')


def _complete_capture(row, source_policy):
    capture = row.get('boxQtyCapture')
    if not isinstance(capture, dict) or capture.get('version') != VERSION or capture.get('status') != 'COMPLETE':
        return False
    if capture.get('partNumber') != row.get('partNumber') or capture.get('identityStatus') != 'EXACT':
        return False
    if capture.get('coverageStatus') != 'ALL_RELEVANT_OFFICIAL_SOURCES_CHECKED' or not str(capture.get('coverageBasis') or '').strip():
        return False
    checked = capture.get('checkedSources')
    if not isinstance(checked, list) or not checked or not capture.get('packagingVariant'):
        return False
    if not SHA.fullmatch(str(row.get('sourceSha256') or '')):
        return False
    if not any(s.get('sourceSha256') == row['sourceSha256'] for s in checked if isinstance(s, dict)):
        return False
    for source in checked:
        if not isinstance(source, dict) or source.get('status') != 'COMPLETE' or source.get('packagingReviewed') is not True:
            return False
        if (source.get('partNumber') != row.get('partNumber')
                or source.get('packagingVariant') != capture['packagingVariant']
                or source.get('packagingSectionStatus') != 'READABLE_COMPLETE'
                or not str(source.get('sectionLocator') or '').strip()):
            return False
        if not _allowed_url(source.get('sourceUrl'), source_policy) or not SHA.fullmatch(str(source.get('sourceSha256') or '')):
            return False
    return True


def resolve(row, unit, policy, source_policy=None):
    """Resolve only an empty FILL cell; caller owns input preservation."""
    scope = effective_scope(policy)
    context = {'version': VERSION, 'scope': policy, 'partNumber': row.get('partNumber'),
               'identityStatus': row.get('identityStatus'), 'sourceSha256': row.get('sourceSha256'),
               'fields': row.get('fields'), 'boxQtyCapture': row.get('boxQtyCapture'),
               'sourcePolicy': source_policy,
               'uom': {k: unit.get(k) for k in ('value', 'status', 'allSourcesApproved', 'sha256', 'contextSha256')}}
    base = {'field': 'Box Qty', 'value': None, 'sources': [],
            'proof': {'version': VERSION, 'scope': scope, 'scopeSource': policy.get('scopeSource') if isinstance(policy, dict) else None,
                      'partNumber': row.get('partNumber'), 'canonicalUOM': unit.get('value'),
                      'uomDecisionSha256': unit.get('sha256'), 'sourceContextSha256': digest(context),
                      'captureVersion': row.get('boxQtyCapture', {}).get('version') if isinstance(row.get('boxQtyCapture'), dict) else None}}
    def outcome(status, reason, value=None, sources=(), kind=None):
        proof = {**base['proof'], 'value': value, 'evidenceKind': kind,
                 'sources': list(sources), 'conflictsChecked': status == 'RESOLVED'}
        return {**base, 'status': status, 'reason': reason, 'value': value,
                'sources': list(sources), 'proof': proof, 'proofSha256': digest(proof)}
    if scope != 'FILL':
        return outcome('PRESERVE', 'BOX_QTY_SCOPE_UNCONFIRMED_OR_PRESERVE')
    if row.get('identityStatus') != 'EXACT' or row.get('rowRunStatus') != 'SUCCEEDED':
        return outcome('HOLD', 'EXACT_IDENTITY_REQUIRED')
    if unit.get('status') != 'ACCEPTED' or unit.get('allSourcesApproved') is not True or unit.get('value') not in UNITS:
        return outcome('HOLD' if unit.get('status') == 'HOLD' else 'REVIEW', 'CANONICAL_UOM_REQUIRED')
    candidates, ambiguous, conflicts = [], [], []
    for f in row.get('fields', []):
        label = str(f.get('name') or '').casefold()
        text = _text(f)
        excerpt = str(f.get('excerpt') or '')
        relevant = label in {'box qty', 'package qty', 'pack qty'} or (label == 'specification' and PACKAGING.search(text))
        if not relevant and f.get('name') in {'Name', 'Description'}:
            relevant = bool(PACKAGING.search(text))
        if not relevant:
            continue
        if f.get('claimStatus') == 'CONFLICT' and f.get('claimScope') == 'EXACT_VARIANT':
            conflicts.append(f); continue
        if not source_valid(f, source_policy, part_number=row.get('partNumber'),
                            primary_source_sha=row.get('sourceSha256')):
            ambiguous.append(f); continue
        # The commercial statement must occur in the cited source as well as
        # the extracted value. A naked numeric Box Qty is not semantic proof.
        statement = text + ' ' + excerpt
        matches = list(COMMERCIAL.finditer(statement))
        if not matches:
            ambiguous.append(f); continue
        values = set()
        for match in matches:
            count, noun = match.groups()
            if _uncertain_statement(statement, match):
                ambiguous.append(f); continue
            if label in {'box qty', 'package qty', 'pack qty'} and POSITIVE.fullmatch(str(f.get('value') or '')) and int(f['value']) != int(count):
                conflicts.append(f); continue
            if not re.fullmatch(UNITS[unit['value']], noun, re.I):
                ambiguous.append(f); continue
            if not COMMERCIAL.search(excerpt) or UNSAFE.search(statement):
                ambiguous.append(f); continue
            values.add(int(count))
        if len(values) == 1:
            candidates.append((next(iter(values)), f))
        elif len(values) > 1:
            conflicts.append(f)
    if conflicts or len({n for n, _ in candidates}) > 1:
        return outcome('HOLD', 'BOX_QTY_SOURCE_CONFLICT', sources=[*conflicts, *(f for _, f in candidates)])
    if ambiguous:
        return outcome('REVIEW', 'BOX_QTY_SEMANTICS_UNRESOLVED', sources=[*ambiguous, *(f for _, f in candidates)])
    if candidates:
        n = candidates[0][0]
        return outcome('RESOLVED', 'EXPLICIT_COMMERCIAL_MULTIPLIER', str(n),
                       [f for _, f in candidates], 'EXPLICIT_MULTIPLIER')
    if _complete_capture(row, source_policy):
        return outcome('RESOLVED', 'COMPLETED_EXACT_PACKAGING_CAPTURE', '1',
                       row['boxQtyCapture']['checkedSources'], 'COMPLETED_CAPTURE_DEFAULT_1')
    return outcome('REVIEW', 'PACKAGING_CAPTURE_INCOMPLETE')


def blank_input(row, cell):
    """A CSV blank is ''. A Google blank is None, but so is an error such as #N/A.

    Only the frozen M01 permission tells them apart: FILL_EMPTY is granted after
    the raw cell was proved empty, and never for an error or unreadable result.
    """
    if cell.get('valueType') not in (None, 'blank') or cell.get('formula') is not None:
        return False
    if cell.get('value') is None and cell.get('valueType') == 'blank':
        from product_mvp.inputs.cell_scope import row_scope
        scope = row_scope(row)
        return scope is not None and any(goal['field'] == 'Box Qty' and goal['operation'] == 'FILL_EMPTY'
            and goal['columnIndex'] == cell.get('columnIndex') for goal in scope['goals'])
    return cell.get('value') == ''


def inspect_customer_input(row, unit, policy, source_policy=None):
    """Read-only diagnostic; never replaces a source cell with a resolver result."""
    if effective_scope(policy) != 'FILL':
        return None
    cell = row.get('inputBoxQty')
    if not isinstance(cell, dict):
        return {'status': 'HOLD', 'reason': 'BOX_QTY_INPUT_CELL_NOT_VERIFIED', 'inputValue': None}
    raw = cell.get('value')
    if blank_input(row, cell):
        return None
    if not isinstance(raw, (str, int)) or isinstance(raw, bool) or not POSITIVE.fullmatch(str(raw)):
        return {'status': 'HOLD', 'reason': 'INVALID_BOX_QTY_CUSTOMER_VALUE', 'inputValue': raw}
    if row.get('identityStatus') != 'EXACT' or unit.get('status') != 'ACCEPTED' or unit.get('allSourcesApproved') is not True:
        return {'status': 'HOLD', 'reason': 'CANONICAL_UOM_OR_IDENTITY_REQUIRED', 'inputValue': raw}
    expected = resolve(row, unit, policy, source_policy)
    if expected['status'] == 'RESOLVED' and str(raw) != expected['value']:
        return {'status': 'HOLD', 'reason': 'BOX_QTY_CUSTOMER_VALUE_CONFLICT',
                'inputValue': raw, 'expectedValue': expected['value'], 'sources': expected['sources']}
    if expected['status'] == 'HOLD':
        return {'status': 'HOLD', 'reason': expected['reason'], 'inputValue': raw,
                'sources': expected['sources']}
    if expected['status'] == 'REVIEW' and expected['reason'] != 'PACKAGING_CAPTURE_INCOMPLETE':
        return {'status': 'REVIEW', 'reason': expected['reason'], 'inputValue': raw,
                'sources': expected['sources']}
    return {'status': 'PRESERVED', 'reason': 'CUSTOMER_VALUE_UNCHANGED', 'inputValue': raw}
