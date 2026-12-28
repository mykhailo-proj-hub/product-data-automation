"""Independent, locally reviewed exact Description spans.

Only the owner Description consumer resolves these targets. Parent facts and
ordinary agent text authority are never promoted by a span decision.
"""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re

from product_mvp.collection.html_extract import DOM_VERSION, VERSION as EXTRACTOR_VERSION
from product_mvp.collection.html_extract import HtmlExtractionOptions, _DOM, _Limit, _decode
from product_mvp.evidence.archive import ArchiveIntegrityError
from product_mvp.evidence.retained import resolve_retained_document
from product_mvp.operator.source_binding import binding, digest

FORMAT = 'DESCRIPTION_SPAN_SET_V1'
KIND = 'SOURCE_FACT_SPAN'
LOCATOR = 'DESCRIPTION_SPAN_V1'
PREFIX = 'description-spans:'
AGENT = re.compile(r'product-approver@[^/\s]+/[^/\s]+')
SHA = re.compile(r'[0-9a-f]{64}')
PAYLOAD_KEYS = {
    'version', 'projectId', 'runId', 'baseRevisionSha256', 'rowId', 'partNumber',
    'parentTargetKey', 'parentRevisionSha256', 'parentExcerptSha256',
    'sourceSha256', 'sourceUrl', 'sourceId', 'rootLocator', 'excludedRanges',
    'spans', 'decisionRef',
}
ROOT_KEYS = {'nodeId', 'path', 'start', 'end', 'extractorVersion', 'domVersion'}
PASS_KEYS = {'role', 'actor', 'agent', 'skillVersion', 'model', 'verdict',
             'proposalSha256', 'exclusionSetSha256', 'decisionRef'}


def _fail(code):
    raise ValueError(code)


def _range(item, excerpt, *, exclusion=False):
    error = 'SPAN_EXCLUSION_CHANGED' if exclusion else 'SPAN_QUOTE_CHANGED'
    required = {'start', 'end', 'quote'} | ({'reasonCode'} if exclusion else set())
    if not isinstance(item, dict) or set(item) != required or not isinstance(item.get('quote'), str):
        _fail(error)
    if (type(item.get('start')) is not int or type(item.get('end')) is not int
            or not 0 <= item['start'] < item['end'] <= len(excerpt)):
        _fail('SPAN_EXCLUSION_CHANGED' if exclusion else 'SPAN_RANGE_CHANGED')
    if excerpt[item['start']:item['end']] != item['quote']:
        if not exclusion and item['quote'] in excerpt:
            _fail('SPAN_RANGE_CHANGED')
        _fail(error)
    if exclusion and not re.fullmatch(r'[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*', str(item['reasonCode'])):
        _fail(error)


def _passes(payload, pass_bytes, pass_sha256):
    if (not isinstance(pass_bytes, (tuple, list)) or len(pass_bytes) != 2
            or not isinstance(pass_sha256, (tuple, list)) or len(pass_sha256) != 2
            or len(set(pass_sha256)) != 2):
        _fail('SPAN_TWO_PASSES_REQUIRED')
    transcripts = []
    for raw, expected in zip(pass_bytes, pass_sha256, strict=True):
        if (not isinstance(raw, bytes) or not isinstance(expected, str)
                or not SHA.fullmatch(expected) or sha256(raw).hexdigest() != expected):
            _fail('SPAN_TWO_PASSES_REQUIRED')
        try:
            text = raw.decode('utf-8')
            item = json.loads(text)
        except (UnicodeError, ValueError):
            _fail('SPAN_TWO_PASSES_REQUIRED')
        if (not isinstance(item, dict) or set(item) != PASS_KEYS
                or item['actor'] != 'AI_AGENT' or item['agent'] != 'product-approver'
                or item['verdict'] != 'APPROVE'
                or not AGENT.fullmatch(f"product-approver@{item['skillVersion']}/{item['model']}")
                or item['proposalSha256'] != digest(payload)
                or item['exclusionSetSha256'] != digest(payload['excludedRanges'])
                or item['decisionRef'] != payload['decisionRef']):
            _fail('SPAN_TWO_PASSES_REQUIRED')
        transcripts.append(text)
    if {json.loads(text)['role'] for text in transcripts} != {'evaluator', 'checker'}:
        _fail('SPAN_TWO_PASSES_REQUIRED')
    return transcripts


