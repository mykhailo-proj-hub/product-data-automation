"""Finite Linux process supervision above the existing durable HTTP authority."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import secrets
import signal
import stat
import subprocess
import sys
import threading
import time
from uuid import uuid4

import psycopg

from . import contracts as c
from .discovery_store import datetime_deadline
from .document_coordinator import RetainedPhaseDeferred
from .finalization_deadline import FinalizationTimeout, IDLE_HTTP_PUBLICATION_DEADLINE, SQL_DEADLINE
from .http_executor import canonical
from .http_worker import COMPLETION_LIMIT, INPUT_LIMIT, completion_path
from .http_transport import TlsCertificateVerificationFailed
from .production import host_clock_sample, retry_after_policy

# Cold retained snapshots and dispatch/register fit inside the heartbeat window.
RETAINED_PHASE_MAX_SECONDS = 4
RETAINED_DISPATCH_MAX_SECONDS = RETAINED_PHASE_MAX_SECONDS
RETAINED_DEFERRAL_REPORT_COUNT = 64

# Same-boot recovery can spend one second on SIGTERM grace and two on SIGKILL.
RECOVERY_PHASE_MAX_SECONDS = 4
# The idle phase includes the final current read and the package writer.
HTTP_PUBLICATION_MAX_SECONDS = 180
HTTP_IDLE_PREPARATION_MAX_SECONDS = 10
HTTP_PUBLICATION_RETRY_SECONDS = 5
RECOVERY_DEFERRAL_REPORT_COUNT = 64
RECOVERY_DEFERRAL_KEY_LIMIT = 4096
RECOVERY_LEGACY_IDENTITY_LIMIT = 4096
# A lease lasts 30 s and is renewed every 10 s, so a busy database may be asked again inside it.
HEARTBEAT_RETRY_SECONDS = 12
FINISH_RETRY_SECONDS = 20
DATABASE_BUSY = (psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled,
                 psycopg.errors.SerializationFailure, psycopg.errors.DeadlockDetected)
_LOG = logging.getLogger(__name__)


@contextmanager
def finite_finalization(seconds=50):
    """Hard wall deadline for parent verification/SQL/publication on Linux main.

    Interrupted transactions roll back. Durable dispatch/completion survives;
    the next supervisor recovers it without restarting acquisition.
    """
    if sys.platform!='linux' or threading.current_thread() is not threading.main_thread():
        c.fail('SUPERVISION_UNAVAILABLE','Linux main-thread deadline control required.',503)
    def expired(*_):raise FinalizationTimeout('FINALIZATION_DEADLINE_EXCEEDED')
    token=SQL_DEADLINE.set(time.monotonic()+seconds)
    old=signal.signal(signal.SIGALRM,expired)
    timer=signal.setitimer(signal.ITIMER_REAL,seconds)
    try:yield
    finally:
        SQL_DEADLINE.reset(token)
        signal.setitimer(signal.ITIMER_REAL,0)
        signal.signal(signal.SIGALRM,old)
        if timer[0]:signal.setitimer(signal.ITIMER_REAL,*timer)


def process_identity(pid, *, proc=Path('/proc'), include_namespace=True):
    try:
        value=(proc/str(pid)/'stat').read_text()
        parts=value[value.rindex(')')+2:].split()
        identity={'pid':int(pid),'state':parts[0],'processGroupId':int(parts[2]),
                'sessionId':int(parts[3]),'startTicks':int(parts[19])}
        if include_namespace:
            identity['pidNamespace']=os.readlink(proc/str(pid)/'ns/pid')
            identity['networkNamespace']=os.readlink(proc/str(pid)/'ns/net')
        return identity
    except FileNotFoundError:return None


def group_members(identity, *, proc=Path('/proc')):
    """Bounded process-tree proof; an unreadable inventory is never isolation."""
    if (identity.get('pidNamespace')!=os.readlink(proc/'self/ns/pid')
            or identity.get('networkNamespace')!=os.readlink(proc/'self/ns/net')):
        raise ValueError('execution namespace changed')
    leader=process_identity(identity['pid'],proc=proc,include_namespace=False)
    if leader and leader['startTicks']!=identity['startTicks']:
        raise ValueError('process identity reused')
    members=[]
    with os.scandir(proc) as entries:
        for index,entry in enumerate(entries):
            if index>=131072:raise ValueError('process inventory bound')
            if not entry.name.isdigit():continue
            try:current=process_identity(int(entry.name),proc=proc,include_namespace=False)
            except ProcessLookupError:continue
            if current and current['processGroupId']==identity['processGroupId'] and current['state']!='Z':
                if current['sessionId']!=identity['sessionId'] or current['startTicks']<identity['startTicks']:
                    raise ValueError('process group identity mismatch')
                members.append(current)
    return members


@dataclass
class Child:
    process: object
    identity: dict
    payload: bytes
    written: int=0


class HttpLaunchClosed(OSError):
    """The launcher has no remaining child to isolate."""


class LinuxProcessBackend:
    """Trusted fixed child, fresh session, stripped environment and bounded pipes."""
    def host_identity(self):
        """Optional deployment-mounted host ID, never an image machine-id.

        Deployments may bind a host-owned non-cloned stable identifier at this
        exact path read-only. Absence disables reboot proofs, not same-boot
        process proofs. The identifier is never inferred from storage contents.
        """
        path=Path('/run/m02-executor-host-id')
        try:
            metadata=path.lstat()
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid!=0 or metadata.st_size>256:return None
            mounted=False
            with Path('/proc/self/mountinfo').open() as stream:
                for line in stream:
                    fields=line.split()
                    if len(fields)>5 and fields[4]==str(path) and 'ro' in fields[5].split(','):
                        mounted=True;break
            if not mounted:return None
            value=path.read_text().strip()
            if not value or len(value)>128:return None
            return c.digest({'format':'M02_EXECUTOR_HOST_ID_V1','hostId':value})
        except OSError:return None

    def physical_stop_observation(self, run, identity, *, installation_id):
        from .physical_stop import require_child_identity
        require_child_identity(identity)
        boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        host=self.host_identity()
        observation={'format':'M02_PHYSICAL_STOP_OBSERVATION_V1','identity':identity,
            'hostBootId':boot,'hostIdentity':host,'installationId':installation_id,'isolated':False,
            'proof':'ISOLATION_UNPROVEN'}
        if boot!=run['hostBootId']:
            if not host or not run.get('hostIdentity'):
                return observation|{'reasonCode':'EXECUTOR_HOST_IDENTITY_UNAVAILABLE'}
            if host!=run['hostIdentity']:
                return observation|{'reasonCode':'EXECUTOR_HOST_IDENTITY_MISMATCH'}
            return observation|{'isolated':True,'proof':'CHANGED_HOST_BOOT'}
        try:
            if group_members(identity):return observation|{'reasonCode':'EXECUTION_GROUP_NOT_EMPTY'}
        except (OSError,ValueError,IndexError) as error:
            reason='EXECUTION_NAMESPACE_CHANGED' if isinstance(error,ValueError) and str(error)=='execution namespace changed' else 'EXECUTION_IDENTITY_UNPROVEN'
            return observation|{'reasonCode':reason}
        return observation|{'isolated':True,'proof':'LINUX_PROCESS_GROUP_EMPTY'}

    def launch(self, payload):
        encoded=canonical(payload)+b'\n'
        if len(encoded)>INPUT_LIMIT:c.fail('CHILD_CONTEXT_TOO_LARGE','Private child context exceeds its pipe bound.',503)
        # No inherited database URL, API key, Google token or arbitrary argv.
        environment={key:os.environ[key] for key in ('PATH','LANG','LC_ALL','SSL_CERT_FILE','SSL_CERT_DIR') if key in os.environ}
        # Bind the same inspected source tree even in a read-only candidate mount.
        # The script and module name are fixed installation code, never payload.
        launcher=('import sys; p=sys.argv[1]; p in sys.path or sys.path.insert(0,p); '
                  'from product_mvp.collection.http_worker import main; raise SystemExit(main())')
        try:
            process=subprocess.Popen([sys.executable,'-I','-c',launcher,str(Path(__file__).resolve().parents[2])],
                stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                start_new_session=True,close_fds=True,env=environment,bufsize=0)
        except (FileNotFoundError, PermissionError) as error:
            # Popen reaps a child that reports a synchronous exec failure.
            raise HttpLaunchClosed('HTTP launcher could not execute') from error
        try:
            identity=process_identity(process.pid)
            if not identity or identity['processGroupId']!=process.pid or identity['sessionId']!=process.pid:
                raise ValueError('child group identity unavailable')
            os.set_blocking(process.stdin.fileno(),False)
            return Child(process,identity,encoded)
        except BaseException:
            # No private permit was released, therefore this child cannot acquire.
            process.kill();process.wait(timeout=2)
            raise

    def release(self, child):
        """Nonblocking, at most one bounded write per scheduler tick."""
        if child.process.stdin is None:return
        try:
            child.written+=os.write(child.process.stdin.fileno(),child.payload[child.written:])
            if child.written==len(child.payload):
                child.process.stdin.close();child.process.stdin=None;child.payload=b''
        except BlockingIOError:pass
        except BrokenPipeError:
            child.process.stdin.close();child.process.stdin=None;child.payload=b''

    def exited(self, child):
        return child.process.poll() is not None

    def isolate(self, identity, *, child=None, grace_seconds=1.0, kill_seconds=2.0):
        """Recheck start identity before signalling; verify no live group remains."""
        started=time.monotonic();signals=[]
        try:
            for signum,wait_seconds in ((signal.SIGTERM,grace_seconds),(signal.SIGKILL,kill_seconds)):
                members=group_members(identity)
                if not members:break
                os.killpg(identity['processGroupId'],signum);signals.append(signum.name)
                until=time.monotonic()+wait_seconds
                while time.monotonic()<until:
                    if child:child.process.poll()
                    if not group_members(identity):break
                    time.sleep(0.02)
            if child:
                if child.process.stdin is not None:child.process.stdin.close();child.process.stdin=None
                child.process.poll()
            isolated=not group_members(identity)
        except (OSError,ValueError,IndexError):isolated=False
        return {'isolated':isolated,'proof':'LINUX_PROCESS_GROUP_EMPTY' if isolated else 'ISOLATION_UNPROVEN',
                'identity':identity,'signals':signals,'elapsedMilliseconds':int((time.monotonic()-started)*1000)}


def read_completion(root, item):
    path=completion_path(root,item['intent']['dispatchId'])
    try:
        fd=os.open(path,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
        with os.fdopen(fd,'rb') as stream:
            metadata=os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size>COMPLETION_LIMIT:
                raise ValueError('completion bound')
            raw=stream.read(COMPLETION_LIMIT+1)
    except FileNotFoundError:return None
    envelope=json.loads(raw);intent=item['intent'];run=item['run']
    if not isinstance(envelope,dict):raise ValueError('completion object required')
    failure=envelope.get('format')=='M02_CHILD_FAILURE_V1'
    if failure:
        def unique_object(pairs):
            value={}
            for key,item in pairs:
                if key in value:raise ValueError('duplicate failure field')
                value[key]=item
            return value
        envelope=json.loads(raw,object_pairs_hook=unique_object)
        if (set(envelope)!={'format','dispatchId','attemptId','assignmentGeneration',
                'permitSha256','hostBootId','composition','failureCode'}
                or envelope['failureCode']!=TlsCertificateVerificationFailed.code
                or type(envelope['assignmentGeneration']) is not int
                or any(not isinstance(envelope[key],str) for key in
                    ('dispatchId','attemptId','permitSha256','hostBootId'))
                or not isinstance(envelope['composition'],dict)):
            raise ValueError('invalid child failure envelope')
        if run and canonical(envelope['composition'])!=canonical(run['composition']):
            raise ValueError('completion composition mismatch')
    if (not run or envelope.get('format') not in ('M02_CHILD_COMPLETION_V1','M02_CHILD_FAILURE_V1')
            or envelope.get('dispatchId')!=intent['dispatchId'] or envelope.get('attemptId')!=intent['attemptId']
            or envelope.get('assignmentGeneration')!=intent['assignmentGeneration']
            or envelope.get('permitSha256')!=run['permitSha256'] or envelope.get('composition')!=run['composition']
            or envelope.get('hostBootId')!=run['hostBootId']):
        raise ValueError('completion identity mismatch')
    return {'envelope':envelope,'sha256':hashlib.sha256(raw).hexdigest()}


class HttpSupervisor:
    def __init__(self, coordinator, execution_store, *, memory_bytes, worker_slots=1,
                 poll_seconds=2, process_backend=None, clock_sample=host_clock_sample, process_limit=128,document_backend=None,resource_partition=None):
        if not c.strict_integer(worker_slots,1,8) or not 0.02<=poll_seconds<=30:
            c.fail('INVALID_SUPERVISOR_CONFIGURATION','Finite slot and polling limits required.',503)
        self.coordinator=coordinator;self.store=execution_store
        if not c.strict_integer(process_limit,4,128):
            c.fail('INVALID_SUPERVISOR_CONFIGURATION','Measured finite process/thread allowance required.',503)
        self.process_limit=process_limit
        self.memory_bytes=memory_bytes;self.slots=worker_slots;self.poll_seconds=poll_seconds
        self.backend=process_backend or LinuxProcessBackend();self.clock=clock_sample
        self.document_backend=document_backend
        if document_backend is not None:self.store.bind_document_executor(document_backend,clock_sample)
        self.store.bind_executor(self.backend,self.coordinator.storage_root_id)
        self.identity='m02-'+str(uuid4());self.active={};self.stopping=False
        self.project_cursor=None;self.work_cursors={};self.recovery_cursor=None;self.recovery_complete=False;self.next_recovery=0
        self.physical_stop_cursor=None;self.physical_stop_scan_complete=False
        self.last_errors={};self.shutdown_deadline=None
        self.document_work_cursors={};self.next_kind_by_project={}
        self._retained_schedule_tick = False
        self._retained_deferrals = {}
        self._recovery_deferrals = {}
        self._legacy_identity_missing = {}
        self._http_launch_closed = {}
        self._interruptible_phase = False
        self._http_publications = {}
        self._http_published_final = {}
        self.coordinator.defer_http_publication = self._defer_http_publication
        self._legacy_identity_reported = False
        self.resource_partition=None
        if resource_partition is not None:self.bind_resource_partition(resource_partition)

    def bind_resource_partition(self,partition):
        from .document_execution_model import validate_resource_partition
        partition=validate_resource_partition(partition)
        if not c.strict_integer(self.memory_bytes,
                partition['httpMemoryBytes']+partition['parentMemoryBytes'],
                partition['processMemoryBytes']-partition['documentMemoryBytes']):
            c.fail('DEPLOYMENT_CAPACITY_UNAVAILABLE','Measured parent tree must fit its pools and the installed total memory limit.',503)
        if self.resource_partition is not None and self.resource_partition!=partition:
            c.fail('DOCUMENT_RESOURCE_PARTITION_INVALID','Installed resource partition changed.',409)
        self.resource_partition=partition
        self.coordinator.resource_partition=partition
        self.coordinator.execution_admission=self.execution_admission

    def _http_child_memory(self,request):
        if self.resource_partition is None:return min(self.memory_bytes,request['effectiveLimits']['processMemoryBytes'])
        partition=self.resource_partition;limits=request['effectiveLimits']
        pool=min(partition['httpMemoryBytes'],limits.get('httpMemoryBytes',partition['httpMemoryBytes']))
        occupied=sum(item.get('memoryBytes',partition['httpChildMemoryBytes']) for item in self.active.values() if item.get('kind')!='DOCUMENT')
        available=pool-partition['httpBaseMemoryBytes']-occupied
        cap=min(partition['httpChildMemoryBytes'],limits['processMemoryBytes'])
        if available<cap:c.fail('RESOURCE_LIMIT_EXCEEDED','Installed shared HTTP tree memory pool is occupied.',409)
        return cap

    def execution_admission(self,candidate,kind):
        from .profiles import check_deployment
        limits=candidate['request']['effectiveLimits'];partition=self.resource_partition
        if kind == 'DOCUMENT':
            from .retained_document_source import effective_limits
            limits = effective_limits(candidate['request'], candidate.get('snapshot', {}).get('source', {}))
        check_deployment(limits,**self.coordinator.deployment,parent_partition=partition)
        if limits['processMemoryBytes']>partition['processMemoryBytes']:
            c.fail('DEPLOYMENT_CAPACITY_UNAVAILABLE','Request process envelope exceeds installed deployment.',503)
        if limits.get('format')=='M02_RESOURCE_PROFILE_V2' and any(limits[key]>partition[key] for key in
                ('httpMemoryBytes','documentMemoryBytes','parentMemoryBytes')):
            c.fail('DEPLOYMENT_CAPACITY_UNAVAILABLE','Request pools exceed the trusted installed resource partition.',503)
        if kind=='HTTP':self._http_child_memory(candidate['request'])

    def stop(self, *_):
        self.stopping=True
        if self.shutdown_deadline is None:self.shutdown_deadline=time.monotonic()+55
        if self._interruptible_phase:
            remaining, _ = signal.getitimer(signal.ITIMER_REAL)
            if remaining > 0.25:
                signal.setitimer(signal.ITIMER_REAL, 0.25)

    @contextmanager
    def _http_admission_phase(self, *, retained=False):
        maximum = 2 if self.active else HTTP_IDLE_PREPARATION_MAX_SECONDS
        with self.finalization(maximum=maximum, retained=retained):
            self._interruptible_phase = True
            try:
                if self.stopping:
                    raise FinalizationTimeout('SUPERVISOR_SHUTDOWN')
                yield
            finally:
                self._interruptible_phase = False

    def finalization(self, *, exclude_dispatch=None, maximum=50, require_full=False, retained=False):
        now=time.monotonic();remaining=maximum
        if not self.stopping:
            beats = [self._heartbeat_limit(active) - now - 0.1 for dispatch, active in self.active.items()
                     if dispatch != exclude_dispatch and not (retained and active.get('recovery'))]
            if beats:remaining=min(remaining,max(0.05,min(beats)))
        if self.shutdown_deadline is not None:remaining=min(remaining,max(0.001,self.shutdown_deadline-now))
        if require_full and remaining < maximum:
            raise RetainedPhaseDeferred()
        return finite_finalization(remaining)

    def _retained_document_phase(self, name, operation, *args, **kwargs):
        if self.stopping:
            raise RetainedPhaseDeferred()
        maximum = RETAINED_PHASE_MAX_SECONDS
        with self.finalization(maximum=maximum, require_full=True, retained=True):
            return operation(*args,**kwargs)

    def _record_retained_deferral(self, project, dispatch=None):
        counters, key = ((self._retained_deferrals, project) if dispatch is None
                         else (self.active[dispatch], 'retainedDeferrals'))
        count = counters.get(key, 0)
        if count >= RETAINED_DEFERRAL_REPORT_COUNT:
            return
        counters[key] = count + 1
        if dispatch is None and len(counters) > 128:
            del counters[next(iter(counters))]
        if count + 1 == RETAINED_DEFERRAL_REPORT_COUNT:
            self._record_error(project, c.CollectionError('RETAINED_PHASE_DEFERRED_REPEATEDLY',
                'Retained work repeatedly deferred for heartbeat or shutdown margin.', 409))

    def _record_error(self, project, error):
        # Public operational diagnostics are codes only, never exception text.
        code=getattr(error,'code','SUPERVISOR_OPERATION_FAILED')
        if self.last_errors.get(project)!=code:  # Survives a restart in the container log.
            _LOG.error('M02_SUPERVISOR_STOP project=%s code=%s', project, code)
        self.last_errors[project]=code
        if len(self.last_errors)>128:self.last_errors.pop(next(iter(self.last_errors)))

    def _finish(self, item, isolation, *, recovery=False):
        intent=item['intent'];project=intent['projectId'];dispatch=intent['dispatchId']
        retained=self.store.retained_physical_stop(intent)
        if retained:
            # Reopen the exact stronger evidence. Rewriting it would require a
            # new observation of an execution domain that may no longer exist.
            isolation=retained['isolation']
        else:
            self.store.receipt(intent,'ISOLATED' if isolation['isolated'] else 'ISOLATION_UNKNOWN',isolation)
        if not isolation['isolated']:
            self.store.fence(intent,'ISOLATION_UNPROVEN')
            self.coordinator.finish_prepared_http(item,None,failure_code='ISOLATION_UNPROVEN')
            return
        physical_stop=retained['physicalStop'] if retained else None
        try:
            if physical_stop is None:
                physical_stop=self.store.reconcile_physical_stop(intent,
                    **({'isolation_receipt_id':retained['isolationReceiptId']} if retained else {}))
        except c.CollectionError as error:
            self._record_error(project,error)
            self.store.receipt(intent,'ISOLATION_UNKNOWN',{'reasonCode':error.code,'physicalOccupancyHeld':True})
        completion=None
        try:completion=read_completion(self.coordinator.blobs.root,item)
        except (OSError,ValueError,KeyError,TypeError):pass
        verified=False
        if completion and completion['envelope']['format']=='M02_CHILD_FAILURE_V1':
            # Identity proves the closed failure, not a capture or exact byte
            # settlement. An immutable prior UNKNOWN keeps its reserved cost;
            # settle_recovered requires a verified response and cannot consume
            # this failure-only protocol.
            if not item.get('result'):
                self.store.receipt(intent,'COMPLETION_VERIFIED',{'envelopeSha256':completion['sha256']})
                self.coordinator.finish_prepared_http(item,None,
                    failure_code=TlsCertificateVerificationFailed.code)
            elif physical_stop and not item['result']['settlement'].get('outcomeKnown'):
                self.store.record_recovered_tls_denial(intent, envelope_sha256=completion['sha256'], clock=self.clock)
        elif completion:
            result=completion['envelope']['result']
            retry_after=None
            try:
                self.coordinator._verify_result(result,intent)
                if item.get('result') and not item['result']['settlement'].get('outcomeKnown') and result['response'].get('status')==429:
                    headers=json.loads(self.coordinator._read(result['response']['responseHeadersRef'],intent['accessDomain'],1024*1024))
                    retry_after=retry_after_policy(headers,now=datetime.now(timezone.utc),
                        fallback_seconds=item['request']['effectiveLimits']['retryPausesSeconds'][0])
            except Exception:
                response=result.get('response') if isinstance(result,dict) else None
                observed=429 if isinstance(response,dict) and response.get('status')==429 else None
                # Fence and preserve the origin constraint even when an earlier
                # immutable UNKNOWN result makes finish_http a historical replay.
                self.store.fence(intent,'HTTP_COMPLETION_UNVERIFIED',observed_http_status=observed,
                    completion_sha256=completion['sha256'])
                self.coordinator.finish_prepared_http(item,result,failure_code='HTTP_COMPLETION_UNVERIFIED')
            else:
                verified=True
                self.store.receipt(intent,'COMPLETION_VERIFIED',{'envelopeSha256':completion['sha256']})
                if item.get('result') and not item['result']['settlement'].get('outcomeKnown'):
                    from .origin_circuit import classify
                    self.store.settle_recovered(intent,result,isolation=isolation,envelope_sha256=completion['sha256'],
                        retry_after=retry_after,
                        clock=self.clock() if retry_after or classify(result['response'],None) in {'DENIAL', 'RESET_STREAK'} else None)
                else:
                    self.coordinator.finish_prepared_http(item,result)
        elif not item.get('result'):
            self.store.fence(intent,'HTTP_OUTCOME_UNKNOWN')
            self.coordinator.finish_prepared_http(item,None,failure_code='HTTP_OUTCOME_UNKNOWN')
        # A known committed capture may need boundary publication. The same
        # gate also repairs completed rows after a prior CLOSED receipt.
        if item.get('result') and item['result'].get('admitted'):
            self.coordinator.consume_revalidation(project)
            self.coordinator._publish(project,item['request'],'RECOVERY:'+dispatch)
        self.store.receipt(intent,'CLOSED',{'isolationSha256':c.digest(isolation),
            'completionSha256':completion['sha256'] if completion else None,
            'outcome':'VERIFIED_COMPLETION' if verified else 'UNKNOWN_RESERVED', 'recovery':recovery,
            'physicalStopSha256':c.digest(physical_stop['body']) if physical_stop else None})

    def _recover_document_item(self, item, intent):
        if self.document_backend is None:
            self._record_error(intent['projectId'],RuntimeError('DOCUMENT_BROKER_UNAVAILABLE'));return
        if not item['run']:
            self.store.fence(intent,'DOCUMENT_DISPATCH_WITHOUT_RUN_UNKNOWN')
            self.coordinator.store.record_document_unknown(intent['projectId'],intent['dispatchId'],'DOCUMENT_DISPATCH_WITHOUT_RUN_UNKNOWN')
            return
        if item.get('leaseCurrent') and intent.get('hostBootId')==self.clock()['bootId']:return
        if intent['dispatchId'] in self.active:return
        prepared=self.coordinator.store.recover_document_context(intent)
        state=self.document_backend.start(prepared,None,item['run'])
        self.active[intent['dispatchId']]={'item':prepared,'run':item['run'],'documentState':state,'kind':'DOCUMENT',
            'heartbeat':time.monotonic()+10,'recovery':True}
        return

    def _recover_http_item(self, item, intent):
        retained=self.store.retained_physical_stop(intent)
        prior_boot = not retained and intent.get('hostBootId') != self.clock()['bootId']
        # An exact retained stopped execution has no live leased
        # child to protect. Without that proof, leave current leases.
        if not retained and item.get('leaseCurrent') and not prior_boot:return
        if retained:
            isolation=retained['isolation']
        elif prior_boot:
            # A caller-selected clock boot is never physical proof.
            observation=self.backend.physical_stop_observation(item['run'],item['child'],
                installation_id=self.coordinator.storage_root_id) if item['run'] and item['child'] else {}
            isolation={'isolated':observation.get('isolated') is True,'proof':observation.get('proof','ISOLATION_UNPROVEN'),
                'identity':item['child'],'clockContinuityVerified':False}
        elif item['child']:
            isolation=self.backend.isolate(item['child'])
        elif item['run']:
            # Crash between spawn and CHILD_BOUND leaves no released
            # permit, but absence of counters still holds full cost.
            isolation={'isolated':False,'proof':'CHILD_IDENTITY_MISSING'}
        else:
            isolation={'isolated':False,'proof':'LEGACY_EXECUTION_IDENTITY_MISSING'}
        self._finish(item,isolation,recovery=True)
        key = (intent['projectId'], intent['dispatchId'])
        if key in self._http_launch_closed:
            self.store.record_never_released(intent, self._http_launch_closed[key][1])
            self._http_launch_closed.pop(key)
        elif (not retained and item['run'] and not item['child']
                and intent.get('supervisorRunId') == item['run']['runId']
                and (prior_boot or isolation.get('proof') == 'CHILD_IDENTITY_MISSING')):
            # Any completion file, even one we cannot validate, holds the slot.
            try:
                completion_path(self.coordinator.blobs.root, intent['dispatchId']).lstat()
            except FileNotFoundError:
                closure = 'FENCED_UNBOUND_PRIOR_BOOT' if prior_boot else 'FENCED_UNBOUND_AFTER_DEADLINE'
                self.store.record_never_released(intent, closure, clock=self.clock())
        if (not self.stopping and isolation.get('proof') == 'LEGACY_EXECUTION_IDENTITY_MISSING'
                and item['run'] is None and item['child'] is None):
            key = (intent['projectId'], intent['dispatchId'])
            self._legacy_identity_missing[key] = c.digest(item.get('result'))
            if len(self._legacy_identity_missing) > RECOVERY_LEGACY_IDENTITY_LIMIT:
                self._legacy_identity_missing.pop(next(iter(self._legacy_identity_missing)))

    def _known_legacy_identity_missing(self, item, intent):
        if self.stopping or intent.get('kind') == 'DOCUMENT' or item['run'] is not None or item['child'] is not None:
            return False
        previous_result = self._legacy_identity_missing.get((intent['projectId'], intent['dispatchId']))
        # Retained stop proof requires both a run and a child receipt. A new result
        # or newly available execution identity must go through normal recovery.
        return previous_result is not None and previous_result == c.digest(item.get('result'))

    def _recover_physical_stop(self, candidate):
        if not candidate['integrityValid']:
            c.fail('CORRUPT_DISPATCH','Recovery discovery identity failed integrity.',503)
        self.store.reconcile_physical_stop(candidate['intent'])

    def _recovery_phase_budget(self, key):
        try:
            if self.stopping:
                budget = self.finalization()
            else:
                self._retained_schedule_tick = True
                # Recovered documents have no heartbeat this supervisor can renew.
                budget = self.finalization(maximum=RECOVERY_PHASE_MAX_SECONDS,
                                           require_full=True, retained=True)
        except RetainedPhaseDeferred:
            count = self._recovery_deferrals.get(key, 0)
            if count < RECOVERY_DEFERRAL_REPORT_COUNT:
                self._recovery_deferrals[key] = count + 1
                if len(self._recovery_deferrals) > RECOVERY_DEFERRAL_KEY_LIMIT:
                    self._recovery_deferrals.pop(next(iter(self._recovery_deferrals)))
                if count + 1 == RECOVERY_DEFERRAL_REPORT_COUNT:
                    self._record_error(key[1], c.CollectionError(
                        'RECOVERY_PHASE_DEFERRED_REPEATEDLY',
                        'Recovery work repeatedly deferred for heartbeat or shutdown margin.', 409))
            return None
        self._recovery_deferrals.pop(key, None)
        return budget

    def _run_recovery_item(self, phase, intent, recover, *args):
        budget = self._recovery_phase_budget((phase, intent['projectId'], intent['dispatchId']))
        if budget is None:
            return False
        with budget:
            recover(*args)
        return True

    def recover_page(self):
        """Recovery precedes new work; bounded pages include every old dispatch."""
        if not self.physical_stop_scan_complete:
            try:
                with self.finalization(maximum=2):
                    candidates=self.store.physical_stop_candidates(self.physical_stop_cursor,limit=1)
                for candidate in candidates:
                    intent = candidate['intent']
                    try:
                        if not self._run_recovery_item('physical_stop', intent, self._recover_physical_stop, candidate):
                            return
                    except (Exception,FinalizationTimeout) as error:
                        self._record_error(candidate['projectId'],error)
                    self.physical_stop_cursor=candidate['cursor']
                if not candidates:self.physical_stop_scan_complete=True
            except (Exception,FinalizationTimeout) as error:
                self._record_error('_physical_stop_recovery',error);return
            if candidates:return
        try:
            cursor = self.recovery_cursor
            budget = (self.finalization(maximum=2) if self.stopping else
                      self._recovery_phase_budget(('selection', '_recovery', cursor)))
            if budget is None:
                return
            with budget:
                page=self.store.outstanding(cursor,limit=1)
        except (Exception,FinalizationTimeout) as error:
            self._record_error('_recovery',error);return
        for item in page:
            intent=item['intent']
            if self._known_legacy_identity_missing(item, intent):
                self.recovery_cursor=item['cursor']
                continue
            try:
                if intent.get('kind')=='DOCUMENT' and (
                        self.stopping or 'retainedBasisRef' in intent.get('job', {})):
                    self._recover_document_item(item, intent)
                else:
                    recover = self._recover_document_item if intent.get('kind')=='DOCUMENT' else self._recover_http_item
                    if not self._run_recovery_item('outstanding', intent, recover, item, intent):
                        return
            except (Exception,FinalizationTimeout) as error:
                self._record_error(intent['projectId'],error)
            self.recovery_cursor=item['cursor']
        if not page:
            self.recovery_complete=True;self.next_recovery=time.monotonic()+10
            if self._legacy_identity_missing and not self._legacy_identity_reported:
                self._legacy_identity_reported = True
                _LOG.warning('LEGACY_EXECUTION_IDENTITY_MISSING count=%d', len(self._legacy_identity_missing))

    def _prepare_supervised_http(self, project, **kwargs):
        permit = secrets.token_hex(32)

        def registration():
            return self.store.prepare_http_registration(permit_sha256=hashlib.sha256(permit.encode()).hexdigest(),
                composition=self.coordinator.composition.to_payload()|{'storageRootId':self.coordinator.storage_root_id})

        prepared = self.coordinator.prepare_http(project, http_registration=registration, **kwargs)
        if prepared['state'] == 'DISPATCHED':
            prepared['_httpPermit'] = permit
        return prepared

    def _start(self, prepared):
        item=prepared['prepared'];intent=item['intent']
        if '_httpPermit' in prepared:
            permit = prepared['_httpPermit']
            prepared['_httpPermit'] = None
            run = item.get('run')
            if (not permit or not run or run['runId'] != intent.get('supervisorRunId')
                    or run['permitSha256'] != hashlib.sha256(permit.encode()).hexdigest()):
                c.fail('SUPERVISOR_RUN_REQUIRED', 'HTTP launch requires the newly committed permit binding.', 409)
        else:
            permit=secrets.token_hex(32)
            run=self.store.register(intent,permit_sha256=hashlib.sha256(permit.encode()).hexdigest(),
                composition=self.coordinator.composition.to_payload()|{'storageRootId':self.coordinator.storage_root_id})
            if not run:return
        item['run']=run
        if intent.get('kind')=='DOCUMENT':
            if self.document_backend is None:c.fail('DOCUMENT_BROKER_UNAVAILABLE','Installed document backend required.',503)
            state=self.document_backend.start(item,permit,run)
            self.active[intent['dispatchId']]={'item':item,'run':run,'documentState':state,'kind':'DOCUMENT','heartbeat':time.monotonic()+10}
            return
        key = (intent['projectId'], intent['dispatchId'])
        child=None
        launch_entered=False
        try:
            if self.stopping:
                raise HttpLaunchClosed('Admission stopped before HTTP launch')
            memory=self._http_child_memory(item['request'])
            payload=self.coordinator.acquisition_context(item)|{'permit':permit,
                'storageRoot':str(self.coordinator.blobs.root),'processLimit':self.process_limit,'memoryBytes':memory}
            launch_entered=True
            child=self.backend.launch(payload)
            if self.stopping:
                c.fail('SUPERVISOR_SHUTDOWN','Admission stopped before HTTP child binding.',409)
            # Never release context until durable PID + start/session binding.
            self.store.receipt(intent,'CHILD_BOUND',child.identity)
        except (Exception,FinalizationTimeout) as error:
            closure = 'LAUNCH_CLOSED' if not launch_entered or isinstance(error, HttpLaunchClosed) else None
            if child:
                # Preserve durable state for recovery rather than blocking other
                # live children on another project's failed launch transaction.
                isolation = self.backend.isolate(child.identity,child=child)
                if isolation['isolated'] is True and isolation['proof'] == 'LINUX_PROCESS_GROUP_EMPTY':
                    closure = 'UNBOUND_CHILD_ISOLATED'
            if closure and intent.get('supervisorRunId') == run['runId']:
                self._http_launch_closed[key] = (item, closure)
            raise
        self.active[intent['dispatchId']]={'item':item,'child':child,'heartbeat':time.monotonic()+10,'memoryBytes':memory}
        try:
            if not self.stopping:
                self.backend.release(child)
        except (Exception,FinalizationTimeout):
            self.backend.isolate(child.identity,child=child)
            raise

    def _defer_http_publication(self, project, request, transition):
        from .publication_cadence import DIAGNOSTIC_PREFIXES
        key = (project, request['requestId'], request['requestVersion'])
        diagnostic = transition.startswith(DIAGNOSTIC_PREFIXES)
        pending = self._http_publications.setdefault(key, {})
        previous = pending.get(diagnostic)
        pending[diagnostic] = (request, transition, previous[2] if previous else 0)
        if self._http_published_final.get(project) == key:
            self._http_published_final.pop(project)

    def http_publication_complete(self, project, request_id, version):
        key = (project, request_id, version)
        return self._http_published_final.get(project) == key and key not in self._http_publications

    def _publish_pending_http(self):
        if self.active:
            return False
        now = time.monotonic()
        ready = next(((key, kind, entry) for key, pending in self._http_publications.items()
                      for kind, entry in pending.items() if entry[2] <= now), None)
        if ready is None:
            return False
        key, kind, (request, transition, _) = ready
        project = key[0]
        try:
            with self.finalization(maximum=HTTP_PUBLICATION_MAX_SECONDS):
                self._interruptible_phase = True
                token = IDLE_HTTP_PUBLICATION_DEADLINE.set(SQL_DEADLINE.get())
                try:
                    if self.stopping:
                        raise FinalizationTimeout('SUPERVISOR_SHUTDOWN')
                    result = self.coordinator._publish_now(project, request, transition)
                finally:
                    IDLE_HTTP_PUBLICATION_DEADLINE.reset(token)
                    self._interruptible_phase = False
            if result.get('reasonCode') in {'REQUEST_SUPERSEDED', 'PUBLICATION_REQUEST_NOT_CURRENT'}:
                self._http_publications.pop(key)
                return False
            failed = (result.get('state') == 'BLOCKED'
                      or result.get('reasonCode') == 'PUBLICATION_CLOSURE_PENDING')
        except (Exception, FinalizationTimeout) as error:
            self._record_error(project, error)
            failed = True
        pending = self._http_publications[key]
        if failed:
            # Rotate the backed-off key so another project can publish first.
            current_request, current_transition, _ = pending[kind]
            pending[kind] = (current_request, current_transition, time.monotonic() + HTTP_PUBLICATION_RETRY_SECONDS)
            self._http_publications[key] = self._http_publications.pop(key)
            return False
        if result.get('cadence', {}).get('kind') == 'FINAL' and result['cadence'].get('complete'):
            self._http_published_final[project] = key
        if pending[kind] is ready[2]:
            pending.pop(kind)
        if not pending:
            self._http_publications.pop(key)
        if kind and self._http_published_final.get(project) == key:
            # A diagnostic that followed FINAL needs a fresh positive check.
            self._defer_http_publication(project, request, 'STATE:AFTER_DIAGNOSTIC')
        return True

    @staticmethod
    def _heartbeat_limit(active):
        """A child waiting for a busy database does not shorten the work of its peers."""
        since = active.get('heartbeatBusySince')
        return active['heartbeat'] if since is None else max(active['heartbeat'], since + HEARTBEAT_RETRY_SECONDS)

    @staticmethod
    def _heartbeat_can_wait(active, error):
        """The lease still holds: ask a busy database again in a second."""
        if active.get('kind') == 'DOCUMENT':
            return False
        since = active.setdefault('heartbeatBusySince', time.monotonic())
        # A stopped child only waits to be finished, which checks the lease and the permission itself.
        return bool(active.get('finishIsolation') or isinstance(error, DATABASE_BUSY)
                    and time.monotonic() - since < HEARTBEAT_RETRY_SECONDS)

    def tick(self):
        self._retained_schedule_tick = False
        # All due leases are serviced before any mailbox/upload/output command.
        for dispatch,active in list(self.active.items()):
            if time.monotonic()<active['heartbeat'] or active.get('recovery'):continue
            pause=10
            try:
                intent = active['item']['intent']
                retained = 'retainedBasisRef' in intent.get('job', {})
                # A due lease takes priority over optional work. Keep the
                # peer heartbeat and shutdown caps while allowing the retained snapshot.
                maximum = RETAINED_PHASE_MAX_SECONDS if retained else 2
                with self.finalization(exclude_dispatch=dispatch, maximum=maximum, retained=retained):
                    clock = self.clock if active.get('kind') == 'DOCUMENT' else self.clock()
                    if not self.store.heartbeat(intent,clock) and not active.get('finishIsolation'):
                        active['pendingReason']='HEARTBEAT_FENCED'
                active.pop('heartbeatBusySince',None)
            except (Exception,FinalizationTimeout) as error:
                if self._heartbeat_can_wait(active,error):pause=1
                else:active['pendingReason']='HEARTBEAT_FENCED'
                self._record_error(active['item']['intent']['projectId'],error)
            active['heartbeat']=time.monotonic()+pause
        for dispatch,active in list(self.active.items()):
            item=active['item'];intent=item['intent']
            if active.get('kind')=='DOCUMENT':
                try:
                    reason=active.get('pendingReason') or ('SUPERVISOR_SHUTDOWN' if self.stopping else None)
                    retained = 'retainedBasisRef' in intent.get('job', {})
                    if retained:
                        self._retained_schedule_tick = True
                        maximum = RETAINED_PHASE_MAX_SECONDS
                        # A live document still needs its own heartbeat; recovery has no lease to renew.
                        if (not self.stopping and not active.get('recovery')
                                and active['heartbeat'] - time.monotonic() - 0.1 < maximum):
                            raise RetainedPhaseDeferred()
                        phase_budget = self.finalization(exclude_dispatch=dispatch,
                            maximum=maximum, require_full=True, retained=True)
                        active.pop('retainedDeferrals', None)
                    else:
                        if reason:self.store.fence(intent,reason)
                        phase_budget = self.finalization(exclude_dispatch=dispatch, maximum=2)
                    with phase_budget:
                        if retained and reason:
                            self.store.fence(intent, reason)
                        terminal=self.document_backend.step(active['documentState'],self.clock(),stop_reason=reason)
                    if active['documentState'].get('neverStartedClosing'):
                        # The immutable UNKNOWN has ended the original lease.
                        active['recovery'] = True
                    if terminal['state']=='TERMINAL':
                        with self.finalization(exclude_dispatch=dispatch, retained=retained):
                            result=self.coordinator.finish_prepared_document(item,terminal,run=active['run'])
                            self.store.receipt(intent,'CLOSED',{'outcome':'DOCUMENT_RETAINED','admitted':result['admitted']})
                        del self.active[dispatch]
                    elif (terminal.get('reason') == 'RETAINED_COMMAND_OUTCOME_UNKNOWN_STOP_BLOCKED'
                            and not active.get('retainedDeadlineRecorded')
                            and datetime.now(timezone.utc) >= datetime_deadline(item['request'])):
                        with self.finalization(exclude_dispatch=dispatch, maximum=2, retained=True):
                            pending = self.document_backend.broker.control_command(intent, active['run'], pending=True)
                            result = self.coordinator.store.finalize_expired_retained(intent, pending) if pending else None
                        if result is not None:
                            # Keep servicing the broker until real isolation can be proved.
                            active['retainedDeadlineRecorded'] = True
                except RetainedPhaseDeferred:
                    self._record_retained_deferral(intent['projectId'], dispatch)
                    continue
                except (Exception,FinalizationTimeout) as error:
                    active['pendingReason']='DOCUMENT_RECONCILIATION_REQUIRED';self._record_error(intent['projectId'],error)
                continue
            child=active['child'];reason=active.get('pendingReason')
            try:
                if self.stopping:reason='SUPERVISOR_SHUTDOWN'
                elif self.clock()['monotonicMilliseconds']>=intent['attemptDeadlineMonotonicMilliseconds']:
                    reason='ATTEMPT_DEADLINE_EXCEEDED'
                elif time.monotonic()>=active['heartbeat']:
                    pause=10
                    try:
                        with self.finalization(exclude_dispatch=dispatch,maximum=2):
                            if not self.store.heartbeat(intent,self.clock()) and not active.get('finishIsolation'):
                                reason='HEARTBEAT_FENCED'
                        active.pop('heartbeatBusySince',None)
                    except (Exception,FinalizationTimeout) as error:
                        if not self._heartbeat_can_wait(active,error):raise
                        self._record_error(intent['projectId'],error);pause=1
                    active['heartbeat']=time.monotonic()+pause
                if not reason and not self.stopping:
                    self.backend.release(child)
                if reason or self.backend.exited(child):
                    with self.finalization(exclude_dispatch=dispatch):
                        if reason:self.store.fence(intent,reason)
                        isolation=(active.get('shutdownIsolation') or active.get('finishIsolation')
                            or self.backend.isolate(child.identity,child=child))
                        if isolation['isolated']:active['finishIsolation']=isolation
                        self._finish(item,isolation)
                    del self.active[dispatch]
            except (Exception,FinalizationTimeout) as error:
                self._record_error(intent['projectId'],error)
                # SQL/verification failure cannot leave a live socket running.
                isolation=active.get('finishIsolation') or self.backend.isolate(child.identity,child=child)
                since=active.setdefault('finishBusySince',time.monotonic())
                if (active.get('finishIsolation') and not reason and isinstance(error,DATABASE_BUSY)
                        and time.monotonic()-since<FINISH_RETRY_SECONDS):
                    # The answer is on disk and only the database was busy, for example while the
                    # cabinet reads the project. Every step repeats safely; the slot stays taken.
                    continue
                if isolation['isolated']:self.active.pop(dispatch,None)
        if self.stopping:return
        if self.recovery_complete and time.monotonic()>=self.next_recovery:
            self.recovery_complete=False;self.recovery_cursor=None
            self.physical_stop_scan_complete=False;self.physical_stop_cursor=None
        if not self.recovery_complete:
            self.recover_page();return
        if self._publish_pending_http() or self.stopping:return
        free=self.slots-len(self.active)
        if free<=0:return
        try:
            retained_recovery = any(active.get('recovery') and
                'retainedBasisRef' in active['item']['intent'].get('job', {}) for active in self.active.values())
            selection = (self._http_admission_phase(retained=retained_recovery)
                         if self.document_backend is None else self.finalization(maximum=2, retained=retained_recovery))
            with selection:
                project_modes = getattr(self.store, 'project_modes', None)
                if self.document_backend is not None and project_modes is not None:
                    page = project_modes(self.project_cursor, limit=1)
                else:
                    page = [(project, None) for project in self.store.projects(self.project_cursor, limit=1)]
        except (Exception,FinalizationTimeout) as error:
            self._record_error('_scheduler',error);return
        if not page:self.project_cursor=None;return
        for project, mode in page:
            previous_project = self.project_cursor
            self.project_cursor=project
            if len(self.active)>=self.slots:break
            try:
                if mode == 'RETAINED_PROCESSING_V1' and self.document_backend is not None:
                    self._retained_schedule_tick = True
                    prepared=self.coordinator.prepare_document(project,worker_identity=self.identity,dispatch_id=str(uuid4()),
                        after_work_id=self.document_work_cursors.get(project),scan_limit=16,retained=True,
                        phase=self._retained_document_phase,start=self._start)
                    self._retained_deferrals.pop(project, None)
                    self.document_work_cursors[project]=prepared.get('scanCursor')
                    if prepared.get('reasonCode'):
                        self._record_error(project, c.CollectionError(prepared['reasonCode'], 'Retained PDF intake diagnostic.', 409))
                    continue
                document=self.document_backend is not None and self.next_kind_by_project.get(project,'DOCUMENT')=='DOCUMENT'
                self.next_kind_by_project[project]='HTTP' if document else 'DOCUMENT'
                preparation = self.finalization(maximum=2) if document else self._http_admission_phase()
                with preparation:
                    if document:
                        prepared=self.coordinator.prepare_document(project,worker_identity=self.identity,dispatch_id=str(uuid4()),
                            after_work_id=self.document_work_cursors.get(project),scan_limit=16)
                        self.document_work_cursors[project]=prepared.get('scanCursor')
                    else:
                        prepared=self._prepare_supervised_http(project,worker_identity=self.identity,dispatch_id=str(uuid4()),
                            after_work_id=self.work_cursors.get(project),scan_limit=16)
                        if prepared['state']=='SCAN_YIELDED':
                            self.work_cursors[project]=prepared['scanCursor']
                        else:
                            self.work_cursors.pop(project,None)
                    if document and prepared['state']=='DISPATCHED':self._start(prepared)
                if not document and prepared['state']=='DISPATCHED':
                    # A committed reservation gets a separate bounded launch phase.
                    # The absolute attempt deadline still belongs to the dispatch.
                    with self.finalization(maximum=2):
                        self._start(prepared)
            except RetainedPhaseDeferred:
                self.project_cursor = previous_project
                self._record_retained_deferral(project)
            except (Exception,FinalizationTimeout) as error:
                self._retained_deferrals.pop(project, None)
                self._record_error(project,error)
        if len(self.work_cursors)>128:
            # Cursors are scheduling hints; removing one cannot reset SQL state.
            self.work_cursors.pop(next(iter(self.work_cursors)))
        if len(self.document_work_cursors)>128:self.document_work_cursors.pop(next(iter(self.document_work_cursors)))
        if len(self.next_kind_by_project)>128:self.next_kind_by_project.pop(next(iter(self.next_kind_by_project)))

    def _next_tick_delay(self):
        delay = min(self.poll_seconds,0.25) if self.active else self.poll_seconds
        if not self._retained_schedule_tick:
            return delay
        now = time.monotonic()
        deadlines = [active['heartbeat'] for active in self.active.values() if not active.get('recovery')]
        if self.shutdown_deadline is not None:
            deadlines.append(self.shutdown_deadline)
        return max(0.0, min(delay, min(deadlines, default=now + delay) - now))

    def drain_http_launch_closures(self):
        # The launching supervisor is the only process holding this observation.
        if not self.stopping:
            raise RuntimeError('HTTP launch closure drain requires stopped admission')
        while self._http_launch_closed and time.monotonic() < self.shutdown_deadline:
            key, (item, closure) = next(iter(self._http_launch_closed.items()))
            intent = item['intent']
            try:
                with self.finalization():
                    self._finish(item, {'isolated': False, 'proof': closure}, recovery=True)
                    self.store.record_never_released(intent, closure)
                self._http_launch_closed.pop(key)
            except (Exception, FinalizationTimeout) as error:
                self._record_error(intent['projectId'], error)
                time.sleep(min(0.25, max(0, self.shutdown_deadline - time.monotonic())))
        if self._http_launch_closed:
            raise RuntimeError('SUPERVISOR_SHUTDOWN_RECONCILIATION_REQUIRED')

    def run(self):
        signal.signal(signal.SIGTERM,self.stop);signal.signal(signal.SIGINT,self.stop)
        while not self.stopping:
            self.tick();time.sleep(self._next_tick_delay())
        deadline=self.shutdown_deadline or time.monotonic()+55
        # Isolate every active socket before spending the shutdown budget on SQL
        # publication; a slow first project cannot leave other children running.
        for active in self.active.values():
            if active.get('kind')=='DOCUMENT':active['pendingReason']='SUPERVISOR_SHUTDOWN'
            else:active['shutdownIsolation']=self.backend.isolate(active['child'].identity,child=active['child'])
        while self.active and time.monotonic()<deadline:
            self.tick()
        self.drain_http_launch_closures()
        if self.active:
            # Never claim stopped while a live/unknown group remains.
            raise RuntimeError('SUPERVISOR_SHUTDOWN_RECONCILIATION_REQUIRED')
