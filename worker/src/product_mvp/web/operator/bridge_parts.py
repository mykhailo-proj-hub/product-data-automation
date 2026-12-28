"""Public catalogue projection; all authority reads use the caller's RR snapshot."""
from product_mvp.runtime.bridge_part_scope import runtime_identity,BridgePartError
from product_mvp.writeback.part_coverage import load_commands,reduce_part


def selection_for(project,catalogue,part):
    return {'groupRef':catalogue['groupRef'],'scopeHash':catalogue['scopeHash'],'partRef':part['partRef'],
        'runtimeRunId':f"{project}-runtime-{part['adapterRunId']}",'number':part['number'],
        'count':catalogue['partCount'],'rowCount':part['rowCount']}


def project_catalogue(connection,settings,store,project,catalogue,*,check_reader=None,plan_scope=None,_loaded=None):
    # _loaded receives each FINAL plan, or its refusal, for the background Result build of this same snapshot.
    from product_mvp.operator.final_values import current_final_version
    from product_mvp.export.local import load_state,ExportBlocked
    from product_mvp.writeback.row_notes import frozen_owner
    from product_mvp.writeback.store import OwnershipIntegrityError
    from product_mvp.writeback.source import LocalFinalVersionLoader
    from product_mvp.writeback.plan import build_plan,PlanError
    from product_mvp.operator.store import OperatorConflictError
    # A denied source authority cannot be bypassed through metadata/history.
    single={}
    for part in catalogue['parts']:
        if check_reader is not None:
            check_reader()
        if len(catalogue['parts'])==1:
            # One part: the FINAL plan below reads this same BASE, so keep it instead of reading twice.
            run_id=f"{project}-runtime-{part['adapterRunId']}";scope={} if plan_scope is None else {'_plan_scope':plan_scope}
            envelope=store._envelope(connection,run_id,**scope)
            try:store._require_current_member(connection,run_id,envelope,head=True,**scope)
            except OperatorConflictError as error:raise BridgePartError(str(error)) from None
            single['_base']=(connection,run_id,envelope);del envelope
            continue
        base=store._read_run(connection,f"{project}-runtime-{part['adapterRunId']}")
        if base.get('currentAuthority') is False:
            raise BridgePartError(base.get('currentAuthorityReason','AUTHORITY_NOT_CURRENT'))
        del base  # Only authority is needed here. Release each part before loading the next.
    if check_reader is not None:
        check_reader()
    corrupt=False
    try:commands=load_commands(connection,project)
    except (ValueError,OwnershipIntegrityError):commands=[];corrupt=True
    parts=[];unresolved=[];verified=[];written=[];empty=[]
    current_members={part['adapterRunId']:part for part in catalogue['parts']}
    for saved in commands:
        plan=saved['plan'];request=saved['request']
        owner_project,runtime,release=runtime_identity(request['finalVersionRef'])
        if owner_project!=project or not release:raise BridgePartError('WRITEBACK_COVERAGE_INTEGRITY_FAILED')
        member=current_members.get(runtime)
        proof=selection_for(project,catalogue,member) if member else None
        same_group=bool(proof and (plan.get('selection')==proof if proof['count']>1 else 'selection' not in plan))
        if saved['status'] not in {'VERIFIED','APPLIED'} or saved.get('result') and (
                saved['result']['conflicts'] or saved['result']['changedAfterWrite'] or saved['result'].get('notWritten')):
            unresolved.append({'runtimeRunId':f'{project}-runtime-{runtime}','finalVersionRef':request['finalVersionRef'],
                'requestId':request['requestId'],'reasonCode':saved['status'],'historical':not same_group})
    for part in catalogue['parts']:
        runtime=part['adapterRunId'];proof=selection_for(project,catalogue,part)
        head=current_final_version(connection,project,runtime)
        ready=False;reason=None
        if check_reader is not None:
            check_reader()
        if head is not None:
            try:
                plan=load_state(settings,head,connection=connection,_reuse_base=True,**single);single.clear()
                ready=plan['status']=='ELIGIBLE' and plan.get('readyForExport') is True
                if _loaded is not None:_loaded[head]=plan
            except ExportBlocked as error:
                reason=str(error)
                if _loaded is not None:_loaded[head]=error
        owner=frozen_owner(connection,project,runtime)
        source=owner['snapshot']['source'];snapshot=owner['ref']['snapshotId']
        applicable=[];part_corrupt=False;prepared=None
        if ready:
            try:
                prepared=LocalFinalVersionLoader(settings)(project,head,connection=connection,
                    _loaded_plan=(settings,head,connection,plan))
            except (PlanError,ExportBlocked):part_corrupt=True
        for saved in commands:
            request=saved['request'];plan=saved['plan']
            if request['finalVersionRef']!=head:continue
            if (request['spreadsheetId']!=source['spreadsheetId'] or request['sheetId']!=source['sheetId']
                    or plan['snapshotRef']!=snapshot
                    or (plan.get('selection')!=proof if proof['count']>1 else 'selection' in plan)):
                part_corrupt=True;continue
            if prepared is not None:
                expected=build_plan(project,request,*prepared)
                if expected!=plan:part_corrupt=True;continue
            applicable.append(saved)
        result=reduce_part(head,ready,applicable)
        if reason:result={'state':'UNAVAILABLE','finalVersionRef':head,'reasonCode':reason}
        if corrupt or part_corrupt:result={'state':'UNAVAILABLE','reasonCode':'WRITEBACK_COVERAGE_INTEGRITY_FAILED'}
        pending={item['reasonCode'] for item in unresolved if item['runtimeRunId']==proof['runtimeRunId']
            and not item['historical'] and item['reasonCode'] in {'UNKNOWN','PLANNED'}}
        if ready and result['state'] in {'VERIFIED','EMPTY_VERIFIED','READY_UNWRITTEN'} and pending:
            result={'state':'UNKNOWN' if 'UNKNOWN' in pending else 'WRITE_PENDING',
                'finalVersionRef':head,'reasonCode':'UNRESOLVED_PRIOR_COMMAND'}
        if result['state'] in {'VERIFIED','EMPTY_VERIFIED'}:
            verified.append(part['number']);(written if result['state']=='VERIFIED' else empty).append(part['number'])
        parts.append({'selection':proof,'firstSourceRow':part['firstSourceRow'],'lastSourceRow':part['lastSourceRow'],
            'status':part['status'],'result':result})
    when=connection.execute('SELECT transaction_timestamp()').fetchone()[0].isoformat()
    return {'projectId':project,'asOf':when,'groupRef':catalogue['groupRef'],'scopeHash':catalogue['scopeHash'],
        'selectedRowCount':catalogue['selectedRowCount'],'partCount':catalogue['partCount'],'parts':parts,
        'coverage':{'verifiedPartNumbers':verified,'writtenPartNumbers':written,'emptyVerifiedPartNumbers':empty,
            'unwrittenPartNumbers':[p['number'] for p in catalogue['parts'] if p['number'] not in verified],
            'unresolved':unresolved}}
