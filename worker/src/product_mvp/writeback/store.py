"""Send intent is committed before the external call; target locks fence our writers.

Memory storage is for tests only. Production never falls back from PostgreSQL.
"""
from contextlib import contextmanager
from copy import deepcopy
from threading import RLock
from time import monotonic
from datetime import timezone
from product_mvp.writeback.plan import digest, unique_frozen_part,PlanError
from product_mvp.writeback.ownership import entered, value_sha256, full_part_counts, part_text, literal_part_preimage


WRITEBACK_HISTORY_STATEMENT_TIMEOUT_SECONDS = 300


class OwnershipIntegrityError(ValueError):
    pass


def _rows(db, sql, args):
    result = db.execute(sql, args)
    return (result if result is not None else db).fetchall()


def _verified_proofs(receipts, plans):
    """Verify immutable SQL identities against payload before producing pins."""
    saved = {}
    for record in plans:
        identity, project, request_id, request_hash, request, book, sheet, final, snapshot, cells, plan = record
        if (not isinstance(plan, dict) or plan.get('id') != identity
                or digest({k: v for k, v in plan.items() if k != 'id'}) != identity
                or plan.get('projectId') != project or plan.get('request') != request
                or request_hash != digest(request) or str(request_id) != request.get('requestId')
                or (book, sheet, final) != tuple(request.get(k) for k in ('spreadsheetId', 'sheetId', 'finalVersionRef'))
                or snapshot != plan.get('snapshotRef') or cells != plan.get('cells')):
            raise OwnershipIntegrityError('OWNERSHIP_PLAN_INTEGRITY_FAILED')
        saved[identity] = (plan, full_part_counts(plan), literal_part_preimage(plan), digest(plan))
    proofs = []
    for identity, plan_id, row, column, written, final, when in receipts:
        if plan_id not in saved:
            raise OwnershipIntegrityError('OWNERSHIP_PLAN_MISSING')
        plan, counts, literal_parts, plan_hash = saved[plan_id]
        cells = [c for c in plan['cells'] if c.get('row') == row and c.get('columnIndex') == column]
        if (len(cells) != 1 or cells[0].get('scopeAction', 'WRITE') != 'WRITE'
                or written != value_sha256(cells[0]['value']) or final != plan['request']['finalVersionRef']
                or not hasattr(when, 'tzinfo') or when.tzinfo is None):
            raise OwnershipIntegrityError('OWNERSHIP_RECEIPT_INTEGRITY_FAILED')
        part = plan.get('parts', {}).get(str(row))
        # Sparse historical plans remain non-authoritative; never reconstruct
        # missing full multiplicity from their selected/planned rows.
        unique = bool(counts is not None and counts[part] == 1 and literal_parts
                      and part_text(plan['partCells'].get(str(row), {})) == part)
        receipt = {'receiptId': identity, 'planId': plan_id, 'row': row, 'columnIndex': column,
            'writtenValueSha256': written, 'finalVersionRef': final,
            'verifiedAt': when.astimezone(timezone.utc).isoformat()}
        receipt['sha256'] = digest(receipt)
        proofs.append({'projectId': plan['projectId'], 'spreadsheetId': plan['request']['spreadsheetId'],
            'sheetId': plan['request']['sheetId'], 'row': row, 'columnIndex': column,
            'part': part, 'field': cells[0].get('column'), 'snapshotRef': plan['snapshotRef'],
            'priorPartUnique': unique, 'writtenValueSha256': written, 'planId': plan_id,
            'planSha256': plan_hash, 'receipt': receipt})
    return proofs


def _load_receipt_proofs(db, rows):
    if not rows:
        return []
    plans = _rows(db, '''SELECT id,project_id,request_id,request_sha256,request_payload,
        spreadsheet_id,sheet_id,final_version_ref,snapshot_ref,cells,plan_payload
        FROM writeback_plans WHERE id=ANY(%s)''', (sorted({r[1] for r in rows}),))
    return _verified_proofs(rows, plans)


