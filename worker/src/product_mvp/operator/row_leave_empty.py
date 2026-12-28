"""Explicit report-only row resolution over an exact frozen authority basis."""
from copy import deepcopy
import hashlib
import re
from uuid import uuid4
from product_mvp.operator import row_not_found as q9

from product_mvp.operator.row_hold import blocking_hold, bind_hold, selected_found
from . import agent_row_review

digest=q9.digest
_LEGACY_SESSION = object()


def human_reason(code, actor_kind='HUMAN'):
    actor='Агент' if actor_kind=='AI_AGENT' else 'Оператор'
    if code=='BRIDGE_HOLD:SOURCE_CONFLICT': return f'Суперечність у джерелах. {actor} лишив рядок порожнім.'
    if code=='BRIDGE_HOLD:WEIGHT_SCOPE_UNRESOLVED': return f'Не підтверджено, чого стосується вага. {actor} лишив рядок порожнім.'
    suffix = ' Агент лишив рядок порожнім.' if actor_kind=='AI_AGENT' else ''
    if code=='DISCOVERY_INCOMPLETE': return 'Пошук на сайті виробника завершено без достатніх даних'+suffix
    if isinstance(code,str) and code.startswith('BRIDGE_HOLD:'):
        return 'Збір завершено з невирішеною причиною: '+code.removeprefix('BRIDGE_HOLD:')+suffix
    return 'Явне рішення оператора лишити рядок порожнім'


class LeaveEmptyError(q9.NotFoundError):
    pass


def command(body):
    try:
        return q9.command(body)
    except q9.NotFoundError:
        raise LeaveEmptyError('INVALID_ROW_LEAVE_EMPTY_COMMAND',status=422) from None


def basis_digest(a, *, _fragments=None):
    basis=q9._leave_empty_basis_digest(a,_fragments=_fragments)
    return digest({'basis':basis, 'blockingHold':a['blockingHold']}) if 'blockingHold' in a else basis

def revision(a, resolutions=None, *, _basis_digest=None):
    return digest({'format':'ROW_LEAVE_EMPTY_REVISION_V1',
        'basisDigest':basis_digest(a) if _basis_digest is None else _basis_digest,
        'history':a.get('resolutions',[]) if resolutions is None else resolutions,
        'otherResolutions':a.get('otherResolutions',[])})


def eligibility(a, *, ignore_resolution=False, _basis_digest=None):
    if not a.get('current'): return 'RUNTIME_NOT_CURRENT'
    if not a.get('scopeVerified') or not a.get('bridgeVerified'): return 'ROW_SCOPE_MISMATCH'
    if not a.get('authorityCurrent'): return 'AUTHORITY_NOT_CURRENT'
    if a.get('integrityReason'): return a['integrityReason']
    if not a.get('terminal'): return 'DISCOVERY_NOT_TERMINAL'
    bridge=a.get('bridge',{})
    if q9._revoked(bridge): return 'SOURCE_ACCESS_REVOKED'
    if bridge.get('outcome') in {'RUNNING','NOT_FOUND_WITHOUT_FALLBACK'}: return 'OUTCOME_NOT_ALLOWED'
    held='blockingHold' in a
    if not held and a.get('extraction'): return 'EXTRACTION_PRESENT'
    if not held and a.get('m04Decisions'): return 'PRIOR_ROW_DECISION'
    if a.get('otherResolutions'): return 'PRIOR_ROW_DECISION'
    if not ignore_resolution and any(e.get('basisDigest')==(basis_digest(a) if _basis_digest is None else _basis_digest)
            for e in a.get('resolutions',[])):
        return 'PRIOR_ROW_DECISION'
    reason=a.get('rowReason')
    if (a.get('rowState')!='needsDecision' or (not held and a.get('cellDecision')) or not isinstance(reason,str)
            or not (reason=='DISCOVERY_INCOMPLETE' or reason.startswith('BRIDGE_HOLD:'))):
        return 'ROW_DECISION_NOT_ALLOWED'
    try:
        from product_mvp.collection.completion import classify_work_completion
        completion=classify_work_completion(a['request'],a['plan'],a['work'],a['bindings'])
        if not completion.valid: return 'DISCOVERY_AUTHORITY_INVALID'
        rid=a['m01RowId']; associated={b['workId'] for b in a['bindings'] if b['rowId']==rid}
        if not associated or rid not in completion.settled_row_ids: return 'DISCOVERY_NOT_TERMINAL'
        if any(e.get('workId') in associated and q9._revoked(e.get('body',{})) for e in a['events']):
            return 'SOURCE_ACCESS_REVOKED'
        for w in a['work']:
            if w['workId'] not in associated: continue
            if q9._revoked(w): return 'SOURCE_ACCESS_REVOKED'
            if (w['workId'] not in completion.deferred_work_ids
                    and w['state'] not in {'SUCCEEDED','FAILED','STOPPED_LIMIT','STOPPED_OPERATOR'}):
                return 'DISCOVERY_NOT_TERMINAL'
        state=a['plan']['productDiscovery'][rid]
        if (state.get('format')!='M02_PRODUCT_DISCOVERY_V1' or state.get('outcome') not in {'INCOMPLETE','FOUND'}
                or not isinstance(state.get('stages'),list) or len(state['stages'])!=4):
            return 'DISCOVERY_AUTHORITY_INVALID'
        for name,stage in zip(('COMMENT','CATALOG','SITEMAP','SITE_SEARCH'),state['stages'],strict=True):
            if (stage.get('stage')!=name or stage.get('status') not in {'PENDING','COMPLETED','SKIPPED','FAILED'}
                    or not isinstance(stage.get('candidates'),list)):
                return 'DISCOVERY_AUTHORITY_INVALID'
            for candidate in stage['candidates']:
                if (not isinstance(candidate,dict) or set(candidate)!={'url','addressRef','decision','reason'}
                        or not q9._candidate_bound(a,stage['stage'],candidate,associated)):
                    return 'DISCOVERY_AUTHORITY_INVALID'
        if held and not selected_found(state):
            return 'DISCOVERY_AUTHORITY_INVALID'
        return None
    except (KeyError,TypeError,ValueError,IndexError):
        return 'DISCOVERY_AUTHORITY_INVALID'