def _parent(base, payload):
    if (not isinstance(payload, dict) or set(payload) != PAYLOAD_KEYS
            or payload['version'] != FORMAT
            or any(payload.get(k) != base.get(k) for k in ('projectId', 'runId'))
            or payload['baseRevisionSha256'] != base.get('reviewRevision')
            or base.get('currentAuthority') is False
            or not isinstance(payload['decisionRef'], str)
            or not 1 <= len(payload['decisionRef']) <= 2000
            or payload['decisionRef'] != payload['decisionRef'].strip()):
        _fail('SPAN_PARENT_NOT_CURRENT')
    rows = [r for r in base.get('rows', ()) if r['rowId'] == payload['rowId']]
    parent = base.get('reviewTargets', {}).get(payload['parentTargetKey'], {})
    if (len(rows) != 1 or parent.get('kind') != 'SOURCE_FACT'
            or parent.get('label') != 'Description' or parent.get('rowId') != payload['rowId']
            or parent.get('revisionSha256') != payload['parentRevisionSha256']
            or parent.get('canApprove') is not True):
        _fail('SPAN_PARENT_NOT_CURRENT')
    row = rows[0]
    fact = parent.get('fact') or {}
    excerpt = fact.get('excerpt')
    if (row.get('partNumber') != payload['partNumber'] or row.get('identityStatus') != 'EXACT'
            or row.get('rowRunStatus') != 'SUCCEEDED' or row.get('status') in {'HOLD', 'REJECTED', 'STOPPED'}
            or fact.get('name') != 'Description' or fact.get('claimScope') != 'EXACT_VARIANT'
            or not isinstance(excerpt, str) or digest(excerpt) != payload['parentExcerptSha256']
            or not (fact.get('method') == 'm02_html_extract_v2'
                    or str(fact.get('method', '')).startswith('m02_html_extract_v2; review='))
            or parent.get('value') != fact.get('value')
            or any(f.get('claimStatus') == 'CONFLICT' for f in row.get('fields', ()))):
        _fail('SPAN_PARENT_NOT_CURRENT')
    if (fact.get('sourceSha256') != payload['sourceSha256']
            or fact.get('sourceUrl') != payload['sourceUrl']
            or type(payload['sourceId']) is not int
            or payload['sourceId'] != fact.get('sourceCapture', {}).get('sourceId')
            or not SHA.fullmatch(str(payload['sourceSha256']))):
        _fail('SPAN_SOURCE_SHA_CHANGED')
    decisions = base.get('currentDecisions', {})
    targets = base.get('reviewTargets', {})
    identity = any(t.get('kind') == 'IDENTITY' and t.get('rowId') == row['rowId']
                   and t.get('canApprove') is True and decisions.get(k, {}).get('action') == 'APPROVE'
                   and decisions[k].get('revisionSha256') == t.get('revisionSha256', base['reviewRevision'])
                   for k, t in targets.items())
    if not identity:
        _fail('SPAN_IDENTITY_APPROVAL_REQUIRED')
    source_key = parent.get('sourceTargetKey')
    source = targets.get(source_key, {})
    event = decisions.get(source_key, {})
    if (source.get('kind') != 'SOURCE_APPLICABILITY' or source.get('rowId') != row['rowId']
            or source.get('canApprove') is not True or event.get('action') != 'APPROVE'
            or event.get('revisionSha256') != source.get('revisionSha256')
            or event.get('decisionId') != parent.get('sourceApprovalId')
            or source.get('sourceSha256') != payload['sourceSha256']
            or source.get('sourceUrl') != payload['sourceUrl']):
        _fail('SPAN_SOURCE_APPROVAL_REQUIRED')
    for key, event in decisions.items():
        target = targets.get(key, {})
        if (event.get('action') in {'REJECT', 'STOP', 'FAMILY_ONLY', 'CORRECT'}
                and target.get('rowId') in (None, row['rowId'])
                and (target.get('kind') in {'RUN', 'ROW', 'IDENTITY'}
                     or key == payload['parentTargetKey'])):
            _fail('SPAN_PARENT_NOT_CURRENT')
    return row, fact, excerpt


