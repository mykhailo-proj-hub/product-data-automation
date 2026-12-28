"""Publication scheduling metadata; every actual write uses the full publisher.

No receipt is a completion marker. Row receipts deduplicate a deterministic
closure; final repair reopens the complete current source and published head.
"""
from uuid import NAMESPACE_URL, uuid5
from .completion import classify_work_completion, _digest


TERMINAL_OUTCOMES = {'FOUND', 'INCOMPLETE', 'NOT_FOUND_WITHOUT_FALLBACK'}
DIAGNOSTIC_PREFIXES = ('UNKNOWN:', 'WAIT:', 'DEADLINE:', 'STOP:')


class PublicationClosurePending(Exception):
    code = 'PUBLICATION_CLOSURE_PENDING'


def _inert_robots_hint(record, checkpoint):
    """The existing unused bootstrap-hint closure, after all COMMENT failures.

    Such a hint cannot create work for any consumer. This is the same narrow
    case accepted by bridge readiness; arbitrary unconsumed captures still wait.
    """
    plan = checkpoint['plan']
    definitions = [w for w in plan['work'] if w['workId'] == record['workId']]
    physical = [w for w in checkpoint['work'] if w['workId'] == record['workId']]
    if len(definitions) != 1 or len(physical) != 1:
        return False
    definition = definitions[0]
    for work in (definition, physical[0]['body']):
        if (work.get('workId') != record['workId'] or work.get('stage') != 'ROBOTS' or work.get('materialClass') != 'ROBOTS'
                or work.get('genericAcquisition') or work.get('addressRef', {}).get('kind') != 'ROBOTS_BOOTSTRAP'):
            return False
    pending, captured = record['body'], record.get('capture')
    if (not isinstance(captured, dict) or pending.get('workId') != record['workId']
            or pending.get('captureId') != record['identity']
            or captured.get('responseId') != record['identity']
            or captured.get('workId') != record['workId']
            or pending.get('captureSha256') != _digest(captured)
            or record.get('sha256') != _digest(pending)):
        return False
    affected = {b['rowId'] for b in checkpoint['bindings'] if b['workId'] == record['workId']}
    if not affected or affected != set(definition['rowIds']):
        return False
    from .discovery import PRODUCT_STAGES
    for row_id in affected:
        outcome = plan.get('productDiscovery', {}).get(row_id, {})
        stages = outcome.get('stages')
        if (outcome.get('format') != 'M02_PRODUCT_DISCOVERY_V1' or outcome.get('outcome') != 'INCOMPLETE'
                or 'selected' not in outcome or outcome['selected'] is not None
                or not isinstance(stages, list) or not stages):
            return False
        if any(not isinstance(stage, dict) or stage.get('status') not in {'PENDING', 'COMPLETED', 'SKIPPED', 'FAILED'}
                or not isinstance(stage.get('candidates'), list)
                or any(not isinstance(candidate, dict) or candidate.get('decision') != 'REJECTED'
                       for candidate in stage['candidates']) for stage in stages):
            return False
        if tuple(stage.get('stage') for stage in stages) != PRODUCT_STAGES:
            return False
        comments = [stage for stage in stages if stage['stage'] == 'COMMENT']
        if len(comments) != 1 or comments[0]['status'] != 'FAILED':
            return False
    return True


