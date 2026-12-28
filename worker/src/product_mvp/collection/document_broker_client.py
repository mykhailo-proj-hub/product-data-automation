"""Opt-in bounded filesystem client. Construction never starts a broker."""
from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
import time
import uuid

from . import document_broker_protocol as wire


class BrokerTimeout(TimeoutError):
    """No authenticated outcome observed; this says nothing about child stop."""


class _ReceiptChain(dict):
    """One authoritative append-only map; its tip is derived in constant time.

    CPython publishes a single dict insertion before delivering a signal to the
    next Python boundary. There are no separately updated tip fields. A seeded
    synchronous client retains only its explicitly trusted anchor, as before.
    """
    def __init__(self, sequence=0, previous_sha256=wire.ZERO_SHA256):
        self._anchor_sequence = wire.integer(sequence)
        self._anchor_digest = wire.sha256(previous_sha256)
        if sequence == 0 and previous_sha256 != wire.ZERO_SHA256:
            raise wire.ProtocolError('Initial receipt chain must start at its zero anchor.')
        dict.__init__(self)
        if sequence:
            dict.__setitem__(self, sequence, previous_sha256)

    @property
    def sequence(self):
        return self._anchor_sequence + len(self) - int(self._anchor_sequence > 0)

    @property
    def previous_sha256(self):
        return self[self.sequence] if self else self._anchor_digest

    def __setitem__(self, number, digest):
        wire.integer(number, 1)
        wire.sha256(digest)
        if number in self:
            if self[number] != digest:
                raise wire.ProtocolError('Retained chain entry cannot change.')
            return None
        if number != self.sequence + 1:
            raise wire.ProtocolError('Retained chain must append contiguously.')
        dict.__setitem__(self, number, digest)
        return None

    def _immutable(self, *_args, **_kwargs):
        raise wire.ProtocolError('Retained receipt chain is append-only.')

    __delitem__ = clear = pop = popitem = update = setdefault = __ior__ = _immutable