def read_latest_receipt_proofs(connection, project, target, coordinates):
    """New-task selection only; never backwards-search for a convenient proof."""
    # Foundation M01-only databases predate W tables. Detect exactly this
    # historical absence without catching arbitrary DB errors/aborting a txn.
    exists = _rows(connection, "SELECT to_regclass('writeback_receipts'),to_regclass('writeback_plans')", ())
    if exists == [(None, None)]:
        return []
    if len(exists) != 1 or any(value is None for value in exists[0]):
        raise OwnershipIntegrityError('OWNERSHIP_STORAGE_UNAVAILABLE')
    if not coordinates:
        return []
    rows = _rows(connection, '''SELECT DISTINCT ON(r.row_number,r.column_index)
        r.id,r.plan_id,r.row_number,r.column_index,r.written_value_sha256,r.final_version_ref,r.verified_at
        FROM writeback_receipts r JOIN writeback_plans p ON p.id=r.plan_id
        WHERE p.project_id=%s AND p.spreadsheet_id=%s AND p.sheet_id=%s
          AND (r.row_number,r.column_index) IN (SELECT * FROM unnest(%s::integer[],%s::integer[]))
        ORDER BY r.row_number,r.column_index,r.id DESC''',
        (project, target['spreadsheetId'], target['sheetId'],
         [r for r, c in coordinates], [c for r, c in coordinates]))
    return _load_receipt_proofs(connection, rows)


def read_exact_receipt_proofs(connection, pins, *, task_created_at):
    """Plain reads on caller transaction; verify exact IDs and DB time fence."""
    rows = _rows(connection, '''SELECT id,plan_id,row_number,column_index,written_value_sha256,
        final_version_ref,verified_at FROM writeback_receipts WHERE id=ANY(%s) ORDER BY id''',
        (sorted(p['receipt']['receiptId'] for p in pins),)) if pins else []
    if (len(rows) != len(pins) or task_created_at is None
            or any(row[-1] > task_created_at for row in rows)):
        raise OwnershipIntegrityError('OWNERSHIP_RECEIPT_BINDING_FAILED')
    actual = _load_receipt_proofs(connection, rows)
    expected = sorted(pins, key=lambda p: p['receipt']['receiptId'])
    if actual != expected:
        raise OwnershipIntegrityError('OWNERSHIP_RECEIPT_BINDING_FAILED')
    return actual


class RequestConflict(ValueError):
    pass


def pending_send(record):
    """A new ID cannot overtake an unknown or inconsistent durable intent."""
    try:
        plan=record['plan'];status=record['status'];request=record['request']
        if (plan.get('request')!=request or digest({k:v for k,v in plan.items() if k!='id'})!=plan.get('id')):
            raise ValueError()
        if status not in {'PLANNED','UNKNOWN'}:raise ValueError()
        sent=record.get('sent');checked=record.get('check')
        if checked is not None and sent is None:raise ValueError()
        if sent is not None:
            if not isinstance(sent,list) or not isinstance(checked,dict) or checked.get('cells')!=sent:raise ValueError()
            cells={(c['row'],c['columnIndex']):c for c in plan['cells']}
            if (len(cells)!=len(plan['cells']) or len(sent)!=len({(c['row'],c['columnIndex']) for c in sent})
                    or any(cells.get((c['row'],c['columnIndex']))!={k:v for k,v in c.items() if k!='before'} for c in sent)):
                raise ValueError()
        seen=set()
        for receipt in record.get('receipts',[]):
            key=(receipt['row'],receipt['columnIndex'])
            cell=next((c for c in plan['cells'] if (c['row'],c['columnIndex'])==key),None)
            if (key in seen or cell is None or cell.get('scopeAction','WRITE')!='WRITE'
                    or receipt['planId']!=plan['id'] or receipt['finalVersionRef']!=request['finalVersionRef']
                    or receipt['writtenValueSha256']!=value_sha256(cell['value'])
                    or sent is None or not any((c['row'],c['columnIndex'])==key for c in sent)):
                raise ValueError()
            seen.add(key)
        if record.get('result') is not None and (record['result'].get('receiptRef')!=plan['id']
                or record['result'].get('status')!=status):raise ValueError()
        return status=='UNKNOWN' or bool(sent)
    except (ValueError,KeyError,TypeError,AttributeError):
        raise PlanError('WRITEBACK_UNRESOLVED_REQUEST') from None