def closed_rows(checkpoint):
    """Return row-local identities only after the full current closure settles.

    The classifier checks all latest definitions and additive bindings. Pending
    expansion is checked explicitly, regardless of bounded recovery pass count.
    Scheduling does not authorize evidence: publication still validates all rows,
    captures, current rights, blobs, restore and late fences in both stages.
    """
    request, plan = checkpoint['request'], checkpoint['plan']
    completion = classify_work_completion(request, plan, checkpoint['work'], checkpoint['bindings'])
    if not completion.valid:
        return {}
    outcomes = plan.get('productDiscovery', {})
    consumed = {r['identity'] for r in checkpoint['records']['consumptions']}
    pending = [r for r in checkpoint['records']['pendingExpansions']
               if r['identity'] not in consumed and not _inert_robots_hint(r, checkpoint)]
    blocked = set(checkpoint['pendingWorkIds']) | {r['workId'] for r in pending}
    for dispatch in checkpoint['dispatches']:
        if not dispatch['known']:
            blocked.add(dispatch['workId'])
    work_map = {w['workId']: w for w in checkpoint['work']}
    definitions = {w['workId']: w for w in plan['work']}
    result = {}
    for row_id in sorted(completion.settled_row_ids):
        outcome = outcomes.get(row_id, {})
        if outcome.get('outcome') not in TERMINAL_OUTCOMES:
            continue
        bindings = [b for b in checkpoint['bindings'] if b['rowId'] == row_id]
        ids = {b['workId'] for b in bindings}
        if ids & blocked or any(work_map[wid]['state'] in {'STOPPED_LIMIT', 'STOPPED_OPERATOR'} for wid in ids):
            continue
        projected = []
        for work_id in sorted(ids):
            item = work_map[work_id]
            # A new consumer of shared work does not alter this row's closure.
            # Original definition hashes remain retained; validate full consumer
            # membership before this projection, never in the publisher itself.
            body = {**item['body'], 'rowIds': [row_id],
                    'workDefinitionSha256': _digest(definitions[work_id])}
            projected.append({k: v for k, v in item.items() if k not in {'revision', 'planRevision', 'body'}} | {'body': body})
        token = {'requestFingerprint': request['fingerprint'], 'rowId': row_id,
                 'row': next(row for row in request['rows'] if row['rowId'] == row_id),
                 'productDiscovery': outcome, 'work': projected, 'bindings': bindings,
                 'dispatches': [d for d in checkpoint['dispatches'] if d['workId'] in ids],
                 'records': {name: [r for r in records if r['workId'] in ids
                                              and (name != 'documentRows' or r.get('rowId') == row_id)]
                             for name, records in checkpoint['records'].items()}}
        result[row_id] = _digest(token)
    return result


def _checked(body, expected, code):
    from . import contracts as c
    if c.digest(body) != expected:
        c.fail(code, 'Publication cadence source failed integrity.', 503)
    return body


