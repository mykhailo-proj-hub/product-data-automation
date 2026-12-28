"""ADR 0051 / task 1038. Transactional, local successor review publication."""
from contextlib import nullcontext
import re

from .carry_forward import _LEVEL, candidate_carries
from .source_binding import digest
from .store import OperatorConflictError, OperatorStoreError, _safe_id

RECEIPT = 'REVIEW_CARRY_FORWARD_V1'


def _runtime(connection, project, run):
    from product_mvp.inputs.context import ProjectContextDocument

    match = re.fullmatch(re.escape(project) + r'-runtime-([1-9][0-9]*)', run)
    if not match:
        raise OperatorStoreError('CARRY_PROJECT_RUN_MISMATCH')
    row = connection.execute('''SELECT r.scope->'frozenBridge', c.schema_version, c.context_version,
          c.context_payload,c.context_sha256,c.approved_by,c.approved_at
        FROM adapter_runs r JOIN project_context_versions c ON c.id=r.project_context_version_id
        WHERE r.project_id=%s AND c.project_id=r.project_id AND r.id=%s
        AND r.scope->>'orchestrator'='m02-bridge-v1'
        AND r.status IN ('SUCCEEDED', 'WAITING_FOR_APPROVAL') ''', (project, int(match[1]))).fetchone()
    if not row or not row[0] or not row[0].get('packageRef'):
        raise OperatorStoreError('CARRY_BRIDGE_RUN_REQUIRED')
    scope, schema, version, payload, sha, approver, approved = row
    context = ProjectContextDocument.model_validate({'schemaVersion': schema, 'version': version,
        'payload': payload, 'approval': {'status': 'APPROVED', 'contextSha256': sha,
                                        'approvedBy': approver, 'approvedAt': approved}})
    return scope, context


def verify_transition(connection, project, predecessor, successor):
    from product_mvp.collection.store import PostgresCollectionStore

    old_scope, old_context = _runtime(connection, project, predecessor)
    new_scope, new_context = _runtime(connection, project, successor)
    before = _package_request(connection, project, old_scope)
    after = _package_request(connection, project, new_scope)
    old_request = PostgresCollectionStore._request(connection, project, before['requestId'], before['requestVersion'])
    current = PostgresCollectionStore._request(connection, project, after['requestId'], after['requestVersion'])
    manufacturers = (old_context.payload.identity.manufacturer, new_context.payload.identity.manufacturer)
    if (current['predecessorRef'] != {k: before[k] for k in ('requestId', 'requestVersion')}
            or old_request['fingerprint'] != before['fingerprint']
            or current['fingerprint'] != after['fingerprint']
            or old_scope['inputBindingsRef']['sha256'] != digest(old_request['inputBindings'])
            or new_scope['inputBindingsRef']['sha256'] != digest(current['inputBindings'])
            or manufacturers[0] != manufacturers[1] or not manufacturers[0]):
        raise OperatorStoreError('CARRY_IMMEDIATE_PREDECESSOR_REQUIRED')
    return old_context, manufacturers


def _package_request(connection, project, scope):
    ref = scope['packageRef']
    stored = connection.execute('''SELECT body FROM m02_package_revisions
        WHERE project_id=%s AND package_id=%s AND revision=%s AND fingerprint=%s''',
        (project, ref['packageId'], ref['revision'], ref['fingerprint'])).fetchone()
    if not stored:
        raise OperatorStoreError('CARRY_PREDECESSOR_PACKAGE_REQUIRED')
    package, = stored
    content = package['content']
    if (digest({k: v for k, v in package.items() if k != 'fingerprint'}) != ref['fingerprint']
            or package['fingerprint'] != ref['fingerprint']
            or digest(content) != package['contentSha256']
            or content['preparedTaskRef'] != scope['preparedTaskRef']
            or content['inputBindingsRef']['sha256'] != scope['inputBindingsRef']['sha256']
            or content['planRef']['sha256'] != scope['planRef']['sha256']):
        raise OperatorStoreError('CARRY_PREDECESSOR_PACKAGE_CHANGED')
    return content['requestRef']


def _historic(connection, store, run, context):
    from .review import decorate
    from .source_conflicts import conflict_notes
    from .workflow import queue_events

    envelope = store._raw_envelope(connection, run, _carry_context=context)
    envelope['_photoSelectionEvents'] = queue_events(connection, run)
    envelope['_sourceConflictNotes'] = conflict_notes(connection, envelope['report'], envelope['revisionSha256'])
    envelope['_descriptionSpanRoot'] = store.reports.root.parent
    return decorate(envelope, store._events(connection, run)) | {'currentAuthority': True}


def _original_commands(connection, run):
    from .agent_import_format import IMPORT_RECEIPT

    rows = connection.execute('''SELECT idempotency_key,request_payload,receipt FROM operator_review_groups
        WHERE run_id=%s ORDER BY id''', (run,)).fetchall()
    groups, imports = {}, {}
    for key, request, receipt in rows:
        for decision in receipt.get('decisionIds', ()):
            if request.get('format') == IMPORT_RECEIPT:
                imports[decision] = receipt['commandId']
            else:
                groups[decision] = key
    return groups | imports