def read_unresolved_request(connection, project):
    """The exact command identity a browser lost; reading it grants nothing."""
    rows = _rows(connection, '''SELECT request_payload,plan_payload,status,check_result,send_cells,result
        FROM writeback_plans WHERE project_id=%s AND status IN ('PLANNED','UNKNOWN') ORDER BY created_at,request_id''',
        (project,))
    for row in rows:
        record = dict(zip(('request', 'plan', 'status', 'check', 'sent', 'result'), row))
        if record['sent'] and pending_send(record):
            return {'request': record['request'], 'status': record['status'], 'cells': len(record['sent']),
                    **({'selection': record['plan']['selection']} if record['plan'].get('selection') else {})}
    return None


def ownership_proof(plan, row, column, value):
    part = plan.get('parts', {}).get(str(row))
    cells = [cell for cell in plan.get('cells', [])
             if cell.get('row') == row and cell.get('columnIndex') == column]
    return {'writtenValueSha256': value, 'part': part, 'snapshotRef': plan['snapshotRef'],
            'field': cells[0].get('column') if len(cells) == 1 else None,
            'priorPartUnique': unique_frozen_part(plan, part)}


class MemoryWritebackStore:
    def __init__(self):
        self.records, self.receipts, self.lock, self.clock = {}, [], RLock(), monotonic

    @contextmanager
    def session(self, project, request):
        with self.lock:
            yield MemorySession(self, project, request)


class MemorySession:
    def __init__(self, store, project, request):
        self.store, self.project, self.request = store, project, request
        self.key = project, request['requestId']

    def existing(self):
        record = self.store.records.get(self.key)
        if record and record['request'] != self.request:
            raise RequestConflict('WRITEBACK_REQUEST_REUSED')
        if record and record['status'] in {'PLANNED','UNKNOWN'} and not record.get('sent'):
            record={**record,'receipts':[r for r in self.store.receipts if r['planId']==record['plan']['id']]}
            pending_send(record)
        return deepcopy(record)

    def age_seconds(self):
        saved = self.store.records.get(self.key, {}).get('savedAt')
        return None if saved is None else self.store.clock() - saved

    def pending(self):
        for (project,request),record in self.store.records.items():
            if project==self.project and request!=self.request['requestId'] and record['status'] in {'PLANNED','UNKNOWN'}:
                proof={**record,'receipts':[r for r in self.store.receipts if r['planId']==record['plan']['id']]}
                if pending_send(proof):raise PlanError('WRITEBACK_UNRESOLVED_REQUEST')

    def ownership(self):
        result = {}
        for receipt in self.store.receipts:
            plan = next(r['plan'] for r in self.store.records.values() if r['plan']['id'] == receipt['planId'])
            if (plan['projectId'], plan['request']['spreadsheetId'], plan['request']['sheetId']) == (
                    self.project, self.request['spreadsheetId'], self.request['sheetId']):
                result[(receipt['row'], receipt['columnIndex'])] = ownership_proof(
                    plan, receipt['row'], receipt['columnIndex'], receipt['writtenValueSha256'])
        return result

    def task_receipts(self, snapshot_ref, coordinates):
        plans = {r['plan']['id']: r['plan'] for r in self.store.records.values()}
        latest = {}
        for receipt in self.store.receipts:
            plan = plans[receipt['planId']]
            target = {key: plan['request'][key] for key in ('spreadsheetId', 'sheetId')}
            key = receipt['row'], receipt['columnIndex']
            if (plan['projectId'] == self.project and key in coordinates
                    and target == {name: self.request[name] for name in target}):
                latest[key] = {**ownership_proof(plan, *key, receipt['writtenValueSha256']), **target,
                    'projectId': self.project, 'row': key[0], 'columnIndex': key[1], 'planId': plan['id']}
        return {key: proof for key, proof in latest.items() if proof['snapshotRef'] == snapshot_ref}

    def save(self, plan, status, *, check=None, sent=None, result=None, receipts=()):
        record = self.store.records.setdefault(self.key, {'request': deepcopy(self.request), 'plan': deepcopy(plan)})
        record.update(status=status, savedAt=self.store.clock())
        for key, value in (('check', check), ('sent', sent), ('result', result)):
            if value is not None:
                record[key] = deepcopy(value)
        for receipt in receipts:
            if not any((r['planId'], r['row'], r['columnIndex']) ==
                       (receipt['planId'], receipt['row'], receipt['columnIndex']) for r in self.store.receipts):
                self.store.receipts.append(deepcopy(receipt))