def document_expansion_pending(contexts, page_plans, work):
    """Prove post-checkpoint expansion from existing typed immutable records.

    finish_document commits SUCCEEDED before its coordinator appends follow-up
    work. A terminal page alone is therefore never proof that expansion ended.
    Each required route/dependency must have the exact retained plan/unavailable
    decision. An empty bounded selection is still a retained decision.
    """
    from .document_runtime_contract import inventory_allows_page_work
    from .document_execution_model import native_structure_evidence
    from .document_plan import route_for_page
    plans = {plan['pagePlanId']: plan['body'] for plan in page_plans}
    definitions = {item['workId']: item['body'] for item in work}
    pending = set()
    for context in contexts:
        checkpoint = context['checkpoint']
        intent = context['dispatch']
        result = context['completion']['result']
        checkpoint_ref = {'id': checkpoint['checkpointId'], 'sha256': _digest(checkpoint)}
        available = [plan for plan in plans.values() if plan['inputId'] == context['inputId']
                     and plan['inventoryCheckpointId'] == (checkpoint['checkpointId']
                         if intent['operation'] == 'DOCUMENT_INVENTORY' else context['inventoryCheckpointId'])]
        def unavailable(route, reason):
            identity = {'inputId': context['inputId'], 'checkpointRef': checkpoint_ref,
                        'route': route, 'reason': reason}
            body = definitions.get(_digest(identity), {})
            return (body.get('stage') == 'UNAVAILABLE' and body.get('inputId') == context['inputId']
                    and body.get('route') == route and body.get('reason') == reason
                    and intent['workId'] in body.get('parents', [])
                    and {'kind': 'DOCUMENT_CHECKPOINT', **checkpoint_ref} in body.get('dependencyRefs', []))
        complete = True
        if intent['operation'] == 'DOCUMENT_INVENTORY':
            # append_page_plan intentionally returns without a plan for an
            # unreadable inventory. Its retained typed inventory proves no work.
            complete = not inventory_allows_page_work(result['inventory']) or bool(available)
        elif intent['operation'] == 'DOCUMENT_PAGE':
            original = plans.get(context['pagePlanId'])
            if (original is None or not isinstance(original.get('pagePurposes'), list)
                    or not isinstance(original.get('purposePolicy'), dict)):
                complete = False
            elif intent['job']['route'] == 'NATIVE':
                for page in result['pages']:
                    route = route_for_page(page['representation'], page['textLayer'],
                        structural_gaps=[gap['code'] for gap in page['gaps']])
                    purpose = next((item for item in original['pagePurposes']
                                    if item['physicalPage'] == page['physicalPage']), None)
                    if purpose is None:
                        complete = False
                        continue
                    evidence = native_structure_evidence(checkpoint_ref, page, purpose, original['purposePolicy'])
                    if route['route'] in ('OCR', 'RASTER_ONLY_OCR'):
                        complete &= unavailable(route['route'], 'DOCUMENT_OCR_EXECUTOR_UNAVAILABLE')
                    elif evidence is None:
                        complete &= unavailable('LAYOUT', 'DOCUMENT_STRUCTURE_UNASSESSED')
                    else:
                        matching = [plan for plan in available if plan['selectionInputs']['route'] == 'LAYOUT'
                            and any(_digest(item) == _digest(evidence) for item in plan.get('routeEvidenceRefs', []))]
                        complete &= any(any(item['physicalPage'] == page['physicalPage']
                            for item in plan['selection']['selected']) or (not plan['selection']['selected']
                                and unavailable('LAYOUT', 'DOCUMENT_STRUCTURE_RESOURCE_LIMIT')) for plan in matching)
            elif intent['job']['route'] == 'LAYOUT' and any(page['gaps'] for page in result['pages']):
                complete &= unavailable('LAYOUT', 'DOCUMENT_COMPLEX_LAYOUT_UNAVAILABLE')
            dependencies = []
            for page in result['pages']:
                for oi, observation in enumerate(page['observations']):
                    for di, dependency in enumerate(observation['dependencies']):
                        if dependency['state'] in ('UNREAD', 'UNRESOLVED') and dependency['physicalPage'] != page['physicalPage']:
                            dependencies.append({'physicalPage': dependency['physicalPage'], 'requiredByPage': page['physicalPage'],
                                'kind': dependency['kind'], 'evidenceRef': 'checkpoint:'+checkpoint_ref['id']+':'+str(page['physicalPage'])+':'+str(oi)+':'+str(di)})
            if dependencies:
                complete &= any(plan['selectionInputs']['route'] == 'NATIVE'
                    and _digest(plan['selectionInputs']['dependencies']) == _digest(dependencies) for plan in available)
        else:
            complete = False
        if not complete:
            pending.add(intent['workId'])
    return pending


def _document_expansion_checkpoint(store, connection, project_id, request, work):
    params = (project_id, request['requestId'], request['requestVersion'])
    contexts = [store._document_checkpoint_context(connection, project_id, cid) for (cid,) in connection.execute(
        """SELECT c.checkpoint_id FROM m02_document_checkpoints c JOIN m02_document_dispatches d USING(project_id,dispatch_id)
        JOIN m02_document_dispatch_results r USING(project_id,dispatch_id)
        WHERE d.project_id=%s AND d.request_id=%s AND d.request_version=%s AND r.admitted ORDER BY c.checkpoint_id""", params)]
    plans = []
    for identity, body, sha in connection.execute("""SELECT p.page_plan_id,p.body,p.body_sha256
        FROM m02_document_page_plans p JOIN m02_document_inputs i USING(project_id,input_id)
        WHERE i.project_id=%s AND i.request_id=%s AND i.request_version=%s ORDER BY p.page_plan_id""", params):
        _checked(body, sha, 'CORRUPT_DOCUMENT_PAGE_PLAN')
        plans.append({'pagePlanId': identity, 'body': body})
    return document_expansion_pending(contexts, plans, work)


