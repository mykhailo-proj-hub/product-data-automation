"""Resolve authority for the existing reviewed Specification pair slot."""
from copy import deepcopy
from html import escape
import re
from dataclasses import dataclass
from product_mvp.evidence.pdf_quote import LOCATOR_KEYS, READER_VERSION, verify_pdf_quote
from product_mvp.fields.box_qty import _allowed_url
from product_mvp.fields.specification import OWNER_PDF_SPEC_PREFIX as OWNER_PREFIX, is_owner_pdf_reference as is_owner_reference
from product_mvp.inputs.cell_scope import allows, row_scope
from product_mvp.operator.actor import OWNER
from product_mvp.operator import owner_description_v2, owner_specification_v2
from product_mvp.operator.source_binding import binding, digest

FORMAT = 'OWNER_PDF_SPECIFICATION_V1'
DESCRIPTION_FORMAT = 'OWNER_PDF_DESCRIPTION_V1'
DESCRIPTION_PREFIX = 'owner-pdf-description:'
DESCRIPTION_METHOD = 'FINAL_OWNER_PDF_DESCRIPTION'
PAIR_KEYS = {'label', 'value', 'assetRef', 'sourceUrl', 'sourceSha256'} | LOCATOR_KEYS
DESCRIPTION_KEYS = {'projectId', 'runId', 'inputSnapshotId', 'sourceBinding', 'rowId', 'partNumber',
                    'sourceRow', 'field', 'specificationRef', 'decisionRef', 'ownerWords', 'relay',
                    'comment', 'reviewedTextSha256'}


def _scope(base, row, payload):
    if (not all(payload.get(key) for key in ('projectId', 'runId', 'inputSnapshotId', 'decisionRef', 'ownerWords', 'relay'))
            or any(payload[key] != base.get(key) for key in ('projectId', 'runId', 'inputSnapshotId'))
            or payload.get('sourceBinding') != binding(base) or base.get('currentAuthority') is False
            or any(payload.get(key) != row.get(key) for key in ('rowId', 'partNumber', 'sourceRow'))
            or type(row.get('sourceRow')) is not int or row.get('identityStatus') != 'EXACT'
            or row.get('rowRunStatus') != 'SUCCEEDED' or row.get('status') in {'HOLD', 'STOPPED', 'REJECTED'}
            or row.get('rowNotFound', {}).get('valid') or row.get('rowLeaveEmpty', {}).get('valid')
            or row_scope(row) is None or not allows(row_scope(row), 'Specification')):
        raise ValueError('OWNER_SPEC_SCOPE_OR_DECISION_CHANGED')
    for target_key, event in base.get('currentDecisions', {}).items():
        target = base['reviewTargets'].get(target_key, {})
        if (event.get('action') in {'REJECT', 'STOP', 'FAMILY_ONLY'}
                and target.get('rowId') in (None, row['rowId'])
                and (target.get('kind') in {'RUN', 'ROW', 'IDENTITY'} or target.get('label') == 'Specification')):
            raise ValueError('OWNER_SPEC_SCOPE_VETO')


