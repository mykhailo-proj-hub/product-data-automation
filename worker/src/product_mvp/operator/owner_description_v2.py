"""Resolve independently checked units for a retained owner Description V2."""
from copy import deepcopy
from hashlib import sha256
import json
import re

from product_mvp.evidence.pdf_quote import LOCATOR_KEYS, READER_VERSION, verify_pdf_quote
from product_mvp.fields.box_qty import _allowed_url
from product_mvp.operator.owner_pdf_scope import scope_verdict, verify_scope
from product_mvp.operator.agent_text import VERSION as TEXT_VERSION, validate_agent_text
from product_mvp.operator.source_binding import binding, digest

VERSION = 'OWNER_PDF_DESCRIPTION_V2'
PAYLOAD_KEYS = {'version', 'text', 'pdfClaims', 'conflicts'}
PDF_KEYS = LOCATOR_KEYS | {'assetRef', 'sourceSha256', 'sourceUrl', 'scope'}
PASS_KEYS = {'role', 'actor', 'agent', 'skillVersion', 'model', 'payloadSha256', 'sourceSetSha256',
             'units', 'pdfScope', 'unresolvedConflicts'}
REVIEW_ERROR = 'OWNER_DESCRIPTION_V2_INDEPENDENT_REVIEW_REQUIRED'


def attest(payload, pass_bytes, pass_sha256):
    """Keep both exact transcripts so FINAL and D5 can recheck the same review."""
    text = payload.get('text')
    pdf = payload.get('pdfClaims')
    conflicts = payload.get('conflicts')
    if (not isinstance(text, dict) or not isinstance(text.get('claims'), list)
            or not isinstance(text.get('units'), list) or not isinstance(pdf, dict)
            or not isinstance(conflicts, list)
            or not isinstance(pass_bytes, (list, tuple)) or len(pass_bytes) != 2
            or not isinstance(pass_sha256, (list, tuple)) or len(pass_sha256) != 2):
        raise ValueError(REVIEW_ERROR)
    payload_hash = digest(payload)
    source_hash = digest({'claims': text['claims'], 'pdfClaims': pdf, 'conflicts': conflicts})
    try:
        units = {unit['unitId']: 'SUPPORTED' for unit in text['units']}
        scopes = {key: scope_verdict(proof, payload['partNumber']) for key, proof in pdf.items()}
        scopes.update({'alternative:' + digest(alt): scope_verdict(alt, payload['partNumber'])
                       for conflict in conflicts for alt in conflict['alternatives'] if alt['kind'] == 'PDF'})
        scopes.update({'selected:' + conflict['specificationFactId']: {
            'scope': scope_verdict(conflict['selectedEvidence'], payload['partNumber']),
            'noAdmissibleDivergentAlternative': True}
            for conflict in conflicts if 'selectedEvidence' in conflict and conflict['alternatives'] == []})
        transcripts = []
        roles = set()
        for raw, pin in zip(pass_bytes, pass_sha256, strict=True):
            if not isinstance(raw, bytes) or len(raw) > 128_000 or sha256(raw).hexdigest() != pin:
                raise ValueError(REVIEW_ERROR)
            decoded = raw.decode('utf8')
            statement = json.loads(decoded)
            if (not isinstance(statement, dict) or set(statement) != PASS_KEYS
                    or statement['actor'] != 'AI_AGENT' or statement['agent'] != 'product-approver'
                    or statement['payloadSha256'] != payload_hash or statement['sourceSetSha256'] != source_hash
                    or statement['role'] not in {'evaluator', 'checker'}
                    or statement['units'] != units or statement['unresolvedConflicts'] != []
                    or statement['pdfScope'] != scopes
                    or any(not isinstance(statement[key], str)
                           or not re.fullmatch(r'[^/\s]{1,120}', statement[key]) for key in ('skillVersion', 'model'))):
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
            or any(not isinstance(entry, str) for entry in review['passTranscripts'])):
        raise ValueError(REVIEW_ERROR)
    return attest(payload, [text.encode('utf8') for text in review['passTranscripts']], review['passSha256'])


