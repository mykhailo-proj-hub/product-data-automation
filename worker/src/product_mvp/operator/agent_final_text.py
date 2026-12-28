"""FINAL candidates from independently loaded offline product-approver records.

Only the worker's trusted loader constructs AgentTextAuthority from immutable
receipts and a live transaction-scoped resolver. Proposals never provide it.
"""
from copy import deepcopy

from product_mvp.operator.agent_text import AgentTextError, NAME_VERSION, SHA, digest, validate_agent_text
from product_mvp.operator.source_binding import binding

RECORD_VERSION = 'IMPORTED_AI_TEXT_RECORD_V1'
PROOF_VERSION = 'FINAL_IMPORTED_AI_TEXT_V1'
NAME_PROOF_VERSION = 'FINAL_IMPORTED_AI_NAME_V1'
PREFIX = 'agent-text:'
RECORD_KEYS = {'version', 'requestId', 'projectId', 'runId', 'rowId', 'sourceBinding',
               'payload', 'reviewedSha256', 'attribution', 'recordSha256'}


class AgentTextAuthority:
    """Explicit capability supplied by the trusted receipt loader, never JSON.

    records is a list/tuple of immutable receipt mappings. recordSha256 is the
    canonical digest of every record member except recordSha256; reviewedSha256
    comes from an independent review authority. Each payload uses the separate
    IMPORTED_AI_TEXT_V1 schema, with sourceBinding=digest(sourceBinding).

    resolve_claim returns the agent_text live evidence contract plus source:
    the complete current approved fact mapping for claim.factId, including its
    sourceUrl/sourceSha256 and current decision references. It must resolve the
    locator and exact quote against those retained bytes in the same transaction.
    """
    __slots__ = ('_records', '_resolve_claim', '_resolve_terminology')

    def __init__(self, records, *, resolve_claim, resolve_terminology=None):
        if not isinstance(records, (list, tuple)) or not callable(resolve_claim):
            raise AgentTextError('IMPORTED_TEXT_AUTHORITY_INVALID')
        self._records = deepcopy(tuple(records))
        self._resolve_claim = resolve_claim
        self._resolve_terminology = resolve_terminology


def build_imported_text(base, row, choice, facts, authority):
    """Revalidate a loaded record for this exact base run and selected field.

    Returns (value, proof). FINAL approval remains a separate journal decision.
    facts must come from current source_options/source_applicability selectors;
    caller-created proposal facts and correction values never grant evidence.
    """
    if not isinstance(authority, AgentTextAuthority) or choice.get('field') not in {'Name', 'Description'}:
        raise AgentTextError('IMPORTED_TEXT_AUTHORITY_REQUIRED')
    request_id = choice.get('requestId')
    if not isinstance(request_id, str) or not request_id.startswith(PREFIX) or not SHA.fullmatch(request_id[len(PREFIX):]):
        raise AgentTextError('IMPORTED_TEXT_REQUEST_INVALID')
    matches = [record for record in authority._records if isinstance(record, dict) and record.get('requestId') == request_id]
    if len(matches) != 1:
        raise AgentTextError('IMPORTED_TEXT_RECORD_UNAVAILABLE')
    record = matches[0]
    if (set(record) not in (RECORD_KEYS, RECORD_KEYS | {'carriedFrom'}) or record['version'] != RECORD_VERSION
            or record['recordSha256'] != digest({k: v for k, v in record.items() if k != 'recordSha256'})
            or record['projectId'] != base['projectId'] or record['runId'] != base['runId']
            or record['rowId'] != row['rowId'] or choice.get('rowId') != row['rowId']
            or record['sourceBinding'] != binding(base)):
        raise AgentTextError('IMPORTED_TEXT_RECORD_STALE')
    if (isinstance(record['payload'], dict) and record['payload'].get('version') == NAME_VERSION
            and any(fact.get('claimStatus') == 'CONFLICT' for fact in row.get('fields', ()))):
        raise AgentTextError('IMPORTED_NAME_SOURCE_CONFLICT')
    attribution = record['attribution']
    if (not isinstance(attribution, dict) or attribution.get('agent') != 'product-approver'
            or any(not isinstance(attribution.get(key), str) or not attribution[key].strip()
                   for key in ('skillVersion', 'model'))):
        raise AgentTextError('IMPORTED_TEXT_ATTRIBUTION_INVALID')
    models = {fact['value'] for fact in facts.values() if fact.get('name') == 'Model #' and isinstance(fact.get('value'), str) and fact['value'].strip()}
    if len(models) > 1:
        raise AgentTextError('IMPORTED_TEXT_MODEL_CONFLICT')
    sources = {}

    def resolve(claim):
        fact_id = claim['factId']
        if fact_id not in facts:
            raise AgentTextError('IMPORTED_TEXT_FACT_NOT_APPROVED')
        fact = facts[fact_id]
        if (not fact.get('sourceUrl') or fact.get('sourceSha256') != claim['sourceSha256']
                or fact.get('name') in {'Category', 'Google Product Category', 'Image', 'Images', 'Datasheets',
                                       'Manuf Link', 'Keywords', 'Attributes', 'Accessories'}):
            raise AgentTextError('IMPORTED_TEXT_FACT_INVALID')
        live = authority._resolve_claim(claim)
        if not isinstance(live, dict) or live.get('source') != fact:
            raise AgentTextError('IMPORTED_TEXT_SOURCE_CHANGED')
        sources[fact_id] = deepcopy(fact)
        return live

    payload = validate_agent_text(record['payload'], project_id=base['projectId'], row_id=row['rowId'],
        source_binding=digest(binding(base)), reviewed_sha256=record['reviewedSha256'],
        resolve_claim=resolve, part_number=row['partNumber'], model_number=next(iter(models), None),
        resolve_terminology=authority._resolve_terminology)
    if choice['field'] not in payload['values']:
        raise AgentTextError('IMPORTED_TEXT_FIELD_NOT_REVIEWED')
    value = payload['values'][choice['field']]
    proof = {'requestId': request_id, 'draftSha256': digest(payload),
        'sources': list(sources.values()), 'semanticReviewRequired': True,
        'agentText': {'version': NAME_PROOF_VERSION if payload['version'] == NAME_VERSION else PROOF_VERSION,
            'recordVersion': RECORD_VERSION,
            'requestId': request_id, 'projectId': record['projectId'], 'runId': record['runId'],
            'rowId': record['rowId'], 'sourceBinding': deepcopy(record['sourceBinding']),
            'recordSha256': record['recordSha256'], 'reviewedSha256': record['reviewedSha256'],
            'attribution': deepcopy(attribution), 'payload': payload,
            **({'carriedFrom': deepcopy(record['carriedFrom'])} if 'carriedFrom' in record else {}),
            'selectedSha256': digest({'field': choice['field'], 'value': value})}}
    return value, proof
