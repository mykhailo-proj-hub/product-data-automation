"""Carry unchanged FINAL_FIELD approvals to the current FINAL release (ADR 0064, task 1152).

Guard marker: new approval route; merged only on the owner's word.
Local worker command only. The original is always read from its sealed revision:
rebuilding an old release would stamp today's binding on yesterday's proof.
"""
from datetime import datetime

from .source_binding import digest
from .store import OperatorConflictError, OperatorStoreError, _safe_id

RECEIPT = 'FINAL_APPROVAL_CARRY_V1'
# These parts of the source binding change when another row is decided. This
# row's own decisions and conflicts are checked by row_veto instead.
RUN_WIDE = frozenset({'decisionDigest', 'sourceConflictSha256', 'photoSelectionSha256', 'rowResolutionDigest'})
EXCLUDED = frozenset({'Image', 'Images', 'Datasheets'})
NAME_ONLY = 'FINAL_NAME_ONLY_DESCRIPTION'
POLICY_KEYS = ('currentContextSha256', 'contextFields', 'automationPolicyVersion', 'accessoriesPolicyVersion')


def final_cells(payload):
    """One entry per unambiguous final cell; positions are not identity."""
    rows = {row['rowId']: row for row in payload['report']['rows']}
    cells, repeated = {}, set()
    for key, target in payload['reviewTargets'].items():
        if target['kind'] != 'FINAL_FIELD':
            continue
        row = rows[target['rowId']]
        field = row['fields'][target['position']]
        cell = (target['rowId'], target['label'], target.get('columnId'))
        if cell in cells or field['name'] != target['label']:
            repeated.add(cell)
        cells[cell] = {'key': key, 'target': target, 'field': field, 'row': row}
    return {cell: item for cell, item in cells.items() if cell not in repeated}


def policy_versions(report):
    return [{k: v for k, v in part.items() if k.endswith('PolicyVersion')}
            for part in (report, report.get('proposal') or {})]


def comparable_proof(item):
    """The proof without run-wide binding digests, or None if it cannot be compared."""
    proof = item['field'].get('finalProof')
    if not isinstance(proof, dict) or not proof.get('method') or not isinstance(proof.get('sourceBinding'), dict):
        return None
    result = {**proof, 'sourceBinding': {k: v for k, v in proof['sourceBinding'].items() if k not in RUN_WIDE}}
    if not result['sourceBinding'].get('runId') or not result['sourceBinding'].get('reviewRevision'):
        return None
    if proof['method'] == NAME_ONLY:
        # This digest covers the Name proof with its binding. The Name itself
        # is compared and carried first, so its verified digest may be renewed.
        names = [f for f in item['row']['fields'] if f['name'] == 'Name']
        if len(names) != 1 or proof.get('nameProofSha256') != digest(names[0].get('finalProof')):
            return None
        result.pop('nameProofSha256')
    return result


def change_reason(old_payload, old, new_payload, new):
    """None only for the same part, value, proof and rules in an eligible cell."""
    old_report, new_report = old_payload['report'], new_payload['report']
    target, field, row = new['target'], new['field'], new['row']
    if target['label'] in EXCLUDED or target.get('columnId') or field.get('columnId'):
        return 'CELL_KIND_EXCLUDED'
    if (new_report.get('sourceCurrent') is not True or target.get('canApprove') is not True
            or field.get('finalEligible') is not True or field.get('automaticAccepted')
            or field.get('status') == 'HOLD' or row.get('status') == 'HOLD'):
        return 'CELL_NOT_ELIGIBLE'
    if old['target'].get('canApprove') is not True or old['field'].get('finalEligible') is not True:
        return 'ORIGINAL_NOT_ELIGIBLE'
    if old_report['projectId'] != new_report['projectId']:
        return 'PROJECT_CHANGED'
    if (old['target']['rowId'] != target['rowId'] or not row.get('partNumber')
            or any(digest(old['row'].get(k)) != digest(row.get(k)) for k in ('partNumber', 'm01CellScope'))):
        return 'PART_OR_ROW_CHANGED'
    if (any(digest(old_payload.get(k)) != digest(new_payload.get(k)) for k in POLICY_KEYS)
            or digest(old_report.get('context')) != digest(new_report.get('context'))
            or policy_versions(old_report) != policy_versions(new_report)):
        return 'POLICY_CHANGED'
    if (digest(old['target'].get('value')) != digest(target.get('value'))
            or digest(old['field'].get('value')) != digest(field.get('value'))
            or digest(target.get('value')) != digest(field.get('value'))):
        return 'VALUE_CHANGED'
    before, after = comparable_proof(old), comparable_proof(new)
    if before is None or after is None or digest(before) != digest(after):
        return 'PROOF_CHANGED'
    # Labels such as ownerUnit or estimate must agree too. Position is layout.
    if (digest({k: v for k, v in old['target'].items() if k != 'position'})
            != digest({k: v for k, v in target.items() if k != 'position'})):
        return 'TARGET_CHANGED'
    return None


