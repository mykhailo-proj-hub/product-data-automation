"""SQL Comment ledger. All provider work belongs outside these transactions."""
from __future__ import annotations

import copy
from uuid import uuid4

from psycopg.types.json import Jsonb

from . import marks


class PostgresMarkStore:
    def __init__(self, workflow_store, *, provider_id='google-sheets', capability_id='unavailable',
                 trusted_verifier_connection_factory=None, google_marks_required=None):
        self.workflow = workflow_store
        # IN-Q09 keeps the Comment ledger dormant: no goals, so no handoff gate.
        # None follows workflow.GOOGLE_COMMENT_MARKS; tests may enable it explicitly.
        self.google_marks_required = google_marks_required
        self.connect = workflow_store.connect
        self.provider_id, self.capability_id = provider_id, capability_id
        # Local code only: ordinary HTTP composition has no privileged verifier.
        # Installation must separately configure an audited internal executor.
        self.verifier_connect = trusted_verifier_connection_factory

    def verifier_available(self):
        if self.verifier_connect is None:
            return False
        with self.verifier_connect() as connection:
            return connection.execute('SELECT m01_mark_is_evidence_writer()').fetchone()[0] is True

    def _current(self, connection, project_id, *, guard=None, head=None):
        w = self.workflow
        w._timeouts(connection)
        guard = guard or w._guard(connection, lock=True)
        head = head or w._head(connection, project_id, lock=True)
        payload = w._payload(connection, project_id, head['revision'])
        snapshot = w._snapshot(connection, project_id, payload['snapshotId'])
        return {'projectId': project_id, 'guard': guard, 'head': head, 'payload': payload,
                'snapshot': snapshot, 'revision': head['revision']}

    @staticmethod
    def _integrity(value, supplied, code='CORRUPT_MARK_LEDGER'):
        if marks.digest(value) != supplied:
            raise marks.MarkError(code, 'Saved Comment evidence failed integrity validation.', 503)
        return value

    def _plan(self, connection, project_id, plan_id):
        row = connection.execute('SELECT payload,plan_sha256 FROM m01_mark_plans WHERE project_id=%s AND plan_id=%s',
            (project_id, plan_id)).fetchone()
        if not row:
            raise marks.MarkError('MARK_PLAN_NOT_FOUND', 'Comment plan not found.', 404)
        p = row[0]
        if p.get('planId') != plan_id or p.get('planHash') != row[1]:
            raise marks.MarkError('CORRUPT_MARK_LEDGER', 'Comment plan binding is corrupt.', 503)
        self._integrity({k: v for k, v in p.items() if k not in {'planId', 'planHash'}}, row[1])
        return p

    def _descriptors(self, connection, project_id, plan):
        refs = [plan['sourceDescriptor'], *plan['conditionalPredicate']['groupDescriptors']]
        values = []
        for ref in refs:
            row = connection.execute('''SELECT payload,descriptor_sha256 FROM m01_mark_descriptors
                WHERE project_id=%s AND descriptor_id=%s''', (project_id, ref['descriptorId'])).fetchone()
            if not row or ref['descriptorHash'] != row[1] or row[0].get('descriptorHash') != row[1]:
                raise marks.MarkError('CORRUPT_MARK_DESCRIPTOR', 'Shared predicate descriptor is missing or corrupt.', 503)
            self._integrity({k: v for k, v in row[0].items() if k not in {'descriptorId', 'descriptorHash'}}, row[1])
            values.append(row[0])
        return values

    def _operation(self, connection, project_id, operation_id, *, lock=False, load_descriptors=False):
        row = connection.execute('''SELECT o.plan_id,o.provider_id,o.capability_id,o.restore_generation,
            h.event_sequence,h.state,h.lease_token,h.lease_expires_at,e.payload,e.event_sha256,
            (h.lease_expires_at<=clock_timestamp()),o.operation_sha256 FROM m01_mark_operations o
            JOIN m01_mark_operation_heads h USING(project_id,operation_id)
            JOIN m01_mark_events e ON e.project_id=h.project_id AND e.operation_id=h.operation_id
             AND e.sequence=h.event_sequence WHERE o.project_id=%s AND o.operation_id=%s'''
            + (' FOR UPDATE OF h' if lock else ''), (project_id, operation_id)).fetchone()
        if not row:
            raise marks.MarkError('MARK_OPERATION_NOT_FOUND', 'Comment operation not found.', 404)
        event = self._integrity(row[8], row[9])
        if event['state'] != row[5] or event['sequence'] != row[4]:
            raise marks.MarkError('CORRUPT_MARK_LEDGER', 'Comment event head is inconsistent.', 503)
        plan = self._plan(connection, project_id, row[0])
        self._integrity({'operationId': operation_id, 'planHash': plan['planHash'], 'providerId': row[1],
                         'capabilityId': row[2], 'restoreGeneration': row[3]}, row[11])
        return {'projectId': project_id, 'operationId': operation_id, 'plan': plan,
            'descriptors': self._descriptors(connection, project_id, plan) if load_descriptors else (),
            'providerId': row[1], 'capabilityId': row[2], 'restoreGeneration': row[3], 'sequence': row[4],
            'state': row[5], 'leaseToken': row[6], 'leaseExpired': bool(row[10]), 'event': event}

    def _event(self, connection, operation, state, *, code=None, evidence=None, lease=None):
        if state not in marks.TRANSITIONS[operation['state']]:
            raise marks.MarkError('MARK_TRANSITION_INVALID', 'Comment operation transition is not allowed.', 409)
        seq = operation['sequence'] + 1
        lease = lease or operation['leaseToken']
        event = {'format': 'M01_MARK_EVENT_V1', 'operationId': operation['operationId'], 'sequence': seq,
            'state': state, 'previousState': operation['state'], 'code': code, 'evidence': evidence,
            'providerId': operation['providerId'], 'capabilityId': operation['capabilityId'],
            'restoreGeneration': operation['restoreGeneration'], 'leaseToken': lease or operation['leaseToken']}
        connection.execute('''INSERT INTO m01_mark_events(project_id,operation_id,sequence,state,event_sha256,payload)
            VALUES(%s,%s,%s,%s,%s,%s)''', (operation['projectId'], operation['operationId'], seq, state,
                                         marks.digest(event), Jsonb(event)))
        result = connection.execute('''UPDATE m01_mark_operation_heads SET event_sequence=%s,state=%s,
            lease_token=%s,lease_expires_at=CASE WHEN %s='SENT' THEN clock_timestamp()+interval '60 seconds' ELSE NULL END
            WHERE project_id=%s AND operation_id=%s AND event_sequence=%s''',
            (seq, state, lease, state, operation['projectId'], operation['operationId'], operation['sequence']))
        if result.rowcount != 1:
            raise marks.MarkError('MARK_EVENT_CHANGED', 'Comment operation changed concurrently.', 409)
        operation.update(sequence=seq, state=state, event=event, leaseToken=lease)
        return event

    def _bump(self, connection, state, affected_rows=()):
        head = state['head']
        head['markRevision'] = head.get('markRevision', 0) + 1
        connection.execute('UPDATE m01_workflow_heads SET mark_revision=%s WHERE project_id=%s',
            (head['markRevision'], state['projectId']))
        if affected_rows and head['activeTaskId']:
            # Revocation uses the entire relation closure, including excluded
            # duplicate prerequisites shared with selected group members.
            wanted = set(affected_rows)
            projected = self._projected(state, connection)
            for group in projected['duplicates']:
                if wanted & set(group['rowIds']):
                    wanted.update(group['rowIds'])
            scope = [{'rowId': rid, 'operation': op, 'fields': ['*']} for rid in sorted(wanted)
                     for op in ('identity', 'collection', 'facts', 'projection', 'variants')]
            generation = head['producerGeneration'] + 1
            event = {'format': 'M01_DEPENDENCY_EVENT_V1', 'type': 'M01_MARK_PREREQUISITE_CHANGED',
                'projectId': state['projectId'], 'generation': generation, 'taskId': head['activeTaskId'],
                'affectedScope': scope, 'reasonCodes': ['MARK_RECEIPT_STALE']}
            connection.execute('''INSERT INTO m01_dependency_events(project_id,generation,task_id,affected_scope,reason_codes)
                VALUES(%s,%s,%s,%s,%s)''', (state['projectId'], generation, head['activeTaskId'], Jsonb(scope),
                                           Jsonb(event['reasonCodes'])))
            self.workflow._outbox(connection, state['projectId'], generation, event['type'], head['activeTaskId'], event)
            connection.execute('UPDATE m01_workflow_heads SET producer_generation=%s WHERE project_id=%s',
                (generation, state['projectId']))
            head['producerGeneration'] = generation

    def _chains(self, connection, project_id):
        rows = connection.execute('''SELECT receipt_id,receipt_sha256,payload,operation_id,verified_event_sequence
            FROM m01_mark_receipts WHERE project_id=%s ORDER BY created_at,receipt_id''', (project_id,)).fetchall()
        links = {}
        for row in rows:
            receipt = self._integrity(row[2], row[1])
            op = self._operation(connection, project_id, row[3])
            verified = connection.execute('''SELECT state,payload,event_sha256 FROM m01_mark_events
                WHERE project_id=%s AND operation_id=%s AND sequence=%s''', (project_id, row[3], row[4])).fetchone()
            if not verified or verified[0] != 'VERIFIED':
                raise marks.MarkError('CORRUPT_MARK_RECEIPT', 'Receipt has no verified event.', 503)
            self._integrity(verified[1], verified[2])
            if receipt['planHash'] != op['plan']['planHash'] or receipt['evidence'] != verified[1]['evidence']:
                raise marks.MarkError('CORRUPT_MARK_RECEIPT', 'Receipt evidence is inconsistent.', 503)
            self._validate_persisted_evidence(op, verified[1], receipt['evidence'])
            ref = {'receiptId': row[0], 'receiptSha256': row[1]}
            links[row[0]] = {'plan': op['plan'], 'state': op['state'], 'receiptRef': ref, 'receipt': receipt,
                            'operationId': op['operationId']}
        chains = []
        predecessors = {link['plan']['predecessor']['receiptId'] for link in links.values() if link['plan']['predecessor']}
        for key in links.keys() - predecessors:
            chain, seen, link = [], set(), links[key]
            while link:
                rid = link['receiptRef']['receiptId']
                if rid in seen:
                    raise marks.MarkError('CORRUPT_MARK_CHAIN', 'Circular receipt lineage.', 503)
                seen.add(rid)
                chain.append(link)
                previous = link['plan']['predecessor']
                if previous and (previous['receiptId'] not in links or links[previous['receiptId']]['receiptRef'] != previous):
                    raise marks.MarkError('CORRUPT_MARK_CHAIN', 'Receipt lineage is incomplete.', 503)
                link = links[previous['receiptId']] if previous else None
            chains.append(chain)
        return chains

    @staticmethod
    def _validate_persisted_evidence(operation, event, evidence):
        """SQL authorship plus complete semantics; hashes alone confer no trust."""
        try:
            capability = evidence['capability']
            if (evidence['format'] != 'M01_VERIFIED_MARK_EVIDENCE_V1'
                    or capability['providerId'] != operation['providerId']
                    or capability['capabilityId'] != operation['capabilityId']
                    or not all(capability.get(k) for k in ('implementationId', 'configurationHash', 'testAttestationId'))):
                raise ValueError()
            fence = {'restoreGeneration': operation['restoreGeneration'], 'leaseToken': event['leaseToken'],
                'operationId': operation['operationId'], 'providerId': operation['providerId']}
            validated = marks.validate_write_and_readback(operation['plan'], evidence['commit'], evidence['readback'],
                capability, operation_key=operation['operationId'], execution_fence=fence)
            if marks.digest(validated) != marks.digest(evidence):
                raise ValueError()
        except (KeyError, TypeError, ValueError, marks.MarkError):
            raise marks.MarkError('CORRUPT_MARK_RECEIPT', 'Stored receipt lacks complete conditional verification proof.', 503) from None

    def projection_locked(self, connection, state, snapshot=None):
        chains = self._chains(connection, state['projectId'])
        if not chains:
            return None
        return marks.project_verified_marks(snapshot or state['snapshot'], chains,
            restore_generation=state['guard']['restoreGeneration'])

    def projection_payload(self, connection, state):
        projection = self.projection_locked(connection, state)
        return projection.to_payload() if projection else {'format': 'M01_VERIFIED_PROJECTION_V1',
            'rawSnapshotHash': marks.snapshot_hash(state['snapshot']), 'transformations': []}

    def _projected(self, state, connection):
        from . import workflow as core
        return core.selection_snapshot(state['snapshot'], state['payload']['contextDraft'],
            trusted_projection=self.projection_locked(connection, state))

    def resolve_locked(self, connection, state, *, persist=False):
        from . import workflow as core
        chains = self._chains(connection, state['projectId'])
        projection = marks.project_verified_marks(state['snapshot'], chains,
            restore_generation=state['guard']['restoreGeneration']) if chains else None
        projection_payload = projection.to_payload() if projection else {'format': 'M01_VERIFIED_PROJECTION_V1',
            'rawSnapshotHash': state['payload']['snapshotDigest'], 'transformations': []}
        snapshot_hash = state['payload']['snapshotDigest']
        transformed_refs = {t['rowId']: t['receipts'] for t in projection_payload['transformations']}
        required = core.GOOGLE_COMMENT_MARKS if self.google_marks_required is None else self.google_marks_required
        # Without required marks no projection is needed (IN-Q09 skips ~11 s per
        # call on a 1 500 x 100 sheet).
        goals = marks.build_mark_goals(state['payload'], state['snapshot'],
            core.selection_snapshot(state['snapshot'], state['payload']['contextDraft'], projection),
            project_id=state['projectId'], rules_hash=core.RULES_HASH,
            policy_hash=core.policy_hash(state['payload']['contextDraft']),
            trusted_projection=projection) if required else ()
        goals_hash = marks.digest([g.to_payload()['goalHash'] for g in goals])
        # Validate shared objects once, rather than expanding the same 2000-row
        # descriptor once per target operation.
        descriptor_rows = connection.execute('''SELECT descriptor_id,descriptor_sha256,payload
            FROM m01_mark_descriptors WHERE project_id=%s''', (state['projectId'],)).fetchall()
        descriptor_ids = {}
        for did, sha, value in descriptor_rows:
            if value.get('descriptorId') != did or value.get('descriptorHash') != sha:
                raise marks.MarkError('CORRUPT_MARK_DESCRIPTOR', 'Shared descriptor binding is corrupt.', 503)
            self._integrity({k: v for k, v in value.items() if k not in {'descriptorId', 'descriptorHash'}}, sha)
            descriptor_ids[did] = sha
        links = [link for chain in chains for link in chain]
        op_rows = connection.execute('SELECT operation_id FROM m01_mark_operations WHERE project_id=%s ORDER BY created_at',
            (state['projectId'],)).fetchall()
        ops = [self._operation(connection, state['projectId'], r[0]) for r in op_rows]
        for op in ops:
            for ref in [op['plan']['sourceDescriptor'], *op['plan']['conditionalPredicate']['groupDescriptors']]:
                if descriptor_ids.get(ref['descriptorId']) != ref['descriptorHash']:
                    raise marks.MarkError('CORRUPT_MARK_DESCRIPTOR', 'Operation descriptor is missing.', 503)
        by_goal, operations_by_goal = {}, {}
        for link in links:
            by_goal.setdefault(link['plan']['goalHash'], []).append(link)
        for op in ops:
            operations_by_goal.setdefault(op['plan']['goalHash'], []).append(op)
        requirements, receipts = [], []
        for goal in goals:
            g = goal.to_payload()
            candidates = [link for link in by_goal.get(g['goalHash'], [])
                if link['state'] == 'VERIFIED' and link['plan']['restoreGeneration'] == state['guard']['restoreGeneration']]
            matched = None
            for link in candidates:
                p = link['plan']
                if p['snapshotHash'] == snapshot_hash or link['receiptRef'] in transformed_refs.get(g['rowId'], []):
                    matched = link
            current_ops = operations_by_goal.get(g['goalHash'], [])
            op = current_ops[-1] if current_ops else None
            code = g['preservationBlocker'] or (None if matched else
                'MARK_RESULT_UNKNOWN' if op and (op['state'] == 'UNKNOWN' or op['state'] == 'SENT' and op['leaseExpired']) else
                'MARK_STALE' if op and op['state'] == 'STALE' else 'CAPABILITY_UNAVAILABLE')
            req = {'rowId': g['rowId'], 'sourceRow': g['sourceRow'], 'goalHash': g['goalHash'],
                'state': 'VERIFIED' if matched else 'ERROR' if g['preservationBlocker'] else op['state'] if op else 'PENDING',
                'code': code, 'receipt': matched['receiptRef'] if matched else None,
                'operationId': op['operationId'] if op else None, 'planId': op['plan']['planId'] if op else None,
                'safeActions': ['reconcile'] if op and op['state'] in {'SENT', 'UNKNOWN'} else ['plan', 'execute']}
            requirements.append(req)
            if matched:
                receipts.append({**matched['receiptRef'], 'goalHash': g['goalHash'], 'rowId': g['rowId']})
        complete = len(receipts) == len(goals) and state['guard']['status'] == 'READY'
        binding = None
        if complete:
            binding = {'format': 'M01_MARK_BINDING_V1', 'projectId': state['projectId'],
                'snapshotId': state['snapshot']['snapshotId'], 'snapshotHash': snapshot_hash,
                'requiredGoalsHash': goals_hash, 'receipts': receipts,
                'projectionBinding': {k: projection_payload[k] for k in ('format', 'rawSnapshotHash', 'transformations')},
                'restoreGeneration': state['guard']['restoreGeneration']}
            binding['bindingSha256'] = marks.digest(binding)
            binding['bindingId'] = 'mark-binding-' + binding['bindingSha256']
            if persist:
                connection.execute('''INSERT INTO m01_mark_bindings(project_id,binding_id,workflow_revision,
                    goals_sha256,receipts_sha256,binding_sha256,payload) VALUES(%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT(project_id,binding_id) DO NOTHING''',
                    (state['projectId'], binding['bindingId'], state['revision'], goals_hash,
                     marks.digest(receipts), binding['bindingSha256'], Jsonb(binding)))
        return {'state': 'NOT_REQUIRED' if not goals else 'VERIFIED' if complete else
                'ERROR' if any(r['state'] == 'ERROR' for r in requirements) else 'PENDING',
            'requirements': requirements, 'binding': binding, 'requiredGoalsHash': goals_hash,
            'complete': complete, 'goals': goals, 'operations': [self.public_operation(o) for o in ops]}

    @staticmethod
    def public_operation(op):
        return {'operationId': op['operationId'], 'planId': op['plan']['planId'], 'rowId': op['plan']['rowId'],
            'state': 'UNKNOWN' if op['state'] == 'SENT' and op['leaseExpired'] else op['state'],
            'eventSequence': op['sequence'], 'code': op['event'].get('code'),
            'goalHash': op['plan']['goalHash'], 'restoreGeneration': op['restoreGeneration']}

    def _command(self, project_id, body, kind, fields, action, *, trusted=False):
        from . import workflow as core
        w = self.workflow
        w._project(project_id)
        body = w._body(body, {'requestId', 'expected', *fields})
        command_hash = marks.digest({'format': core.SERIALIZATION, 'actorScope': 'LOCAL_OPERATOR',
            'projectId': project_id, 'commandKind': kind, 'body': body})
        if trusted and self.verifier_connect is None:
            raise marks.MarkError('VERIFIER_AUTHORITY_UNAVAILABLE', 'Installation verifier is not configured.', 503)
        with (self.verifier_connect if trusted else self.connect)() as connection:
            state = self._current(connection, project_id)
            previous = connection.execute('''SELECT command_sha256,receipt FROM m01_workflow_receipts
                WHERE project_id=%s AND request_id=%s''', (project_id, body['requestId'])).fetchone()
            if previous:
                if previous[0] != command_hash:
                    core.fail('REQUEST_KEY_CONFLICT', 'Request key is bound to another command.', 409)
                return {'replayed': True, 'receipt': previous[1], 'claimed': [],
                        'workflow': w._view(connection, project_id, state['head'], state['guard'])}
            if state['guard']['status'] != 'READY':
                core.fail('RESTORE_NOT_READY', 'Restore reconciliation is required.', 503)
            core.check_expected(body['expected'], core.expected(state['payload'], state['revision'], state['head'], state['guard']))
            result, changed, affected = action(connection, state, body)
            if changed:
                self._bump(connection, state, affected)
            receipt = {'format': 'M01_MARK_COMMAND_RECEIPT_V1', 'projectId': project_id, 'requestId': body['requestId'],
                'commandKind': kind, 'commandSha256': command_hash, 'actorScope': 'LOCAL_OPERATOR',
                'workflowRevision': state['revision'], 'markRevision': state['head'].get('markRevision', 0),
                'restoreGeneration': state['guard']['restoreGeneration'],
                **{key: value for key, value in result.items() if key != 'claimed'}}
            if 'claimed' in result:
                receipt['operationIds'] = [op['operationId'] for op in result['claimed']]
            connection.execute('''INSERT INTO m01_workflow_receipts(project_id,request_id,command_kind,command_sha256,receipt)
                VALUES(%s,%s,%s,%s,%s)''', (project_id, body['requestId'], kind, command_hash, Jsonb(receipt)))
            return {'replayed': False, 'receipt': receipt, 'claimed': result.get('claimed', []),
                    'workflow': w._view(connection, project_id, state['head'], state['guard'])}

    def ensure_plans_locked(self, connection, state):
        project_id = state['projectId']
        current = self.resolve_locked(connection, state)
        created, changed = [], False
        chains = self._chains(connection, project_id)
        saved_descriptors = set()
        for goal in current['goals']:
            g = goal.to_payload()
            if g['preservationBlocker'] or any(r['goalHash'] == g['goalHash'] and r['state'] == 'VERIFIED'
                                                for r in current['requirements']):
                continue
            existing = connection.execute('''SELECT p.plan_id FROM m01_mark_plans p
                JOIN m01_mark_operations o USING(project_id,plan_id)
                JOIN m01_mark_operation_heads h USING(project_id,operation_id)
                WHERE p.project_id=%s AND p.goal_sha256=%s AND p.snapshot_id=%s
                AND h.state<>'STALE' ORDER BY p.created_at DESC LIMIT 1''',
                (project_id, g['goalHash'], state['snapshot']['snapshotId'])).fetchone()
            if existing:
                created.append(existing[0])
                continue
            predecessor = next((chain[0] for chain in chains if chain[0]['state'] == 'VERIFIED'
                                and chain[0]['plan']['lineageHash'] == g['lineageHash']), None)
            if predecessor and predecessor['plan']['postimage'] != next(c['cell'] for r in state['snapshot']['rows']
                    if r['rowId'] == g['rowId'] for c in r['cells'] if c['columnIndex'] == g['columnIndex']):
                # The saved original capture cannot be used to overwrite a
                # verified remote postimage; explicitly reread first.
                continue
            versions = connection.execute('''SELECT payload->>'markerVersion',goal_sha256 FROM m01_mark_plans
                WHERE project_id=%s AND payload->>'markerId'=%s''', (project_id, g['markerId'])).fetchall()
            same = [int(r[0]) for r in versions if r[1] == g['goalHash']]
            version = max(same) if same else max([int(r[0]) for r in versions] + [0]) + 1
            plan = marks.build_mark_plan(goal, state, predecessor, marker_version=version).to_payload()
            for descriptor in goal.descriptors:
                if id(descriptor) in saved_descriptors:
                    continue
                d = descriptor.to_payload()
                connection.execute('''INSERT INTO m01_mark_descriptors(project_id,descriptor_id,descriptor_sha256,payload)
                    VALUES(%s,%s,%s,%s) ON CONFLICT(project_id,descriptor_id) DO NOTHING''',
                    (project_id, d['descriptorId'], d['descriptorHash'], Jsonb(d)))
                saved_descriptors.add(id(descriptor))
            inserted = connection.execute('''INSERT INTO m01_mark_plans(project_id,plan_id,workflow_revision,snapshot_id,
                source_descriptor_id,plan_sha256,goal_sha256,restore_generation,payload) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(project_id,plan_id) DO NOTHING''',
                (project_id, plan['planId'], state['revision'], plan['snapshotId'], plan['sourceDescriptor']['descriptorId'], plan['planHash'],
                 plan['goalHash'], plan['restoreGeneration'], Jsonb(plan)))
            if inserted.rowcount == 0:
                created.append(plan['planId'])
                continue
            operation_id = 'mark-op-' + marks.digest({'projectId': project_id, 'planHash': plan['planHash']})
            operation = {'operationId': operation_id, 'planHash': plan['planHash'], 'providerId': self.provider_id,
                'capabilityId': self.capability_id, 'restoreGeneration': plan['restoreGeneration']}
            connection.execute('''INSERT INTO m01_mark_operations(project_id,operation_id,plan_id,operation_sha256,
                provider_id,capability_id,restore_generation) VALUES(%s,%s,%s,%s,%s,%s,%s)''',
                (project_id, operation_id, plan['planId'], marks.digest(operation), self.provider_id,
                 self.capability_id, plan['restoreGeneration']))
            event = {'format': 'M01_MARK_EVENT_V1', 'operationId': operation_id, 'sequence': 1,
                'state': 'PLANNED', 'code': 'CAPABILITY_UNAVAILABLE' if self.capability_id == 'unavailable' else None}
            connection.execute('''INSERT INTO m01_mark_events(project_id,operation_id,sequence,state,event_sha256,payload)
                VALUES(%s,%s,1,'PLANNED',%s,%s)''', (project_id, operation_id, marks.digest(event), Jsonb(event)))
            connection.execute('''INSERT INTO m01_mark_operation_heads(project_id,operation_id,event_sequence,state)
                VALUES(%s,%s,1,'PLANNED')''', (project_id, operation_id))
            created.append(plan['planId'])
            changed = True
        return {'planIds': created}, changed, ()

    def plan_marks(self, project_id, body):
        def action(connection, state, command):
            return self.ensure_plans_locked(connection, state)
        return self._command(project_id, body, 'marks/plan', (), action)

    @staticmethod
    def _ids(body, key):
        values = body[key]
        if not isinstance(values, list) or not values or len(values) > 2000 or any(
                not isinstance(v, str) or len(v) > 150 for v in values) or len(set(values)) != len(values):
            raise marks.MarkError('INVALID_MARK_IDENTIFIERS', 'Supply distinct bounded server identifiers.')
        return sorted(values)

    def transfer_candidates(self, project_id, plan_ids):
        """Read-only preflight; provider status lookup happens after SQL closes.

        Revocation never releases a target. A fresh plan can transfer that exact
        claim only after the current registered provider independently confirms
        the old immutable terminal commit. UNKNOWN/SENT never qualify.
        """
        candidates = []
        with self.connect() as connection:
            state = self._current(connection, project_id)
            if state['guard']['status'] != 'READY':
                return []
            for pid in self._ids({'planIds': plan_ids}, 'planIds'):
                candidates.extend(self.transfer_candidates_locked(connection, state, pid))
        return candidates

    def transfer_candidates_locked(self, connection, state, pid):
        project_id = state['projectId']
        plan = self._plan(connection, project_id, pid)
        source = plan['source']
        claimed = connection.execute('''SELECT project_id,operation_id FROM m01_mark_target_claims
            WHERE provider_id=%s AND spreadsheet_id=%s AND sheet_id=%s AND source_row=%s AND column_index=%s''',
            (self.provider_id, source['spreadsheetId'], source['sheetId'], plan['sourceRow'], plan['columnIndex'])).fetchone()
        if not claimed or claimed[0] != project_id:
            return []
        previous = self._operation(connection, project_id, claimed[1])
        if (previous['state'] != 'STALE' or previous['event'].get('previousState') != 'VERIFIED'
                or not previous['event'].get('code') or plan['snapshotId'] == previous['plan']['snapshotId']
                or previous['restoreGeneration'] != state['guard']['restoreGeneration']):
            return []
        link = next((link for chain in self._chains(connection, project_id) for link in chain
            if link['operationId'] == previous['operationId']), None)
        if link:
            return [{'newPlanId': pid, 'previousOperationId': previous['operationId'],
                'previousEventSequence': previous['sequence'], 'previousEventHash': marks.digest(previous['event']),
                'receiptRef': link['receiptRef'], 'capability': link['receipt']['evidence']['capability'],
                'commit': link['receipt']['evidence']['commit']}]
        return []

    def claim(self, project_id, body, capability, *, terminal_transfers=None):
        def action(connection, state, command):
            ids = self._ids(command, 'planIds')
            current = self.resolve_locked(connection, state)
            goal_hashes = {g.to_payload()['goalHash'] for g in current['goals']}
            claimed, changed = [], False
            for pid in ids:
                p = self._plan(connection, project_id, pid)
                row = connection.execute('SELECT operation_id FROM m01_mark_operations WHERE project_id=%s AND plan_id=%s',
                                         (project_id, pid)).fetchone()
                op = self._operation(connection, project_id, row[0], lock=True)
                if op['state'] == 'SENT' and op['leaseExpired']:
                    self._event(connection, op, 'UNKNOWN', code='EXECUTOR_LEASE_EXPIRED')
                    changed = True
                if op['state'] != 'PLANNED' or not capability:
                    continue
                if (p['goalHash'] not in goal_hashes or p['snapshotHash'] != state['payload']['snapshotDigest']
                        or p['restoreGeneration'] != state['guard']['restoreGeneration']):
                    self._event(connection, op, 'STALE', code='MARK_BASIS_CHANGED')
                    changed = True
                    continue
                if capability['providerId'] != op['providerId'] or capability['capabilityId'] != op['capabilityId']:
                    raise marks.MarkError('CAPABILITY_MISMATCH', 'Provider does not match the immutable plan.', 409)
                source = p['source']
                conflict = connection.execute('''INSERT INTO m01_mark_target_claims(provider_id,spreadsheet_id,sheet_id,
                    source_row,column_index,project_id,operation_id) VALUES(%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT DO NOTHING RETURNING operation_id''',
                    (op['providerId'], source['spreadsheetId'], source['sheetId'], p['sourceRow'], p['columnIndex'],
                     project_id, op['operationId'])).fetchone()
                if not conflict:
                    prior = connection.execute('''SELECT project_id,operation_id FROM m01_mark_target_claims
                        WHERE provider_id=%s AND spreadsheet_id=%s AND sheet_id=%s AND source_row=%s AND column_index=%s''',
                        (op['providerId'], source['spreadsheetId'], source['sheetId'], p['sourceRow'], p['columnIndex'])).fetchone()
                    if prior != (project_id, op['operationId']):
                        # Only a verified predecessor of this exact chain can
                        # hand its target claim to the next operation.
                        previous = p['predecessor']
                        predecessor = connection.execute('''SELECT operation_id FROM m01_mark_receipts
                            WHERE project_id=%s AND receipt_id=%s''', (project_id, previous['receiptId'])).fetchone() if previous else None
                        verified_predecessor = (predecessor and prior == (project_id, predecessor[0]) and self._operation(
                            connection, project_id, predecessor[0])['state'] == 'VERIFIED')
                        transfer = (terminal_transfers or {}).get(prior[1]) if prior and prior[0] == project_id else None
                        if not verified_predecessor:
                            previous_op = self._operation(connection, project_id, prior[1], lock=True) if transfer else None
                            candidate = next((c for c in self.transfer_candidates_locked(connection, state, pid)
                                if c['previousOperationId'] == prior[1]), None) if transfer else None
                            if (not candidate or marks.digest(candidate) != marks.digest(transfer.get('candidate'))
                                    or marks.digest(transfer.get('status')) != marks.digest(candidate['commit'])
                                    or marks.digest(capability) != marks.digest(candidate['capability'])
                                    or transfer['status'].get('state') != 'COMMITTED'):
                                raise marks.MarkError('MARK_TARGET_BUSY', 'An unresolved operation owns this source target.', 409)
                        moved = connection.execute('''UPDATE m01_mark_target_claims SET operation_id=%s
                            WHERE project_id=%s AND operation_id=%s AND provider_id=%s AND spreadsheet_id=%s
                              AND sheet_id=%s AND source_row=%s AND column_index=%s''',
                            (op['operationId'], project_id, prior[1], op['providerId'], source['spreadsheetId'], source['sheetId'],
                             p['sourceRow'], p['columnIndex']))
                        if moved.rowcount != 1:
                            raise marks.MarkError('MARK_TARGET_BUSY', 'Source target ownership changed concurrently.', 409)
                lease = uuid4().hex
                fence = {'restoreGeneration': p['restoreGeneration'], 'leaseToken': lease,
                         'operationId': op['operationId'], 'providerId': op['providerId']}
                self._event(connection, op, 'SENT', lease=lease, evidence={'executionFence': fence,
                    'terminalTransfer': (terminal_transfers or {}).get(prior[1]) if not conflict else None})
                claimed.append({'operationId': op['operationId'], 'leaseToken': lease})
                changed = True
            return {'claimed': claimed, 'capabilityCode': None if capability else 'CAPABILITY_UNAVAILABLE'}, changed, ()
        return self._command(project_id, body, 'marks/execute', {'planIds'}, action, trusted=capability is not None)

    def reconcile_command(self, project_id, body):
        def action(connection, state, command):
            ids = self._ids(command, 'operationIds')
            for oid in ids:
                self._operation(connection, project_id, oid, lock=True)
            return {'operationIds': ids}, False, ()
        return self._command(project_id, body, 'marks/reconcile', {'operationIds'}, action)

    def observation_request(self, project_id, operation_id):
        with self.connect() as connection:
            state = self._current(connection, project_id)
            if state['guard']['status'] != 'READY':
                raise marks.MarkError('RESTORE_NOT_READY', 'Restore reconciliation required.', 503)
            op = self._operation(connection, project_id, operation_id, lock=True, load_descriptors=True)
            if op['state'] == 'SENT' and op['leaseExpired']:
                self._event(connection, op, 'UNKNOWN', code='EXECUTOR_LEASE_EXPIRED')
                self._bump(connection, state)
            elif op['state'] == 'SENT' and (op['plan']['selectionDigest'] != state['payload']['selection']['selectionDigest']
                    or op['plan']['snapshotHash'] != state['payload']['snapshotDigest']
                    or op['restoreGeneration'] != state['guard']['restoreGeneration']):
                self._event(connection, op, 'UNKNOWN', code='MARK_BASIS_CHANGED_BEFORE_DISPATCH')
                self._bump(connection, state)
            return op

    def finalize(self, project_id, operation_id, *, lease_token=None, evidence=None, terminal_no_write=None, code=None):
        """Internal dispatcher only. HTTP never accepts this argument surface."""
        trusted = evidence is not None or terminal_no_write is not None
        if trusted and self.verifier_connect is None:
            raise marks.MarkError('VERIFIER_AUTHORITY_UNAVAILABLE', 'Installation verifier is not configured.', 503)
        with (self.verifier_connect if trusted else self.connect)() as connection:
            state = self._current(connection, project_id)
            op = self._operation(connection, project_id, operation_id, lock=True)
            if op['state'] not in {'SENT', 'UNKNOWN'}:
                return self.public_operation(op)
            if lease_token is not None and lease_token != op['leaseToken']:
                return self.public_operation(op)
            adopt = (state['guard']['status'] == 'READY' and op['restoreGeneration'] == state['guard']['restoreGeneration']
                     and op['plan']['selectionDigest'] == state['payload']['selection']['selectionDigest']
                     and op['plan']['snapshotHash'] == state['payload']['snapshotDigest'])
            affected = ()
            if evidence and adopt:
                event = self._event(connection, op, 'VERIFIED', evidence=evidence)
                receipt = {'format': 'M01_MARK_RECEIPT_V1', 'projectId': project_id,
                    'operationId': operation_id, 'planId': op['plan']['planId'], 'planHash': op['plan']['planHash'],
                    'goalHash': op['plan']['goalHash'], 'verifiedEventSequence': event['sequence'],
                    'restoreGeneration': op['restoreGeneration'], 'evidence': evidence}
                sha = marks.digest(receipt)
                connection.execute('''INSERT INTO m01_mark_receipts(project_id,receipt_id,operation_id,verified_event_sequence,
                    receipt_sha256,payload) VALUES(%s,%s,%s,%s,%s,%s)''',
                    (project_id, 'mark-receipt-' + sha, operation_id, event['sequence'], sha, Jsonb(receipt)))
            elif terminal_no_write:
                self._event(connection, op, 'STALE', code=code or 'PROVIDER_REJECTED', evidence=terminal_no_write)
                connection.execute('DELETE FROM m01_mark_target_claims WHERE project_id=%s AND operation_id=%s',
                    (project_id, operation_id))
            elif evidence and not adopt:
                # Fully fenced authoritative terminal evidence cannot become
                # current permission, but it proves this key cannot commit late.
                self._event(connection, op, 'STALE', code='HISTORICAL_COMMIT_NOT_ADOPTED', evidence=evidence)
                connection.execute('DELETE FROM m01_mark_target_claims WHERE project_id=%s AND operation_id=%s',
                    (project_id, operation_id))
            elif op['state'] == 'SENT':
                self._event(connection, op, 'UNKNOWN', code=code or 'OUTCOME_UNCERTAIN')
            else:
                return self.public_operation(op)
            self._bump(connection, state, affected)
            return self.public_operation(op)

    def revoke(self, project_id, operation_id, reason):
        with self.connect() as connection:
            state = self._current(connection, project_id)
            if state['guard']['status'] != 'READY':
                raise marks.MarkError('RESTORE_NOT_READY', 'Restore reconciliation required.', 503)
            op = self._operation(connection, project_id, operation_id, lock=True)
            if op['state'] != 'VERIFIED':
                return self.public_operation(op)
            self._event(connection, op, 'STALE', code=reason)
            self._bump(connection, state, (op['plan']['rowId'],))
            return self.public_operation(op)

    def read_operation(self, project_id, operation_id):
        with self.connect() as connection:
            state = self._current(connection, project_id)
            op = self._operation(connection, project_id, operation_id)
            current = self.resolve_locked(connection, state)
            return {**self.public_operation(op), 'currentAdmissible': any(
                r['operationId'] == operation_id and r['state'] == 'VERIFIED' for r in current['requirements']),
                'restoreState': state['guard']['status'], 'restoreGeneration': state['guard']['restoreGeneration']}
