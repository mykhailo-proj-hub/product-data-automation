"""Carry only independently reviewed text with a complete successor fact map."""
from copy import deepcopy

from psycopg.types.json import Jsonb

from .agent_final_text import AgentTextAuthority, PREFIX, RECORD_VERSION, build_imported_text
from .agent_text import SHA
from .agent_text_records import TEXT_RECEIPT, _facts, reviewed_text_attestation
from .agent_text_evidence import claim_resolver, retained_quote_read_scope, terminology_resolver
from .carry_forward import text_fact_carries
from .source_binding import binding, digest, policy_binding
from .text_brand_rules import FIXED_GUARDS, TextBrandRulesStore, default_snapshot


def _recorded_policy(store, project, context, binding_sha):
    history = (store._read(project) or {}).get('revisions', ())
    candidates = [default_snapshot(project, context)]
    candidates.extend({'projectId': project, 'revision': item['revision'],
        'contextSha256': context, 'contextCurrent': True, 'policySha256': item['policySha256'],
        'provenance': 'OPERATOR_CONFIRMED', 'aliases': item['aliases'],
        'guardedNames': [*FIXED_GUARDS, *item['additionalGuardedNames']]}
        for item in history if item['contextSha256'] == context)
    matches = [snapshot for snapshot in candidates if digest(policy_binding({
        'projectId': project, 'textBrandRules': snapshot})) == binding_sha]
    return matches[0] if len(matches) == 1 else None


def _rebind(payload, mapping, row_id, facts, source_binding):
    output = deepcopy(payload)
    output.update(rowId=row_id, sourceBinding=source_binding)
    for claim in output['claims']:
        fact_id = mapping[claim['factId']]
        fact = facts.get(fact_id)
        if not fact or fact.get('sourceSha256') != claim['sourceSha256']:
            raise ValueError('CARRY_TEXT_FACT_NOT_CURRENT')
        claim.update(rowId=row_id, factId=fact_id, sourceBinding=source_binding,
                     sourceId=str(fact['sourceCapture']['sourceId']))
    return output


# Guard marker: task 1039, tightening the reviewed ADR 0051 carry proof.
def _attested_origin(connection, project, run, key, request, record):
    def reviewed_material(payload):
        material = {k: v for k, v in payload.items() if k not in {'rowId', 'sourceBinding', 'claims'}}
        return material | {'claims': [{k: v for k, v in claim.items()
            if k not in {'rowId', 'sourceBinding', 'factId', 'sourceId'}} for claim in payload['claims']]}

    first = record
    origin_key = first.get('carriedFrom', {}).get('originalCommandId', key)
    material = reviewed_material(first['payload'])
    seen = set()
    while (run, key) not in seen:
        seen.add((run, key))
        payload, proof, actor = record['payload'], record['sourceBinding'], record['attribution']
        if (record['version'] != RECORD_VERSION or record['runId'] != run or record['projectId'] != project
                or record['rowId'] != payload['rowId'] or record['requestId'] != PREFIX + key
                or digest({k: v for k, v in record.items() if k not in {'requestId', 'recordSha256'}}) != key
                or proof['runId'] != run or not SHA.fullmatch(proof['reviewRevision'])
                or payload['sourceBinding'] != digest(proof) or digest(payload) != record['reviewedSha256']
                or digest({k: v for k, v in record.items() if k != 'recordSha256'}) != record['recordSha256']
                or request['recordSha256'] != record['recordSha256']
                or actor != first['attribution'] or actor['agent'] != 'product-approver'
                or reviewed_material(payload) != material):
            return False
        if 'carriedFrom' not in record:
            return ('carriedFrom' not in request and key == origin_key
                    and request.get('attestationSha256') == reviewed_text_attestation(run_id=run, project_id=project,
                        review_revision=proof['reviewRevision'], reviewed_sha256=record['reviewedSha256'],
                        skill_version=actor['skillVersion'], model=actor['model']))
        link = record['carriedFrom']
        if link != request.get('carriedFrom') or link['originalCommandId'] != origin_key:
            return False
        run, key = link['runId'], link['commandId']
        parent = connection.execute('''SELECT request_payload, receipt FROM operator_review_groups
            WHERE run_id=%s AND idempotency_key=%s AND request_payload->>'format'=%s''',
            (run, key, TEXT_RECEIPT)).fetchone()
        if not parent:
            return False
        request, receipt = parent
        record = receipt['record']
        if any(link[k] != record[k] for k in ('requestId', 'recordSha256', 'reviewedSha256')):
            return False
    return False