def project_authority(a, *, _cascade_cache=None, _basis_fragments=None):
    basis=basis_digest(a,_fragments=_basis_fragments);events=a.get('resolutions',[])
    current=[(index,e) for index,e in enumerate(events) if e.get('basisDigest')==basis and e.get('action')=='ROW_LEAVE_EMPTY']
    reason=eligibility(a,_basis_digest=basis)
    cascade=q9._projection_cascade_digest(a,_cascade_cache)
    valid=(len(current)==1 and eligibility(a,ignore_resolution=True,_basis_digest=basis) is None
        and ('blockingHold' not in a or current[0][1].get('reasonCode')==a['rowReason'])
        and current[0][1].get('cascadeDigest')==cascade
        and current[0][1].get('revisionBefore')==revision(a,events[:current[0][0]],_basis_digest=basis))
    details={}
    rev=revision(a,_basis_digest=basis)
    if reason is None and a.get('partNumber'):
        target=agent_row_review.target(a,basis,cascade,rev,events)
        if target is not None:
            details['agentTarget']=target
    if valid:
        index,event=current[0]
        if 'actorKind' in event:
            valid=agent_row_review.verified_event(event,a,events[:index])
            if valid:
                details.update(actorKind=event['actorKind'],actorId=event['actorId'])
        if valid:
            # The report-only proof has six immutable keys. Attribution belongs to history.
            proof={key:event[key] for key in ('decisionId','action','revisionBefore','cascadeDigest','basisDigest','reasonCode')}
            details.update(resolution=proof,reasonCode=event['reasonCode'])
    stale=bool(events) and not valid
    return {'valid':valid,'canLeaveEmpty':reason is None,'leaveEmptyRevision':rev,
        'basisDigest':basis,'runtimeRunId':a.get('runtimeRunId'),
        'cascadeDigest':cascade,'reason':None if valid else 'ROW_LEAVE_EMPTY_STALE' if stale else reason,
        'eligibilityReason':reason,'stalePending':stale,'events':deepcopy(events),
        **details}


read_history=q9._leave_empty_history

def read_authority(connection,envelope,*,locked=None,common=None,settings=None):
    try:
        result=q9._read_authority(connection,envelope,locked=locked,family='ROW_LEAVE_EMPTY',settings=settings) if common is None else deepcopy(common)
        for a in result.values():
            bridge=a.get('bridge',{})
            a['bridgeVerified']=bool(bridge.get('format')=='M02_BRIDGE_ROW_RESULT_V1' and
                (bridge.get('outcome')=='INCOMPLETE' or bridge.get('status') in {'HOLD','NEEDS_OPERATOR'}))
            a['otherResolutions']=a.pop('resolutions',[])
            a['resolutions']=a.pop('leaveEmptyHistory',[])
        return result
    except q9.NotFoundError as error:
        raise LeaveEmptyError('ROW_LEAVE_EMPTY_UNAVAILABLE',error.reason,status=503) from None


