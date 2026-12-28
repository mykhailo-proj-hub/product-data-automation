"""Versioned additions inside the existing append-only owner Specification receipt."""
from copy import deepcopy
from hashlib import sha256
import json
import re

from product_mvp.operator.source_binding import digest
from product_mvp.evidence.pdf_quote import LOCATOR_KEYS
from product_mvp.operator.owner_pdf_scope import scope_verdict, SECTION, DOCUMENT_VISUAL

VERSION = 'OWNER_SPECIFICATION_V2'
KEYS = {'version', 'legacySpecificationRef', 'addedPairs', 'conflictFactIds'}
PASS_KEYS = {'role', 'actor', 'agent', 'skillVersion', 'model', 'payloadSha256', 'pairs', 'unresolvedConflicts'}
REVIEW_ERROR = 'OWNER_SPEC_V2_INDEPENDENT_REVIEW_REQUIRED'


def attest(payload, pass_bytes, pass_sha256):
    """Pin two matching independent decisions to the exact payload and scope rules."""
    try:
        if (not isinstance(pass_bytes, (tuple, list)) or len(pass_bytes) != 2
                or not isinstance(pass_sha256, (tuple, list)) or len(pass_sha256) != 2
                or len(set(pass_sha256)) != 2):
            raise ValueError(REVIEW_ERROR)
        verdicts = {digest(pair): (scope_verdict(pair, payload['partNumber']) if pair['kind'] == 'PDF'
                    else {'spanDecisionId': pair['spanDecisionId'], 'literalSubrange': True})
                    for pair in payload['addedPairs']}
        verdicts.update({digest(pair): {'verdict': 'APPROVE', 'scope': 'SAME_PAGE'} for pair in payload['pairs']})
        transcripts, roles = [], set()
        for raw, pin in zip(pass_bytes, pass_sha256, strict=True):
            if not isinstance(raw, bytes) or len(raw) > 128_000 or sha256(raw).hexdigest() != pin:
                raise ValueError(REVIEW_ERROR)
            decoded = raw.decode('utf8')
            statement = json.loads(decoded)
            if (not isinstance(statement, dict) or set(statement) != PASS_KEYS
                    or statement['actor'] != 'AI_AGENT' or statement['agent'] != 'product-approver'
                    or statement['role'] not in {'evaluator', 'checker'}
                    or statement['payloadSha256'] != digest(payload) or statement['pairs'] != verdicts
                    or statement['unresolvedConflicts'] != []
                    or any(not isinstance(statement[k], str) or not re.fullmatch(r'[^/\s]{1,120}', statement[k])
                           for k in ('skillVersion', 'model'))):
                raise ValueError(REVIEW_ERROR)
            roles.add(statement['role'])
            transcripts.append(decoded)
        if roles != {'evaluator', 'checker'}:
            raise ValueError(REVIEW_ERROR)
    except (TypeError, KeyError, UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError(REVIEW_ERROR) from exc
    return {'passTranscripts': transcripts, 'passSha256': list(pass_sha256)}


def replay_attestation(payload, review):
    if (not isinstance(review, dict) or set(review) != {'passTranscripts', 'passSha256'}
            or not isinstance(review['passTranscripts'], list)
            or any(not isinstance(item, str) for item in review['passTranscripts'])):
        raise ValueError(REVIEW_ERROR)
    return attest(payload, [item.encode('utf8') for item in review['passTranscripts']], review['passSha256'])


def _html(base, row, root, pair):
    from product_mvp.operator.description_spans import LOCATOR, resolve_claim
    required = {'kind', 'label', 'value', 'claim', 'spanDecisionId', 'sourceUrl', 'charRange', 'quote'}
    if (set(pair) != required or not isinstance(pair['claim'], dict)
            or pair['claim'].get('locator') != LOCATOR
            or pair['claim'].get('rowId') != row['rowId']
            or not isinstance(pair['charRange'], list) or len(pair['charRange']) != 2
            or any(type(offset) is not int for offset in pair['charRange'])
            or type(pair['spanDecisionId']) is not int or not isinstance(pair['quote'], str)):
        raise ValueError('OWNER_SPEC_V2_HTML_PROVENANCE_REQUIRED')
    live = resolve_claim(base, root, pair['claim'])
    source = live['source']
    start, end = pair['charRange']
    span = source['span']
    # Subranges use the native parent excerpt offsets of the sealed span.
    if (live.get('current') is not True or live.get('quoteVerified') is not True
            or source.get('name') != 'Description' or source.get('sourceUrl') != pair['sourceUrl']
            or source.get('spanDecisionId') != pair['spanDecisionId']
            or not span['start'] <= start < end <= span['end']
            or span['quote'][start-span['start']:end-span['start']] != pair['quote']
            or pair['value'] not in pair['quote']):
        raise ValueError('OWNER_SPEC_V2_HTML_PROVENANCE_CHANGED')
    return source


def pairs(base, row, payload, root, legacy, result, previous_pairs):
    from product_mvp.operator import owner_description_v2
    from product_mvp.operator.corrections import validate_value
    from product_mvp.operator.specification_draft import parameter_key

    required = {'projectId', 'runId', 'inputSnapshotId', 'sourceBinding', 'rowId', 'partNumber',
                'sourceRow', 'decisionRef', 'ownerWords', 'relay', 'comment', 'pairs'} | KEYS
    if set(payload) != required:
        raise ValueError('OWNER_SPEC_V2_PAYLOAD_REQUIRED')
    if not all(pair in payload['pairs'] for pair in previous_pairs):
        raise ValueError('OWNER_SPEC_V2_LEGACY_PAIR_REQUIRED')
    added = payload.get('addedPairs')
    conflicts = payload.get('conflictFactIds')
    if (not isinstance(added, list) or len(added) + len(result) > 100
            or not isinstance(conflicts, list) or any(not isinstance(f, str) for f in conflicts)
            or len(set(conflicts)) != len(conflicts)
            or not {p['factId'] for p in legacy} <= set(conflicts)):
        raise ValueError('OWNER_SPEC_V2_PAIRS_OR_CONFLICTS_REQUIRED')
    keys = {parameter_key(pair['label']) for pair in result}
    old_ids = {p['factId'] for p in legacy}
    for pair in added:
        if not isinstance(pair, dict) or pair.get('kind') not in {'PDF', 'HTML'}:
            raise ValueError('OWNER_SPEC_V2_PROVENANCE_REQUIRED')
        validate_value('Specification', {'parameter': pair.get('label'), 'value': pair.get('value')})
        key = parameter_key(pair['label'])
        if key in keys:
            raise ValueError('OWNER_SPEC_V2_DUPLICATE_PARAMETER')
        if pair['kind'] == 'PDF':
            if set(pair) != LOCATOR_KEYS | {'label', 'value', 'assetRef', 'sourceUrl', 'sourceSha256', 'kind', 'scope'}:
                raise ValueError('OWNER_SPEC_V2_PDF_PROVENANCE_REQUIRED')
            if (not isinstance(pair['scope'], dict) or pair['scope'].get('rule') not in {SECTION, DOCUMENT_VISUAL}
                    or pair['value'] not in pair['quote']):
                raise ValueError('OWNER_SPEC_V2_PDF_SCOPE_REQUIRED')
            owner_description_v2._pdf(base, row, root, {k: v for k, v in pair.items() if k not in {'kind', 'label', 'value'}})
            source = {k: deepcopy(pair[k]) for k in ('page', 'assetRef', 'sourceSha256', 'sourceUrl', 'quote', 'charRange', 'scope')}
        else:
            proof = _html(base, row, root, pair)
            source = {'sourceSha256': proof['sourceSha256'], 'sourceUrl': pair['sourceUrl'],
                      'quote': pair['quote'], 'charRange': pair['charRange'], 'spanProof': deepcopy(proof)}
        source = json.loads(json.dumps(source, ensure_ascii=False, sort_keys=True))
        result.append({'label': pair['label'], 'value': pair['value'], **source,
                       'method': VERSION, 'factId': digest(pair)})
        keys.add(key)
    if not set(conflicts) <= {pair['factId'] for pair in result}:
        raise ValueError('OWNER_SPEC_V2_CONFLICT_PAIR_REQUIRED')
    # Old facts keep their V1 serialization, including fact IDs, byte for byte.
    for pair in result:
        if pair['factId'] not in old_ids:
            pair['conflict'] = pair['factId'] in conflicts
    return result