def _pdf(base, row, root, proof):
    if (not isinstance(proof, dict) or set(proof) != PDF_KEYS
            or not isinstance(proof['assetRef'], str)):
        raise ValueError('OWNER_DESCRIPTION_V2_PDF_PROVENANCE_REQUIRED')
    target = base['reviewTargets'].get(proof['assetRef'], {})
    asset = target.get('value') or {}
    event = base.get('currentDecisions', {}).get(proof['assetRef'], {})
    if (target.get('kind') != 'ASSET' or target.get('rowId') != row['rowId']
            or target.get('canApprove') is not True or asset.get('validationStatus') != 'VALID'
            or asset.get('mimeType') != 'application/pdf' or asset.get('sourceUrl') != proof['sourceUrl']
            or asset.get('sha256') != proof['sourceSha256'] or not _allowed_url(proof['sourceUrl'], base.get('sourcePolicy'))
            or event.get('action') in {'REJECT', 'FAMILY_ONLY', 'STOP'}):
        raise ValueError('OWNER_DESCRIPTION_V2_PDF_PROVENANCE_CHANGED')
    body, text = verify_pdf_quote(root, asset, proof, normalize_whitespace=False)
    scope = proof['scope']
    if isinstance(scope, dict) and 'rule' in scope:
        verify_scope(row, root, asset, body, proof)
        return body, text
    if (not isinstance(scope, dict) or set(scope) != {'charRange', 'quote'}
            or not isinstance(scope['quote'], str) or not 1 <= len(scope['quote']) <= 4000
            or not isinstance(scope['charRange'], list) or len(scope['charRange']) != 2
            or any(type(offset) is not int for offset in scope['charRange'])):
        raise ValueError('OWNER_DESCRIPTION_V2_PDF_SCOPE_REQUIRED')
    start, end = scope['charRange']
    quote_start, quote_end = proof['charRange']
    part = re.escape(row['partNumber'])
    if (not 0 <= start <= quote_start < quote_end <= end <= len(text) or text[start:end] != scope['quote']
            or not re.search(rf'(?<![\w-]){part}(?![\w-])', scope['quote'])):
        raise ValueError('OWNER_DESCRIPTION_V2_PDF_SCOPE_CHANGED')
    return body, text


def _excluded_html(base, row, root, alternative):
    """A sealed exclusion can prove Comment text without approving the parent."""
    from product_mvp.operator.description_spans import KIND, _checked_stored

    if (set(alternative) != {'kind', 'spanTargetKey', 'quote', 'charRange'}
            or not isinstance(alternative['spanTargetKey'], str)
            or not isinstance(alternative['charRange'], list) or len(alternative['charRange']) != 2
            or any(type(offset) is not int for offset in alternative['charRange'])):
        raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_PROVENANCE_REQUIRED')
    target = base['reviewTargets'].get(alternative['spanTargetKey'], {})
    if target.get('kind') != KIND or target.get('rowId') != row['rowId']:
        raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_PROVENANCE_CHANGED')
    record = _checked_stored(base, target['spanRecord'], root)
    start, end = alternative['charRange']
    ranges = record['payload']['excludedRanges']
    if not any(item['start'] <= start < end <= item['end']
               and item['quote'][start-item['start']:end-item['start']] == alternative['quote']
               and item['reasonCode'] in {'SOURCE_CONFLICT', 'OWNER_SELECTED_PDF'} for item in ranges):
        raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_PROVENANCE_CHANGED')


def _conflicts(base, row, root, payload, pairs):
    pairs = [pair for pair in pairs if pair.get('conflict', True)]
    conflicts = payload['conflicts']
    if not isinstance(conflicts, list) or not 1 <= len(conflicts) <= 100:
        raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_REQUIRED')
    selected = {}
    sealed_comments = []
    no_alternative = False
    keys = {'specificationFactId', 'alternatives'}
    for conflict in conflicts:
        if (not isinstance(conflict, dict) or set(conflict) not in (keys, keys | {'selectedEvidence'})
                or not isinstance(conflict['specificationFactId'], str) or conflict['specificationFactId'] in selected):
            raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_REQUIRED')
        fact_id = conflict['specificationFactId']
        pair = next((p for p in pairs if p['factId'] == fact_id), None)
        if pair is None:
            raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_OWNER_CHOICE_CHANGED')
        alternatives = conflict['alternatives']
        if (not isinstance(alternatives, list) or len(alternatives) > 16
                or ('selectedEvidence' in conflict) != (alternatives == [])):
            raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_PROVENANCE_REQUIRED')
        if not alternatives:
            witness = conflict['selectedEvidence']
            _pdf(base, row, root, witness)
            quote = ' '.join(witness['quote'].split())
            if (any(witness[key] != pair[key] for key in ('assetRef', 'sourceSha256', 'sourceUrl'))
                    or quote != ' '.join(pair['quote'].split())):
                raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_OWNER_CHOICE_CHANGED')
            sealed_comments.append('Exact retained PDF: ' + quote)
            no_alternative = True
            selected[fact_id] = deepcopy(conflict)
            continue
        quotes = {pair['quote']}
        for alternative in alternatives:
            if (not isinstance(alternative, dict) or not isinstance(alternative.get('quote'), str)
                    or alternative['quote'] in quotes):
                raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_PROVENANCE_REQUIRED')
            kind = alternative.get('kind')
            if kind == 'PDF':
                _pdf(base, row, root, {k: v for k, v in alternative.items() if k != 'kind'})
            elif kind == 'HTML':
                _excluded_html(base, row, root, alternative)
            else:
                raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_PROVENANCE_REQUIRED')
            quotes.add(alternative['quote'])
        if any(' '.join(quote.split()) not in payload['comment'] for quote in quotes):
            raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_COMMENT_CHANGED')
        sealed_comments.append('Verified source excerpts: ' + ' / '.join(' '.join(q.split()) for q in sorted(quotes)))
        selected[fact_id] = deepcopy(conflict)
    if no_alternative and payload['comment'] != ' | '.join(sealed_comments):
        raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_COMMENT_CHANGED')
    if set(selected) != {p['factId'] for p in pairs}:
        raise ValueError('OWNER_DESCRIPTION_V2_CONFLICT_OWNER_CHOICE_REQUIRED')
    return selected