def read_checkpoint(store, connection, project_id, request):
    """Called under the normal collection lock; no network/blob IO or new state."""
    params = (project_id, request['requestId'], request['requestVersion'])
    plan = store.latest_plan(connection, project_id, request)
    work = []
    for wid, body, state, reason, revision, generation, attempts, plan_revision in connection.execute(
            """SELECT work_id,body,state,reason,revision,assignment_generation,attempt_count,plan_revision
            FROM m02_work_items WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY work_id""", params):
        work.append({'workId': wid, 'rowId': body['rowId'], 'body': body, 'state': state, 'reason': reason,
                     'revision': revision, 'assignmentGeneration': generation,
                     'attemptCount': attempts, 'planRevision': plan_revision})
    bindings = [{'workId': wid, 'rowId': rid} for wid, rid in connection.execute(
        """SELECT work_id,row_id FROM m02_http_work_bindings
        WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY work_id,row_id""", params)]
    dispatches = []
    for kind, table, result_table in (('HTTP', 'm02_http_dispatches', 'm02_http_dispatch_results'),
                                    ('DOCUMENT', 'm02_document_dispatches', 'm02_document_dispatch_results')):
        if kind == 'DOCUMENT' and request.get('executionMode') != 'HTTP_DOCUMENT_V2':
            continue
        for wid, did, body, sha, result, result_sha in connection.execute(
                'SELECT d.work_id,d.dispatch_id,d.body,d.body_sha256,r.body,r.body_sha256 FROM '+table+' d LEFT JOIN '+result_table+
                ' r USING(project_id,dispatch_id) WHERE d.project_id=%s AND d.request_id=%s AND d.request_version=%s ORDER BY d.dispatch_id', params):
            _checked(body, sha, 'CORRUPT_DISPATCH')
            if result is not None:
                _checked(result, result_sha, 'CORRUPT_RESULT')
            known = (bool(result and result.get('settlement', {}).get('outcomeKnown') is True)
                     if kind == 'HTTP' else bool(result and result.get('completionSha256')))
            dispatches.append({'workId': wid, 'dispatchId': str(did), 'kind': kind,
                               'dispatchSha256': sha, 'resultSha256': result_sha, 'known': known})
    records = {}
    for name, table, identity in (('pendingExpansions', 'm02_discovery_pending', 'capture_id'),
            ('consumptions', 'm02_discovery_consumptions', 'capture_id'),
            ('acquisitionEvents', 'm02_acquisition_events', 'sequence'),
            ('validations', 'm02_representation_validations', 'validation_id'),
            ('materialUses', 'm02_material_uses', 'use_id')):
        if name == 'consumptions':
            query = """SELECT c.capture_id,p.work_id,c.body,c.body_sha256 FROM m02_discovery_consumptions c
                JOIN m02_discovery_pending p USING(project_id,request_id,request_version,capture_id)
                WHERE c.project_id=%s AND c.request_id=%s AND c.request_version=%s ORDER BY p.work_id,c.capture_id"""
        else:
            query = 'SELECT '+identity+',work_id,body,body_sha256 FROM '+table+' WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY work_id,'+identity
        records[name] = []
        for key, wid, body, sha in connection.execute(query, params):
            _checked(body, sha, 'CORRUPT_PACKAGE_DISCOVERY')
            record = {'identity': str(key), 'workId': wid, 'sha256': sha}
            if name == 'pendingExpansions':
                record['body'] = body
                captured = connection.execute('SELECT body,body_sha256 FROM m02_http_captures WHERE project_id=%s AND capture_id=%s',
                                              (project_id, key)).fetchone()
                if captured:
                    record['capture'] = _checked(*captured, 'CORRUPT_CAPTURE')
            records[name].append(record)
    pending = {wid for (wid,) in connection.execute("""SELECT d.work_id FROM m02_revalidation_pending p
        JOIN m02_http_dispatches d USING(project_id,dispatch_id)
        WHERE p.project_id=%s AND p.request_id=%s AND p.request_version=%s AND NOT p.completed""", params)}
    if request.get('executionMode') == 'HTTP_DOCUMENT_V2':
        # Same durable candidate set as inspect_document_inputs, without its
        # bounded cursor or current-rights filtering: either can hide pending IO.
        pending.update(wid for (wid,) in connection.execute("""SELECT s.work_id FROM (
            SELECT c.work_id,c.capture_id,NULL::text use_id FROM m02_http_captures c
            JOIN m02_http_dispatch_results r USING(project_id,dispatch_id)
            WHERE c.project_id=%s AND c.request_id=%s AND c.request_version=%s AND r.admitted
              AND c.body->>'status'='200' AND c.body->>'detectedType'='application/pdf' AND c.body->'bodyComplete'='true'::jsonb
            UNION ALL SELECT u.work_id,(u.body->'decision'->'priorCaptureRef'->>'captureId')::uuid,u.use_id
            FROM m02_material_uses u JOIN m02_http_captures prior ON prior.project_id=u.project_id
              AND prior.capture_id=(u.body->'decision'->'priorCaptureRef'->>'captureId')::uuid
            WHERE u.project_id=%s AND u.request_id=%s AND u.request_version=%s
              AND u.body->'decision'->>'disposition'='USE_VALIDATED_PRIOR'
              AND prior.body->>'status'='200' AND prior.body->>'detectedType'='application/pdf'
              AND prior.body->'bodyComplete'='true'::jsonb) s
            WHERE NOT EXISTS(SELECT 1 FROM m02_document_inputs i WHERE i.project_id=%s AND i.request_id=%s
              AND i.request_version=%s AND i.source_work_id=s.work_id AND i.capture_id=s.capture_id
              AND i.material_use_id IS NOT DISTINCT FROM s.use_id)""", (*params, *params, *params)))
        pending.update(_document_expansion_checkpoint(store, connection, project_id, request, work))
        for name, table, identity in (('documentInputs', 'm02_document_inputs', 'input_id'),
                ('documentRows', 'm02_document_checkpoint_rows', 'attachment_id')):
            records[name] = []
            column = 'source_work_id' if name == 'documentInputs' else 'work_id'
            for key, wid, body, sha in connection.execute('SELECT '+identity+','+column+',body,body_sha256 FROM '+table+
                    ' WHERE project_id=%s AND request_id=%s AND request_version=%s ORDER BY '+identity, params):
                _checked(body, sha, 'CORRUPT_DOCUMENT_PACKAGE')
                records[name].append({'identity': str(key), 'workId': wid, 'sha256': sha,
                                      **({'rowId': body['rowId']} if name == 'documentRows' else {})})
    checkpoint = {'request': request, 'plan': plan, 'work': work, 'bindings': bindings,
                  'records': records, 'dispatches': dispatches, 'pendingWorkIds': sorted(pending)}
    checkpoint['transition'] = _digest(checkpoint)
    return checkpoint


