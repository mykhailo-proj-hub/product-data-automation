"""Durable private command outbox and contiguous authenticated receipt inbox.

The lifetime mailbox lock has one parent actor across projects. Project and
broker transaction locks never span blob or mailbox IO. Restart reopens exact
bytes, not a regenerated PREPARE.
"""
from __future__ import annotations

import hashlib
from copy import deepcopy
import os
from pathlib import Path
import time
from uuid import uuid4

from psycopg.types.json import Jsonb

from . import contracts as c
from . import document_broker_protocol as w
from . import document_never_started as never_started
from .blobs import BlobRef
from .document_stop import validate_installation
from .retained_document_source import document_transaction


class DocumentBrokerStore:
    def __init__(self, collection, blobs, client, installation, *, test_installation_id=None):
        self.collection, self.blobs, self.client = collection, blobs, client
        self.installation = validate_installation(installation, test_installation_id=test_installation_id)
        self.test_installation_id = test_installation_id
        self._requests, self._receipts, self._histories = {}, {}, {}
        if (str(Path(installation['mailbox']['inbox']).absolute()) != str(client.inbox.absolute())
                or str(Path(installation['mailbox']['outbox']).absolute()) != str(client.outbox.absolute())
                or any(getattr(client, name) != installation[key] for name, key in
                       (('installation_id', 'installationId'), ('parent_id', 'parentId'), ('broker_id', 'brokerId')))):
            raise w.ProtocolError('Client differs from admitted parent mailbox mapping.')
        self._actor = None
        self._acquire_actor()
        try:
            self._register_installation()
            self.restore_receipts()
        except BaseException:
            self.close()
            raise

    def _acquire_actor(self):
        if not self.client.inbox.is_dir() or not self.client.outbox.is_dir():
            raise w.ProtocolError('Admitted mailbox mapping is unavailable.')
        lock = self.client.inbox / ('.parent-' + self.installation['installationId'] + '.lock')
        if lock.is_symlink():
            raise w.ProtocolError('Unsafe mailbox actor lock.')
        stream = open(lock, 'a+b')
        try:
            if os.name == 'nt':
                import msvcrt
                stream.seek(0, 2)
                if not stream.tell():
                    stream.write(b'0')
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            raise w.ProtocolError('Installed mailbox already has a parent actor.') from None
        self._actor = stream

    def close(self):
        actor, self._actor = self._actor, None
        if actor is not None:
            try:
                if os.name == 'nt':
                    import msvcrt
                    actor.seek(0)
                    msvcrt.locking(actor.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(actor.fileno(), fcntl.LOCK_UN)
            finally:
                actor.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _owned(self):
        if self._actor is None:
            raise w.ProtocolError('Mailbox actor is closed.')

    def _register_installation(self):
        descriptor = self.installation
        with self.collection.connect() as connection:
            connection.execute('''INSERT INTO m02_document_broker_installations
                (installation_id,broker_id,parent_id,storage_root_id,daemon_id,policy_sha256,host_manifest_sha256,
                 receipt_key_id,journal_generation,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(installation_id) DO NOTHING''', tuple(descriptor[key] for key in
                ('installationId', 'brokerId', 'parentId', 'storageRootId', 'daemonId', 'policySha256',
                 'hostManifestSha256', 'receiptKeyId', 'journalGeneration')) + (Jsonb(descriptor), c.digest(descriptor)))
            row = connection.execute('''SELECT body,body_sha256 FROM m02_document_broker_installations
                WHERE installation_id=%s''', (descriptor['installationId'],)).fetchone()
            if not row or row != (descriptor, c.digest(descriptor)):
                raise w.ProtocolError('Retained installation changed; explicit recovery required.')

    def _retain(self, raw, domain):
        return self.blobs.install((raw[offset:offset + self.blobs.CHUNK_LIMIT]
            for offset in range(0, len(raw), self.blobs.CHUNK_LIMIT)), access_domain=domain,
            byte_limit=w.MAX_CONTROL_BYTES, completion=lambda: True,
            expected_sha256=hashlib.sha256(raw).hexdigest(), deadline_monotonic=time.monotonic() + 2).blob.to_payload()

    def _read(self, ref, domain):
        with self.blobs.open_verified(BlobRef(ref['sha256'], ref['sizeBytes'], ref['accessDomainHash']),
                access_domain=domain, byte_limit=w.MAX_CONTROL_BYTES, deadline_monotonic=time.monotonic() + 2) as stream:
            return stream.read(w.MAX_CONTROL_BYTES + 1)

    def retain_command(self, intent, run, verb, body, command_id=None):
        self._owned()
        command_id = command_id or str(uuid4())
        request = w.make_request(installation_id=self.installation['installationId'],
            parent_id=self.installation['parentId'], command_id=command_id, verb=verb, run_id=run['runId'],
            dispatch_sha256=c.digest(intent), body=body, key=self.client.request_key)
        raw = w.canonical_bytes(request)
        domain = run['accessDomain']
        retained_release = verb == 'RELEASE' and 'retainedBasisRef' in intent.get('job', {})
        closing = never_started.is_close(verb, body)
        private_ref = None if retained_release else self._retain(raw, domain)
        base = {'format': 'M02_DOCUMENT_BROKER_COMMAND_V1', 'installationId': self.installation['installationId'],
            'commandId': command_id, 'projectId': intent['projectId'], 'dispatchId': intent['dispatchId'],
            'runId': run['runId'], 'verb': verb, 'requestSha256': w.digest(request),
            'privateRequestRef': private_ref, 'accessDomain': domain}
        transaction = (document_transaction(self.collection, intent['projectId'], retained=True)
                       if retained_release else self.collection.connect())
        with transaction as connection:
            if retained_release:
                # Acquire shared authority before creating private bytes. The
                # project and broker transaction locks follow the fsync.
                base['privateRequestRef'] = self._retain(raw, domain)
            locked = self.collection._lock(connection, intent['projectId']) if verb == 'RELEASE' or closing else None
            connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                               ('M02_DOCUMENT_BROKER:' + self.installation['installationId'],))
            if self.collection.execution_dispatch(connection, intent['projectId'], intent['dispatchId']) != intent:
                raise w.ProtocolError('Exact committed document dispatch required.')
            retained_run = connection.execute('''SELECT body,body_sha256 FROM m02_supervisor_runs
                WHERE project_id=%s AND dispatch_id=%s AND run_id=%s''',
                (intent['projectId'], intent['dispatchId'], run['runId'])).fetchone()
            if retained_run != (run, c.digest(run)):
                raise w.ProtocolError('Exact committed supervisor run required.')
            previous = connection.execute('''SELECT body,body_sha256 FROM m02_document_broker_commands
                WHERE installation_id=%s AND command_id=%s''', (self.installation['installationId'], command_id)).fetchone()
            if previous:
                candidate = dict(base, commandSequence=previous[0]['commandSequence'])
                if previous != (candidate, c.digest(candidate)):
                    raise w.ProtocolError('Command ID reuse changes immutable original bytes.')
                return previous[0]
            if closing:
                self._check_never_started_admission(connection, locked, intent, base, request)
            if verb == 'RELEASE':
                snapshot = self.collection.document_snapshot(connection, intent, locked)
                row = snapshot['workRow']
                if not (row[1] == 'RUNNING' and row[3] == intent['assignmentGeneration'] and row[6] is True
                        and str(row[7]) == intent['attemptId'] and row[8] == intent['workerIdentity']):
                    raise w.ProtocolError('Current assignment fenced before durable RELEASE intent.')
                child = connection.execute('''SELECT body,body_sha256 FROM m02_supervisor_receipts
                    WHERE project_id=%s AND dispatch_id=%s AND kind='CHILD_BOUND' ''',
                    (intent['projectId'], intent['dispatchId'])).fetchone()
                evidence = child[0].get('evidence', {}) if child else {}
                if (not child or child[1] != c.digest(child[0]) or child[1] != body['childBoundReceiptSha256']
                        or evidence.get('format') != 'M02_DOCUMENT_CHILD_BOUND_V1'
                        or evidence.get('runId') != run['runId']
                        or evidence.get('createdReceiptRef') != {'sha256': body['createdReceiptSha256']}
                        or hashlib.sha256(body['permit'].encode('ascii')).hexdigest() != run['permitSha256']):
                    raise w.ProtocolError('RELEASE requires exact committed CHILD_BOUND and original permit.')
            number = connection.execute('''SELECT COALESCE(MAX((body->>'commandSequence')::bigint),0)+1
                FROM m02_document_broker_commands WHERE installation_id=%s''', (self.installation['installationId'],)).fetchone()[0]
            record = dict(base, commandSequence=number)
            connection.execute('''INSERT INTO m02_document_broker_commands
                (installation_id,command_id,project_id,dispatch_id,run_id,verb,request_sha256,private_request_ref,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''', tuple(record[key] for key in
                ('installationId', 'commandId', 'projectId', 'dispatchId', 'runId', 'verb', 'requestSha256'))
                + (Jsonb(base['privateRequestRef']), Jsonb(record), c.digest(record)))
        self._requests[command_id] = (c.digest(record), deepcopy(request))
        return record

    def _check_never_started_admission(self, connection, locked, intent, command, request):
        project, dispatch = intent['projectId'], intent['dispatchId']
        if (locked[0]['status'] != 'READY' or 'retainedBasisRef' not in intent.get('job', {})):
            c.fail('NEVER_STARTED_AUTHORITY_HOLD', 'Exact retained execution required for closure.', 409)
        body = request['body']
        basis = body[never_started.CLEANUP] if request['verb'] == 'STOP' else body
        result = self.collection.execution_result(connection, project, dispatch)
        if (not result or result.get('format') != 'M02_DOCUMENT_DISPATCH_RESULT_V1'
                or result.get('projectId') != project or result.get('dispatchId') != dispatch
                or result.get('reasonCode') != never_started.UNKNOWN
                or result.get('admitted') is not False or result.get('historical') is not True
                or not {'checkpointRef', 'completionSha256'} <= result.keys()
                or result['checkpointRef'] is not None or result['completionSha256'] is not None
                or c.digest(result) != basis['sqlReceiptSha256']):
            c.fail('NEVER_STARTED_UNKNOWN_HOLD', 'Exact historical no-output result required.', 409)
        occupied_material = connection.execute('''SELECT EXISTS (
            SELECT 1 FROM m02_document_completions WHERE project_id=%s AND dispatch_id=%s
            UNION ALL
            SELECT 1 FROM m02_document_checkpoints WHERE project_id=%s AND dispatch_id=%s)''',
            (project, dispatch, project, dispatch)).fetchone()
        if occupied_material != (False,):
            c.fail('NEVER_STARTED_OUTPUT_HOLD', 'Completion or checkpoint preserves occupancy.', 409)
        counts = self._close_attempts(connection, command)
        if counts.get('RELEASE'):
            c.fail('NEVER_STARTED_RELEASE_HOLD', 'Retained RELEASE preserves occupancy.', 409)
        if not self._ack_attempt_allowed(request, counts):
            c.fail('NEVER_STARTED_ACK_ATTEMPT_HOLD', 'Only the original ACK and one bound retry are admitted.', 409)
        if not self._close_evidence(connection, command, request):
            c.fail('NEVER_STARTED_PROOF_HOLD', 'Exact prior broker evidence required.', 409)

    def _close_attempts(self, connection, command, before_command=None):
        return dict(connection.execute('''SELECT verb,count(*) FROM m02_document_broker_commands
            WHERE installation_id=%s AND project_id=%s AND dispatch_id=%s AND run_id=%s
              AND verb IN ('RELEASE','ACK_NEVER_STARTED')
              AND (%s::bigint IS NULL OR (body->>'commandSequence')::bigint < %s)
            GROUP BY verb''', (command['installationId'], command['projectId'], command['dispatchId'],
                               command['runId'], before_command, before_command)).fetchall())

    @staticmethod
    def _ack_attempt_allowed(request, counts):
        if request['verb'] != never_started.ACK:
            return True
        prior = 0 if request['body']['previousHoldReceiptSha256'] is None else 1
        return counts.get(never_started.ACK, 0) == prior

    def _close_evidence(self, connection, command, request, before_sequence=None):
        verb, body = request['verb'], request['body']
        references = never_started.references(verb, body)
        rows = connection.execute('''SELECT c.body,c.body_sha256,r.body,r.body_sha256
            FROM m02_document_broker_receipts r JOIN m02_document_broker_commands c USING(installation_id,command_id)
            WHERE r.installation_id=%s AND r.project_id=%s AND r.dispatch_id=%s AND r.run_id=%s
              AND r.receipt_sha256=ANY(%s::text[])
              AND (%s::bigint IS NULL OR r.journal_sequence < %s)''',
            (command['installationId'], command['projectId'], command['dispatchId'], command['runId'],
             references, before_sequence, before_sequence)).fetchall()
        linked = {}
        for row in rows:
            prior_command = self._checked(row[:2])
            prior_record = self._checked(row[2:])
            prior_id = prior_command['commandId']
            prior_request, prior_receipt = self._requests.get(prior_id), self._receipts.get(prior_id)
            if (prior_request is None or prior_request[0] != c.digest(prior_command)
                    or prior_receipt is None or prior_receipt[0] != c.digest(prior_record)
                    or prior_receipt[1]['sha256'] != prior_record['receiptSha256']):
                return False
            linked[prior_record['receiptSha256']] = (prior_request[1], prior_receipt[1])
        return never_started.evidence_matches(verb, body, linked.get)

    def _check_close_history(self, command, request, sequence):
        if not never_started.is_close(request['verb'], request['body']):
            return
        with self.collection.connect() as connection:
            counts = self._close_attempts(connection, command, command['commandSequence'])
            if (counts.get('RELEASE') or not self._ack_attempt_allowed(request, counts)
                    or not self._close_evidence(connection, command, request, sequence)):
                raise w.ProtocolError('Retained never-started closure history differs.')

    @staticmethod
    def _checked(row):
        if not row or c.digest(row[0]) != row[1]:
            raise w.ProtocolError('Retained broker history integrity failed.')
        return row[0]

    @staticmethod
    def _receipt_index(receipt):
        return {'state': receipt['state'], 'requestSha256': receipt['requestSha256'],
                'metadataSha256': receipt['body'].get('metadataSha256'),
                'terminalProof': receipt['body'].get('terminalProof')}

    def _check_receipt_index(self, record, receipt):
        if any(record.get(key) != value for key, value in self._receipt_index(receipt).items()):
            raise w.ProtocolError('Indexed lifecycle proof differs from authenticated private receipt.')

    def _command(self, command):
        self._owned()
        with self.collection.connect() as connection:
            retained = self._checked(connection.execute('''SELECT body,body_sha256 FROM m02_document_broker_commands
                WHERE installation_id=%s AND command_id=%s''', (self.installation['installationId'], command['commandId'])).fetchone())
        if retained != command:
            raise w.ProtocolError('Exact committed command required.')
        return retained

    def request(self, command):
        command = self._command(command)
        return self._request_from_record(command)

    def _request_from_record(self, command):
        """The caller has just reopened the immutable SQL wrapper."""
        cached = self._requests.get(command['commandId'])
        if cached is not None:
            if cached[0] != c.digest(command):
                raise w.ProtocolError('Authenticated command cache differs from immutable SQL wrapper.')
            return deepcopy(cached[1])
        raw = self._read(command['privateRequestRef'], command['accessDomain'])
        request = w.verify_request(raw, self.client.request_key)
        with self.collection.connect() as connection:
            intent = self.collection.execution_dispatch(connection, command['projectId'], command['dispatchId'])
        if (w.digest(request) != command['requestSha256'] or w.canonical_bytes(request) != raw
                or not intent or request['dispatchSha256'] != c.digest(intent)
                or any(request[a] != command[b] for a, b in
                       (('installationId', 'installationId'), ('commandId', 'commandId'), ('runId', 'runId'), ('verb', 'verb')))):
            raise w.ProtocolError('Retained private request differs from SQL command.')
        self._requests[command['commandId']] = (c.digest(command), deepcopy(request))
        return request

    def control_command(self, intent, run, verb=None, *, pending=False):
        """One indexed control lookup; STOP never waits for a whole run replay."""
        self._owned()
        with self.collection.connect() as connection:
            row = connection.execute('''SELECT c.body,c.body_sha256 FROM m02_document_broker_commands c
                LEFT JOIN m02_document_broker_receipts r USING(installation_id,command_id)
                WHERE c.installation_id=%s AND c.project_id=%s AND c.dispatch_id=%s AND c.run_id=%s
                  AND (%s::text IS NULL OR c.verb=%s) AND (%s=false OR r.command_id IS NULL)
                ORDER BY (c.body->>'commandSequence')::bigint LIMIT 1''',
                (self.installation['installationId'], intent['projectId'], intent['dispatchId'], run['runId'], verb, verb, pending)).fetchone()
        return self._checked(row) if row else None

    def terminal_receipt(self, intent, run):
        self._owned()
        with self.collection.connect() as connection:
            row = connection.execute('''SELECT r.body,r.body_sha256,c.body,c.body_sha256
                FROM m02_document_broker_receipts r JOIN m02_document_broker_commands c USING(installation_id,command_id)
                WHERE r.installation_id=%s AND r.project_id=%s AND r.dispatch_id=%s AND r.run_id=%s
                  AND r.body->'terminalProof' IS NOT NULL AND r.body->'terminalProof'<>'null'::jsonb
                  AND c.verb <> 'ACK_NEVER_STARTED'
                ORDER BY r.journal_sequence LIMIT 1''',
                (self.installation['installationId'], intent['projectId'], intent['dispatchId'], run['runId'])).fetchone()
        if row is None:
            return None
        record, command = self._checked(row[:2]), self._checked(row[2:])
        return self._receipt_from_record(record, command)

    def verified_history(self, intent, run):
        """Authenticate at most four new entries, retaining progress per entry.

        A complete result is rooted in the zero-anchor chain and immutable SQL
        wrapper digests. Restart rebuilds it from SQL; caller data never seeds
        this cache. The supervisor rechecks the wrapper list under its SQL lock.
        """
        self._owned()
        key = (intent['projectId'], intent['dispatchId'], run['runId'])
        history = self._histories.setdefault(key, {'cursor': 0, 'entries': []})
        with self.collection.connect() as connection:
            rows = connection.execute('''SELECT c.body,c.body_sha256,r.body,r.body_sha256
                FROM m02_document_broker_commands c LEFT JOIN m02_document_broker_receipts r USING(installation_id,command_id)
                WHERE c.installation_id=%s AND c.project_id=%s AND c.dispatch_id=%s AND c.run_id=%s
                  AND (c.body->>'commandSequence')::bigint>%s
                ORDER BY (c.body->>'commandSequence')::bigint LIMIT 4''',
                (self.installation['installationId'], *key, history['cursor'])).fetchall()
        for row in rows:
            command = self._checked(row[:2])
            request = self._request_from_record(command)
            if row[2] is None:
                return None
            receipt = self._receipt_from_record(self._checked(row[2:]), command, request=request)
            if receipt is None:
                return None
            # An interruption before this atomic assignment just repeats one
            # authenticated entry; it never starts the already checked prefix.
            history = {'cursor': command['commandSequence'],
                       'entries': history['entries'] + [(command, request, receipt)]}
            self._histories[key] = history
        if len(rows) == 4:
            return None
        entries = history['entries']
        commands = [entry[0] for entry in entries]
        requests = [entry[1] for entry in entries]
        receipts = [entry[2] for entry in entries]
        return deepcopy({'run': run, 'commands': commands, 'requests': requests, 'receipts': receipts,
            'prepare': next((value for value in requests if value['verb'] == 'PREPARE'), None),
            'created': next((value for value in receipts if value['state'] == 'CREATED'), None),
            'terminals': [receipt for request, receipt in zip(requests, receipts)
                          if request['verb'] != never_started.ACK and receipt['body'].get('terminalProof')]})

    def commands(self, intent, run):
        self._owned()
        with self.collection.connect() as connection:
            rows = connection.execute('''SELECT body,body_sha256 FROM m02_document_broker_commands
                WHERE installation_id=%s AND project_id=%s AND dispatch_id=%s AND run_id=%s
                ORDER BY (body->>'commandSequence')::bigint''',
                (self.installation['installationId'], intent['projectId'], intent['dispatchId'], run['runId'])).fetchall()
        return [self._checked(row) for row in rows]

    def submit_once(self, command):
        request = self.request(command)
        # One outstanding command installation-wide preserves contiguous receipt import.
        with self.collection.connect() as connection:
            earlier = connection.execute('''SELECT c.command_id FROM m02_document_broker_commands c
                LEFT JOIN m02_document_broker_receipts r USING(installation_id,command_id)
                WHERE c.installation_id=%s AND (c.body->>'commandSequence')::bigint<%s
                  AND r.command_id IS NULL LIMIT 1''', (self.installation['installationId'], command['commandSequence'])).fetchone()
        if earlier:
            return False
        self.client.submit_once(w.canonical_bytes(request))
        return True

    def _receipt_rows(self, *, after=0, limit=None):
        with self.collection.connect() as connection:
            return connection.execute('''SELECT r.body,r.body_sha256,c.body,c.body_sha256
                FROM m02_document_broker_receipts r JOIN m02_document_broker_commands c USING(installation_id,command_id)
                WHERE r.installation_id=%s AND r.journal_sequence>%s ORDER BY r.journal_sequence LIMIT %s''',
                (self.installation['installationId'], after, limit)).fetchall()

    def restore_receipts(self):
        self._owned()
        number, previous, retained = 0, w.ZERO_SHA256, {}
        for row in self._receipt_rows():
            record, command = self._checked(row[:2]), self._checked(row[2:])
            request = self._request_from_record(command)
            raw = self._read(record['privateReceiptRef'], command['accessDomain'])
            receipt = w.verify_receipt(raw, self.client.receipt_key, request=request, sequence=number + 1, previous_sha256=previous)
            self._check_receipt_index(record, receipt)
            if (receipt['brokerId'] != self.installation['brokerId'] or receipt['sha256'] != record['receiptSha256']
                    or receipt['journalSequence'] != record['journalSequence'] or receipt['previousReceiptSha256'] != record['previousSha256']):
                raise w.ProtocolError('Retained receipt chain identity differs.')
            self._check_close_history(command, request, receipt['journalSequence'])
            number, previous = receipt['journalSequence'], receipt['sha256']
            retained[number] = previous
            self._receipts[command['commandId']] = (c.digest(record), deepcopy(receipt))
        with self.collection.connect() as connection:
            head = connection.execute('''SELECT journal_sequence,receipt_sha256 FROM m02_document_broker_heads
                WHERE installation_id=%s''', (self.installation['installationId'],)).fetchone()
        if head != ((number, previous) if number else None):
            raise w.ProtocolError('Retained receipt head differs from complete chain.')
        self.client.restore_receipt_chain(retained)
        return {'journalSequence': number, 'receiptSha256': previous}

    def reconcile_receipts(self):
        """Repair one committed tail page after commit-before-memory interruption."""
        self._owned()
        for row in self._receipt_rows(after=self.client.sequence, limit=4):
            record, command = self._checked(row[:2]), self._checked(row[2:])
            request = self._request_from_record(command)
            raw = self._read(record['privateReceiptRef'], command['accessDomain'])
            receipt = w.verify_receipt(raw, self.client.receipt_key, request=request,
                sequence=self.client.sequence + 1, previous_sha256=self.client.previous_sha256)
            self._check_receipt_index(record, receipt)
            if (receipt['sha256'] != record['receiptSha256'] or receipt['brokerId'] != self.installation['brokerId']
                    or receipt['journalSequence'] != record['journalSequence']
                    or receipt['previousReceiptSha256'] != record['previousSha256']):
                raise w.ProtocolError('Committed tail differs from authenticated receipt chain.')
            self._check_close_history(command, request, receipt['journalSequence'])
            self.client._accept(raw, request)
            self._receipts[command['commandId']] = (c.digest(record), deepcopy(receipt))

    def _receipt_from_record(self, record, command, *, request=None):
        if record['journalSequence'] > self.client.sequence:
            self.reconcile_receipts()
        if record['journalSequence'] > self.client.sequence:
            return None
        cached = self._receipts.get(command['commandId'])
        if cached is not None:
            if cached[0] != c.digest(record):
                raise w.ProtocolError('Authenticated receipt cache differs from immutable SQL wrapper.')
            receipt = deepcopy(cached[1])
        else:
            raw = self._read(record['privateReceiptRef'], command['accessDomain'])
            receipt = w.verify_receipt(raw, self.client.receipt_key,
                request=request or self._request_from_record(command))
            self._check_receipt_index(record, receipt)
            self._receipts[command['commandId']] = (c.digest(record), deepcopy(receipt))
        if receipt['sha256'] != record['receiptSha256'] or self.client.retained.get(receipt['journalSequence']) != receipt['sha256']:
            raise w.ProtocolError('Receipt outside authenticated retained chain.')
        return receipt

    def receipt(self, command):
        command = self._command(command)
        with self.collection.connect() as connection:
            row = connection.execute('''SELECT body,body_sha256 FROM m02_document_broker_receipts
                WHERE installation_id=%s AND command_id=%s''', (self.installation['installationId'], command['commandId'])).fetchone()
        if row is None:
            return None
        record = self._checked(row)
        return self._receipt_from_record(record, command)

    def receipts(self, intent, run):
        return [receipt for command in self.commands(intent, run) if (receipt := self.receipt(command)) is not None]

    def poll_once(self, command):
        old = self.receipt(command)
        if old is not None:
            raw = self.client.poll_once(w.canonical_bytes(self.request(command)))
            if raw is not None:
                with self.collection.connect() as connection:
                    record = self._checked(connection.execute('''SELECT body,body_sha256 FROM m02_document_broker_receipts
                        WHERE installation_id=%s AND command_id=%s''',
                        (self.installation['installationId'], command['commandId'])).fetchone())
                if raw != self._read(record['privateReceiptRef'], command['accessDomain']):
                    raise w.ProtocolError('Duplicate receipt changed retained exact bytes.')
            return old
        request = self.request(command)
        raw = self.client.poll_once(w.canonical_bytes(request))
        if raw is None:
            return None
        receipt = w.verify_receipt(raw, self.client.receipt_key, request=request,
            sequence=self.client.sequence + 1, previous_sha256=self.client.previous_sha256)
        if receipt['brokerId'] != self.installation['brokerId']:
            raise w.ProtocolError('Broker identity differs.')
        self._check_close_history(command, request, receipt['journalSequence'])
        private_ref = self._retain(raw, command['accessDomain'])
        record = {'format': 'M02_DOCUMENT_BROKER_RECEIPT_V1', 'installationId': receipt['installationId'],
            'journalSequence': receipt['journalSequence'], 'commandId': receipt['commandId'],
            'projectId': command['projectId'], 'dispatchId': command['dispatchId'], 'runId': receipt['runId'],
            'receiptSha256': receipt['sha256'], 'previousSha256': receipt['previousReceiptSha256'],
            'privateReceiptRef': private_ref, **self._receipt_index(receipt)}
        with self.collection.connect() as connection:
            connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',
                               ('M02_DOCUMENT_BROKER:' + self.installation['installationId'],))
            head = connection.execute('''SELECT journal_sequence,receipt_sha256 FROM m02_document_broker_heads
                WHERE installation_id=%s''', (self.installation['installationId'],)).fetchone()
            if head != ((self.client.sequence, self.client.previous_sha256) if self.client.sequence else None):
                raise w.ProtocolError('Receipt head changed during private retention.')
            connection.execute('''INSERT INTO m02_document_broker_receipts
                (installation_id,journal_sequence,command_id,project_id,dispatch_id,run_id,receipt_sha256,
                 previous_sha256,private_receipt_ref,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                tuple(record[key] for key in ('installationId', 'journalSequence', 'commandId', 'projectId', 'dispatchId',
                    'runId', 'receiptSha256', 'previousSha256')) + (Jsonb(private_ref), Jsonb(record), c.digest(record)))
            connection.execute('''INSERT INTO m02_document_broker_heads(installation_id,journal_sequence,receipt_sha256)
                VALUES(%s,%s,%s) ON CONFLICT(installation_id) DO UPDATE SET
                journal_sequence=excluded.journal_sequence,receipt_sha256=excluded.receipt_sha256''',
                (record['installationId'], record['journalSequence'], record['receiptSha256']))
        self.client._accept(raw, request)  # Only advance memory AFTER durable SQL commit.
        self._receipts[command['commandId']] = (c.digest(record), deepcopy(receipt))
        return receipt