def _pairs_v1(base, row, payload, root):
    from product_mvp.operator.corrections import validate_value
    from product_mvp.operator.specification_draft import parameter_key

    _scope(base, row, payload)
    raw = payload.get('pairs')
    comment = payload.get('comment')
    if (not isinstance(raw, list) or not 1 <= len(raw) <= 100
            or not isinstance(comment, str) or not 1 <= len(comment.strip()) <= 4000
            or '\n' in comment or '\r' in comment or comment != comment.strip()):
        raise ValueError('OWNER_SPEC_PAIRS_OR_COMMENT_INVALID')
    result = []
    keys = set()
    for pair in raw:
        if (not isinstance(pair, dict) or set(pair) != PAIR_KEYS
                or not isinstance(pair['assetRef'], str) or not isinstance(pair['quote'], str)):
            raise ValueError('OWNER_SPEC_PDF_PROVENANCE_REQUIRED')
        validate_value('Specification', {'parameter': pair['label'], 'value': pair['value']})
        target = base.get('reviewTargets', {}).get(pair['assetRef'], {})
        asset = target.get('value') or {}
        key = parameter_key(pair['label'])
        if (key in keys or target.get('kind') != 'ASSET' or target.get('rowId') != row['rowId']
                or target.get('canApprove') is not True or asset.get('validationStatus') != 'VALID'
                or asset.get('mimeType') != 'application/pdf' or pair['sourceUrl'] != asset.get('sourceUrl')
                or pair['sourceSha256'] != asset.get('sha256')
                or not _allowed_url(pair['sourceUrl'], base.get('sourcePolicy'))
                or pair['value'] not in pair['quote']
                or base.get('currentDecisions', {}).get(pair['assetRef'], {}).get('action') in {'REJECT', 'FAMILY_ONLY', 'STOP'}):
            raise ValueError('OWNER_SPEC_PDF_PROVENANCE_MISMATCH')
        verify_pdf_quote(root, asset, pair)
        keys.add(key)
        # A JSONB round trip must not reorder the fields serialized in the FINAL excerpt.
        result.append({
            'label': pair['label'], 'value': pair['value'], 'page': pair['page'], 'assetRef': pair['assetRef'],
            'sourceSha256': pair['sourceSha256'], 'sourceUrl': pair['sourceUrl'], 'quote': pair['quote'],
            'charRange': pair['charRange'], 'method': FORMAT, 'factId': digest(pair), 'readerVersion': READER_VERSION,
        })
    return result


def _pairs(base, row, payload, root, records=None):
    if payload.get('version') == owner_specification_v2.VERSION:
        reference = payload.get('legacySpecificationRef')
        previous = _bound_record((records or {}).get(reference), reference)
        if 'version' in previous:
            raise ValueError('OWNER_SPEC_V2_V1_PREDECESSOR_REQUIRED')
        legacy = _pairs_v1(base, row, previous, root)
        result = _pairs_v1(base, row, payload, root)
        return owner_specification_v2.pairs(base, row, payload, root, legacy, result, previous['pairs'])
    if 'version' in payload:
        raise ValueError('OWNER_SPEC_VERSION_REQUIRED')
    return _pairs_v1(base, row, payload, root)


def checked_owner_record(base, payload, root, actor, *, approved_payload_sha256,
                         legacy_records=None, pass_bytes=(), pass_sha256=()):
    """Entry for a trusted local owner runner. Never called by HTTP."""
    if actor != OWNER or not isinstance(payload, dict) or digest(payload) != approved_payload_sha256:
        raise ValueError('OWNER_SPEC_EXPLICIT_AUTHORIZATION_REQUIRED')
    for key in ('decisionRef', 'ownerWords', 'relay'):
        value = payload.get(key)
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 2000 or value != value.strip():
            raise ValueError('OWNER_SPEC_DECISION_REFERENCE_REQUIRED')
    row = next((candidate for candidate in base['rows'] if candidate['rowId'] == payload.get('rowId')), None)
    if row is None:
        raise ValueError('OWNER_SPEC_ROW_REQUIRED')
    v2 = payload.get('version') == owner_specification_v2.VERSION
    if not v2 and (pass_bytes or pass_sha256):
        raise ValueError('OWNER_SPEC_V2_INDEPENDENT_REVIEW_REQUIRED')
    review = owner_specification_v2.attest(payload, pass_bytes, pass_sha256) if v2 else None
    _pairs(base, row, payload, root, legacy_records)
    record = {'format': FORMAT, 'actorKind': actor.kind, 'actorId': actor.actor_id,
              'payload': deepcopy(payload), 'approvedPayloadSha256': approved_payload_sha256}
    if review is not None:
        record['independentReview'] = review
    return record