def classify_row(report,row,a):
    from product_mvp.operator.row_state import columns,project_cell
    cells=[project_cell(report,row,f) for f in columns(report)]
    # Only the row-owned graph is mutable; common snapshot inputs stay read-only.
    common=('request','plan','work','bindings','events')
    predecessor=a.get('retainedFieldInputs')
    row_owned=deepcopy({k:v for k,v in a.items() if k not in (*common,'retainedFieldInputs','blockingHold','unidentified')})
    row_owned.update({k:a[k] for k in common if k in a})
    a=row_owned;bridge=row.get('bridge',{})
    a['cellDecision']=any(c['state'] in {'decide','conflict'} for c in cells)
    a['rowState']='needsDecision' if (bridge.get('format')=='M02_BRIDGE_ROW_RESULT_V1'
        and bridge.get('outcome')!='RUNNING' and (bridge.get('status') in {'HOLD','NEEDS_OPERATOR'}
        or bridge.get('outcome')=='INCOMPLETE' or row.get('identityStatus')!='EXACT')) else None
    a['rowReason']=('DISCOVERY_INCOMPLETE' if bridge.get('outcome')=='INCOMPLETE' else
        'BRIDGE_HOLD:'+bridge['reasonCode'] if isinstance(bridge.get('reasonCode'),str) and bridge['reasonCode'] else None)
    if bridge.get('outcome')=='FOUND' and bridge.get('identityStatus')=='EXACT':
        a['bridgeVerified']=False
        hold=blocking_hold(report,row,a)
        if hold:
            a['partNumber']=row.get('partNumber')
            bind_hold(a,hold,predecessor)
    # Guard marker 1046, owner 21.12: «Агент схвалює».
    elif (row.get('identityStatus') in {'REVIEW','NO_SOURCE'}
            and bridge.get('identityStatus') != 'EXACT'):
        a['partNumber']=row.get('partNumber')
        a['unidentified']={'identityStatus':row['identityStatus'],'reasonCode':a['rowReason']}
    return a


def project(report,authority):
    cascade_cache={}
    basis_fragments=q9._LeaveEmptyBasisFragments()
    for row in report.get('rows',[]):
        row.pop('rowLeaveEmpty',None);row.pop('canLeaveEmpty',None);row.pop('leaveEmptyRevision',None)
        if row['rowId'] in authority:
            row['rowLeaveEmpty']=project_authority(classify_row(report,row,authority[row['rowId']]),
                _cascade_cache=cascade_cache,_basis_fragments=basis_fragments)
    compose_digest(report)


def compose_digest(report):
    families=[]
    has_empty_history=any(r.get('rowLeaveEmpty',{}).get('events') for r in report.get('rows',[]))
    for row in sorted(report.get('rows',[]),key=lambda r:r['rowId']):
        for name,key in (('rowNotFound','notFoundRevision'),('rowLeaveEmpty','leaveEmptyRevision')):
            p=row.get(name,{})
            if p.get('events'):
                families.append({'rowId':row['rowId'],'events':p['events'],
                    'valid':p.get('valid'),'revision':p.get(key),
                    **({'family':name} if has_empty_history else {})})
    report.pop('rowResolutionDigest',None)
    if families: report['rowResolutionDigest']=digest(families)


def current_value_transition(report,row,final):
    """A source-bound human M05 approval discharges only this row's stale blocker."""
    from product_mvp.operator.source_review import binding
    expected=binding(report)
    if (not final or final.get('reportKind')!='FINAL_REVIEW' or final.get('sourceCurrent') is not True
            or final.get('_currentFinalHeadVerified') is not True
            or final.get('sourceBinding')!=expected or final.get('proposalSourceBinding')!=expected
            or report.get('adapterRunId') is not None and final.get('adapterRunId')!=report['adapterRunId']): return False
    rows=[r for r in final.get('rows',[]) if r.get('rowId')==row['rowId']]
    if len(rows)!=1 or not rows[0].get('fields') or rows[0].get('rowResolutionProof'): return False
    for key,event in final.get('currentDecisions',{}).items():
        target=final.get('reviewTargets',{}).get(key,{})
        if (target.get('kind')=='FINAL_FIELD' and target.get('rowId')==row['rowId']
                and event.get('actorKind','HUMAN')=='HUMAN'
                and target.get('canApprove') and event.get('action')=='APPROVE'
                and event.get('revisionSha256')==final.get('reviewRevision')):
            pos=target.get('position')
            if type(pos) is int and 0<=pos<len(rows[0]['fields']):
                fact=rows[0]['fields'][pos]
                if fact.get('finalEligible') and not fact.get('automaticAccepted') and fact.get('finalProof',{}).get('sourceBinding')==expected:
                    return True
    return False