class DocumentBrokerClient:
    def __init__(self, *, inbox, outbox, installation_id, parent_id, broker_id,
                 request_key, receipt_key, sequence=0, previous_sha256=wire.ZERO_SHA256):
        self.inbox, self.outbox = Path(inbox), Path(outbox)
        self.installation_id = wire.identity(installation_id)
        self.parent_id, self.broker_id = wire.identity(parent_id), wire.identity(broker_id)
        self.request_key, self.receipt_key = request_key, receipt_key
        self._chain = _ReceiptChain(sequence, previous_sha256)

    @property
    def retained(self):
        return self._chain

    @property
    def sequence(self):
        return self._chain.sequence

    @property
    def previous_sha256(self):
        return self._chain.previous_sha256

    def restore_receipt_chain(self, retained):
        """Publish a fully authenticated SQL replay in one replacement.

        The durable store authenticates each raw receipt first. Build/validate
        the replacement privately; interruption exposes either complete chain.
        This full replay is startup work, never a per-receipt map copy.
        """
        if not isinstance(retained, dict):
            raise wire.ProtocolError('Retained authenticated chain map required.')
        replacement = _ReceiptChain()
        for number in range(1, len(retained) + 1):
            if number not in retained:
                raise wire.ProtocolError('Restored receipt chain has a gap.')
            replacement[number] = retained[number]
        self._chain = replacement
        return None

    @classmethod
    def from_files(cls, *, request_key_file, receipt_key_file, **options):
        def key(path):
            with open(path, 'rb') as stream:
                value = stream.read(33)
            if len(value) != 32:
                raise wire.ProtocolError('Installation key must be exactly 32 bytes.')
            return value
        return cls(request_key=key(request_key_file), receipt_key=key(receipt_key_file), **options)

    def _accept(self, raw, request=None):
        receipt = wire.verify_receipt(raw, self.receipt_key, request=request)
        if receipt['installationId'] != self.installation_id or receipt['brokerId'] != self.broker_id:
            raise wire.ProtocolError('Unexpected broker installation identity.')
        number = receipt['journalSequence']
        if number <= self.sequence:
            if self.retained.get(number) != receipt['sha256']:
                raise wire.ProtocolError('Replay is outside retained receipt-chain closure.')
        else:
            if number != self.sequence + 1 or receipt['previousReceiptSha256'] != self.previous_sha256:
                raise wire.ProtocolError('Receipt chain gap; replay retained receipts before proceeding.')
            self.retained[number] = receipt['sha256']
        return receipt

    def replay_receipt(self, raw):
        """Apply retained SQL/blob receipts in sequence after reconnect."""
        return self._accept(raw)

    def submit_once(self, raw):
        """Publish retained exact wire bytes once, without waiting for a reply.

        Reusing a command ID can only republish identical authenticated bytes.
        The durable adapter, not this transport, owns command retention.
        """
        request = wire.verify_request(raw, self.request_key)
        if (wire.canonical_bytes(request) != raw or request['installationId'] != self.installation_id
                or request['parentId'] != self.parent_id):
            raise wire.ProtocolError('Retained request installation or canonical bytes differ.')
        command_id = request['commandId']
        target = self.inbox / (command_id + '.req')
        try:
            with open(target, 'rb') as stream:
                existing = stream.read(wire.MAX_CONTROL_BYTES + 1)
            if existing != raw:
                raise wire.ProtocolError('Command ID already has different mailbox bytes.')
            return request
        except FileNotFoundError:
            pass
        if sum(1 for _ in self.inbox.glob('*.req')) >= 8:
            raise wire.ProtocolError('Mailbox outstanding-request ceiling reached.')
        temporary = self.inbox / (command_id + '.' + uuid.uuid4().hex + '.tmp')
        try:
            with open(temporary, 'xb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            if os.name != 'nt':
                descriptor = os.open(self.inbox, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        finally:
            temporary.unlink(missing_ok=True)
        return request

    def poll_once(self, raw):
        """Read at most one bounded receipt; absence has no stop semantics."""
        request = wire.verify_request(raw, self.request_key)
        if (request['installationId'] != self.installation_id or request['parentId'] != self.parent_id
                or wire.canonical_bytes(request) != raw):
            raise wire.ProtocolError('Unexpected retained request identity.')
        try:
            with open(self.outbox / (request['commandId'] + '.receipt'), 'rb') as stream:
                response = stream.read(wire.MAX_CONTROL_BYTES + 1)
        except FileNotFoundError:
            return None
        # Chain advancement belongs to the SQL importer after durable retention.
        receipt = wire.verify_receipt(response, self.receipt_key, request=request)
        if receipt['installationId'] != self.installation_id or receipt['brokerId'] != self.broker_id:
            raise wire.ProtocolError('Unexpected broker installation identity.')
        return response

    def request(self, verb, *, run_id, dispatch_sha256, body, command_id=None, timeout=30):
        if not 0 < timeout <= 300:
            raise ValueError('Bounded client timeout required.')
        command_id = command_id or str(uuid.uuid4())
        request = wire.make_request(installation_id=self.installation_id, parent_id=self.parent_id,
            command_id=command_id, verb=verb, run_id=run_id, dispatch_sha256=dispatch_sha256,
            body=body, key=self.request_key)
        raw = wire.canonical_bytes(request)
        self.submit_once(raw)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            response = self.poll_once(raw)
            if response is None:
                time.sleep(min(.25, max(0, deadline - time.monotonic())))
                continue
            return self._accept(response, request)
        raise BrokerTimeout('No retained authenticated broker receipt before client timeout.')

    def upload(self, *, run_id, dispatch_sha256, source, input_sha256, input_size_bytes, artifact):
        """One outstanding chunk; caller has already verified private input lineage."""
        if artifact not in ('DOCUMENT', 'INVENTORY'):
            raise wire.ProtocolError('Fixed DOCUMENT or INVENTORY artifact required.')
        wire.integer(input_size_bytes, 1, wire.MAX_INPUT_BYTES if artifact == 'DOCUMENT' else wire.MAX_INVENTORY_INPUT_BYTES)
        wire.sha256(input_sha256)
        actual, size, index = hashlib.sha256(), 0, 0
        while True:
            data = source.read(min(wire.MAX_CHUNK_BYTES, input_size_bytes - size) + (1 if size == input_size_bytes else 0))
            if not data:
                break
            size += len(data)
            if size > input_size_bytes:
                raise wire.ProtocolError('Upload exceeds immutable declared size.')
            actual.update(data)
            receipt = self.request('UPLOAD_CHUNK', run_id=run_id, dispatch_sha256=dispatch_sha256,
                body={'artifact': artifact, 'index': index, 'data': base64.b64encode(data).decode('ascii'),
                    'sha256': hashlib.sha256(data).hexdigest(), 'totalSizeBytes': input_size_bytes,
                    'inputSha256': input_sha256})
            if receipt['state'] != 'UPLOADING':
                raise wire.ProtocolError('Broker rejected input chunk.')
            index += 1
        if size != input_size_bytes or actual.hexdigest() != input_sha256:
            raise wire.ProtocolError('Local input changed during upload.')
        return receipt  # Caller explicitly SEAL_INPUT only after every expected artifact.

    def read_output(self, *, run_id, dispatch_sha256, output_sha256, output_size_bytes):
        wire.integer(output_size_bytes, 1, wire.MAX_OUTPUT_BYTES)
        result = bytearray()
        for index in range((output_size_bytes + wire.MAX_CHUNK_BYTES - 1) // wire.MAX_CHUNK_BYTES):
            receipt = self.request('STATUS', run_id=run_id, dispatch_sha256=dispatch_sha256,
                body={'outputIndex': index})
            body = receipt['body']
            if body.get('outputSha256') != output_sha256 or body.get('outputSizeBytes') != output_size_bytes:
                raise wire.ProtocolError('Output receipt binding changed.')
            chunk = body.get('outputChunk')
            wire.exact(chunk, {'index', 'data', 'sha256'})
            if chunk['index'] != index:
                raise wire.ProtocolError('Output chunk index mismatch.')
            data = wire.chunk_bytes(chunk)
            if len(result) + len(data) > output_size_bytes:
                raise wire.ProtocolError('Output exceeds retained byte length.')
            result.extend(data)
        if len(result) != output_size_bytes or hashlib.sha256(result).hexdigest() != output_sha256:
            raise wire.ProtocolError('Output final hash/size mismatch.')
        return bytes(result)