def _bound_record(record, reference):
    v2 = (isinstance(record, dict) and isinstance(record.get('payload'), dict)
          and record['payload'].get('version') == owner_specification_v2.VERSION)
    keys = {'format', 'actorKind', 'actorId', 'payload', 'approvedPayloadSha256'}
    if v2:
        keys.add('independentReview')
    if (not isinstance(record, dict) or set(record) != keys
            or record['format'] != FORMAT or record['actorKind'] != OWNER.kind or record['actorId'] != OWNER.actor_id
            or record['approvedPayloadSha256'] != digest(record['payload'])
            or reference != OWNER_PREFIX + digest(record)):
        raise ValueError('OWNER_SPEC_RECEIPT_REQUIRED')
    if v2:
        owner_specification_v2.replay_attestation(record['payload'], record['independentReview'])
    return record['payload']


@dataclass(frozen=True)
class SpecificationPairAuthority:
    legacy: object
    owner_records: dict
    root: object
    description_records: dict | None = None

    is_owner_reference = staticmethod(is_owner_reference)

    def is_v2(self, reference):
        """Report the format of an owner receipt already verified by reviewed_pairs."""
        return self.owner_records[reference]['payload'].get('version') == owner_specification_v2.VERSION

    def reviewed_pairs(self, base, row, choice):
        reference = choice['specPairsRequestId']
        if not is_owner_reference(reference):
            if self.legacy is None:
                raise ValueError('REVIEWED_SPECIFICATION_RECEIPT_REQUIRED')
            return self.legacy.reviewed_pairs(base, row, choice)
        payload = _bound_record(self.owner_records.get(reference), reference)
        return _pairs(base, row, payload, self.root, self.owner_records)

    def reviewed_description(self, base, row, choice):
        ref = choice['descriptionRequestId']
        payload = _description_record_payload((self.description_records or {}).get(ref), ref)
        if (set(choice) != {'kind', 'field', 'rowId', 'descriptionRequestId', 'specPairsRequestId'}
                or choice['kind'] != 'OWNER_PDF_DESCRIPTION' or choice['field'] != 'Description'
                or choice['rowId'] != row['rowId'] or choice['specPairsRequestId'] != payload['specificationRef']):
            raise ValueError('OWNER_DESCRIPTION_CHOICE_CHANGED')
        value, sources = _description(base, row, payload, self)
        return value, {'method': DESCRIPTION_METHOD, 'sourceBinding': binding(base),
                       'descriptionChoice': deepcopy(choice), 'sources': sources}


def _description(base, row, payload, authority):
    from product_mvp.fields.product_html import validate_content

    _scope(base, row, payload)
    if payload['field'] != 'Description' or not allows(row_scope(row), 'Description'):
        raise ValueError('OWNER_DESCRIPTION_SCOPE_REQUIRED')
    if any(f.get('claimStatus') == 'CONFLICT' for f in row.get('fields', ())):
        raise ValueError('OWNER_DESCRIPTION_SOURCE_CONFLICT')
    for key, decision in base.get('currentDecisions', {}).items():
        target = base.get('reviewTargets', {}).get(key, {})
        if (target.get('rowId') == row['rowId'] and target.get('label') == 'Description'
                and target.get('kind') == 'FIELD'
                and decision.get('action') in {'REJECT', 'STOP', 'FAMILY_ONLY', 'CORRECT'}):
            raise ValueError('OWNER_DESCRIPTION_SOURCE_VETO')
    specification_ref = payload['specificationRef']
    if not is_owner_reference(specification_ref):
        raise ValueError('OWNER_DESCRIPTION_PDF_PROVENANCE_REQUIRED')
    pairs = authority.reviewed_pairs(base, row, {'specPairsRequestId': specification_ref})
    if payload.get('version') == owner_description_v2.VERSION:
        value, sources = owner_description_v2.describe(base, row, payload, authority.root, pairs)
    else:
        value, sources = _description_v1(base, row, payload, authority, pairs)
    name = payload['text']['values']['Name'] if payload.get('version') == owner_description_v2.VERSION else payload['nameClaim']['quote']
    validate_content({'Name': name, 'Description': value})
    if 'textBrandRules' in base:
        from product_mvp.fields.text.preparation import prepare_text, row_identifiers
        prepared = prepare_text('Description', value, project_id=base['projectId'],
                                identifiers=row_identifiers(row), brand_rules=base['textBrandRules'])
        if prepared['preparationStatus'] == 'BLOCKED' or prepared['issues'] or prepared['value'] != value:
            raise ValueError('OWNER_DESCRIPTION_BRAND_POLICY_CHANGED')
    if payload['reviewedTextSha256'] != digest(value):
        raise ValueError('OWNER_DESCRIPTION_REVIEWED_TEXT_CHANGED')
    return value, sources + pairs