def _native_parent(root, fact, payload):
    locator = payload['rootLocator']
    if (not isinstance(locator, dict) or set(locator) != ROOT_KEYS
            or locator['extractorVersion'] != EXTRACTOR_VERSION or locator['domVersion'] != DOM_VERSION
            or any(type(locator[k]) is not int for k in ('nodeId', 'start', 'end'))):
        _fail('SPAN_PARENT_ROOT_CHANGED')
    try:
        document = resolve_retained_document(Path(root), fact)
        if document.content_type.split(';', 1)[0].strip().lower() not in {'text/html', 'application/xhtml+xml'}:
            _fail('SPAN_SOURCE_SHA_CHANGED')
        encoding = re.search(r'(?:^|;)\s*charset\s*=\s*([^;\s]+)', document.content_type, re.I)
        decoded, gaps = _decode(document.body, encoding[1].strip('"\'') if encoding else None)
        if gaps['losses']:
            _fail('SPAN_PARENT_ROOT_CHANGED')
        dom = _DOM(decoded, HtmlExtractionOptions.from_value(None), boundary_text=True)
        dom.feed(decoded)
        dom.close()
        dom.finish()
    except ArchiveIntegrityError:
        _fail('SPAN_SOURCE_SHA_CHANGED')
    except (OSError, ValueError, _Limit, RecursionError, AssertionError):
        _fail('SPAN_PARENT_ROOT_CHANGED')
    # A complete parent observation has one exact, closed, inert lexical root.
    # Matching the quote in a different node cannot repair this locator.
    matches = [node for node in dom.nodes
               if node.attrs.get('itemprop') == 'description'
               and node.end_kind == 'EXPLICIT_END_TAG'
               and dom.text(node.index) == fact['excerpt']]
    if len(matches) != 1:
        _fail('SPAN_PARENT_ROOT_CHANGED')
    node = matches[0]
    actual = {'nodeId': node.index, 'path': node.path, 'start': node.start, 'end': node.end,
              'extractorVersion': EXTRACTOR_VERSION, 'domVersion': DOM_VERSION}
    if actual != locator or node.hidden:
        _fail('SPAN_PARENT_ROOT_CHANGED')
    parent = node.parent
    while parent is not None:
        ancestor = dom.nodes[parent]
        if (ancestor.hidden or ancestor.tag in {'nav', 'aside', 'header', 'footer', 'template', 'script', 'style'}
                or ancestor.attrs.get('role') in {'navigation', 'menu', 'banner', 'contentinfo'}):
            _fail('SPAN_PARENT_ROOT_CHANGED')
        parent = ancestor.parent
    relevant = set()
    pending = [node.index]
    while pending:
        index = pending.pop()
        relevant.add(index)
        pending.extend(dom.nodes[index].children)
    for index in relevant:
        child = dom.nodes[index]
        if (child.hidden or child.tag in {'script', 'style', 'noscript', 'template', 'nav', 'header',
                                         'footer', 'form', 'button', 'input', 'select'}
                or child.attrs.get('role') in {'navigation', 'menu', 'banner', 'contentinfo'}):
            _fail('SPAN_PARENT_ROOT_CHANGED')
    if any(node.start <= loss.get('offset', node.start - 1) < node.end
           and (loss.get('code'), loss.get('tag')) != ('UNMATCHED_END_TAG', 'br')
           for loss in dom.losses):
        _fail('SPAN_PARENT_ROOT_CHANGED')
    return document