def row_veto(row_id, label, origin, base, final, negatives, approvals, notes):
    """Return why this row may not reuse the original approval.

    negatives: (decision id, row id or None, target kind) of every non-APPROVE event.
    approvals: (decision id, row id or None, target kind, label) of every source APPROVE.
    notes: (created at, row id, label, verdict, reason code, decision ids) of every HOLD or REVIEW annotation.
    """
    if row_id in (base.get('sourceConflicts') or {}) or row_id in (final.get('sourceConflicts') or {}):
        return 'SOURCE_CONFLICT'
    base_rows = [row for row in base['rows'] if row['rowId'] == row_id]
    if (len(base_rows) != 1 or base_rows[0].get('status') == 'HOLD'
            or any(f.get('claimStatus') == 'CONFLICT' for f in base_rows[0].get('fields', ()))):
        return 'SOURCE_CONFLICT'
    # A row once left empty or not found needs a person's new look, not an older approval.
    if any((base_rows[0].get(name) or {}).get('events') for name in ('rowLeaveEmpty', 'rowNotFound')):
        return 'ROW_RESOLUTION_HISTORY'
    for decision_id, rejected_row, kind in negatives:
        if rejected_row in (None, row_id) and (decision_id > origin['decisionId'] or kind in {'RUN', 'ROW'}):
            return 'LATER_REJECT_STOP_OR_CORRECTION'
    # The approver chose among the candidates of that time. A PDF cell names a column, not our field.
    if any(number > origin['decisionId'] and row in (None, row_id) and (name == label or kind == 'PDF_CELL')
           for number, row, kind, name in approvals):
        return 'NEWER_CANDIDATE_APPROVED'
    made = datetime.fromisoformat(origin['createdAt'])
    for created, noted_row, name, verdict, code, decision_ids in notes:
        if noted_row == row_id and created > made and (verdict == 'HOLD' or name == label) and (
                code == 'SOURCE_CONFLICT' or origin['decisionId'] not in decision_ids):
            return 'LATER_' + verdict
    return None


def _history(store, connection, project, base_run, base):
    """Every decision and HOLD or REVIEW annotation of this runtime, base and all releases."""
    from .agent_import_format import IMPORT_RECEIPT
    from .revision_store import expand_audit_revision

    prefix = base_run + '-release-'
    runs = [run for run, in connection.execute('''SELECT DISTINCT run_id FROM operator_review_events
        WHERE left(run_id, length(%s))=%s ORDER BY run_id''', (prefix, prefix)).fetchall()]
    payloads, origins, latest, negatives, approvals = {}, {}, {}, [], []
    for event in base['decisions']:
        target = base['reviewTargets'].get(event['targetKey'], {})  # Unknown target blocks every row.
        seen = event['decisionId'], target.get('rowId'), target.get('kind')
        if event['action'] == 'APPROVE':
            approvals.append((*seen, target.get('label')))
        else:
            negatives.append(seen)
    events = sorted((event for run in runs for event in store._events(connection, run)),
                    key=lambda event: event['decisionId'])
    for event in events:
        ref = event['runId'], event['revisionSha256']
        if ref not in payloads:
            payload = expand_audit_revision(connection, *ref, project_id=project)
            items = final_cells(payload)
            payloads[ref] = payload, items, {item['key']: cell for cell, item in items.items()}
        payload, _, cells = payloads[ref]
        target = payload['reviewTargets'].get(event['targetKey'], {})
        if event['action'] != 'APPROVE':
            negatives.append((event['decisionId'], target.get('rowId'), target.get('kind')))
        if event['targetKey'] in cells:
            latest[cells[event['targetKey']]] = event
        origins[event['runId'], event['decisionId']] = event
    notes = [(created, item.get('rowId'), item.get('label'), item['verdict'], item.get('reasonCode'), receipt.get('decisionIds', ()))
             for created, receipt in connection.execute('''SELECT created_at,receipt FROM operator_review_groups
                 WHERE (run_id=%s OR left(run_id, length(%s))=%s) AND request_payload->>'format'=%s''',
                 (base_run, prefix, prefix, IMPORT_RECEIPT)).fetchall()
             for item in receipt.get('annotations', ()) if item.get('verdict') in {'HOLD', 'REVIEW'}]
    return payloads, origins, latest, negatives, approvals, notes