def _description_v1(base, row, payload, authority, pairs):
    from product_mvp.operator.agent_text_evidence import claim_resolver

    claim = payload['nameClaim']
    details = payload['htmlClaims']
    if not isinstance(details, list) or len(details) > 10:
        raise ValueError('OWNER_DESCRIPTION_HTML_PROVENANCE_REQUIRED')
    resolve = claim_resolver(base, authority.root)
    claim_binding = digest(binding(base))
    sources = []
    for kind, item in [('Name', claim), *[('Description', detail) for detail in details]]:
        if (not isinstance(item, dict) or not isinstance(item.get('quote'), str)
                or item.get('rowId') != row['rowId'] or item.get('projectId') != base['projectId']
                or item.get('sourceBinding') != claim_binding):
            raise ValueError('OWNER_DESCRIPTION_HTML_PROVENANCE_REQUIRED')
        if kind == 'Description' and base.get('reviewTargets', {}).get(item.get('factId'), {}).get('kind') == 'SOURCE_FACT_SPAN':
            from product_mvp.operator.description_spans import resolve_claim as resolve_span
            resolved = resolve_span(base, authority.root, item)
        else:
            resolved = resolve(item)
        source = resolved.get('source', {})
        if (resolved.get('current') is not True or resolved.get('quoteVerified') is not True
                or source.get('name') != kind or (kind == 'Name' and source.get('value') != item['quote'])):
            raise ValueError('OWNER_DESCRIPTION_HTML_PROVENANCE_CHANGED')
        sources.append(deepcopy(source))
    name = claim['quote']
    statements = [detail['quote'] for detail in details] + [f"{pair['label']}: {pair['value']}" for pair in pairs]
    value = ('<p><strong>' + escape(name, quote=False) + '</strong></p><ul>'
             + ''.join('<li>' + escape(text, quote=False) + '</li>' for text in statements) + '</ul>')
    return value, sources


def reviewed_description_attestation(payload):
    version = 'OWNER_PDF_DESCRIPTION_REVIEW_V2' if payload.get('version') == owner_description_v2.VERSION else 'OWNER_PDF_DESCRIPTION_REVIEW_V1'
    return digest({'format': version, 'payloadSha256': digest(payload),
                   'sourceBinding': payload['sourceBinding'], 'reviewedTextSha256': payload['reviewedTextSha256']})


