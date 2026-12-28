"""Fixed acquisition child: private input, blobs and HTTP only; no SQL authority.

Never import the parent store/configuration or accept arbitrary executor code.
The only stdout/stderr destination is /dev/null. Completion is fsynced before
exit, so a parent crash cannot turn a completed capture into another download.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
from pathlib import Path
import sys
import tempfile
import time
from uuid import UUID

from .blobs import BlobStore
from .composition import inspect_composition
from .http_executor import CaptureContext, collect_http_hop, canonical
from .http_transport import DispatchPermit, SingleHopHttpTransport, TlsCertificateVerificationFailed
from .item_data import method_for

INPUT_LIMIT=256*1024
COMPLETION_LIMIT=1024*1024


def completion_path(root, dispatch_id):
    return Path(root)/'supervisor'/(str(UUID(dispatch_id))+'.json')


def persist_completion(blobs, dispatch_id, body):
    encoded=canonical(body)
    if len(encoded)>COMPLETION_LIMIT:raise ValueError('completion bound')
    directory=blobs._directory('supervisor')
    descriptor,name=tempfile.mkstemp(prefix='closed-',dir=directory)
    temporary=Path(name)
    try:
        with os.fdopen(descriptor,'wb') as stream:
            stream.write(encoded);stream.flush();os.fsync(stream.fileno())
        os.link(temporary,completion_path(blobs.root,dispatch_id))
        blobs._sync_directory(directory)
    finally:
        temporary.unlink(missing_ok=True)


def acquire(payload, *, transport=None):
    """Fixed protocol also usable by an isolated fake transport test."""
    intent=payload['intent'];request=payload['request']
    boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    if boot!=intent['hostBootId']:raise ValueError('boot mismatch')
    deadline=intent['attemptDeadlineMonotonicMilliseconds']/1000
    if time.monotonic()>=deadline:raise ValueError('deadline')
    composition=inspect_composition().to_payload() | {'storageRootId':payload['composition']['storageRootId']}
    if composition!=payload['composition']:raise ValueError('composition mismatch')
    blobs=BlobStore(Path(payload['storageRoot']))
    context=CaptureContext(intent['projectId'],request['requestId'],request['requestVersion'],request['fingerprint'],
        intent['workId'],intent['assignmentGeneration'],intent['accessDomain'],request['collectionPolicyRef'],
        intent['access'],source_role_ref=intent['sourceRole'],language=intent.get('language'),region=intent['region'])
    permit=DispatchPermit(payload['exactUrl'],hashlib.sha256(canonical(intent['access'])).hexdigest(),
        intent['reservationId'],intent['attemptId'],intent['reservation']['byteAllowance'],deadline,
        method=method_for(payload.get('intendedMaterialClass','HTML')),item_site=(payload.get('materialContext') or {}).get('itemSite'))
    from .revalidation import checked_headers
    headers=checked_headers(intent['effectiveRequestHeaders'])
    if hashlib.sha256(canonical(headers)).hexdigest()!=intent['effectiveRequestHeadersSha256']:raise ValueError('header plan mismatch')
    try:
        result=collect_http_hop(permit,context=context,store=blobs,transport=transport or SingleHopHttpTransport(),
            composition_ref=composition,headers=headers,
            decoded_byte_limit=intent['reservation']['byteAllowance'],
            intended_material_class=payload.get('intendedMaterialClass','HTML'),
            material_context=payload.get('materialContext'),
            **({'causal_policy': payload['causalPolicy']} if 'causalPolicy' in payload else {}))
    except TlsCertificateVerificationFailed:
        # No response/capture or inferred counters: retain only the closed TLS
        # provenance and the same durable child/permit identity as completion.
        outcome={'format':'M02_CHILD_FAILURE_V1',
            'failureCode':TlsCertificateVerificationFailed.code}
    else:
        outcome={'format':'M02_CHILD_COMPLETION_V1','result':result}
    envelope=outcome|{'dispatchId':intent['dispatchId'],
        'attemptId':intent['attemptId'],'assignmentGeneration':intent['assignmentGeneration'],
        'permitSha256':hashlib.sha256(payload['permit'].encode()).hexdigest(),
        'hostBootId':boot,'composition':composition}
    persist_completion(blobs,intent['dispatchId'],envelope)
    return envelope


def main():
    # Establish finite process controls before reading any private context.
    import resource
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    resource.setrlimit(resource.RLIMIT_NOFILE,(128,128))
    resource.setrlimit(resource.RLIMIT_CPU,(35,35))
    resource.setrlimit(resource.RLIMIT_FSIZE,(64*1024**2,64*1024**2))
    try:
        raw=sys.stdin.buffer.readline(INPUT_LIMIT+1)
        if len(raw)>INPUT_LIMIT or not raw.endswith(b'\n'):return 2
        payload=json.loads(raw)
        # Linux counts resolver threads in NPROC for the nonroot worker UID.
        # This ceiling comes from the parent's measured cgroup process limit;
        # the fixed installed child starts one bounded resolver thread, no jobs.
        processes=payload['processLimit']
        if type(processes) is not int or not 4<=processes<=128:return 2
        resource.setrlimit(resource.RLIMIT_NPROC,(processes,processes))
        memory=payload['memoryBytes']
        if type(memory) is not int or memory<128*1024**2:return 2
        resource.setrlimit(resource.RLIMIT_AS,(memory,memory))
        remaining=payload['intent']['attemptDeadlineMonotonicMilliseconds']/1000-time.monotonic()
        if remaining<=0:return 2
        signal.signal(signal.SIGALRM,signal.SIG_DFL)
        signal.setitimer(signal.ITIMER_REAL,remaining)
        acquire(payload)
        return 0
    except Exception:
        # Exception strings may contain a signed address or credentials.
        return 2


if __name__=='__main__':
    raise SystemExit(main())
