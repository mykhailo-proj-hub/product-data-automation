"""Atomic selected-target review and independent durable queue operations."""
import psycopg
from psycopg.types.json import Jsonb

from product_mvp.operator.corrections import project
from product_mvp.operator.review import decorate, require_retained_approval, validate_request
from product_mvp.operator.source_applicability import validate_applicability
from product_mvp.operator.store import OperatorConflictError, OperatorStoreError, _safe_id, _review_run_id
from product_mvp.operator.revision_store import RevisionWriter
from product_mvp.operator.actor import journal_request, require_owner_approval, same_request


def lock(connection, run_id):
    repeatable = connection.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
    if repeatable:
        connection.execute('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE')
    connection.execute("SET LOCAL lock_timeout = '5s'")
    connection.execute("SET LOCAL statement_timeout = '30s'")
    connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 11))', (run_id,))
    return repeatable


def seal(connection, run_id, envelope, *, revision_writer=None, project_id=None):
    writer = revision_writer or RevisionWriter(connection, run_id)
    return writer.seal(envelope, project_id=project_id)


def insert(connection, run_id, envelope, request, *, revision_writer=None, project_id=None, review_events=()):
    validate_request(envelope, request, review_events=review_events)
    seal(connection, run_id, envelope, revision_writer=revision_writer, project_id=project_id)
    payload = journal_request(request)
    if 'actor_kind' in payload:
        return int(connection.execute('''INSERT INTO operator_review_events
            (run_id,revision_sha256,target_key,action,reviewer,reason,idempotency_key,request_payload,actor_kind,actor_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id''', (run_id, envelope['revisionSha256'],
            request['target_key'], request['action'], request['reviewer'], request['reason'],
            request['idempotency_key'], Jsonb(payload), request['actor_kind'], request['actor_id'])).fetchone()[0])
    return int(connection.execute('''INSERT INTO operator_review_events
        (run_id,revision_sha256,target_key,action,reviewer,reason,idempotency_key,request_payload)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id''', (run_id, envelope['revisionSha256'],
        request['target_key'], request['action'], request['reviewer'], request['reason'],
        request['idempotency_key'], Jsonb(payload))).fetchone()[0])


def latest_id(events, key):
    return next((e['decisionId'] for e in reversed(events) if e['targetKey'] == key), None)


def check_latest(events, key, expected):
    if latest_id(events, key) != expected:
        raise OperatorConflictError('Another decision changed a selected target; reload before reviewing')


def group(store, run_id, request, *, explicit_actor=None):
    _review_run_id(run_id, 'run_id')
    _safe_id(request['idempotency_key'], 'idempotency_key')
    if not request['reviewer'].strip() or not request['reason'].strip():
        raise OperatorStoreError('Reviewer and reason are required')
    with store.connect() as connection:
        return group_locked(store, connection, run_id, request, repeatable=lock(connection, run_id),
                            explicit_actor=explicit_actor)