def carry_text_records(connection, root, previous, current, carries, *, apply):
    old_run, run, project = previous['runId'], current['runId'], current['projectId']
    records = connection.execute('''SELECT idempotency_key, request_payload, receipt
        FROM operator_review_groups WHERE run_id=%s AND request_payload->>'format'=%s ORDER BY id''',
        (old_run, TEXT_RECEIPT)).fetchall()
    old_context = previous['context']['sha256']
    brand = current['textBrandRules']
    store = TextBrandRulesStore(root)
    source_binding = binding(current)
    rows = {r['rowId']: r for r in current['rows']}
    plan = []
    with retained_quote_read_scope():
        for old_key, original_request, receipt in records:
            item = {'predecessorRequestId': PREFIX + old_key}
            try:
                original = receipt['record']
                valid = _attested_origin(connection, project, old_run, old_key, original_request, original)
            except (AttributeError, KeyError, TypeError, ValueError):
                valid = False
            if not valid:
                plan.append(item | {'state': 'REVIEW', 'reason': 'CARRY_TEXT_ORIGINAL_RECEIPT_INVALID'})
                continue
            payload = original['payload']
            mapping = text_fact_carries(payload, carries)
            proof = original['sourceBinding']
            attribution = original['attribution']
            why = None
            if not mapping:
                why = 'CARRY_TEXT_SUPPORT_NOT_CARRIED'
            policy = _recorded_policy(store, project, old_context, proof.get('textBrandRulesSha256'))
            if not why and (brand.get('contextCurrent') is not True or not policy
                    or any(policy[k] != brand[k] for k in ('aliases', 'guardedNames', 'provenance'))):
                why = 'CARRY_TEXT_POLICY_NOT_CURRENT_OR_CHANGED'
            if why:
                plan.append(item | {'state': 'REVIEW', 'reason': why})
                continue
            rid = carries[next(iter(mapping.values()))]['rowId']
            row = rows[rid]
            item.update(rowId=rid, partNumber=row['partNumber'])
            carried_from = {'runId': old_run, 'requestId': original['requestId'], 'commandId': old_key,
                'recordSha256': original['recordSha256'], 'reviewedSha256': original['reviewedSha256'],
                'originalCommandId': original.get('carriedFrom', {}).get('originalCommandId', old_key)}
            try:
                facts = _facts(current, row)
                new = _rebind(payload, mapping, rid, facts, digest(source_binding))
                record = {'version': RECORD_VERSION, 'projectId': project, 'runId': run, 'rowId': rid,
                          'sourceBinding': source_binding, 'payload': new, 'reviewedSha256': digest(new),
                          'attribution': attribution, 'carriedFrom': carried_from}
                key = digest(record)
                record['requestId'] = PREFIX + key
                record['recordSha256'] = digest(record)
                authority = AgentTextAuthority([record], resolve_claim=claim_resolver(current, root),
                                               resolve_terminology=terminology_resolver(root))
                for field in new['values']:
                    build_imported_text(current, row, {'field': field, 'rowId': rid,
                        'requestId': record['requestId']}, facts, authority)
            except (ValueError, KeyError, TypeError) as error:
                plan.append(item | {'state': 'REVIEW', 'reason': str(error)})
                continue
            if apply:
                request = {'format': TEXT_RECEIPT, 'recordSha256': record['recordSha256'],
                           'carriedFrom': carried_from}
                connection.execute('''INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt)
                    VALUES (%s,%s,%s,%s)''', (run, key, Jsonb(request), Jsonb({'record': record})))
            plan.append(item | {'state': 'CARRIED' if apply else 'ELIGIBLE',
                               'carriedFrom': carried_from, 'fields': list(new['values']),
                               **({'requestId': record['requestId']} if apply else {})})
    return plan
