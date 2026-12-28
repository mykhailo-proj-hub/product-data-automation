"""Local installation-owner attestation for a historical HTTP dispatch."""
import argparse
from datetime import date, datetime
from hashlib import file_digest
import json
import os
from pathlib import Path
import stat
from uuid import UUID

import psycopg

from . import contracts as c
from .admin import require_administrator
from .production_store import ProductionCollectionStore
from .supervisor_store import SupervisorStore


def checked_evidence(files):
    if not 1 <= len(files) <= 32:
        c.fail('ATTESTATION_EVIDENCE_REQUIRED', 'Supply one to 32 evidence files with their SHA-256 values.')
    refs = []
    for name, expected in files:
        path = Path(name)
        if not c.sha256(expected):
            c.fail('ATTESTATION_EVIDENCE_HASH_INVALID', 'Each evidence file needs a lowercase SHA-256.')
        try:
            if not path.is_file():
                raise OSError()
            with path.open('rb') as stream:
                metadata = os.fstat(stream.fileno())
                if not stat.S_ISREG(metadata.st_mode) or not metadata.st_size:
                    raise OSError()
                actual = file_digest(stream, 'sha256').hexdigest()
        except OSError:
            c.fail('ATTESTATION_EVIDENCE_UNREADABLE', 'Each evidence reference must be a nonempty readable regular file.')
        if actual != expected:
            c.fail('ATTESTATION_EVIDENCE_MISMATCH', 'Evidence bytes do not match their supplied SHA-256.')
        refs.append({'name':path.name,'sha256':actual})
    return sorted(refs,key=lambda ref:(ref['name'],ref['sha256']))


def attest(store, project, dispatch, expected_sha, *, reason, owner_words, owner_date, evidence_files):
    c.project(project)
    dispatch = str(UUID(dispatch))
    if not c.sha256(expected_sha) or not 1 <= len(reason.strip()) <= 2048 or not 1 <= len(owner_words.strip()) <= 4096:
        c.fail('INVALID_OWNER_ATTESTATION', 'Exact dispatch SHA-256, reason and verbatim owner wording are required.')
    if date.fromisoformat(owner_date).isoformat() != owner_date:
        c.fail('INVALID_OWNER_ATTESTATION', 'The date of the owner wording must be YYYY-MM-DD.')
    evidence = checked_evidence(evidence_files)
    supervisor = SupervisorStore(store)
    with store.connect() as db:
        require_administrator(db)
        supervisor._recovery_lock(db,project)
        intent = store._dispatch(db,project,dispatch)
        if intent is None or c.digest(intent) != expected_sha:
            c.fail('ATTESTATION_DISPATCH_MISMATCH', 'Dispatch is missing or its SHA-256 differs.', 409)
        state = db.execute('''SELECT d.created_at,m.applied_at,w.assignment_generation,w.lease_expires_at,
            clock_timestamp(),p.body->>'acceptedAt',
            EXISTS(SELECT 1 FROM m02_supervisor_runs s WHERE (s.project_id,s.dispatch_id)=(d.project_id,d.dispatch_id)),
            EXISTS(SELECT 1 FROM m02_supervisor_receipts s WHERE (s.project_id,s.dispatch_id)=(d.project_id,d.dispatch_id)
                AND s.kind='CHILD_BOUND'),
            EXISTS(SELECT 1 FROM m02_http_captures s WHERE (s.project_id,s.dispatch_id)=(d.project_id,d.dispatch_id))
            FROM m02_http_dispatches d JOIN m02_work_items w USING(project_id,request_id,request_version,work_id)
            JOIN schema_versions m ON m.version=51
            LEFT JOIN m02_http_never_released p USING(project_id,dispatch_id)
            WHERE d.project_id=%s AND d.dispatch_id=%s''',(project,dispatch)).fetchone()
        if state is None:
            c.fail('MIGRATION_REQUIRED', 'Migration 051 is required.', 503)
        created, installed, generation, lease, now, retained, run, bound, capture = state
        if run or bound or 'supervisorRunId' in intent:
            c.fail('ATTESTATION_SUPERVISOR_HISTORY', 'A run, route marker or child binding exists.', 409)
        if capture:
            c.fail('ATTESTATION_OUTCOME_KNOWN', 'A capture exists for this dispatch.', 409)
        if created >= installed:
            c.fail('ATTESTATION_DISPATCH_TOO_NEW', 'The dispatch must predate migration 051.', 409)
        if lease is not None and lease > now:
            c.fail('ATTESTATION_LEASE_CURRENT', 'The dispatch lease is current.', 409)
        if datetime.fromisoformat(intent['attemptDeadlineAt']) >= now:
            c.fail('ATTESTATION_DEADLINE_CURRENT', 'The attempt deadline has yet to pass.', 409)
        outcome = store._result(db,project,dispatch)
        if outcome and (outcome['settlement'].get('outcomeKnown') is not False
                        or outcome.get('result') is not None or outcome.get('observedHttpStatus') is not None):
            c.fail('ATTESTATION_OUTCOME_KNOWN', 'The dispatch has a response or known outcome.', 409)
        return supervisor._insert_never_released(db,intent,{
            'kind':'OWNER_ATTESTED_NEVER_RELEASED','runId':None,'fenceGeneration':generation,
            'acceptedAt':retained or now.isoformat(),'reason':reason,'ownerWords':owner_words,
            'ownerDate':owner_date,'evidence':evidence})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project',required=True)
    parser.add_argument('--dispatch-id',required=True)
    parser.add_argument('--dispatch-sha256',required=True)
    parser.add_argument('--reason',required=True)
    parser.add_argument('--owner-words',required=True)
    parser.add_argument('--owner-date',required=True)
    parser.add_argument('--evidence',action='append',nargs=2,required=True,metavar=('FILE','SHA256'))
    args = parser.parse_args(argv)
    try:
        dsn = os.environ.get('DATABASE_URL')
        if not dsn:
            c.fail('DATABASE_URL_REQUIRED', 'Use the installation-owner database connection.')
        body = attest(ProductionCollectionStore(dsn),args.project,args.dispatch_id,args.dispatch_sha256,
                      reason=args.reason,owner_words=args.owner_words,owner_date=args.owner_date,
                      evidence_files=args.evidence)
        print(json.dumps({'receipt':body,'sha256':c.digest(body)},ensure_ascii=False))
        return 0
    except (ValueError,psycopg.Error) as error:
        print(json.dumps({'status':'UNKNOWN_HOLD','reasonCode':getattr(error,'code','ATTESTATION_REFUSED')}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