PARTIAL_PUBLICATIONS = 5  # Every package holds all rows: a large project gets four before FINAL, not one per row.


def command_id(project_id, request, transition):
    identity = ':'.join((project_id, request['requestId'], str(request['requestVersion']),
                         str(request.get('fingerprint', request.get('requestFingerprint'))), transition))
    return str(uuid5(NAMESPACE_URL, 'M02_AUTO_PACKAGE:'+identity))


def _annotate(result, kind, *, rows=(), attempted=False):
    receipt = result.get('receipt', {})
    return {**result, 'cadence': {'kind': kind, 'complete': kind != 'DIAGNOSTIC_INCOMPLETE',
        'rowIds': list(rows), 'attempted': attempted, 'receiptReplay': result.get('replayed', False),
        'committedRevision': bool(attempted and receipt.get('changed') and not result.get('replayed')),
        'unchangedContent': bool(attempted and receipt and not receipt.get('changed') and not result.get('replayed'))}}


def snapshot_closed_rows(store, connection, project_id, snapshot):
    """Additional deny-only eligibility on a fully verified current source.

    Caller must already own the normal collection locks and supply the exact
    full source read on this connection (request/plans/work/bindings). No new
    connection, byte IO, authority cache or publication is performed here.
    Return {rowId: closureToken}; missing rows are NOT terminal. This never
    substitutes for the publisher/loader's full current-authority verification.
    """
    checkpoint = read_checkpoint(store, connection, project_id, snapshot['request'])
    checkpoint.update(plan=snapshot['plans'][-1], work=snapshot['work'], bindings=snapshot['bindings'])
    return closed_rows(checkpoint)