def checked_owner_description_record(base, payload, authority, actor, *, approved_payload_sha256,
                                     attestation_sha256, pass_bytes=(), pass_sha256=()):
    if actor != OWNER or not isinstance(payload, dict) or digest(payload) != approved_payload_sha256:
        raise ValueError('OWNER_DESCRIPTION_EXPLICIT_AUTHORIZATION_REQUIRED')
    v2 = payload.get('version') == owner_description_v2.VERSION
    keys = DESCRIPTION_KEYS | (owner_description_v2.PAYLOAD_KEYS if v2 else {'nameClaim', 'htmlClaims'})
    if set(payload) != keys:
        raise ValueError('OWNER_DESCRIPTION_PROVENANCE_REQUIRED')
    if attestation_sha256 != reviewed_description_attestation(payload):
        raise ValueError('OWNER_DESCRIPTION_INDEPENDENT_REVIEW_REQUIRED')
    for key, max_length in (('decisionRef', 2000), ('ownerWords', 2000), ('relay', 2000), ('comment', 4000)):
        text = payload[key]
        if (not isinstance(text, str) or not 1 <= len(text) <= max_length
                or text != text.strip() or '\n' in text or '\r' in text):
            raise ValueError('OWNER_DESCRIPTION_DECISION_REFERENCE_REQUIRED')
    row = next((candidate for candidate in base['rows'] if candidate['rowId'] == payload['rowId']), None)
    if row is None:
        raise ValueError('OWNER_DESCRIPTION_SCOPE_REQUIRED')
    if not v2 and (pass_bytes or pass_sha256):
        raise ValueError('OWNER_DESCRIPTION_INDEPENDENT_REVIEW_REQUIRED')
    review = owner_description_v2.attest(payload, pass_bytes, pass_sha256) if v2 else None
    _description(base, row, payload, authority)
    record = {'format': DESCRIPTION_FORMAT, 'actorKind': actor.kind, 'actorId': actor.actor_id,
              'payload': deepcopy(payload), 'approvedPayloadSha256': approved_payload_sha256,
              'attestationSha256': attestation_sha256}
    if review is not None:
        record['independentReview'] = review
    return DESCRIPTION_PREFIX + digest(record), record


def is_description_reference(reference):
    return isinstance(reference, str) and re.fullmatch(DESCRIPTION_PREFIX + r'[0-9a-f]{64}', reference) is not None


def _description_record_payload(record, reference):
    if not isinstance(record, dict) or not isinstance(record.get('payload'), dict):
        raise ValueError('OWNER_DESCRIPTION_RECEIPT_REQUIRED')
    payload = record['payload']
    v2 = payload.get('version') == owner_description_v2.VERSION
    keys = {'format', 'actorKind', 'actorId', 'payload', 'approvedPayloadSha256', 'attestationSha256'}
    if v2:
        keys.add('independentReview')
    if (set(record) != keys or record['format'] != DESCRIPTION_FORMAT or record['actorKind'] != OWNER.kind
            or record['actorId'] != OWNER.actor_id or record['approvedPayloadSha256'] != digest(record['payload'])
            or record['attestationSha256'] != reviewed_description_attestation(record['payload'])
            or reference != DESCRIPTION_PREFIX + digest(record)):
        raise ValueError('OWNER_DESCRIPTION_RECEIPT_REQUIRED')
    if v2:
        owner_description_v2.replay_attestation(payload, record['independentReview'])
    return payload


def _authority_records(connection, run, format_version, refs):
    if not refs:
        return {}
    return dict(connection.execute(
        """SELECT receipt->>'requestId', receipt->'record' FROM operator_review_groups
           WHERE run_id=%s AND request_payload->>'format'=%s AND receipt->>'requestId'=ANY(%s)""",
        (run, format_version, sorted(refs))))


def _owner_records_with_predecessors(connection, run, refs):
    records = _authority_records(connection, run, FORMAT, refs)
    predecessors = {record.get('payload', {}).get('legacySpecificationRef') for record in records.values()}
    predecessors.discard(None)
    records.update(_authority_records(connection, run, FORMAT, predecessors))
    return records


def load_pair_authority(connection, base, root, choices):
    from product_mvp.operator.al30_spec_pairs import load_pair_authority as legacy_authority

    legacy = legacy_authority(connection, base, root, choices)
    refs = {choice['specPairsRequestId'] for choice in choices if isinstance(choice, dict)
            and choice.get('kind') == 'SPECIFICATION' and is_owner_reference(choice.get('specPairsRequestId'))}
    descriptions = {c['descriptionRequestId'] for c in choices if isinstance(c, dict)
                    and c.get('kind') == 'OWNER_PDF_DESCRIPTION'
                    and is_description_reference(c.get('descriptionRequestId'))}
    if not refs and not descriptions:
        return legacy
    description_records = _authority_records(connection, base['runId'], DESCRIPTION_FORMAT, descriptions)
    refs.update(record.get('payload', {}).get('specificationRef') for record in description_records.values())
    refs.discard(None)
    records = _owner_records_with_predecessors(connection, base['runId'], refs)
    return SpecificationPairAuthority(legacy, records, root, description_records)