class PostgresWritebackStore:
    def __init__(self, database_url, *, connection_factory=None):
        import psycopg
        self.connect = connection_factory or (lambda: psycopg.connect(database_url, connect_timeout=5))

    @contextmanager
    def session(self, project, request):
        with self.connect() as connection:
            # Session locks survive checkpoints and closing releases on crash.
            keys = [f"writeback-project:{project}",f"writeback-request:{project}:{request['requestId']}",
                    f"writeback-target:{request['spreadsheetId']}:{request['sheetId']}"]
            held=[]
            try:
                connection.execute('SET TRANSACTION ISOLATION LEVEL READ COMMITTED')
                connection.execute("SET lock_timeout = '5s'")
                connection.execute("SET statement_timeout = '30s'")
                for key in keys:
                    connection.execute('SELECT pg_advisory_lock(hashtextextended(%s, 30))', (key,))
                    held.append(key)
                connection.commit()
                yield PostgresSession(connection, project, request)
            finally:
                connection.rollback()
                for key in reversed(held):
                    connection.execute('SELECT pg_advisory_unlock(hashtextextended(%s, 30))', (key,))
                connection.commit()


class PostgresSession:
    def __init__(self, connection, project, request):
        self.connection, self.project, self.request = connection, project, request
        self._review_history_checked = False

    def existing(self):
        row = self.connection.execute('''SELECT request_payload,plan_payload,status,check_result,send_cells,result
            FROM writeback_plans WHERE project_id=%s AND request_id=%s''',
            (self.project, self.request['requestId'])).fetchone()
        if row is None:
            return None
        if row[0] != self.request:
            raise RequestConflict('WRITEBACK_REQUEST_REUSED')
        record=dict(zip(('request', 'plan', 'status', 'check', 'sent', 'result'), row))
        if record['status'] in {'PLANNED','UNKNOWN'} and not record['sent']:
            try:
                rows=self.connection.execute('''SELECT id,plan_id,row_number,column_index,written_value_sha256,final_version_ref,verified_at
                    FROM writeback_receipts WHERE plan_id=%s ORDER BY id''',(record['plan']['id'],)).fetchall()
                _load_receipt_proofs(self.connection,rows)
                record['receipts']=[{'planId':r[1],'row':r[2],'columnIndex':r[3],
                    'writtenValueSha256':r[4],'finalVersionRef':r[5]} for r in rows]
                pending_send(record)
            except (OwnershipIntegrityError,ValueError,KeyError,TypeError):
                raise PlanError('WRITEBACK_UNRESOLVED_REQUEST') from None
        return record

    def age_seconds(self):
        row = self.connection.execute('''SELECT extract(epoch FROM clock_timestamp()-updated_at)::float8
            FROM writeback_plans WHERE project_id=%s AND request_id=%s''',
            (self.project, self.request['requestId'])).fetchone()
        return row[0] if row else None

    def pending(self):
        records=self.connection.execute('''SELECT id,project_id,request_id,request_sha256,request_payload,
            spreadsheet_id,sheet_id,final_version_ref,snapshot_ref,cells,plan_payload,status,check_result,send_cells,result
            FROM writeback_plans WHERE project_id=%s AND request_id<>%s AND status IN ('PLANNED','UNKNOWN')
            ORDER BY request_id''',(self.project,self.request['requestId'])).fetchall()
        try:
            receipts=self.connection.execute('''SELECT id,plan_id,row_number,column_index,written_value_sha256,final_version_ref,verified_at
                FROM writeback_receipts WHERE plan_id=ANY(%s) ORDER BY id''',([record[0] for record in records],)).fetchall() if records else []
            _verified_proofs(receipts,[record[:11] for record in records])
            for record in records:
                saved=dict(zip(('request','plan','status','check','sent','result'),
                    (record[4],record[10],*record[11:])))
                saved['receipts']=[{'planId':r[1],'row':r[2],'columnIndex':r[3],
                    'writtenValueSha256':r[4],'finalVersionRef':r[5]} for r in receipts if r[1]==record[0]]
                if pending_send(saved):raise PlanError('WRITEBACK_UNRESOLVED_REQUEST')
        except (OwnershipIntegrityError,ValueError,TypeError,KeyError):
            raise PlanError('WRITEBACK_UNRESOLVED_REQUEST') from None

    def ownership(self):
        rows = self.connection.execute('''SELECT DISTINCT ON (r.row_number,r.column_index)
            r.row_number,r.column_index,r.written_value_sha256,p.id
            FROM writeback_receipts r JOIN writeback_plans p ON p.id=r.plan_id
            WHERE p.project_id=%s AND p.spreadsheet_id=%s AND p.sheet_id=%s
            ORDER BY r.row_number,r.column_index,r.id DESC''',
            (self.project, self.request['spreadsheetId'], self.request['sheetId'])).fetchall()
        if not rows: return {}
        # Fetch each immutable plan once, rather than repeating its complete
        # frozen Part preimage for every receipt/cell in the result set.
        plans = dict(self.connection.execute('SELECT id,plan_payload FROM writeback_plans WHERE id=ANY(%s)',
            (list({plan_id for _, _, _, plan_id in rows}),)).fetchall())
        return {(row, column): ownership_proof(plans[plan_id], row, column, value)
                for row, column, value, plan_id in rows}

    def task_receipts(self, snapshot_ref, coordinates):
        """Only what this same frozen task wrote; the latest receipt decides, an older one never returns."""
        try:
            proofs = read_latest_receipt_proofs(self.connection, self.project, self.request, sorted(coordinates))
        except OwnershipIntegrityError as error:
            raise PlanError(str(error)) from None
        return {(p['row'], p['columnIndex']): p for p in proofs if p['snapshotRef'] == snapshot_ref}

    def save(self, plan, status, *, check=None, sent=None, result=None, receipts=()):
        from psycopg.types.json import Jsonb
        c = self.connection
        if not self._review_history_checked:
            from product_mvp.operator.revision_store import verify_command_revisions_full
            c.execute("SELECT set_config('statement_timeout', %s, true)",
                      (f'{WRITEBACK_HISTORY_STATEMENT_TIMEOUT_SECONDS}s',))
            verify_command_revisions_full(c, self.request['finalVersionRef'], project_id=self.project)
            c.execute("SET LOCAL statement_timeout = '30s'")
            # Only this command session, after PASS; later durable checkpoints
            # and source authority/currentness checks retain their old behavior.
            self._review_history_checked = True
        c.execute('''INSERT INTO writeback_plans
            (id,project_id,request_id,request_sha256,request_payload,spreadsheet_id,sheet_id,
             final_version_ref,snapshot_ref,cells,plan_payload,status,check_result,send_cells,result)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(project_id,request_id) DO UPDATE SET status=EXCLUDED.status,
             check_result=COALESCE(EXCLUDED.check_result,writeback_plans.check_result),
             send_cells=COALESCE(EXCLUDED.send_cells,writeback_plans.send_cells),
             result=COALESCE(EXCLUDED.result,writeback_plans.result),updated_at=clock_timestamp()''',
            (plan['id'], self.project, self.request['requestId'], digest(self.request), Jsonb(self.request),
             self.request['spreadsheetId'], self.request['sheetId'], self.request['finalVersionRef'], plan['snapshotRef'],
             Jsonb(plan['cells']), Jsonb(plan), status, Jsonb(check) if check is not None else None,
             Jsonb(sent) if sent is not None else None, Jsonb(result) if result is not None else None))
        for receipt in receipts:
            c.execute('''INSERT INTO writeback_receipts(plan_id,row_number,column_index,written_value_sha256,final_version_ref)
                VALUES(%s,%s,%s,%s,%s) ON CONFLICT(plan_id,row_number,column_index) DO NOTHING''',
                (plan['id'], receipt['row'], receipt['columnIndex'], receipt['writtenValueSha256'], receipt['finalVersionRef']))
        c.commit()