def closure_guard(store, project_id, expected_rows, *, final=False):
    """Bind scheduling to the exact staged source under its existing SQL lock."""
    def check(connection, snapshot):
        current = snapshot_closed_rows(store, connection, project_id, snapshot)
        if (any(current.get(row_id) != token for row_id, token in expected_rows.items())
                or final and set(current) != {row['rowId'] for row in snapshot['request']['rows']}):
            raise PublicationClosurePending('Chosen publication closure changed or has pending expansion.')
    return check


def publish_boundary(store, publisher, project_id, request, transition):
    """One common gate for results, replay, revalidation, idle and supervisor."""
    if transition.startswith(DIAGNOSTIC_PREFIXES):
        command = command_id(project_id, request, transition)
        return _annotate(publisher.publish(project_id, request['requestId'], request['requestVersion'], command),
                         'DIAGNOSTIC_INCOMPLETE', attempted=True)
    checkpoint = store.publication_checkpoint(project_id)
    if not checkpoint or (checkpoint['request']['requestId'], checkpoint['request']['requestVersion']) != (request['requestId'], request['requestVersion']):
        return {'state': 'DEFERRED', 'reasonCode': 'PUBLICATION_REQUEST_NOT_CURRENT'}
    request = checkpoint['request']  # replay intents need not contain the request fingerprint
    rows = closed_rows(checkpoint)
    if rows and len(rows) == len(request['rows']):
        # A final receipt can be historical. Reopen the complete source/head
        # before deciding there is no missing publication, including after CLOSED.
        guard = closure_guard(store, project_id, rows, final=True)
        with store.connect() as connection:
            locked = store._lock(connection, project_id)
            snapshot = publisher._snapshot(connection, project_id, request['requestId'], request['requestVersion'], locked,
                                           purpose='PRODUCER_READ')
            guard(connection, snapshot)
            head = publisher._head(connection, project_id, request['requestId'], request['requestVersion'])
            if head and head[2]['content'].get('sourceBindingSha256') == snapshot['semanticHash']:
                return {'state': 'CURRENT', 'cadence': {'kind': 'FINAL', 'complete': True, 'attempted': False,
                                                       'rowIds': sorted(rows)}}
            # Bind the observed head too: an old matching source receipt cannot
            # suppress repair of a missing/different current package head.
            final = 'FINAL:'+snapshot['sourceHash']+':'+(head[3] if head else 'NONE')
        return _annotate(publisher.publish(project_id, request['requestId'], request['requestVersion'],
                                          command_id(project_id, request, final), scheduling_guard=guard), 'FINAL', rows=sorted(rows), attempted=True)
    step = len(rows)*PARTIAL_PUBLICATIONS//len(request['rows'])
    if step:
        command = command_id(project_id, request, 'ROWS:'+str(step))
        body = {'format': 'M02_PUBLISH_COMMAND_V1', 'projectId': project_id, 'requestId': request['requestId'],
                'requestVersion': request['requestVersion'], 'commandId': command}
        with store.connect() as connection:
            store._lock(connection, project_id)
            prior = publisher._receipt(connection, project_id, command, _digest(body))
        if not prior:  # Existing checksum-verified receipt, never a mutable marker.
            return _annotate(publisher.publish(project_id, request['requestId'], request['requestVersion'], command,
                                              scheduling_guard=closure_guard(store, project_id, rows)),
                             'ROW_BOUNDARY', rows=sorted(rows), attempted=True)
    return {'state': 'DEFERRED', 'reasonCode': 'PUBLICATION_ROW_BOUNDARY_PENDING'}
