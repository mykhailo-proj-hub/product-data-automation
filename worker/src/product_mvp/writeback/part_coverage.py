"""Read-only coverage from exact saved commands; no source-authority promotion."""
from product_mvp.writeback.plan import digest
from product_mvp.writeback.ownership import value_sha256
from product_mvp.writeback.precheck import source_conflict_groups, STALE_OWN_VALUE

STATUSES={'PLANNED','UNKNOWN','VERIFIED','APPLIED','PARTIAL_CONFLICTS','BLOCKED_STRUCTURE','NOT_APPLIED'}


def verify_command(saved):
    try:
        plan=saved['plan'];request=saved['request'];status=saved['status']
        if (status not in STATUSES or plan['request']!=request
                or digest({k:v for k,v in plan.items() if k!='id'})!=plan['id']):raise ValueError()
        cells=plan['cells'];by={(cell['row'],cell['columnIndex']):cell for cell in cells}
        if len(by)!=len(cells):raise ValueError()
        if any(c.get('scopeAction','WRITE') not in {'WRITE','DIAGNOSTIC_ONLY'} for c in cells):raise ValueError()
        checked=saved.get('check');sent=saved.get('sent');result=saved.get('result')
        if checked is not None and sent is None:raise ValueError()
        if checked is not None and (not isinstance(checked,dict)
                or set(checked)!={'cells','blocked','conflicts','changedAfterWrite'}
                or checked['blocked'] not in (None,'BLOCKED_STRUCTURE')
                or any(not isinstance(checked[k],list) for k in ('cells','conflicts','changedAfterWrite'))
                or checked['blocked'] is not None and any(checked[k] for k in ('cells','conflicts','changedAfterWrite'))):raise ValueError()
        if sent is not None and (not isinstance(sent,list) or len(sent)!=len({(c['row'],c['columnIndex']) for c in sent})
                or any(c.get('scopeAction','WRITE')!='WRITE'
                    or by.get((c['row'],c['columnIndex']))!={k:v for k,v in c.items() if k!='before'} for c in sent)):raise ValueError()
        if sent is not None and (not isinstance(checked,dict) or checked['cells']!=sent):raise ValueError()
        if checked is not None and checked['blocked'] is None:
            # Every actionable cell must be sent or explicitly rejected by the
            # saved precheck. Mutable empty/subset proofs cannot shrink a plan.
            conflicts=checked['conflicts'];rejected=set();labels={(c['row'],c['column']):c for c in cells}
            if len(labels)!=len(cells) or not isinstance(conflicts,list):raise ValueError()
            groups = {(row, column): satisfied.get(column)
                      for row, columns, satisfied in source_conflict_groups(plan) for column in columns}
            pairs = {(row, column) for row, spec, note in plan.get('specificationCommentPairs', [])
                     for column in (spec, note)}
            stale = {(c['row'], c['column']): c for c in plan.get('staleOwnCells', [])}
            # A pinned cell without a value is watched twice: ours still there, or changed by somebody.
            if any(labels[key].get('scopeAction') != 'DIAGNOSTIC_ONLY' for key in stale.keys() & labels.keys()): raise ValueError()
            changed = []
            for conflict in conflicts:
                cell=labels.get((conflict['row'],conflict['column']))
                keys = {'row','column','current','planned'}
                code = conflict.get('code')
                if (set(conflict) != (keys if code is None else keys | {'code'})
                        or not isinstance(conflict['current'], dict)):
                    raise ValueError()
                row = conflict['row']
                if code == STALE_OWN_VALUE:
                    known = stale[(row, conflict['column'])]
                    if conflict['planned'] != {} or value_sha256(conflict['current']) != known['writtenValueSha256']:
                        raise ValueError()
                    key = (row, known['columnIndex'])
                elif cell is None:
                    indexes = [col for (r, col), value in groups.items() if r == row and value is not None
                               and plan['headers'][col - 1] == conflict['column']]
                    if code != 'SOURCE_CONFLICT_COMMENT_GROUP_CONFLICT' or len(indexes) != 1:
                        raise ValueError()
                    key = (row, indexes[0])
                    if conflict['planned'] != groups[key] or conflict['current'] == groups[key]:
                        raise ValueError()
                else:
                    key = (row, cell['columnIndex'])
                    if (conflict['planned'] != cell['value'] or code not in (None,
                            'SOURCE_CONFLICT_COMMENT_GROUP_CONFLICT', 'SPECIFICATION_COMMENT_PAIR_CONFLICT')
                            or code == 'SOURCE_CONFLICT_COMMENT_GROUP_CONFLICT' and key not in groups
                            or code == 'SPECIFICATION_COMMENT_PAIR_CONFLICT' and key not in pairs):
                        raise ValueError()
                    if code is None and cell.get('expected','').startswith('OWN:'):
                        changed.append(conflict)
                if key in rejected:raise ValueError()
                rejected.add(key)
            accepted={(c['row'],c['columnIndex']) for c in sent or []}
            writes={key for key,c in by.items() if c.get('scopeAction','WRITE')=='WRITE'}
            if accepted&rejected or writes!=(accepted|(rejected&writes)):raise ValueError()
            if checked['changedAfterWrite']!=changed:raise ValueError()
        receipts=saved.get('receipts',[]);seen=set()
        for receipt in receipts:
            key=(receipt['row'],receipt['columnIndex']);cell=by.get(key)
            if (key in seen or cell is None or receipt['planId']!=plan['id']
                    or receipt['finalVersionRef']!=request['finalVersionRef']
                    or receipt['writtenValueSha256']!=value_sha256(cell['value'])
                    or sent is None or not any((c['row'],c['columnIndex'])==key for c in sent)):raise ValueError()
            seen.add(key)
        if result is not None and (result.get('leftEmptyRows')!=plan.get('leftEmptyRows')
                or result.get('selection')!=plan.get('selection')):raise ValueError()
        if status in {'PLANNED','UNKNOWN'}:
            if result is not None and (result['status']!=status or result['receiptRef']!=plan['id']):raise ValueError()
            return saved
        if (not isinstance(checked,dict) or not isinstance(result,dict) or result['status']!=status
                or result['receiptRef']!=plan['id'] or type(result['written']) is not int
                or result['written']!=len(receipts) or result['conflicts']!=checked['conflicts']
                or result['blocked']!=checked['blocked']):raise ValueError()
        if status in {'VERIFIED','APPLIED'}:
            if (result['conflicts']!=checked['conflicts'] or result['blocked']!=checked['blocked']
                    or checked['blocked'] is not None or sent is None or checked['cells']!=sent or len(sent)!=len(receipts)):raise ValueError()
        return saved
    except (KeyError,TypeError,ValueError,AttributeError):raise ValueError('WRITEBACK_COVERAGE_INTEGRITY_FAILED') from None