def append(store,project_id,row_id,body,session,*,actor_kind=_LEGACY_SESSION):
    if actor_kind is not _LEGACY_SESSION and actor_kind != 'HUMAN':
        raise LeaveEmptyError('ROW_LEAVE_EMPTY_HUMAN_REQUIRED')
    return _append(store,project_id,row_id,body,session,actor_kind=actor_kind)


def _verify_agent_target(connection, report, projection, pins, *, root, row):
    from .measurement_delegation import read_order

    if (not projection.get('agentTarget') or digest(pins) != digest(projection['agentTarget'])
            or report.get('runId') != pins['runId'] or report.get('projectId') != pins['projectId']
            or report.get('adapterRunId') != pins['runtimeRunId']):
        raise LeaveEmptyError('ROW_LEAVE_EMPTY_AGENT_TARGET_CHANGED')
    if root is None:
        raise LeaveEmptyError('ROW_LEAVE_EMPTY_AGENT_TARGET_CHANGED')
    try:
        from .owner_registry import resolve
        scope = read_order(root, report, row)
        if resolve(root, report, row, 'Weight'):
            raise LeaveEmptyError('ROW_LEAVE_EMPTY_AGENT_TARGET_CHANGED')
    except (ValueError, KeyError, TypeError) as exc:
        raise LeaveEmptyError('ROW_LEAVE_EMPTY_AGENT_TARGET_CHANGED') from exc
    if scope and scope.get('weight') is not None:
        raise LeaveEmptyError('ROW_LEAVE_EMPTY_DELEGATED_WEIGHT')
    if connection.execute("""SELECT 1 FROM operator_review_groups
            WHERE run_id=%s AND request_payload->>'format'='LOCAL_AGENT_MEASUREMENT_V1'
            AND receipt->'record'->'payload'->>'rowId'=%s
            AND receipt->'record'->'payload'->'values'->'Weight'->>'kind'='DELEGATED_WEIGHT'""",
            (pins['runId'], pins['rowId'])).fetchone():
        raise LeaveEmptyError('ROW_LEAVE_EMPTY_DELEGATED_WEIGHT')