def _request(store, connection, report, envelope, target, key, match, origin, command):
    from .actor import require_owner_approval
    from .agent_gallery import gallery_sha
    from .agent_gallery_retained import require_originals
    from .agent_policy import permits_agent_approval, primary_image_sha256
    from .review import require_retained_approval, validate_request
    from .source_applicability import validate_applicability

    action = match['action']
    row_id = target['rowId']
    source = match['carriedFrom'] | {'commandId': command, 'originalCreatedAt': origin['createdAt']}
    if origin.get('carriedFrom'):
        source['originalCommandId'] = origin['carriedFrom']['originalCommandId']
    else:
        source['originalCommandId'] = command
    request = {'action': action, 'target_key': key, 'expected_revision': envelope['revisionSha256'],
        'expected_decision_id': None, 'reviewer': origin['reviewer'], 'reason': origin['reason'],
        'actor_kind': match['actorKind'], 'actor_id': match['actorId'],
        'idempotency_key': 'carry-' + digest([report['runId'], source, key]),
        'carried_from': source}
    require_owner_approval(target, action, origin['reviewer'], None)
    if target['kind'] == 'SOURCE_APPLICABILITY' and action == 'APPROVE':
        proof = origin.get('sourceApplicability')
        if not proof:
            raise OperatorStoreError('CARRY_SOURCE_PROOF_REQUIRED')
        proof = {**proof, 'target_key': key, 'expected_decision_id': None}
        request['source_applicability'] = proof
        request['source_verification'] = validate_applicability(envelope, target, proof, store.reports.root.parent)
    if match['actorKind'] == 'AI_AGENT':
        primary = primary_image_sha256(report, row_id) if target['kind'] == 'ASSET' else None
        gallery = gallery_sha(report, target) if target['kind'] == 'ASSET' and target['value'].get('role') == 'GALLERY_IMAGE' else None
        if (origin.get('agentApprovalProject') != report['projectId']
                or not permits_agent_approval(report['projectId'], origin['agentApprovalProject'], action, target,
                    primary_image_sha256=primary, selected_image_sha256=gallery, source_report=report,
                    actor_id=match['actorId'])):
            raise OperatorStoreError('CARRY_AGENT_POLICY_REFUSED')
        request['agent_approval_project'] = origin['agentApprovalProject']
        if primary is not None:
            request['agent_primary_image_sha256'] = primary
        if action == 'APPROVE' and target['kind'] == 'ASSET' and target['value']['mimeType'].startswith('image/'):
            from pathlib import PurePosixPath
            asset = target['value']
            part = next(r['partNumber'] for r in report['rows'] if r['rowId'] == row_id)
            stem = PurePosixPath(asset['filename']).stem.casefold()
            exact_part = re.search(r'(?<![^\W_])' + re.escape(part.casefold()) + r'(?![^\W_])', stem)
            # Older review events do not retain the verifier's title quote.
            # An image without the exact part token must reprove product media.
            product_media = [key] if asset['role'] == 'PRIMARY_IMAGE' and not exact_part else ()
            require_originals(store, connection, report, [key], replay=envelope.get('_galleryReplay'),
                              product_media=product_media)
    validate_request(envelope, request)
    if action == 'APPROVE':
        require_retained_approval(target, store.reports.root.parent, envelope=envelope, connection=connection)
    return request


def _projection(run, request, decision_id):
    event = {'runId': run, 'decisionId': decision_id, 'targetKey': request['target_key'],
             'revisionSha256': request['expected_revision'], 'action': request['action'],
             'actorKind': request['actor_kind'], 'actorId': request['actor_id'],
             'reviewer': request['reviewer'], 'reason': request['reason'], 'carriedFrom': request['carried_from'],
             'createdAt': request['carried_from']['originalCreatedAt'],
             'idempotencyKey': request['idempotency_key']}
    if request.get('agent_approval_project'):
        event.update(agentApprovalProject=request['agent_approval_project'],
                     agentPrimaryImageSha256=request.get('agent_primary_image_sha256'))
    if request.get('source_applicability'):
        event.update(sourceApplicability=request['source_applicability'],
                     sourceVerification=request['source_verification'])
    return event