def reduce_part(final_ref,ready,commands):
    if final_ref is None:return {'state':'NO_CURRENT_FINAL'}
    result={'finalVersionRef':final_ref}
    if not ready:return {**result,'state':'NEEDS_REVIEW'}
    try:
        for command in commands:verify_command(command)
    except ValueError:return {**result,'state':'UNAVAILABLE','reasonCode':'WRITEBACK_COVERAGE_INTEGRITY_FAILED'}
    states={command['status'] for command in commands}
    for status,state in [('UNKNOWN','UNKNOWN'),('PLANNED','WRITE_PENDING'),('PARTIAL_CONFLICTS','PARTIAL_CONFLICTS'),
            ('BLOCKED_STRUCTURE','BLOCKED_STRUCTURE')]:
        if status in states:return {**result,'state':state}
    if any(c.get('result') and (c['result']['conflicts'] or c['result']['blocked']
            or c['result']['changedAfterWrite'] or c['result'].get('notWritten'))
            for c in commands if c['status'] != 'NOT_APPLIED'):
        return {**result,'state':'PARTIAL_CONFLICTS'}
    successes=[command for command in commands if command['status'] in {'VERIFIED','APPLIED'}]
    if successes:
        # A repeated command expects our own earlier value instead of an empty cell.
        shapes={digest({'cells':[{k:v for k,v in cell.items() if k not in ('expected','taskReceiptPlan')} for cell in c['plan']['cells']],'sourceToken':c['plan']['sourceToken'],
            'snapshotSha256':c['plan']['snapshotSha256']}) for c in successes}
        if len(shapes)!=1:return {**result,'state':'UNAVAILABLE','reasonCode':'WRITEBACK_COVERAGE_CONTRADICTORY'}
        return {**result,'state':'VERIFIED' if any(c['result']['written'] for c in successes) else 'EMPTY_VERIFIED'}
    if 'NOT_APPLIED' in states:return {**result,'state':'NOT_APPLIED'}
    return {**result,'state':'READY_UNWRITTEN'}


def load_commands(connection,project):
    records=connection.execute('''SELECT id,project_id,request_id,request_sha256,request_payload,spreadsheet_id,sheet_id,
        final_version_ref,snapshot_ref,cells,plan_payload,status,check_result,send_cells,result
        FROM writeback_plans WHERE project_id=%s ORDER BY id''',(project,)).fetchall()
    receipts=connection.execute('''SELECT r.id,r.plan_id,r.row_number,r.column_index,r.written_value_sha256,r.final_version_ref,r.verified_at
        FROM writeback_receipts r JOIN writeback_plans p ON p.id=r.plan_id WHERE p.project_id=%s ORDER BY r.id''',(project,)).fetchall()
    from product_mvp.writeback.store import _verified_proofs
    _verified_proofs(receipts,[record[:11] for record in records])
    commands=[]
    for record in records:
        saved={'request':record[4],'plan':record[10],'status':record[11],'check':record[12],'sent':record[13],'result':record[14],
            'receipts':[{'planId':r[1],'row':r[2],'columnIndex':r[3],'writtenValueSha256':r[4],'finalVersionRef':r[5]}
                for r in receipts if r[1]==record[0]]}
        commands.append(verify_command(saved))
    return commands
