"""Independent full-node Description proposals. The existing fact policy still decides eligibility."""
from collections import Counter, OrderedDict
from copy import deepcopy
from hashlib import sha256
from threading import Lock

from product_mvp.collection.closed_product_scope import closed_product_root, disjoint_end_repair
from product_mvp.collection.extraction_bridge import _FATAL_GAPS
from product_mvp.collection.html_boundaries import BoundaryIndex
from product_mvp.collection.html_dom_queries import _products, _visible
from product_mvp.collection.html_extract import html_extract, ordered_extraction
from product_mvp.collection.jsonld_media import ownership_base
from product_mvp.collection.visible_description import description_observations
from product_mvp.collection.visible_label_replay import (
    document_visible_label_proof, visible_owner_description, visible_owner_description_sentence,
)
from product_mvp.evidence.archive import ArchiveIntegrityError
from product_mvp.evidence.retained import resolve_retained_document
from product_mvp.operator.source_binding import digest


_METHOD = 'm02_html_extract_v2'
NODE_METHOD = _METHOD + '; review=DESCRIPTION_NODE_V1'


_MEMO = OrderedDict()
_MEMO_LIMIT = 1024
_MEMO_LOCK = Lock()


def _nodes(doc, part):
    """Parse a page once per process. The key holds every input and the bytes are hashed on each call."""
    key = (sha256(doc.body).hexdigest(), doc.sha256, doc.final_url, doc.status_code, doc.content_type, part)
    with _MEMO_LOCK:
        found = _MEMO.get(key)
        if found is not None:
            _MEMO.move_to_end(key)
    if found is None:
        found = _parse_nodes(doc, part)
        with _MEMO_LOCK:
            _MEMO[key] = found
            while len(_MEMO) > _MEMO_LIMIT:
                _MEMO.popitem(last=False)
    return deepcopy(found)


def parsed_pages():
    """The parsed pages of this process, for a sibling process of the same program start."""
    with _MEMO_LOCK:
        return dict(_MEMO)


def remember_pages(pages):
    with _MEMO_LOCK:
        for key, found in pages.items():
            _MEMO.setdefault(key, found)
        while len(_MEMO) > _MEMO_LIMIT:
            _MEMO.popitem(last=False)


def _parse_nodes(doc, part):
    if doc.content_type.split(';', 1)[0].strip().lower() not in {'text/html', 'application/xhtml+xml'}:
        return []
    raw = html_extract(doc.body, {'sha256': doc.sha256, 'sourceUrl': doc.final_url}, 'DESCRIPTION_NODES_V1')
    boundary = BoundaryIndex(raw, part, source_url=doc.final_url, source_document=doc)
    ext = dict(raw, _bridge_nodes=boundary.nodes)
    gaps = {g['code'] for g in ext['gaps']}
    if (ext['bodySha256'] != doc.sha256 or ext['captureOriginalSha256'] != doc.sha256
            or boundary.identity_issue or boundary.mixed_products
            or any('LIMIT' in g or 'TRUNCAT' in g for g in gaps)):
        return []
    if not boundary.matches:
        literal = document_visible_label_proof(doc, raw, part)
        observed = []
        if literal:
            ordered = ordered_extraction(raw, doc.body)
            observed = list(visible_owner_description(ordered, literal))
            sentence = visible_owner_description_sentence(ordered, literal, {text for text, _ in observed})
            if sentence:
                observed.append(sentence)
    else:
        observed = _structured_observations(doc, ext, boundary, gaps)
    labels = {}
    for text, _ in observed:
        key, sep, value = text.partition(':')
        if sep and key.strip() and value.strip() and labels.setdefault(key.strip().casefold(), text) != text:
            return []  # Repeated parameter with differing statements needs conflict review.
    counts = Counter(text for text, _ in observed)
    return [(text, proof) for text, proof in observed if counts[text] == 1]


def _structured_observations(doc, ext, boundary, gaps):
    if len(boundary.product_ids) != 1 or _products(ext) != boundary.product_ids:
        return []
    base = ownership_base(ext, doc.final_url)
    if gaps & _FATAL_GAPS and (gaps & _FATAL_GAPS != {'IMPLICIT_END_REPAIR'}
                              or not disjoint_end_repair(ext, boundary, base, doc.body)):
        return []
    owner, = [o for o in ext['structuredObjects'] if o['objectId'] in boundary.product_ids]
    if owner['channel'] == 'microdata':
        root = boundary.nodes[owner['locator']['nodeId']]
    else:
        root = closed_product_root(ext, boundary, base)
    if (not root or not _visible(ext, root) or not boundary.states[root['nodeId']][0]
            or root['locator']['endStatus'] != 'EXPLICIT_END_TAG'):
        return []
    return list(description_observations(ext, root))