def _request(store, connection, envelope, report, events, item, origin, command, evidence):
    from .actor import require_owner_approval
    from .agent_policy import permits_agent_approval
    from .review import require_retained_approval, validate_request
    from .workflow import latest_id

    target, key = item['target'], item['key']
    kind = origin.get('actorKind', 'HUMAN')
    actor = origin.get('actorId', origin['reviewer'].strip())
    source = {'rowId': target['rowId'], **{name: origin[name] for name in
              ('runId', 'targetKey', 'decisionId', 'revisionSha256', 'idempotencyKey')},
              'commandId': command, 'originalCreatedAt': origin['createdAt'],
              'originalCommandId': origin['idempotencyKey']}
    request = {'action': 'APPROVE', 'target_key': key, 'expected_revision': envelope['revisionSha256'],
               'expected_decision_id': latest_id(events, key), 'reviewer': origin['reviewer'],
               'reason': origin['reason'], 'actor_kind': kind, 'actor_id': actor, 'carried_from': source,
               'idempotency_key': 'final-carry-' + digest([report['runId'], envelope['revisionSha256'], source, key])}
    require_owner_approval(target, 'APPROVE', origin['reviewer'], None)
    if kind == 'AI_AGENT':
        if not permits_agent_approval(report['projectId'], origin.get('agentApprovalProject'), 'APPROVE', target,
                                      **evidence.get(key, {}), actor_id=actor, source_report=report):
            raise OperatorStoreError('CARRY_AGENT_POLICY_REFUSED')
        request['agent_approval_project'] = origin['agentApprovalProject']
    validate_request(envelope, request, review_events=events)
    require_retained_approval(target, store.reports.root.parent, envelope=envelope, connection=connection)
    return request


def _carry(store, connection, envelope, base, base_run, command, *, apply):
    from .agent_import import _policy_evidence
    from .carry_publication import _projection
    from .review import decorate
    from .revision_store import RevisionWriter
    from .workflow import insert, queue_events

    run, project = envelope['report']['runId'], envelope['report']['projectId']
    payloads, origins, latest, negatives, approvals, notes = _history(store, connection, project, base_run, base)
    events = store._events(connection, run)
    writer = RevisionWriter(connection, run)
    cells, carried, refusals = final_cells(envelope), {}, []
    queued = {item['targetKey']: item for item in queue_events(connection, run)
              if item['action'] in {'DEFER', 'RESUME'} and item['revisionSha256'] == envelope['revisionSha256']}
    simulated = max((ref[1] for ref in origins), default=0)

    def original(cell, item, report):
        last = latest[cell]
        link = last.get('carriedFrom')
        root = origins.get((link['runId'], link['decisionId'])) if link else last
        if last['action'] != 'APPROVE' or root is None or root['action'] != 'APPROVE' or root.get('carriedFrom'):
            raise OperatorStoreError('ORIGINAL_NOT_A_CURRENT_APPROVAL')
        old_payload, old_cells, by_key = payloads[root['runId'], root['revisionSha256']]
        if by_key.get(root['targetKey']) != cell:
            raise OperatorStoreError('ORIGINAL_CELL_CHANGED')
        reason = (change_reason(old_payload, old_cells[cell], envelope, item)
                  or ('DEFERRED_BY_OPERATOR' if queued.get(item['key'], {}).get('action') == 'DEFER' else None)
                  or row_veto(cell[0], cell[1], root, base, report, negatives, approvals, notes))
        if reason:
            raise OperatorStoreError(reason)
        if cell[1] == 'Description' and (cell[0], 'Name') in names and (cell[0], 'Name', None) not in carried:
            raise OperatorStoreError('NAME_NOT_CARRIED')
        return root

    names = {cell[:2] for cell in cells if cell[1] == 'Name'}
    waiting = [cell for cell in sorted(cells, key=str) if cell in latest and not (
        latest[cell]['runId'] == run and latest[cell]['revisionSha256'] == envelope['revisionSha256'])]
    # Name first: a Description never outlives the approval of its Name.
    # Each pass builds the report and the agent evidence once, not per cell.
    for descriptions in (False, True):
        report = decorate(envelope, events)
        roots = {}
        for cell in (c for c in waiting if (c[1] == 'Description') is descriptions):
            try:
                roots[cell] = original(cell, cells[cell], report)
            except (OperatorStoreError, ValueError, KeyError, TypeError) as exc:
                refusals.append({'targetKey': cells[cell]['key'], 'rowId': cell[0], 'label': cell[1], 'reason': str(exc)})
        verdicts = [{'targetKey': cells[cell]['key'], 'verdict': 'APPROVE', 'rowId': cell[0],
                     'kind': 'FINAL_FIELD', 'label': cell[1]}
                    for cell, root in roots.items() if root.get('actorKind') == 'AI_AGENT']
        evidence = _policy_evidence(store, connection, report, verdicts) if verdicts else {}
        for cell, root in roots.items():
            item = cells[cell]
            try:
                request = _request(store, connection, envelope, report, events, item, root, command, evidence)
            except (OperatorStoreError, ValueError, KeyError, TypeError) as exc:
                refusals.append({'targetKey': item['key'], 'rowId': cell[0], 'label': cell[1], 'reason': str(exc)})
                continue
            if apply:
                decision = insert(connection, run, envelope, request, revision_writer=writer,
                                  project_id=project, review_events=events)
            else:
                simulated += 1
                decision = simulated
            events.append(_projection(run, request, decision))
            carried[cell] = {'targetKey': item['key'], 'rowId': cell[0], 'label': cell[1],
                             'actorKind': request['actor_kind'], 'actorId': request['actor_id'],
                             'carriedFrom': request['carried_from'], 'valueSha256': digest(item['target']['value']),
                             'proofSha256': digest(comparable_proof(item)), **({'decisionId': decision} if apply else {})}
    return list(carried.values()), refusals