def checked_record(base, payload, root, *, actor, authorized_project, pass_bytes, pass_sha256):
    """Trusted local preparation; the browser cannot supply this record."""
    if (getattr(actor, 'kind', None) != 'AI_AGENT'
            or not AGENT.fullmatch(str(getattr(actor, 'actor_id', '')))
            or not authorized_project or authorized_project != base.get('projectId')):
        _fail('SPAN_AGENT_AUTHORITY_REQUIRED')
    row, fact, excerpt = _parent(base, payload)
    exclusions = payload['excludedRanges']
    spans = payload['spans']
    if not isinstance(exclusions, list) or not 1 <= len(exclusions) <= 100:
        _fail('SPAN_EXCLUSIONS_REQUIRED')
    if not isinstance(spans, list) or not 1 <= len(spans) <= 100:
        _fail('SPAN_RANGE_CHANGED')
    for excluded in exclusions:
        _range(excluded, excerpt, exclusion=True)
    if len({(e['start'], e['end']) for e in exclusions}) != len(exclusions):
        _fail('SPAN_EXCLUSION_CHANGED')
    for span in spans:
        _range(span, excerpt)
        if any(span['start'] < e['end'] and e['start'] < span['end'] for e in exclusions):
            _fail('SPAN_EXCLUDED_OVERLAP')
    if len({(s['start'], s['end']) for s in spans}) != len(spans):
        _fail('SPAN_RANGE_CHANGED')
    transcripts = _passes(payload, pass_bytes, pass_sha256)
    if any(actor.actor_id != f"product-approver@{p['skillVersion']}/{p['model']}"
           for p in (json.loads(raw) for raw in transcripts)):
        _fail('SPAN_AGENT_AUTHORITY_REQUIRED')
    _native_parent(root, fact, payload)
    return {'format': FORMAT, 'payload': deepcopy(payload), 'actorKind': actor.kind, 'actorId': actor.actor_id,
            'passSha256': list(pass_sha256), 'passTranscripts': transcripts}


def _checked_stored(base, record, root):
    from product_mvp.operator.actor import ReviewActor
    if not isinstance(record, dict) or set(record) != {
            'format', 'payload', 'actorKind', 'actorId', 'passSha256', 'passTranscripts'}:
        _fail('SPAN_REVIEW_RECORD_REQUIRED')
    if record['format'] != FORMAT:
        _fail('SPAN_REVIEW_RECORD_REQUIRED')
    return checked_record(base, record['payload'], root,
        actor=ReviewActor(record['actorKind'], record['actorId']), authorized_project=base.get('projectId'),
        pass_bytes=tuple(text.encode('utf8') for text in record['passTranscripts']),
        pass_sha256=record['passSha256'])


def project(base, records, root):
    targets = {}
    # The newest independently sealed set is authoritative for its parent.
    # Old span decisions remain in history but no longer project a target.
    latest = {}
    for record in records:
        payload = record.get('payload') if isinstance(record, dict) else None
        if not isinstance(payload, dict) or not isinstance(payload.get('parentTargetKey'), str):
            _fail('SPAN_REVIEW_RECORD_REQUIRED')
        latest[payload['parentTargetKey']] = record
    for record in latest.values():
        try:
            checked = _checked_stored(base, record, root)
        except (ValueError, TypeError, KeyError):
            continue
        payload = checked['payload']
        for span in payload['spans']:
            key = digest([KIND, digest(checked), span])
            target = {'kind': KIND, 'rowId': payload['rowId'], 'label': 'Description',
                'value': span['quote'], 'position': 0, 'canApprove': True, 'canCorrect': False,
                'automaticAccepted': False, 'requiresOperatorApproval': True,
                'approvalBlockReason': None, 'parentTargetKey': payload['parentTargetKey'],
                'sourceTargetKey': base['reviewTargets'][payload['parentTargetKey']]['sourceTargetKey'],
                'sourceSha256': payload['sourceSha256'], 'span': deepcopy(span),
                'spanRecord': deepcopy(checked), 'exclusionSetSha256': digest(payload['excludedRanges'])}
            target['revisionSha256'] = digest([KIND, key, payload['parentRevisionSha256'],
                base['currentDecisions'][target['sourceTargetKey']]['decisionId'],
                sorted((k, e['decisionId']) for k, e in base['currentDecisions'].items()
                    if base['reviewTargets'].get(k, {}).get('kind') == 'IDENTITY'
                    and base['reviewTargets'][k].get('rowId') == payload['rowId']
                    and e.get('action') == 'APPROVE')])
            targets[key] = target
    return targets


