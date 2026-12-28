"""Optional M02 worker composition. Web/Uvicorn never starts this scheduler.

Readiness is measured in the actual Linux container; environment variables do
not certify memory, process isolation or disk space. Profiles remain owner
activated and checked again before every dispatch. PDF capability is separate.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time

import psycopg

from product_mvp.config import Settings
from product_mvp.db import require_current_schema
from . import contracts as c
from .blobs import BlobStore
from .composition import inspect_composition
from .production import ProductionCoordinator, host_clock_sample
from .production_store import ProductionCollectionStore
from .supervisor import HttpSupervisor, SQL_DEADLINE
from .supervisor_store import SupervisorStore



class BoundedConnection:
    """Clamp every runtime query to its parent finalization deadline.

    The proxy also catches base-store attempts to increase statement/lock
    timeouts. No socket or filesystem work is performed under database locks.
    """
    def __init__(self,connection):self.connection=connection

    def execute(self,query,params=None,*,_publication_insert=False,**kwargs):
        deadline = SQL_DEADLINE.get()
        remaining = deadline-time.monotonic() if deadline is not None else 5.0
        if not _publication_insert or deadline is None:
            remaining = min(5.0, remaining)
        if remaining<=0:raise TimeoutError('FINALIZATION_DEADLINE_EXCEEDED')
        milliseconds=max(1,int(remaining*1000))
        self.connection.execute("SELECT set_config('statement_timeout',%s,true),set_config('lock_timeout',%s,true)",
            (str(milliseconds),str(min(1000,milliseconds))))
        # SET LOCAL in inherited lock methods must not weaken these caps.
        if isinstance(query,str) and query.strip().lower().startswith(('set local statement_timeout','set local lock_timeout')):
            return self.connection.execute('SELECT 1')
        return self.connection.execute(query,params,**kwargs)

    def execute_with_deadline(self, deadline, query, *args, **kwargs):
        outer = SQL_DEADLINE.get()
        token = SQL_DEADLINE.set(min(outer, deadline) if outer is not None else deadline)
        try:
            return self.execute(query, *args, **kwargs)
        finally:
            SQL_DEADLINE.reset(token)

    def __getattr__(self,name):return getattr(self.connection,name)


def connection_factory(database_url):
    @contextmanager
    def connect():
        remaining=SQL_DEADLINE.get()
        timeout=3 if remaining is None else max(1,min(3,int(remaining-time.monotonic())))
        if remaining is not None and remaining<=time.monotonic():raise TimeoutError('FINALIZATION_DEADLINE_EXCEEDED')
        with psycopg.connect(database_url,connect_timeout=timeout,
                options='-c statement_timeout=5000 -c lock_timeout=1000') as connection:
            yield BoundedConnection(connection)
    return connect


def _finite_cgroup(root, name):
    values=[];current=root
    while True:
        content=(current/name).read_text().strip()
        if content!='max':
            value=int(content)
            if value<=0:raise ValueError('cgroup limit')
            values.append(value)
        if current==Path('/sys/fs/cgroup'):break
        current=current.parent
    if not values:raise ValueError('unbounded cgroup')
    return min(values)


def inspect_installation(storage_root):
    """Measured prerequisites, never a claim based on Windows venv metadata."""
    if (sys.platform!='linux' or threading.current_thread() is not threading.main_thread()
            or not hasattr(signal,'setitimer')):
        c.fail('SUPERVISION_UNAVAILABLE','Linux process-group and main-thread timer controls required.',503)
    try:
        clock=host_clock_sample()
        status=dict(line.split(':',1) for line in Path('/proc/self/status').read_text().splitlines() if ':' in line)
        if int(status['CapEff'].strip(),16)!=0 or status['NoNewPrivs'].strip()!='1':
            raise ValueError('process privileges')
        groups=Path('/proc/self/cgroup').read_text().splitlines()
        unified=[line[3:] for line in groups if line.startswith('0::')]
        if len(unified)!=1 or '..' in Path(unified[0]).parts:raise ValueError('cgroup identity')
        base=Path('/sys/fs/cgroup');root=base/unified[0].lstrip('/')
        # A private cgroup namespace exposes its delegated limit at mount root.
        if not root.exists() and (base/'memory.max').exists():root=base
        memory=_finite_cgroup(root,'memory.max');pids=_finite_cgroup(root,'pids.max')
        if memory<128*1024**2 or pids<4:raise ValueError('cgroup capacity')
        fs=os.statvfs(storage_root);free=fs.f_bavail*fs.f_frsize
        if free<20*1024**2:raise ValueError('disk capacity')
        if os.stat(storage_root).st_mode&0o077:raise ValueError('private storage permissions')
    except (OSError,ValueError,KeyError):
        c.fail('SUPERVISION_UNAVAILABLE','Measured process-tree limits, privileges or private storage are unavailable.',503)
    return {'format':'M02_LINUX_READINESS_V1','hostBootId':clock['bootId'],
        'memoryBytes':memory,'pidsLimit':pids,'diskFreeBytes':free,
        'memoryLimitProof':'CGROUP_V2_EFFECTIVE_MEMORY_MAX','processLimitProof':'CGROUP_V2_EFFECTIVE_PIDS_MAX',
        'processControl':'LINUX_SESSION_START_IDENTITY_V1','capabilities':['HTTP_HTML_V1'],
        'deployment':{'memory_bytes':memory,'temporary_bytes':free-10*1024**2,
                      'retained_headroom_bytes':10*1024**2}}


def bind_storage_id(blobs, storage_root_id):
    marker=blobs.root/'storage-root-id'
    try:
        fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600)
    except FileExistsError:pass
    else:
        with os.fdopen(fd,'wb') as stream:
            stream.write(storage_root_id.encode('ascii'));stream.flush();os.fsync(stream.fileno())
        blobs._sync_directory(blobs.root)
    fd=os.open(marker,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
    with os.fdopen(fd,'rb') as stream:
        if stream.read(129)!=storage_root_id.encode('ascii'):
            c.fail('STORAGE_IDENTITY_MISMATCH','Storage root belongs to a different installation identity.',503)


def create_collection_store(settings):
    """Shared API/coordinator composition; constructing a store performs no IO.

    DISABLED permits historical reads only. Callers guard admission/execution
    before invoking mutating methods.
    """
    if settings.collection_runtime_mode not in {'DISABLED','HTTP_HTML_V1','HTTP_DOCUMENT_V2'}:
        c.fail('UNSUPPORTED_EXECUTOR','Supported explicit collection runtime mode required.',503)
    if settings.collection_runtime_mode != 'DISABLED':
        from .production import product_search_executor
        product_search_executor(search_enabled=getattr(settings, 'search_enabled', False))
    return ProductionCollectionStore('', connection_factory=connection_factory(settings.database_url.get_secret_value()),
        runtime_context_settings=settings)


def create_supervisor(settings):
    from .production import product_search_executor
    product_search_executor(search_enabled=getattr(settings, 'search_enabled', False))
    if settings.collection_runtime_mode=='DISABLED':return None
    if settings.collection_runtime_mode not in {'HTTP_HTML_V1','HTTP_DOCUMENT_V2'}:
        c.fail('UNSUPPORTED_EXECUTOR','Supported explicit collection runtime mode required.',503)
    # Reject unsupported platforms before creating any directories or DB work.
    if sys.platform!='linux':c.fail('SUPERVISION_UNAVAILABLE','Production collection requires verified Linux supervision.',503)
    composition=inspect_composition()
    blobs=BlobStore(settings.collection_storage_root)
    readiness=inspect_installation(blobs.root)
    bind_storage_id(blobs,settings.collection_storage_root_id)
    connect=connection_factory(settings.database_url.get_secret_value())
    with connect() as connection:
        require_current_schema(connection.execute('SELECT COALESCE(MAX(version),0) FROM schema_versions').fetchone()[0])
    store=create_collection_store(settings)
    coordinator=ProductionCoordinator(store,blobs,storage_root_id=settings.collection_storage_root_id,
        deployment=readiness['deployment'],composition_receipt=composition)
    supervisor=HttpSupervisor(coordinator,SupervisorStore(store),memory_bytes=readiness['memoryBytes'],
        worker_slots=settings.collection_worker_slots,poll_seconds=settings.collection_poll_seconds,
        process_limit=min(128,readiness['pidsLimit']))
    if settings.collection_runtime_mode=='HTTP_DOCUMENT_V2':
        from .document_stop import validate_installation
        from .document_broker_protocol import decode_json
        from .document_broker_client import DocumentBrokerClient
        from .document_broker_store import DocumentBrokerStore
        from .document_backend import DocumentBackend
        descriptor=settings.collection_document_installation_file
        for path in (descriptor,settings.collection_document_request_key_file,settings.collection_document_receipt_key_file):
            metadata=path.lstat()
            if (path.is_symlink() or not path.is_file() or metadata.st_uid!=os.getuid() or metadata.st_mode&0o022):
                c.fail('DOCUMENT_INSTALLATION_UNAVAILABLE','Installation-owned ordinary private deployment files required.',503)
        with descriptor.open('rb') as stream:installation=validate_installation(decode_json(stream.read(1024*1024+1)))
        if installation['linuxBootId']!=readiness['hostBootId'] or installation['storageRootId']!=settings.collection_storage_root_id:
            c.fail('DOCUMENT_CLOCK_DOMAIN_MISMATCH','Installed document host/storage must match the actual parent kernel and storage.',503)
        supervisor.bind_resource_partition(installation.get('resourcePartition'))
        client=DocumentBrokerClient.from_files(inbox=installation['mailbox']['inbox'],outbox=installation['mailbox']['outbox'],
            installation_id=installation['installationId'],parent_id=installation['parentId'],broker_id=installation['brokerId'],
            request_key_file=settings.collection_document_request_key_file,receipt_key_file=settings.collection_document_receipt_key_file)
        broker=DocumentBrokerStore(store,blobs,client,installation)
        backend=DocumentBackend(coordinator,supervisor.store,broker,
            finish_never_started=coordinator.finish_prepared_document)
        supervisor.document_backend=backend;supervisor.store.bind_document_executor(backend,host_clock_sample)
        readiness['capabilities']=['HTTP_HTML_V1','DOCUMENT_INVENTORY','NATIVE_TEXT_V1','NATIVE_SIMPLE_TABLE_V1']
    supervisor.readiness=readiness
    return supervisor


def main():
    try:
        supervisor=create_supervisor(Settings())
        if supervisor is None:
            print(json.dumps({'state':'DISABLED','reasonCode':'EXPLICIT_ACTIVATION_REQUIRED'}));return 0
        print(json.dumps({'state':'READY','capabilities':supervisor.readiness['capabilities'],
                          'composition':supervisor.coordinator.composition.to_payload()}),flush=True)
        supervisor.run();return 0
    except Exception as error:
        reason=getattr(error,'code','SUPERVISOR_UNAVAILABLE')
        if getattr(error,'status_code',None)==503 and getattr(error,'detail',None)=={'code':'SEARCH_ACCOUNTING_UNAVAILABLE'}:
            reason='SEARCH_ACCOUNTING_UNAVAILABLE'
        print(json.dumps({'state':'UNAVAILABLE','reasonCode':reason}),flush=True)
        return 2


if __name__=='__main__':
    raise SystemExit(main())