def group_locked(store, connection, run_id, request, *, repeatable, explicit_actor=None):
    # The caller owns the transaction and has acquired the run review lock.
    replay = connection.execute('SELECT request_payload,receipt FROM operator_review_groups WHERE run_id=%s AND idempotency_key=%s',
                                (run_id, request['idempotency_key'])).fetchone()
    if replay:
        if not same_request(replay[0], request):
            raise OperatorConflictError('Group idempotency key already used for different content')
        return {**replay[1], 'actorKind': request['actor_kind'], 'actorId': request['actor_id'],
                'idempotentReplay': True}
    revision_writer = RevisionWriter(connection, run_id)
    base_guard = store._final_base_guard(connection, run_id) if repeatable else None
    envelope = store._envelope(connection, run_id,
        **({'_base_guard':base_guard} if base_guard is not None else {}))
    store._require_current_member(connection,run_id,envelope,head=True, _base_guard=base_guard)
    if request['expected_revision'] != envelope['revisionSha256']:
        raise OperatorConflictError('Run evidence changed; reload before reviewing the group')
    events = store._events(connection, run_id)
    targets, candidates = project(envelope, events)
    row_id = request['row_id']
    if row_id not in {r['rowId'] for r in envelope['report']['rows']}:
        raise OperatorStoreError('Review group row does not belong to the run')
    items = request['items']
    if len({i['target_key'] for i in items}) != len(items):
        raise OperatorStoreError('Review group contains duplicate targets')
    source_key, source_request = None, None
    agent_group = request['actor_kind'] == 'AI_AGENT' and request.get('agent_approval_project') is not None
    agent_source = request.get('agent_source_decision') if agent_group else None
    if request['mode'] == 'SOURCE_FACTS':
        matching = [(k, t) for k, t in targets.items() if t['kind'] == 'SOURCE_APPLICABILITY'
                    and t['rowId'] == row_id and t['sourceSha256'] == request.get('source_sha256')]
        if len(matching) != 1:
            raise OperatorStoreError('Review group requires one retained official source for this row')
        source_key, source = matching[0]
        applicability = request.get('applicability')
        if agent_group:
            check_latest(events, source_key, request['agent_expected_source_id'])
            if agent_source and agent_source['targetKey'] != source_key:
                raise OperatorStoreError('Agent verdict does not match the selected source')
        if applicability:
            if applicability['target_key'] != source_key:
                raise OperatorStoreError('Applicability target does not match the selected source')
            check_latest(events, source_key, applicability.get('expected_decision_id'))
            verification = validate_applicability(envelope, source, applicability, store.reports.root.parent)
            source_request = {'action': 'APPROVE', 'target_key': source_key,
                'expected_revision': source['revisionSha256'], 'expected_decision_id': applicability.get('expected_decision_id'),
                'reviewer': request['reviewer'], 'reason': request['reason'],
                'actor_kind': request['actor_kind'], 'actor_id': request['actor_id'],
                'idempotency_key': 'g-' + request['idempotency_key'][:64] + '-source',
                'source_applicability': applicability, 'source_verification': verification}
            if agent_source:
                source_request.update(agent_approval_project=request['agent_approval_project'],
                                      agent_reason_code=agent_source['reasonCode'], reason=agent_source['reasonUk'])
            validate_request(candidates[source_key], source_request)
        elif agent_source and agent_source['verdict'] == 'REJECT':
            if any(item.get('action') != 'REJECT' for item in items):
                raise OperatorStoreError('A rejected source cannot authorize fact approval')
            source_request = {'action': 'REJECT', 'target_key': source_key,
                'expected_revision': source['revisionSha256'],
                'expected_decision_id': request['agent_expected_source_id'],
                'reviewer': request['reviewer'], 'reason': agent_source['reasonUk'],
                'agent_reason_code': agent_source['reasonCode'], 'agent_approval_project': request['agent_approval_project'],
                'actor_kind': request['actor_kind'], 'actor_id': request['actor_id'],
                'idempotency_key': 'g-' + request['idempotency_key'][:64] + '-source'}
            validate_request(candidates[source_key], source_request)
        elif not agent_group or any(item.get('action') == 'APPROVE' for item in items):
            current = next((e for e in reversed(events) if e['targetKey'] == source_key), None)
            if not current or current['action'] != 'APPROVE' or current['revisionSha256'] != source['revisionSha256'] or not source['canApprove']:
                raise OperatorStoreError('Selected source needs explicit applicability review')
        if not items and not source_request:
            raise OperatorStoreError('Review group must explicitly select facts or applicability')
    elif request['mode'] != 'FINAL_FIELDS' or envelope['report'].get('reportKind') != 'FINAL_REVIEW' or not items:
        raise OperatorStoreError('Final-field group requires selected current final fields')
    if request['mode'] == 'FINAL_FIELDS' and (request.get('applicability') or request.get('source_sha256')):
        raise OperatorStoreError('Final-field review cannot approve source applicability')
    # Every item is checked before the first insert. A later SQL failure also
    # rolls the entire transaction back, including the source event/receipt.
    for item in items:
        target = targets.get(item['target_key'])
        if not target or target.get('rowId') != row_id:
            raise OperatorStoreError('Selected target belongs to another run or row')
        if item['expected_revision'] != target.get('revisionSha256', envelope['revisionSha256']):
            raise OperatorConflictError('Selected target revision changed')
        check_latest(events, item['target_key'], item.get('expected_decision_id'))
        if request['mode'] == 'SOURCE_FACTS':
            action = item.get('action', 'APPROVE') if agent_group else 'APPROVE'
            if (action not in {'APPROVE', 'REJECT'} or target['kind'] != 'SOURCE_FACT'
                    or target['sourceTargetKey'] != source_key
                    or action == 'APPROVE' and not target['canApproveInGroup']):
                raise OperatorStoreError('Only eligible explicitly selected facts from this source may be decided')
            if action == 'APPROVE':
                require_retained_approval(target, store.reports.root.parent)
        elif (target['kind'] != 'FINAL_FIELD' or not target['canApprove']
              or next(r for r in envelope['report']['rows'] if r['rowId'] == row_id)['fields'][target['position']].get('automaticAccepted')):
            raise OperatorStoreError('Only eligible selected final fields require group approval')
        if request['mode'] == 'FINAL_FIELDS':
            require_owner_approval(target, 'APPROVE', request['reviewer'], explicit_actor)
            if target.get('nameOnlyDescription') and request['actor_kind'] == 'HUMAN':
                validate_request(envelope, {**item, 'action': 'APPROVE', 'actor_kind': 'HUMAN'},
                                 review_events=events)
            require_retained_approval(target, store.reports.root.parent, envelope=envelope,
                                      connection=connection)
        if item.get('pdf_mapping') is not None:
            raise OperatorStoreError('This review group does not map canonical PDF cells')
    def write_selected(targets, candidates, review_events):
        ids = []
        if source_request:
            ids.append(insert(connection, run_id, candidates[source_key], source_request,
                              revision_writer=revision_writer, project_id=envelope['report']['projectId']))
            events = store._events(connection, run_id)
            targets, candidates = project(envelope, events)
        for index, item in enumerate(items):
            target = targets[item['target_key']]
            decision_envelope = candidates.get(item['target_key'], envelope)
            decision = {'action': 'APPROVE', 'target_key': item['target_key'],
                'expected_revision': decision_envelope['revisionSha256'],
                'expected_decision_id': item.get('expected_decision_id'),
                'reviewer': request['reviewer'], 'reason': request['reason'],
                'actor_kind': request['actor_kind'], 'actor_id': request['actor_id'],
                'idempotency_key': 'g-' + request['idempotency_key'][:64] + '-' + str(index)}
            if agent_group and request['mode'] == 'SOURCE_FACTS':
                decision.update(action=item['action'], reason=item['reason'],
                                agent_reason_code=item['agent_reason_code'],
                                agent_approval_project=request['agent_approval_project'])
            ids.append(insert(connection, run_id, decision_envelope, decision,
                              revision_writer=revision_writer, project_id=envelope['report']['projectId'],
                              review_events=review_events))
        return ids

    ids = write_selected(targets, candidates, events)
    receipt = {'runId': run_id, 'rowId': row_id, 'mode': request['mode'],
        'baseRevisionSha256': envelope['revisionSha256'], 'decisionIds': ids,
        'targetKeys': ([source_key] if source_request else []) + [i['target_key'] for i in items],
        'idempotencyKey': request['idempotency_key'], 'idempotentReplay': False}
    attribution = {'actorKind': request['actor_kind'], 'actorId': request['actor_id']}
    payload = journal_request(request)
    if 'actor_kind' in payload:
        receipt.update(attribution)
    connection.execute('''INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt)
        VALUES (%s,%s,%s,%s)''', (run_id, request['idempotency_key'], Jsonb(payload), Jsonb(receipt)))
    return {**receipt, **attribution}