def describe(base, row, payload, root, pairs):
    from product_mvp.evidence.retained import resolve_retained_document
    from product_mvp.operator.agent_text_evidence import claim_resolver
    from product_mvp.operator.description_spans import KIND, resolve_claim as resolve_span

    text = payload['text']
    pdf_claims = payload['pdfClaims']
    if (not isinstance(text, dict) or text.get('version') != TEXT_VERSION
            or not isinstance(pdf_claims, dict) or not pdf_claims
            or not isinstance(text.get('values'), dict) or not isinstance(text['values'].get('Name'), str)):
        raise ValueError('OWNER_DESCRIPTION_V2_TEXT_REQUIRED')
    ordinary = claim_resolver(base, root)
    sources = {}
    approved_name_claims = set()

    def resolve(claim):
        claim_id = claim['claimId']
        if claim_id in pdf_claims:
            proof = pdf_claims[claim_id]
            if (not isinstance(proof, dict) or claim['locator'] != VERSION
                    or claim['sourceId'] != proof.get('assetRef') or claim['factId'] != proof.get('assetRef')
                    or any(claim[k] != proof.get(k) for k in ('quote', 'sourceSha256'))):
                raise ValueError('OWNER_DESCRIPTION_V2_PDF_PROVENANCE_CHANGED')
            body, retained = _pdf(base, row, root, proof)
            asset = base['reviewTargets'][proof['assetRef']]['value']
            sources[claim_id] = {
                'source': {**deepcopy(proof), 'readerVersion': READER_VERSION},
                'sourceUrl': asset['sourceUrl'], 'sourceSha256': asset['sha256'],
            }
            return {**claim, 'current': True, 'quoteVerified': True, 'sourceBytes': body, 'retainedText': retained}
        if base['reviewTargets'].get(claim['factId'], {}).get('kind') == KIND:
            live = resolve_span(base, root, claim)
            document = resolve_retained_document(root, live['source'])
            live = {**live, 'sourceBytes': document.body, 'retainedText': live['source']['excerpt']}
        else:
            live = ordinary(claim)
        source = live['source']
        if source.get('name') not in {'Name', 'Description'}:
            raise ValueError('OWNER_DESCRIPTION_V2_HTML_PROVENANCE_CHANGED')
        if source.get('name') == 'Name' and source.get('value') == claim['quote'] == text['values']['Name']:
            approved_name_claims.add(claim_id)
        sources[claim_id] = {
            'source': deepcopy(source), 'sourceUrl': source.get('sourceUrl'),
            'sourceSha256': source.get('sourceSha256'),
        }
        return live

    # Keep native specific evidence errors, which validate_agent_text wraps for its callers.
    try:
        reviewed = validate_agent_text(text, project_id=base['projectId'], row_id=row['rowId'],
            source_binding=digest(binding(base)), reviewed_sha256=digest(text), resolve_claim=resolve,
            part_number=row['partNumber'], model_number=text.get('modelNumber'))
    except ValueError as exc:
        if isinstance(exc.__cause__, ValueError) and str(exc.__cause__).startswith(('OWNER_DESCRIPTION_', 'OWNER_SPEC_')):
            raise ValueError(str(exc.__cause__)) from exc
        raise
    if not set(pdf_claims) <= sources.keys() or not approved_name_claims:
        raise ValueError('OWNER_DESCRIPTION_V2_TEXT_PROVENANCE_REQUIRED')
    if any(not set(unit['claimIds']) <= approved_name_claims for unit in reviewed['units']
           if unit['blockId'] in {'Name:0', 'Description:0'}):
        raise ValueError('OWNER_DESCRIPTION_V2_NAME_PROVENANCE_REQUIRED')
    selected = _conflicts(base, row, root, payload, pairs)
    # Preserve a stable serialized proof across PostgreSQL JSONB key reordering.
    proved = [{'claimId': key, **sources[key]} for key in sorted(sources)]
    selected_pairs = {pair['factId']: pair for pair in pairs}
    proved.extend({
        'ownerChoice': selected[key],
        'sourceUrl': selected_pairs[key].get('sourceUrl'),
        'sourceSha256': selected_pairs[key].get('sourceSha256'),
    } for key in sorted(selected))
    return reviewed['values']['Description'], json.loads(json.dumps(proved, ensure_ascii=False, sort_keys=True))

