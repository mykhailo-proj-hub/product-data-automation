"""Incremental installed-document backend for the existing supervisor queue."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import os
import stat
import time

from . import contracts as c
from . import document_broker_protocol as w
from . import document_never_started as never_started
from . import document_runtime_contract as contract
from .blobs import BlobError, BlobRef
from .document_stop import child_bound, verify_stop
from .physical_stop import receipt_id
from .document_model import DocumentError


class DocumentBackend:
    def __init__(self, coordinator, supervisor_store, broker_store, *, finish_never_started=None):
        self.coordinator, self.supervisor, self.broker = coordinator, supervisor_store, broker_store
        self.finish_never_started = finish_never_started

    def start(self, prepared, permit, run):
        intent = prepared['intent']
        if (run['runId'] is None or run['dispatchId'] != intent['dispatchId']
                or run['hostBootId'] != self.broker.installation['linuxBootId']):
            raise w.ProtocolError('Original admitted Linux run identity required.')
        if permit is not None and hashlib.sha256(permit.encode('ascii')).hexdigest() != run['permitSha256']:
            raise w.ProtocolError('Release permit differs from original SQL run.')
        context = self.coordinator.document_context(prepared, permit)
        template = {key: value for key, value in context.items() if key != 'permit'}
        return {'prepared': prepared, 'intent': intent, 'run': run, 'permit': permit, 'template': template}

    @staticmethod
    def _pending(reason=None):
        return {'state': 'PENDING', 'reason': reason}

    def _issue(self, state, verb, body):
        command = self.broker.retain_command(state['intent'], state['run'], verb, body)
        self.broker.submit_once(command)
        return self._pending()

    def close(self, state):
        for reader in state.pop('inputReaders', {}).values():
            if reader.get('context') is not None:
                reader['context'].__exit__(None, None, None)
            else:
                reader['stream'].close()

    @staticmethod
    def _retained(state):
        return 'retainedBasisRef' in state['template']['job']

    def _input(self, state, artifact, offset, length):
        prepared = state['prepared']
        if artifact == 'INVENTORY':
            if 'inventoryBytes' not in state:
                state['inventoryBytes'] = w.canonical_bytes(prepared['inventoryBundle'])
            raw = state['inventoryBytes']
            return raw[offset:offset + length]
        ref = prepared['inputRef']
        readers = state.setdefault('inputReaders', {})
        reader = readers.get(artifact)
        if reader is None:
            # Pin the already admitted private descriptor. Hash the stream once
            # incrementally; broker SEAL_INPUT independently verifies its entire
            # copied artifact before create/release. No whole-PDF hash per chunk.
            context = None
            if self._retained(state):
                # The coordinator opens PROCESS authority in a fresh snapshot.
                # No retained authority is converted to a host path or HTTP grant.
                context = self.coordinator.document_process_input(prepared)
                stream = context.__enter__()
            else:
                path = self.coordinator.blobs._path(BlobRef(ref['sha256'], ref['sizeBytes'], ref['accessDomainHash']),
                    prepared['accessDomain'], w.MAX_INPUT_BYTES)
                fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0))
                stream = os.fdopen(fd, 'rb')
                metadata = os.fstat(stream.fileno())
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != ref['sizeBytes']:
                    stream.close()
                    raise w.ProtocolError('Retained private input descriptor changed.')
            reader = {'stream': stream, 'context': context,
                      'verified': (0, hashlib.sha256()), 'ref': dict(ref)}
            readers[artifact] = reader
        if reader['ref'] != ref:
            raise w.ProtocolError('Private input reference changed during upload.')
        position, actual = reader['verified']
        read_offset = min(position, offset)
        reader['stream'].seek(read_offset)
        data = reader['stream'].read(min(w.MAX_CHUNK_BYTES, ref['sizeBytes'] - read_offset))
        if len(data) != min(w.MAX_CHUNK_BYTES, ref['sizeBytes'] - read_offset):
            raise w.ProtocolError('Retained input descriptor was truncated.')
        if read_offset == position:
            digest = actual.copy()
            digest.update(data)
            # One atomic cursor+hash update survives an interruption between
            # reading bytes and retaining the corresponding SQL command.
            reader['verified'] = (position + len(data), digest)
            if position + len(data) == ref['sizeBytes'] and digest.hexdigest() != ref['sha256']:
                raise w.ProtocolError('Retained input aggregate digest changed.')
        if read_offset < offset:
            return None  # Rebuild one prefix chunk per recovery tick.
        return data[:length]

    def _bound(self, state, prepare, created, terminal=None):
        if created is not None:
            evidence = child_bound(self.broker.installation, prepare, created, state['run'],
                                   test_installation_id=self.broker.test_installation_id)
        elif terminal and terminal['body'].get('terminalProof', {}).get('createIntent') is False:
            evidence = {'format': 'M02_DOCUMENT_NO_CHILD_BOUND_V1', 'runId': state['run']['runId'],
                'installationRef': {'installationId': self.broker.installation['installationId'],
                                    'sha256': w.digest(self.broker.installation)},
                'prepareRequestSha256': w.digest(prepare), 'brokerReceiptSha256': terminal['sha256']}
        else:
            return None
        self.supervisor.receipt(state['intent'], 'CHILD_BOUND', evidence)
        bound = self.supervisor.document_child_bound(state['intent'])
        if bound is None or bound.get('evidence') != evidence:
            raise w.ProtocolError('Committed CHILD_BOUND could not be reopened exactly.')
        return bound

    def _stop(self, state, prepare, terminal, created, requests):
        bound = self._bound(state, prepare, created, terminal)
        pure = verify_stop(self.broker.installation, prepare, terminal, state['run'], bound,
                           commands=requests, created_receipt=created, test_installation_id=self.broker.test_installation_id)
        closure = dict(pure, childReceiptId=receipt_id(bound))
        isolated = self.supervisor.receipt(state['intent'], 'ISOLATED',
            {'format': 'M02_DOCUMENT_ISOLATED_V1', 'closure': closure})
        closure = dict(closure, isolationReceiptId=receipt_id(isolated))
        self.supervisor.record_document_stop(state['intent'], state['run'], closure)
        return closure

    def step(self, state, clock, stop_reason=None):
        try:
            return self._step(state, clock, stop_reason)
        except c.CollectionError as error:
            if error.code == 'RETAINED_DOCUMENT_AUTHORITY_BUSY' and self._retained(state):
                return self._pending(error.code)
            raise

    def _close_never_started(self, state, history, terminal_result):
        pairs = list(zip(history['requests'], history['receipts']))
        stop = next((receipt for request, receipt in pairs
                     if request['verb'] == 'STOP' and never_started.CLEANUP not in request['body']
                     and receipt['state'] == 'TERMINAL'
                     and receipt['body'].get('terminalProof', {}).get('format') == never_started.NO_START
                     and 'outputSha256' not in receipt['body']), None)
        if stop is None:
            return self._issue(state, 'STOP', {'reason': 'NEVER_STARTED_RECONCILE'})
        result = state.get('neverStartedResult')
        if result is None:
            result = self.finish_never_started(state['prepared'], terminal_result, run=state['run'])
            state['neverStartedResult'] = result
        state['neverStartedClosing'] = True
        outcome = dict(terminal_result, neverStartedOutcome='NOT_MEASURED')
        base = {'stopReceiptSha256': stop['sha256'], 'sqlReceiptSha256': w.digest(result)}
        cleanup = next((receipt for request, receipt in reversed(pairs)
                        if request['verb'] == 'STOP' and request['body'].get(never_started.CLEANUP) == base), None)
        if cleanup is None:
            try:
                return self._issue(state, 'STOP', {'reason': 'NEVER_STARTED_RECONCILE',
                                                  never_started.CLEANUP: base})
            except c.CollectionError as error:
                if not (error.status == 409 and error.code.startswith('NEVER_STARTED_')):
                    raise
                return dict(outcome, neverStartedReason=error.code)
        if cleanup['state'] != 'TERMINAL' or cleanup['body'].get('containerAbsent') is not True:
            return dict(outcome, neverStartedReason=cleanup['body'].get('holdReason', 'NEVER_STARTED_CLEANUP_HOLD'))
        last_ack = next(((request, receipt) for request, receipt in reversed(pairs)
                         if request['verb'] == never_started.ACK), None)
        previous = None
        if last_ack is not None:
            last_request, last_receipt = last_ack
            if last_receipt['state'] == never_started.ACK and last_receipt['body'].get('containerAbsent') is True:
                return dict(outcome, neverStartedReason='NEVER_STARTED_CONFIRMED')
            if (last_receipt['state'] != 'COMMAND_REJECTED'
                    or last_receipt['body'].get('neverStartedAckHold') is not True
                    or last_request['body']['previousHoldReceiptSha256'] is not None):
                return dict(outcome, neverStartedReason=last_receipt['body'].get('holdReason', 'NEVER_STARTED_ACK_HOLD'))
            previous = last_receipt['sha256']
        try:
            return self._issue(state, never_started.ACK,
                dict(base, cleanupReceiptSha256=cleanup['sha256'], previousHoldReceiptSha256=previous))
        except c.CollectionError as error:
            if not (error.status == 409 and error.code.startswith('NEVER_STARTED_')):
                raise
            return dict(outcome, neverStartedReason=error.code)

    def _step(self, state, clock, stop_reason):
        """Progress at most one immutable command, input chunk or output chunk.

        SQL is the recovery cursor. Missing/rejected/ambiguous commands never
        produce terminal success or release occupancy. The supervisor can keep
        servicing due HTTP heartbeats between calls.
        """
        intent, run, prepared = state['intent'], state['run'], state['prepared']
        installation = self.broker.installation
        if state.get('neverStartedClosing'):
            stop_reason = stop_reason or 'NEVER_STARTED_RECONCILE'
        if clock['bootId'] != run['hostBootId'] or clock['bootId'] != installation['linuxBootId']:
            stop_reason = stop_reason or 'ORIGINAL_LINUX_CLOCK_UNAVAILABLE'
        deadline = datetime.fromisoformat(run['deadlineAt'].replace('Z', '+00:00'))
        if (datetime.now(timezone.utc) >= deadline
                or clock['monotonicMilliseconds'] >= run['deadlineMonotonicMilliseconds']):
            stop_reason = stop_reason or 'ORIGINAL_DEADLINE_EXPIRED'
        if self._retained(state) and not stop_reason:
            try:
                allowed = self.coordinator.document_release_allowed(prepared, clock)
            except BaseException:
                self.close(state)
                raise
            if not allowed:
                stop_reason = 'CURRENT_DOCUMENT_AUTHORITY_FENCED'
        if stop_reason and self._retained(state):
            self.close(state)
        pending = self.broker.control_command(intent, run, pending=True)
        if pending is not None:
            receipt = self.broker.poll_once(pending)
            if receipt is None:
                if (stop_reason and self._retained(state)
                        and pending['verb'] in {'PREPARE', 'UPLOAD_CHUNK', 'SEAL_INPUT', 'RELEASE'}):
                    # The committed outbox does not prove whether publication
                    # happened. Replaying can release bytes or launch after a
                    # revoke; absence cannot certify cancellation or child stop.
                    return self._pending('RETAINED_COMMAND_OUTCOME_UNKNOWN_STOP_BLOCKED')
                self.broker.submit_once(pending)  # Byte-identical replay, including after restart.
            return self._pending('AWAITING_RETAINED_RECEIPT')
        if stop_reason:
            self.close(state)
            prepare_command = self.broker.control_command(intent, run, 'PREPARE')
            if prepare_command is None:
                return self._pending('NO_TRUSTED_NEVER_PREPARED_PROOF')
            if self.broker.terminal_receipt(intent, run) is None:
                if self.broker.control_command(intent, run, 'STOP') is None:
                    return self._issue(state, 'STOP', {'reason': stop_reason})
                return self._issue(state, 'STATUS', {'outputIndex': None})
        history = self.broker.verified_history(intent, run)
        if history is None:
            return self._pending('AUTHENTICATING_BOUNDED_HISTORY')
        commands, requests, receipts = history['commands'], history['requests'], history['receipts']
        prepare = history['prepare']
        if prepare is None:
            if stop_reason or state['permit'] is None:
                return self._pending('NO_TRUSTED_NEVER_PREPARED_PROOF')
            if clock['bootId'] != intent['hostBootId']:
                return self._pending('ORIGINAL_LINUX_CLOCK_UNAVAILABLE')
            job = state['template']['job']
            inventory = None
            if prepared.get('inventoryBundle') is not None:
                raw = w.canonical_bytes(prepared['inventoryBundle'])
                inventory = {'sha256': hashlib.sha256(raw).hexdigest(), 'sizeBytes': len(raw),
                             'bundleSha256': w.digest(prepared['inventoryBundle'])}
            return self._issue(state, 'PREPARE', {'childContextTemplate': state['template'],
                'permitSha256': run['permitSha256'], 'inputSha256': job['inputBlob']['sha256'],
                'inputSizeBytes': job['inputBlob']['sizeBytes'], 'operation': intent['operation'],
                'parentObservedMonotonicMilliseconds': clock['monotonicMilliseconds'], 'inventoryInput': inventory})
        # Original PREPARE is immutable. Compare its admitted template after recovery.
        if prepare['body']['childContextTemplate'] != state['template']:
            raise w.ProtocolError('Recovery changed original launch template.')
        # Keep the first terminal proof as immutable stop identity. Later output
        # STATUS receipts extend the chain, not the already committed stop.
        terminal = next(iter(history['terminals']), None)
        created = history['created']
        if terminal is not None:
            self.close(state)
            if 'stopClosure' not in state:
                state['stopClosure'] = self._stop(state, prepare, terminal, created, requests)
            closure = state['stopClosure']
            body = terminal['body']
            if 'outputSha256' not in body:
                outcome = {'state': 'TERMINAL', 'completion': None, 'completionRef': None,
                           'stopClosure': closure, 'accounting': None}
                if (self.finish_never_started is not None
                        and body.get('terminalProof', {}).get('format') == never_started.NO_START
                        and self._retained(state)):
                    return self._close_never_started(state, history, outcome)
                return outcome
            w.sha256(body['outputSha256'])
            w.integer(body.get('outputSizeBytes'), 1, min(w.MAX_OUTPUT_BYTES, installation['maxOutputBytes']))
            descriptor = (body['outputSha256'], body['outputSizeBytes'])
            output_state = state.setdefault('outputState', {'descriptor': descriptor, 'raw': b'', 'chunks': 0})
            if output_state['descriptor'] != descriptor:
                raise w.ProtocolError('Original terminal output descriptor changed.')
            output = output_state['raw']
            output_pairs = [(request, receipt) for request, receipt in zip(requests, receipts)
                            if request['verb'] == 'STATUS' and request['body']['outputIndex'] is not None
                            and receipt['state'] not in ('COMMAND_REJECTED', 'REJECTED')]
            if output_state['chunks'] < len(output_pairs):
                request, receipt = output_pairs[output_state['chunks']]
                value = receipt['body']
                if value.get('outputSha256') != body['outputSha256'] or value.get('outputSizeBytes') != body['outputSizeBytes']:
                    raise w.ProtocolError('Output receipt descriptor changed.')
                chunk = w.exact(value.get('outputChunk'), {'index', 'data', 'sha256'})
                if type(chunk['index']) is not int or chunk['index'] != len(output) // w.MAX_CHUNK_BYTES:
                    raise w.ProtocolError('Output chunk sequence differs.')
                data = w.chunk_bytes(chunk)
                remaining = body['outputSizeBytes'] - len(output)
                if len(data) != min(w.MAX_CHUNK_BYTES, remaining):
                    raise w.ProtocolError('Output chunk length differs from immutable descriptor.')
                state['outputState'] = {'descriptor': descriptor, 'raw': output + data, 'chunks': output_state['chunks'] + 1}
                return self._pending('VERIFYING_RETAINED_OUTPUT_CHUNK')
            if len(output) < body['outputSizeBytes']:
                return self._issue(state, 'STATUS', {'outputIndex': len(output) // w.MAX_CHUNK_BYTES})
            if len(output) != body['outputSizeBytes'] or hashlib.sha256(output).hexdigest() != body['outputSha256']:
                raise w.ProtocolError('Output final hash/size differs.')
            raw = bytes(output)
            stored = self.coordinator.blobs.install((raw[offset:offset + self.coordinator.blobs.CHUNK_LIMIT]
                for offset in range(0, len(raw), self.coordinator.blobs.CHUNK_LIMIT)),
                access_domain=prepared['accessDomain'], byte_limit=w.MAX_OUTPUT_BYTES, completion=lambda: True,
                expected_sha256=body['outputSha256'], deadline_monotonic=time.monotonic() + 2)
            try:
                completion = contract.validate_document_completion(contract.decode_document_json(raw),
                    dispatch=intent, authority=prepared['authority'], composition=prepared['composition'])
            except DocumentError as error:
                return {'state': 'TERMINAL', 'completion': None, 'completionRef': stored.blob.to_payload(),
                        'stopClosure': closure, 'accounting': None, 'outputValidationError': error.code}
            return {'state': 'TERMINAL', 'completion': completion, 'completionRef': stored.blob.to_payload(),
                    'stopClosure': closure, 'accounting': completion['resourceReceipt']}
        outcomes = {'PREPARE': {'PREPARED', 'UPLOADING', 'CREATED', 'RELEASE_AUTHORIZED', 'STARTED', 'RUNNING'},
                    'UPLOAD_CHUNK': {'UPLOADING'}, 'SEAL_INPUT': {'CREATED'},
                    'RELEASE': {'RELEASE_AUTHORIZED', 'STARTED', 'RUNNING'}, 'ACK_RETAINED': {'ACK_RETAINED'},
                    never_started.ACK: {never_started.ACK}}
        rejected = any(receipt['state'] in ('COMMAND_REJECTED', 'REJECTED')
            or (request['verb'] in outcomes and receipt['state'] not in outcomes[request['verb']])
            for request, receipt in zip(requests, receipts))
        released = any(request['verb'] == 'RELEASE' and receipt['state'] in outcomes['RELEASE']
                       for request, receipt in zip(requests, receipts))
        if rejected:
            stop_reason = stop_reason or 'BROKER_COMMAND_REJECTED_RECONCILE'
        if state['permit'] is None and not released:
            stop_reason = stop_reason or 'UNRETAINED_RELEASE_PERMIT_AFTER_RECOVERY'
        if stop_reason:
            self.close(state)
            if any(request['verb'] == 'STOP' for request in requests):
                return self._issue(state, 'STATUS', {'outputIndex': None})
            return self._issue(state, 'STOP', {'reason': stop_reason})
        if created is not None:
            bound = self._bound(state, prepare, created)
            if not released:
                # Recheck current admission outside SQL immediately before the
                # durable RELEASE. Coordinator owns the live authority gate.
                if not self.coordinator.document_release_allowed(prepared, clock):
                    return self._issue(state, 'STOP', {'reason': 'CURRENT_DOCUMENT_AUTHORITY_FENCED'})
                return self._issue(state, 'RELEASE', {'permit': state['permit'],
                    'createdReceiptSha256': created['sha256'], 'childBoundReceiptSha256': c.digest(bound)})
            return self._issue(state, 'STATUS', {'outputIndex': None})
        artifacts = {'DOCUMENT': {'sha256': prepare['body']['inputSha256'], 'sizeBytes': prepare['body']['inputSizeBytes']},
                     'INVENTORY': prepare['body']['inventoryInput']}
        for artifact, descriptor in artifacts.items():
            if descriptor is None:
                continue
            uploaded = [request for request, receipt in zip(requests, receipts)
                        if request['verb'] == 'UPLOAD_CHUNK' and request['body']['artifact'] == artifact
                        and receipt['state'] == 'UPLOADING']
            offset = len(uploaded) * w.MAX_CHUNK_BYTES
            if offset >= descriptor['sizeBytes']:
                continue
            try:
                data = self._input(state, artifact, offset, min(w.MAX_CHUNK_BYTES, descriptor['sizeBytes'] - offset))
            except (c.CollectionError, BlobError, OSError, w.ProtocolError) as error:
                if not self._retained(state) or getattr(error, 'code', None) == 'RETAINED_DOCUMENT_AUTHORITY_BUSY':
                    raise
                self.close(state)
                # Keep ambiguous process outcomes in the existing STOP/reconcile
                # lane. An unreadable/fenced input can never become execution.
                return self._issue(state, 'STOP', {'reason': 'RETAINED_PROCESS_INPUT_UNAVAILABLE'})
            except BaseException:
                if self._retained(state):
                    self.close(state)
                raise
            if data is None:
                return self._pending('VERIFYING_RETAINED_INPUT_PREFIX')
            if len(data) != min(w.MAX_CHUNK_BYTES, descriptor['sizeBytes'] - offset):
                raise w.ProtocolError('Retained input chunk disappeared.')
            return self._issue(state, 'UPLOAD_CHUNK', {'artifact': artifact, 'index': len(uploaded),
                'data': base64.b64encode(data).decode('ascii'), 'sha256': hashlib.sha256(data).hexdigest(),
                'totalSizeBytes': descriptor['sizeBytes'], 'inputSha256': descriptor['sha256']})
        if not any(request['verb'] == 'SEAL_INPUT' for request in requests):
            self.close(state)
            return self._issue(state, 'SEAL_INPUT', {})
        return self._issue(state, 'STATUS', {'outputIndex': None})