def _identity(targets, latest, row, revision):
    approvals = [latest[k]['decisionId'] for k, t in targets.items()
                 if t['kind'] == 'IDENTITY' and t['rowId'] == row['rowId'] and t.get('canApprove')
                 and t['value'] == row['partNumber'] and latest.get(k, {}).get('action') == 'APPROVE'
                 and latest[k]['revisionSha256'] == revision]
    return approvals[0] if len(approvals) == 1 else None


def node_facts(envelope, row, latest, items, sha):
    """Only a verified source supplies capture coordinates, never a rejected parent's text."""
    root = envelope.get('_descriptionSpanRoot')
    rid = row['rowId']
    authority = envelope.get('_rowNotFoundAuthority', {}).get(rid, {})
    if (not root or row.get('sourceSha256') != sha or authority.get('integrityReason')
            or any(authority.get(k) is not True for k in ('current', 'scopeVerified', 'authorityCurrent', 'terminal'))
            or not row.get('bridge') or authority.get('bridge') != row['bridge']
            or row['bridge'].get('preparedTaskRef', {}).get('projectId') != envelope['report']['projectId']
            or row['bridge'].get('outcome') != 'FOUND'
            or row['bridge'].get('identityStatus') != 'EXACT'
            or not row['bridge'].get('rowId')
            or any(f.get('claimStatus') == 'CONFLICT' or 'HOLD:' in str(f.get('method')) for f in row['fields'])):
        return []
    identity = _identity(envelope['reviewTargets'], latest, row, envelope['revisionSha256'])
    if not identity or len({digest([f.get('sourceUrl'), f.get('sourceCapture')]) for _, f, _ in items}) != 1:
        return []
    anchors = [(i, f) for i, f, _ in items if f.get('claimScope') == 'EXACT_VARIANT'
               and isinstance(f.get('sourceCapture'), dict) and f.get('method') in
               (_METHOD, _METHOD + '; review=RAW_TEXT_REQUIRES_EDITORIAL_REVIEW')]
    if not anchors:
        return []
    index, anchor = next(((i, f) for i, f in anchors if f['name'] == 'Description'), anchors[0])
    source_id = anchor['sourceCapture'].get('sourceId')
    if type(source_id) is not int or source_id <= 0 or row.get('sourceUrl', anchor['sourceUrl']) != anchor['sourceUrl']:
        return []
    try:
        doc = resolve_retained_document(root, anchor)
        observed = _nodes(doc, row['partNumber'])
    except (ArchiveIntegrityError, OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
        return []
    results = []
    existing = {f.get('excerpt') for _, f, _ in items if f['name'] == 'Description'}
    for text, proof in observed:
        if text in existing:
            continue
        fact = dict(name='Description', status='REVIEW', claimStatus='MISSING', claimScope='EXACT_VARIANT',
                    value=text, excerpt=text, reviewRequired=True, method=NODE_METHOD,
                    sourceUrl=doc.final_url, sourceSha256=sha, sourceCapture=anchor['sourceCapture'],
                    descriptionNode={**proof, 'identityApprovalId': identity})
        results.append((index, fact, {'ref': digest(fact), **fact}))
    return results


def replay_node(base, row, fact, doc, memo):
    """Match the entire approved observation, even if another element repeats the quote."""
    identity = _identity(base['reviewTargets'], base['currentDecisions'], row, base['reviewRevision'])
    key = (doc.sha256, doc.final_url, row['partNumber'])
    if key not in memo:
        memo[key] = dict(_nodes(doc, row['partNumber']))
    proof = memo[key].get(fact['excerpt'])
    return (identity and proof and fact['sourceMethod'] == NODE_METHOD and fact['name'] == 'Description'
            and fact['value'] == fact['excerpt'] and row['sourceSha256'] == doc.sha256
            and fact.get('descriptionNode') == {**proof, 'identityApprovalId': identity})