def _publish_candidates(store, connection, previous, envelope, events, commands, manufacturers, *, apply):
    from .carry_evidence import retained_packets
    from .corrections import project
    from .revision_store import RevisionWriter
    from .review import decorate
    from .workflow import insert

    run = envelope['report']['runId']
    writer = RevisionWriter(connection, run)
    root_path = store.reports.root.parent
    old_packets = retained_packets(connection, root_path, previous)
    accepted, result, refusals = {}, [], []
    identities, sources = set(), set()
    simulated = max((e['decisionId'] for e in events), default=0) + 1
    for level in range(3):
        targets, roots = project(envelope, events)
        report = decorate(envelope, events)
        # Approved sources unlock their retained atomic description targets.
        # The pairing still accounts for the already-carried parents.
        comparison = report | {'currentAuthority': True, 'latestDecisionIds': {
            k: v for k, v in report['latestDecisionIds'].items() if k not in accepted}}
        candidates = candidate_carries(previous, comparison, old_packets,
            retained_packets(connection, root_path, comparison), manufacturers=manufacturers)
        for key, match in candidates.items():
            if _LEVEL[match['kind']] != level:
                continue
            target = targets.get(key)
            predecessor_key = match['carriedFrom']['targetKey']
            origin = previous['currentDecisions'][predecessor_key]
            rid = match['rowId']
            parent = (target or {}).get('sourceTargetKey')
            try:
                if (not target or key in report['latestDecisionIds']
                        or (level > 0 and rid not in identities)
                        or (level > 1 and rid not in sources)
                        or (parent is not None and accepted.get(parent, {}).get('action') != 'APPROVE')):
                    raise OperatorStoreError('CARRY_PARENT_OR_TARGET_NOT_CURRENT')
                root = roots.get(key, envelope)
                request = _request(store, connection, report, root, target, key, match, origin,
                                   commands.get(origin['decisionId'], origin['idempotencyKey']))
            except (OperatorStoreError, ValueError, KeyError, TypeError) as exc:
                refusals.append({'targetKey': key, 'reason': str(exc)})
                continue
            if apply:
                event_id = insert(connection, run, root, request, revision_writer=writer)
            else:
                event_id = simulated
                simulated += 1
            events.append(_projection(run, request, event_id))
            accepted[key] = match
            result.append(match | {'targetKey': key, 'carriedFrom': request['carried_from'],
                                   **({'decisionId': event_id} if apply else {})})
            if match['action'] == 'APPROVE':
                if level == 0:
                    identities.add(rid)
                elif level == 1:
                    sources.add(rid)
    return accepted, result, refusals


def publish(store, project, predecessor, successor, command, *, apply=False):
    from psycopg.types.json import Jsonb
    from .carry_text import carry_text_records
    from .review import decorate
    from .workflow import lock

    _safe_id(project, 'project')
    _safe_id(command, 'command')
    if predecessor == successor or not all(re.fullmatch(re.escape(project) + r'-runtime-[1-9][0-9]*', run)
                                            for run in (predecessor, successor)):
        raise OperatorStoreError('CARRY_DISTINCT_PROJECT_BASE_RUNS_REQUIRED')
    key = 'carry-' + digest(command)[:58]  # operator_review_groups has a 64-character key limit.
    identity = {'format': RECEIPT, 'projectId': project, 'predecessor': predecessor,
                'successor': successor, 'commandId': command}
    with store.connect() as connection:
        for run in sorted((predecessor, successor)):
            lock(connection, run)
        receipt = connection.execute('''SELECT request_payload,receipt FROM operator_review_groups
            WHERE run_id=%s AND idempotency_key=%s''', (successor, key)).fetchone()
        if receipt:
            if receipt[0] != identity:
                raise OperatorConflictError('CARRY_COMMAND_REUSED')
            return receipt[1] | {'idempotentReplay': True}
        context, makers = verify_transition(connection, project, predecessor, successor)
        envelope = store._envelope(connection, successor)
        if store._require_current_member(connection, successor, envelope, head=True) is None:
            raise OperatorStoreError('CARRY_CURRENT_RUNTIME_REQUIRED')
        previous = _historic(connection, store, predecessor, context)
        events = store._events(connection, successor)
        root = store.reports.root.parent
        accepted, decisions, refusals = _publish_candidates(
            store, connection, previous, envelope, events,
            _original_commands(connection, predecessor), makers, apply=apply)
        if apply:
            events = store._events(connection, successor)
        from .text_brand_rules import TextBrandRulesStore
        policy = TextBrandRulesStore(root)
        # Hold the stock policy writer lock until the database commit. The
        # review advisory locks and all events are still in this transaction.
        with policy._lock(project) if apply else nullcontext():
            if policy.load(project, envelope.get('currentContextSha256')) != envelope['textBrandRules']:
                raise OperatorConflictError('CARRY_TEXT_POLICY_CHANGED')
            text = carry_text_records(connection, root, previous, decorate(envelope, events),
                                      accepted, apply=apply)
            store._require_current_member(connection, successor, envelope, head=True)
            if policy.load(project, envelope.get('currentContextSha256')) != envelope['textBrandRules']:
                raise OperatorConflictError('CARRY_TEXT_POLICY_CHANGED')
            result = identity | {'dryRun': not apply, 'decisions': decisions, 'refusals': refusals, 'text': text}
            if apply:
                connection.execute('''INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt)
                    VALUES (%s,%s,%s,%s)''', (successor, key, Jsonb(identity), Jsonb(result)))
                connection.commit()
            else:
                connection.rollback()
            return result