def stage_owner_pairs(store, payload, actor, *, approved_payload_sha256, pass_bytes=(), pass_sha256=()):
    """Persist only from the local owner relay; caller authorizes exact bytes."""
    from psycopg.types.json import Jsonb
    from product_mvp.operator.review import decorate
    from product_mvp.operator.workflow import lock

    run = payload['runId']
    with store.connect() as connection:
        lock(connection, run)
        envelope = store._envelope(connection, run)
        store._require_current_member(connection, run, envelope, head=True)
        base = decorate(envelope, store._events(connection, run))
        predecessor = payload.get('legacySpecificationRef')
        records = _authority_records(connection, run, FORMAT, {predecessor}) if predecessor else {}
        record = checked_owner_record(base, payload, store.reports.root.parent, actor,
            approved_payload_sha256=approved_payload_sha256, legacy_records=records,
            pass_bytes=pass_bytes, pass_sha256=pass_sha256)
        key = digest(record)
        reference = OWNER_PREFIX + key
        request = {'format': FORMAT, 'recordSha256': key}
        receipt = {'requestId': reference, 'record': record}
        previous = connection.execute(
            'SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
            (run, key)).fetchone()
        if previous is None:
            connection.execute(
                'INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt) VALUES (%s,%s,%s,%s)',
                (run, key, Jsonb(request), Jsonb(receipt)))
        elif previous != (request, receipt):
            raise ValueError('OWNER_SPEC_RECEIPT_CHANGED')
        return reference


def stage_owner_description(store, payload, actor, *, approved_payload_sha256, attestation_sha256,
                            pass_bytes=(), pass_sha256=()):
    """Stage the exact reviewed companion through the trusted local owner relay."""
    if actor != OWNER:
        raise ValueError('OWNER_DESCRIPTION_EXPLICIT_AUTHORIZATION_REQUIRED')
    from psycopg.types.json import Jsonb
    from product_mvp.operator.review import decorate
    from product_mvp.operator.workflow import lock

    run = payload['runId']
    with store.connect() as connection:
        lock(connection, run)
        envelope = store._envelope(connection, run)
        store._require_current_member(connection, run, envelope, head=True)
        base = decorate(envelope, store._events(connection, run))
        records = _owner_records_with_predecessors(connection, run, {payload['specificationRef']})
        authority = SpecificationPairAuthority(None, records, store.reports.root.parent)
        reference, record = checked_owner_description_record(
            base, payload, authority, actor, approved_payload_sha256=approved_payload_sha256,
            attestation_sha256=attestation_sha256, pass_bytes=pass_bytes, pass_sha256=pass_sha256)
        key = digest(record)
        request = {'format': DESCRIPTION_FORMAT, 'recordSha256': key}
        receipt = {'requestId': reference, 'record': record}
        previous = connection.execute(
            'SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
            (run, key)).fetchone()
        if previous is None:
            connection.execute(
                'INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt) VALUES (%s,%s,%s,%s)',
                (run, key, Jsonb(request), Jsonb(receipt)))
        elif previous != (request, receipt):
            raise ValueError('OWNER_DESCRIPTION_RECEIPT_CHANGED')
        return reference