def queue_events(connection, run_id):
    return [{'queueEventId': int(r[0]), 'targetKey': r[1], 'revisionSha256': r[2], 'action': r[3],
             'reviewer': r[4], 'reason': r[5], 'createdAt': r[6].isoformat()} for r in connection.execute(
        '''SELECT id,target_key,revision_sha256,action,reviewer,reason,created_at FROM operator_review_queue_events
           WHERE run_id=%s ORDER BY id''', (run_id,)).fetchall()]


def queue(store, run_id, request):
    _review_run_id(run_id, 'run_id')
    _safe_id(request['idempotency_key'], 'idempotency_key')
    if request.get('action') not in {'DEFER', 'RESUME', 'EXCLUDE', 'RESTORE'} or not request['reviewer'].strip() or not request['reason'].strip():
        raise OperatorStoreError('Queue action, reviewer and reason are required')
    with store.connect() as connection:
        repeatable = lock(connection, run_id)
        replay = connection.execute('SELECT id,request_payload FROM operator_review_queue_events WHERE run_id=%s AND idempotency_key=%s',
                                    (run_id, request['idempotency_key'])).fetchone()
        if replay:
            if replay[1] != request:
                raise OperatorConflictError('Queue idempotency key already used for different content')
            return {'queueEventId': int(replay[0]), 'idempotentReplay': True}
        revision_writer = RevisionWriter(connection, run_id)
        base_guard = store._final_base_guard(connection, run_id) if repeatable else None
        envelope = store._envelope(connection, run_id,
            **({'_base_guard':base_guard} if base_guard is not None else {}))
        store._require_current_member(connection,run_id,envelope,head=True, _base_guard=base_guard)
        events = store._events(connection, run_id)
        targets, candidates = project(envelope, events)
        target = targets.get(request['target_key'])
        if not target:
            raise OperatorStoreError('Queue target does not belong to current run')
        revision = target.get('revisionSha256', envelope['revisionSha256'])
        if revision != request['expected_revision']:
            raise OperatorConflictError('Queue question changed; reload before deferring')
        history = queue_events(connection, run_id)
        previous = next((e['queueEventId'] for e in reversed(history) if e['targetKey'] == request['target_key']), None)
        if previous != request.get('expected_queue_event_id'):
            raise OperatorConflictError('Queue question was changed by another action')
        from product_mvp.operator.review_queue import project as project_queue
        report = decorate(envelope, events)
        projected = project_queue(report, history)
        from product_mvp.operator.photo_selection import image_target, excluded
        if request['action'] in {'EXCLUDE', 'RESTORE'}:
            if not image_target(report, target):
                raise OperatorStoreError('Photo selection requires a source image asset')
            explicit = request['target_key'] in report['photoSelection']['explicitExcludedTargetKeys']
            if request['action'] == 'RESTORE' and not explicit:
                raise OperatorStoreError('Only an explicitly excluded photo can be restored')
            if request['action'] == 'EXCLUDE' and explicit:
                raise OperatorStoreError('Photo is already explicitly excluded')
        elif excluded(report, request['target_key']) or request['target_key'] not in {q['targetKey'] for q in projected['questions']}:
            raise OperatorStoreError('Resolved, excluded or automatic fields do not require queue actions')
        seal(connection, run_id, candidates.get(request['target_key'], envelope),
             revision_writer=revision_writer, project_id=envelope['report']['projectId'])
        event_id = int(connection.execute('''INSERT INTO operator_review_queue_events
            (run_id,revision_sha256,target_key,action,reviewer,reason,idempotency_key,request_payload)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id''', (run_id, revision, request['target_key'],
            request['action'], request['reviewer'], request['reason'], request['idempotency_key'], Jsonb(request))).fetchone()[0])
        return {'queueEventId': event_id, 'idempotentReplay': False}