def project_envelope(envelope, events, targets):
    records = envelope.get('_descriptionSpanRecords', ())
    if not records:
        return {}, {}
    base = deepcopy(envelope['report'])
    current = {event['targetKey']: event for event in events}
    current = {k: e for k, e in current.items() if targets.get(k, {}).get('canApprove')
               and e.get('revisionSha256') == targets[k].get('revisionSha256', envelope['revisionSha256'])}
    base.update(reviewRevision=envelope['revisionSha256'], reviewTargets=targets, currentDecisions=current)
    span_targets = project(base, records, envelope['_descriptionSpanRoot'])
    candidates = {key: {**envelope, 'revisionSha256': target['revisionSha256'],
                        'reviewTargets': {key: target}} for key, target in span_targets.items()}
    return span_targets, candidates


def require_approval(target, request):
    if target.get('kind') != KIND:
        return
    if (request.get('action') != 'APPROVE' or request.get('actor_kind') != 'AI_AGENT'
            or not AGENT.fullmatch(str(request.get('actor_id', '')))
            or request.get('agent_approval_project') != target['spanRecord']['payload']['projectId']):
        _fail('SPAN_AGENT_AUTHORITY_REQUIRED')


def resolve_claim(base, root, claim):
    target = base.get('reviewTargets', {}).get(claim.get('factId'), {})
    if target.get('kind') != KIND:
        _fail('SPAN_APPROVAL_REQUIRED')
    record = _checked_stored(base, target['spanRecord'], root)
    targets = project(base, [record], root)
    fresh = targets.get(claim['factId'])
    event = base.get('currentDecisions', {}).get(claim['factId'], {})
    if (fresh != target or event.get('action') != 'APPROVE'
            or event.get('revisionSha256') != target['revisionSha256']
            or event.get('actorKind') != 'AI_AGENT'
            or not AGENT.fullmatch(str(event.get('actorId', '')))):
        _fail('SPAN_APPROVAL_REQUIRED')
    payload = record['payload']
    if claim.get('sourceSha256') != payload['sourceSha256']:
        _fail('SPAN_SOURCE_SHA_CHANGED')
    if (claim.get('projectId') != base['projectId'] or claim.get('rowId') != payload['rowId']
            or claim.get('sourceBinding') != digest(binding(base))
            or claim.get('sourceId') != str(payload['sourceId'])
            or claim.get('sourceSha256') != payload['sourceSha256']
            or claim.get('locator') != LOCATOR or claim.get('quote') != target['value']):
        _fail('SPAN_QUOTE_CHANGED')
    fact = base['reviewTargets'][payload['parentTargetKey']]['fact']
    source = {**deepcopy(fact), 'value': target['value'], 'excerpt': target['value'],
              'method': LOCATOR, 'sourceMethod': fact.get('method'),
              'spanTargetKey': claim['factId'], 'spanDecisionId': event['decisionId'],
              'parentTargetKey': payload['parentTargetKey'], 'span': deepcopy(target['span']),
              'exclusionSetSha256': target['exclusionSetSha256'], 'spanRecordSha256': digest(record)}
    return {**deepcopy(claim), 'current': True, 'quoteVerified': True, 'source': source}