def conflict_selections(final, *, description=False):
    """Project note identities from the freshly rebuilt and approved FINAL."""
    label = 'Description' if description else 'Specification'
    choice_key = 'descriptionChoice' if description else 'specificationChoice'
    ref_key = 'descriptionRequestId' if description else 'specPairsRequestId'
    result_ref = 'descriptionRef' if description else 'specificationRef'
    result_sha = 'descriptionSha256' if description else 'specificationSha256'
    matches_ref = is_description_reference if description else is_owner_reference
    error = 'OWNER_DESCRIPTION' if description else 'OWNER_SPEC'
    selections = []
    for key, target in final.get('reviewTargets', {}).items():
        if target.get('kind') != 'FINAL_FIELD' or target.get('label') != label:
            continue
        decision = final.get('currentDecisions', {}).get(key, {})
        if decision.get('action') != 'APPROVE':
            continue
        row = next(r for r in final['rows'] if r['rowId'] == target['rowId'])
        field = row['fields'][target['position']]
        choice = field.get('finalProof', {}).get(choice_key) or {}
        ref = choice.get(ref_key)
        if not matches_ref(ref):
            continue
        if (decision.get('actorKind'), decision.get('actorId')) != (OWNER.kind, OWNER.actor_id):
            raise ValueError(error + '_EXPLICIT_AUTHORIZATION_REQUIRED')
        selections.append({'targetKey': key, 'decisionId': decision['decisionId'], 'runtimeRowId': row['rowId'],
                           'partNumber': row['partNumber'], result_ref: ref,
                           'sourceBinding': final['sourceBinding'],
                           result_sha: digest({'stringValue': field['value']})})
    return selections


def stored_conflict_notes(connection, base_run, final, selections, *, description=False):
    """Rebuild text from exact receipts and the stored FINAL approval journal."""
    from product_mvp.operator.revision_store import read_projection

    label = 'Description' if description else 'Specification'
    choice_key = 'descriptionChoice' if description else 'specificationChoice'
    ref_key = 'descriptionRequestId' if description else 'specPairsRequestId'
    result_ref = 'descriptionRef' if description else 'specificationRef'
    result_sha = 'descriptionSha256' if description else 'specificationSha256'
    read_payload = _description_record_payload if description else _bound_record
    format_version = DESCRIPTION_FORMAT if description else FORMAT
    error = 'OWNER_DESCRIPTION' if description else 'OWNER_SPEC'
    sealed = read_projection(connection, final['runId'], final['revision'])
    sealed_report = sealed['report']
    sealed_rows = {row['rowId']: row for row in sealed_report['rows']}
    records = _authority_records(connection, base_run, format_version, {s[result_ref] for s in selections})
    notes = []
    for selection in selections:
        ref = selection[result_ref]
        payload = read_payload(records.get(ref), ref)
        current = connection.execute(
            """SELECT id, action, revision_sha256, actor_kind, actor_id FROM operator_review_events
               WHERE run_id=%s AND target_key=%s ORDER BY id DESC LIMIT 1""",
            (final['runId'], selection['targetKey'])).fetchone()
        target = sealed['reviewTargets'][selection['targetKey']]
        field = sealed_rows[target['rowId']]['fields'][target['position']]
        choice = field['finalProof'][choice_key]
        if (target['kind'] != 'FINAL_FIELD' or target['label'] != label
                or target['rowId'] != selection['runtimeRowId'] or choice.get(ref_key) != ref
                or not field['finalEligible'] or digest({'stringValue': field['value']}) != selection[result_sha]
                or sealed_report['sourceBinding'] != selection['sourceBinding']
                or current != (selection['decisionId'], 'APPROVE', final['revision'], OWNER.kind, OWNER.actor_id)
                or payload['runId'] != base_run or payload['rowId'] != selection['runtimeRowId']
                or payload['partNumber'] != selection['partNumber']
                or payload['sourceBinding'] != selection['sourceBinding']
                or description and (payload['field'] != label or payload['reviewedTextSha256'] != digest(field['value'])
                                    or payload['specificationRef'] != choice.get('specPairsRequestId'))):
            raise ValueError(error + '_NOTE_BINDING_CHANGED')
        notes.append({'runtimeRowId': payload['rowId'], 'sourceRow': payload['sourceRow'],
                      'partNumber': payload['partNumber'], result_ref: ref,
                      result_sha: selection[result_sha], 'text': '[Note] ' + payload['comment']})
    return notes
