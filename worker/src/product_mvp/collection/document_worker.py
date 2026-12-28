"""Fixed native document entrypoint and independent process watchdog.

The trusted broker seals launch metadata. This wrapper verifies local bindings;
the parent validates authority/result closure and the broker observes lifecycle.
No engine imports or input opens occur in the watchdog/production parent.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import threading
import time

from .document_broker_protocol import (LAUNCH_METADATA_FILE, MAX_CONTROL_BYTES, SANDBOX_POLICY,
    canonical_bytes, decode_json, encode_completion_frames, validate_launch_input,
    validate_launch_metadata)
from .document_model import DocumentError, canonical_digest, invalid
from .document_runtime_contract import (MAX_CONTEXT_BYTES, validate_document_child_payload)
from .document_inventory_input import (INVENTORY_INPUT_FILE,MAX_INVENTORY_INPUT_BYTES,
    decode_inventory_input)

PINNED_IMAGE_SHA256 = 'cdb44f0f61db6c1b0b891a9b3b64182e44359585a85027b63ab1cdb9ec8d5675'
CODE_ROOT = '/opt/m02-code'

# Exact static exception messages select a closed line. DocumentError text is
# never forwarded, including for an unknown check or a PDF-controlled string.
_CONTRACT_CHECK_DIAGNOSTICS = {
    'Malformed outline tree reference.': 'DOCUMENT_CHECK_OUTLINE_REFERENCE',
    'Invalid bounded structural bookmark.': 'DOCUMENT_CHECK_BOOKMARK_BOUNDS',
    'bookmarks must be a bounded array.': 'DOCUMENT_CHECK_BOOKMARK_COUNT',
    'Invalid document inventory axes.': 'DOCUMENT_CHECK_INVENTORY_AXES',
    'Page count and its reliability state disagree.': 'DOCUMENT_CHECK_PAGE_COUNT',
    'Invalid inventory diagnostic.': 'DOCUMENT_CHECK_INVENTORY_DIAGNOSTIC',
    'inventory diagnostics must be a bounded array.': 'DOCUMENT_CHECK_INVENTORY_DIAGNOSTIC_COUNT',
    'Invalid measured resource telemetry; no clamping is allowed.': 'DOCUMENT_CHECK_RESOURCE_TELEMETRY',
    'Structural inventory cannot consume or claim content page attempts.': 'DOCUMENT_CHECK_INVENTORY_PAGE_ATTEMPTS',
    'Unusable or interrupted inventory cannot silently unlock page work.': 'DOCUMENT_CHECK_INVENTORY_SUCCESS',
    'Cyclic page geometry inheritance.': 'DOCUMENT_CHECK_PAGE_GEOMETRY_CYCLE',
    'Malformed page parent.': 'DOCUMENT_CHECK_PAGE_PARENT',
    'Page geometry inheritance cap exceeded.': 'DOCUMENT_CHECK_PAGE_GEOMETRY_DEPTH',
    'Original box unavailable or malformed.': 'DOCUMENT_CHECK_PAGE_BOX',
    'Malformed original box.': 'DOCUMENT_CHECK_PAGE_BOX',
    'Malformed original rotation.': 'DOCUMENT_CHECK_PAGE_ROTATION',
}
_UNCLASSIFIED_CONTRACT_CHECK = 'DOCUMENT_CHECK_UNCLASSIFIED'
_ALLOWED_DIAGNOSTIC_LINES = frozenset(
    (code + '\n').encode('ascii')
    for code in (*_CONTRACT_CHECK_DIAGNOSTICS.values(), _UNCLASSIFIED_CONTRACT_CHECK)
)
_ENGINE_BOOTSTRAP = ('import runpy,sys;sys.path.insert(0,"/opt/m02-code");'
    'from product_mvp.collection.document_worker import engine_main;sys.exit(engine_main())')


def process_started_monotonic(pid='self'):
    """Linux process creation time includes interpreter/module initialization."""
    text = Path('/proc/'+str(pid)+'/stat').read_text(encoding='ascii')
    fields = text[text.rfind(')')+2:].split()
    return int(fields[19]) / os.sysconf('SC_CLK_TCK')


def check_clocks(deadline, *, boot_id=None, monotonic=None, utc_now=None):
    boot = (Path('/proc/sys/kernel/random/boot_id').read_text(encoding='ascii').strip()
            if boot_id is None else boot_id)
    mono = time.monotonic() if monotonic is None else monotonic
    now = datetime.now(timezone.utc) if utc_now is None else utc_now
    absolute = datetime.fromisoformat(deadline['attemptDeadlineAt'].replace('Z','+00:00'))
    if (boot != deadline['hostBootId'] or absolute.tzinfo is None
            or absolute.utcoffset() != timezone.utc.utcoffset(absolute)
            or now >= absolute or mono*1000 >= deadline['attemptDeadlineMonotonicMilliseconds']):
        invalid('Original native deadline/host continuity unavailable.','DOCUMENT_DEADLINE_BINDING')
    return min(deadline['attemptDeadlineMonotonicMilliseconds']/1000,
               mono + (absolute-now).total_seconds())


def validate_local_launch(raw, metadata, *, installed_receipt=None):
    """Sealed hashes + shared local schema + actual installed code/dependencies."""
    metadata = validate_launch_metadata(metadata)
    context = validate_document_child_payload(validate_launch_input(raw,metadata))
    manifest = context['compositionManifest']
    if manifest['imageSha256'] != PINNED_IMAGE_SHA256:
        invalid('Unrecognized native image composition.','DOCUMENT_COMPOSITION_MISMATCH')
    if manifest['sandboxPolicySha256']!=canonical_digest(SANDBOX_POLICY):
        invalid('Native sandbox policy differs from installed broker policy.','DOCUMENT_COMPOSITION_MISMATCH')
    if installed_receipt is None:
        from .composition import inspect_composition
        installed_receipt = inspect_composition()
    actual = installed_receipt.to_payload()
    if canonical_digest(actual) != canonical_digest(manifest['installedComposition']):
        invalid('Measured native code/dependencies differ.','DOCUMENT_COMPOSITION_MISMATCH')
    return context


def read_launch(stream, *, metadata_path=LAUNCH_METADATA_FILE):
    with open(metadata_path,'rb') as source:
        metadata = validate_launch_metadata(decode_json(source.read(MAX_CONTROL_BYTES+1)))
    raw = stream.read(MAX_CONTEXT_BYTES+1)
    if len(raw)>MAX_CONTEXT_BYTES:
        invalid('Launch input exceeds byte cap.','DOCUMENT_OUTPUT_LIMIT')
    return raw,metadata


def completion_payload(context, result, receipt):
    """Raw envelope only; final parent validates full retained authority closure."""
    manifest=context['compositionManifest']
    return {'format':'M02_DOCUMENT_COMPLETION_V1','dispatchRef':context['dispatchRef'],
        'jobSha256':canonical_digest(context['job']),
        'compositionReceiptRef':{'id':manifest['id'],'sha256':canonical_digest(manifest)},
        'resultKind':'INVENTORY' if context['job']['format']=='M02_DOCUMENT_INVENTORY_JOB_V1' else 'PAGE',
        'result':result,'resourceReceipt':receipt}


def read_inventory_input(context,metadata):
    """Resolve the second fixed, sealed input; never rerun inventory for PAGE."""
    refs=[ref for ref in context['job']['dependencyRefs'] if ref['kind']=='DOCUMENT_INVENTORY']
    descriptor=metadata['inputArtifacts']['INVENTORY']
    if context['job']['format']=='M02_DOCUMENT_INVENTORY_JOB_V1':
        if descriptor is not None or refs or os.path.lexists(INVENTORY_INPUT_FILE):
            invalid('Structural launch must not contain retained inventory.','DOCUMENT_INPUT_MISMATCH')
        return None
    if descriptor is None:
        invalid('Retained inventory descriptor missing.','DOCUMENT_INVENTORY_DEPENDENCY_MISSING')
    with os.fdopen(os.open(INVENTORY_INPUT_FILE,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)),'rb') as stream:
        before=os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size!=descriptor['sizeBytes']:
            invalid('Retained inventory type/size differs.','DOCUMENT_INPUT_MISMATCH')
        raw=stream.read(MAX_INVENTORY_INPUT_BYTES+1)
        after=os.fstat(stream.fileno())
    if (len(raw)>MAX_INVENTORY_INPUT_BYTES or len(raw)!=descriptor['sizeBytes']
            or hashlib.sha256(raw).hexdigest()!=descriptor['sha256']
            or (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns)!=
               (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns)):
        invalid('Retained inventory raw identity differs.','DOCUMENT_INPUT_MISMATCH')
    bundle=decode_inventory_input(raw,page_job=context['job'])
    if canonical_digest(bundle)!=descriptor['bundleSha256']:
        invalid('Retained inventory bundle identity differs.','DOCUMENT_INPUT_MISMATCH')
    return bundle['result']['inventory']


def execute_context(context, *, inventory=None, runtime=None):
    """Actual engine-side operation; tests may provide measured runtime/input."""
    from .document_native import NativeRuntime, extract_native, inventory_native
    job=context['job']
    if runtime is None:
        runtime=NativeRuntime(job,started=process_started_monotonic(os.getppid()),
            deadline=check_clocks(context['deadline']),output_directory=context['outputDirectory'])
    result=None
    try:
        if job['format']=='M02_DOCUMENT_INVENTORY_JOB_V1':
            result=inventory_native(job,input_path=context['inputFile'],runtime=runtime)
        else:
            if inventory is None:
                invalid('Retained structural inventory dependency unavailable.','DOCUMENT_INVENTORY_DEPENDENCY_MISSING')
            result=extract_native(job,input_path=context['inputFile'],inventory=inventory,runtime=runtime)
    except DocumentError as error:
        runtime.termination_reason=error.code
        if error.code == 'DOCUMENT_CONTRACT_INVALID':
            diagnostic = _CONTRACT_CHECK_DIAGNOSTICS.get(str(error), _UNCLASSIFIED_CONTRACT_CHECK)
            sys.stderr.write(diagnostic + '\n')
    except Exception:
        # Do not serialize exception text, file paths or PDF-controlled messages.
        runtime.termination_reason='DOCUMENT_NATIVE_ENGINE_FAILED'
    receipt=runtime.receipt()
    if receipt['overruns']:
        result=None
    payload=completion_payload(context,result,receipt)
    encoded=canonical_bytes(payload)
    maximum=min(8*1024*1024,job['limits']['max_output_bytes'])
    if len(encoded)>maximum:
        runtime.termination_reason='DOCUMENT_OUTPUT_LIMIT'
        payload=completion_payload(context,None,runtime.receipt())
    return payload


def engine_main():
    """Private fixed subprocess target; no caller-chosen arguments or modules."""
    try:
        raw,metadata=read_launch(sys.stdin.buffer)
        context=validate_local_launch(raw,metadata)
        check_clocks(context['deadline'])
        inventory=read_inventory_input(context,metadata)
        # Engine diagnostics are isolated from the internal completion pipe.
        output=sys.stdout.buffer
        sys.stdout=sys.stderr
        payload=execute_context(context,inventory=inventory)
        encoded=canonical_bytes(payload)
        if len(encoded)>metadata['maxOutputBytes']:
            return 75
        output.write(encoded);output.flush()
        return 0
    except Exception:
        sys.stderr.write('DOCUMENT_LAUNCH_REJECTED\n')
        return 65


def supervise(raw,metadata,context,*,stdout,stderr):
    """Independent watchdog: blocked native code cannot reset original expiry.

    Watchdog/invalid internal output emits no successful completion. Its costs
    remain UNKNOWN unless separate trusted measurements are retained by parent.
    """
    expiry=check_clocks(context['deadline'])
    cap=metadata['maxOutputBytes'];diagnostic_cap=metadata['maxDiagnosticBytes']
    child=subprocess.Popen([sys.executable,'-I','-B','-c',_ENGINE_BOOTSTRAP],
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
        cwd='/work',env={'LANG':'C.UTF-8'},start_new_session=True)
    output=bytearray();diagnostics=bytearray();overflow=threading.Event()
    def consume(source,target,maximum):
        while True:
            block=source.read(16384)
            if not block:break
            if len(target)+len(block)>maximum:
                overflow.set()
                break
            target.extend(block)
    readers=[threading.Thread(target=consume,args=(child.stdout,output,cap),daemon=True),
             threading.Thread(target=consume,args=(child.stderr,diagnostics,diagnostic_cap),daemon=True)]
    for reader in readers:reader.start()
    writer_error=threading.Event()
    def send_context():
        try:
            child.stdin.write(raw);child.stdin.close()
        except OSError:
            writer_error.set()
    writer=threading.Thread(target=send_context,daemon=True)
    writer.start()
    try:
        while child.poll() is None:
            if overflow.is_set() or time.monotonic()>=expiry:
                os.killpg(child.pid,signal.SIGKILL)
                child.wait(timeout=2)
                return 75 if overflow.is_set() else 124
            time.sleep(min(.025,max(0,expiry-time.monotonic())))
        for reader in readers:reader.join(timeout=1)
        writer.join(timeout=1)
        if any(r.is_alive() for r in readers) or writer.is_alive() or writer_error.is_set() or overflow.is_set() or child.returncode:
            return 75 if overflow.is_set() else 70
        payload=decode_json(bytes(output),cap)
        if (payload.get('dispatchRef')!=context['dispatchRef']
                or payload.get('jobSha256')!=metadata['jobSha256']):
            return 65
        # Include watchdog/interpreter/init and retained IPC memory, measured
        # after engine exit. Counters remain the engine's actual attempt list.
        from .document_native import NativeRuntime
        measured=NativeRuntime(context['job'],started=process_started_monotonic(),
            deadline=expiry,output_directory=context['outputDirectory'])
        measured.attempts=payload['resourceReceipt']['attemptedPages']
        measured.termination_reason=payload['resourceReceipt']['terminationReason']
        measured.temporary_peak=payload['resourceReceipt']['temporaryBytes']
        receipt=measured.receipt()
        payload['resourceReceipt']=receipt
        if receipt['overruns']:
            payload['result']=None
        elif payload['result'] is not None:
            payload['result']['telemetry']={key:value for key,value in receipt.items()
                if key not in {'format','attemptedPages','overruns'}}
        encoded=canonical_bytes(payload)
        for frame in encode_completion_frames(encoded,run_id=metadata['runId'],
                dispatch_sha256=metadata['dispatchSha256'],job_sha256=metadata['jobSha256'],max_output_bytes=cap):
            stdout.write(frame)
        stdout.flush()
        # Only a single exact allowlisted line can leave the child watchdog.
        if diagnostics:
            line = bytes(diagnostics)
            if (len(line) <= 256 and line in _ALLOWED_DIAGNOSTIC_LINES
                    and payload['result'] is None
                    and receipt['terminationReason'] == 'DOCUMENT_CONTRACT_INVALID'):
                stderr.write(line)
            else:
                stderr.write(b'DOCUMENT_NATIVE_DIAGNOSTICS_SUPPRESSED\n')
            stderr.flush()
        return 0
    finally:
        if child.poll() is None:
            os.killpg(child.pid,signal.SIGKILL)
            child.wait(timeout=2)
        for thread in readers+[writer]:thread.join(timeout=1)
        for stream in (child.stdin,child.stdout,child.stderr):
            if stream is not None:stream.close()


def main():
    try:
        raw,metadata=read_launch(sys.stdin.buffer)
        context=validate_local_launch(raw,metadata)
        check_clocks(context['deadline'])
        return supervise(raw,metadata,context,stdout=sys.stdout.buffer,stderr=sys.stderr.buffer)
    except Exception:
        sys.stderr.write('DOCUMENT_LAUNCH_REJECTED\n')
        return 65


if __name__=='__main__':sys.exit(main())