def publish(store, project, run, command, *, apply=False):
    from psycopg.types.json import Jsonb
    from .final_values import RELEASE
    from .review import decorate
    from .workflow import lock

    _safe_id(project, 'project')
    _safe_id(command, 'command')
    release = RELEASE.fullmatch(run)
    if release is None or not release[1].startswith(project + '-runtime-'):
        raise OperatorStoreError('CARRY_FINAL_RELEASE_REQUIRED')
    base_run = release[1]
    key = 'final-carry-' + digest(command)[:52]  # operator_review_groups has a 64-character key limit.
    identity = {'format': RECEIPT, 'projectId': project, 'successor': run, 'commandId': command}
    with store.connect() as connection:
        # The base lock also keeps out a new release and new source decisions.
        for locked in (base_run, run):
            lock(connection, locked)
        prior = connection.execute('''SELECT request_payload,receipt FROM operator_review_groups
            WHERE run_id=%s AND idempotency_key=%s''', (run, key)).fetchone()
        if prior:
            if (prior[0] != identity
                    or prior[1]['reviewRevision'] != store._envelope(connection, run)['revisionSha256']):
                raise OperatorConflictError('CARRY_COMMAND_REUSED')
            return prior[1] | {'idempotentReplay': True}
        envelope = store._envelope(connection, run)
        if (envelope['report'].get('projectId') != project
                or store._require_current_member(connection, run, envelope, head=True) is None):
            raise OperatorStoreError('CARRY_CURRENT_RELEASE_REQUIRED')
        if envelope['report'].get('sourceCurrent') is not True:
            raise OperatorConflictError('CARRY_SOURCE_REVIEW_CHANGED')
        decisions, refusals = _carry(store, connection, envelope, envelope['_retainedApprovalBase'],
                                     base_run, command, apply=apply)
        result = identity | {'dryRun': not apply, 'reviewRevision': envelope['revisionSha256'],
                             'decisions': decisions, 'refusals': refusals}
        if not apply:
            connection.rollback()
            return result
        fresh = store._envelope(connection, run)
        store._require_current_member(connection, run, fresh, head=True)
        projected = decorate(fresh, store._events(connection, run))
        if (fresh['revisionSha256'] != envelope['revisionSha256'] or projected.get('sourceCurrent') is not True
                or any(projected['currentDecisions'].get(item['targetKey'], {}).get('decisionId') != item['decisionId']
                       for item in decisions)):
            raise OperatorConflictError('CARRY_FINAL_CHANGED_DURING_WRITE')
        connection.execute('''INSERT INTO operator_review_groups(run_id,idempotency_key,request_payload,receipt)
            VALUES (%s,%s,%s,%s)''', (run, key, Jsonb(identity), Jsonb(result)))
        connection.commit()
        return result