def _append(store,project_id,row_id,body,session,*,actor_kind,reviews=None,owner_sha=None):
    import psycopg
    from psycopg.types.json import Jsonb
    from product_mvp.collection.production_store import ProductionCollectionStore
    body=command(body)
    if not re.fullmatch(r'runtime-row-[1-9][0-9]*',row_id):
        raise LeaveEmptyError('ROW_LEAVE_EMPTY_NOT_ALLOWED','ROW_SCOPE_MISMATCH')
    payload={'rowId':row_id,**body}
    audit={}
    if actor_kind=='AI_AGENT':
        audit=agent_row_review.attribution(reviews,project_id)
    for attempt in range(3):
        try:
            with store.connect() as c:
                c.execute('SET TRANSACTION ISOLATION LEVEL SERIALIZABLE')
                c.execute("SET LOCAL lock_timeout='5s'");c.execute("SET LOCAL statement_timeout='30s'")
                c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,11))',(f'rle-command:{project_id}:{body["requestId"]}',))
                replay=c.execute('SELECT request_payload,response_payload FROM operator_row_leave_empty_events WHERE project_id=%s AND request_id=%s',
                    (project_id,body['requestId'])).fetchone()
                if replay:
                    if (replay[0]!=payload or replay[1].get('actorKind','HUMAN')!=audit.get('actorKind','HUMAN')
                            or any(replay[1].get(k)!=v for k,v in audit.items())):
                        raise LeaveEmptyError('ROW_LEAVE_EMPTY_REQUEST_REUSED')
                    return replay[1]
                locked=ProductionCollectionStore('',connection_factory=store.connect)._lock(c,project_id)
                run_id=f'{project_id}-runtime-{body["runtimeRunId"]}'
                c.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,11))',(run_id,))
                c.execute('SELECT id FROM adapter_runs WHERE id=%s AND project_id=%s FOR UPDATE',(body['runtimeRunId'],project_id)).fetchone()
                c.execute('SELECT id FROM adapter_row_runs WHERE id=%s AND adapter_run_id=%s FOR UPDATE',
                    (int(row_id.removeprefix('runtime-row-')),body['runtimeRunId'])).fetchone()
                # Rebuild the same complete authority that issued the GET cap,
                # freshly inside this command's transaction and existing locks.
                env=store._envelope(c,run_id,_authority_locked=locked)
                authority=env.get('_rowLeaveEmptyAuthority',{})
                if not isinstance(authority,dict):
                    raise LeaveEmptyError('ROW_LEAVE_EMPTY_UNAVAILABLE',status=503)
                report=store._command_review(c,run_id,env)
                row=next((r for r in report['rows'] if r['rowId']==row_id),None)
                if row is None or row_id not in authority: raise LeaveEmptyError('ROW_LEAVE_EMPTY_NOT_ALLOWED','NOT_M01')
                a=classify_row(report,row,authority[row_id]);p=project_authority(a)
                if body['expectedRevision']!=p['leaveEmptyRevision']: raise LeaveEmptyError('REVISION_CHANGED')
                if not p['canLeaveEmpty']: raise LeaveEmptyError('ROW_LEAVE_EMPTY_NOT_ALLOWED',p['eligibilityReason'])
                if owner_sha is not None:
                    from .owner_registry import resolve, digest as owner_digest
                    row['rowLeaveEmpty'] = p
                    item = resolve(store.reports.root.parent, report, row, None)
                    if actor_kind != 'HUMAN' or not item or owner_digest(item) != owner_sha:
                        raise LeaveEmptyError('REVISION_CHANGED')
                if audit:
                    reports = getattr(store, 'reports', None)
                    root = reports.root.parent if reports is not None else None
                    _verify_agent_target(c, report, p, reviews[0]['target'], root=root, row=row)
                elif 'blockingHold' in a and actor_kind!='HUMAN':
                    raise LeaveEmptyError('ROW_LEAVE_EMPTY_HUMAN_REQUIRED')
                decision=str(uuid4());reason=a['rowReason']
                event={'decisionId':decision,'action':'ROW_LEAVE_EMPTY','cascadeDigest':p['cascadeDigest'],
                    'basisDigest':p['basisDigest'],'revisionBefore':p['leaveEmptyRevision'],'reasonCode':reason}
                if audit:
                    event.update(audit,agentDecision=reviews)
                after=revision(a,[*a['resolutions'],event]);now=c.execute('SELECT clock_timestamp()').fetchone()[0]
                response={'requestId':body['requestId'],'projectId':project_id,'rowId':row_id,'runtimeRunId':body['runtimeRunId'],
                    'decisionId':decision,'rowState':'leftEmpty','revisionBefore':p['leaveEmptyRevision'],'revisionAfter':after,
                    'cascadeDigest':p['cascadeDigest'],'basisDigest':p['basisDigest'],'reasonCode':reason,'decidedAt':now.isoformat()}
                saved={k:a[k] for k in ('preparedTaskRef','requestRef','frozenBridge','currentAuthorityDigest','inputSnapshotId','sourceRow')}
                if 'blockingHold' in a:
                    saved.update(actorKind=actor_kind,blockingHold=a['blockingHold'],bridge=a['bridge'])
                if audit:
                    saved.update(audit,agentDecision=reviews)
                    response.update(audit)
                if owner_sha is not None:
                    saved.update(actorKind='HUMAN', actorId='OWNER', ownerDecisionSha256=owner_sha)
                return c.execute('''INSERT INTO operator_row_leave_empty_events
                    (id,project_id,adapter_run_id,adapter_row_run_id,product_row_id,m01_row_id,request_id,request_payload,
                     session_sha256,created_at,revision_before,revision_after,cascade_digest,basis_digest,reason_code,authority_payload,response_payload)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING response_payload''',
                    (decision,project_id,a['runtimeRunId'],int(row_id.removeprefix('runtime-row-')),a['productRowId'],a['m01RowId'],
                     body['requestId'],Jsonb(payload),hashlib.sha256(session.encode()).hexdigest(),now,p['leaveEmptyRevision'],after,
                     p['cascadeDigest'],p['basisDigest'],reason,Jsonb(saved),Jsonb(response))).fetchone()[0]
        except psycopg.errors.SerializationFailure:
            if attempt==2: raise LeaveEmptyError('ROW_LEAVE_EMPTY_UNAVAILABLE',status=503) from None
        except psycopg.errors.UniqueViolation as error:
            if (error.diag.table_name!='operator_row_leave_empty_events' or error.diag.constraint_name!='operator_row_leave_empty_events_project_id_request_id_key'): raise
            if attempt==2: raise LeaveEmptyError('ROW_LEAVE_EMPTY_UNAVAILABLE',status=503) from None
