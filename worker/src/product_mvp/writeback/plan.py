from copy import deepcopy
from collections import Counter
from product_mvp.writeback.ownership import (digest, value_sha256, entered, part_text, unique_frozen_part, identity_matches,
    same_task_receipt)
import json
import math
import re

FIELDS = frozenset({'Manuf Link', 'Image', 'Images', 'Datasheets', 'Specification', 'Name',
                   'Description', 'Unit of Measure', 'Weight', 'Length', 'Width', 'Height'})
NUMERIC_FIELDS = frozenset({'Weight', 'Length', 'Width', 'Height'})
RED = {'red': 1, 'green': 0, 'blue': 0}
NF_TEXT='[Note] Не знайдено на сайті виробника'
SOURCE_CONFLICT_FIELDS = {'SPECIFICATION_SOURCE_CONFLICT': 'Specification',
                          'DESCRIPTION_SOURCE_CONFLICT': 'Description'}

class PlanError(ValueError):
    pass

def empty(cell):
    return entered(cell) in ({}, {'stringValue': ''}) and not cell.get('effectiveValue')

def blank_preimage(cell):
    """Typed empty strings and formulas displaying nothing are occupied."""
    if (not isinstance(cell, dict) or cell.get('userEnteredValue', {}) != {}
            or cell.get('effectiveValue', {}) != {} or cell.get('formattedValue', '') != ''
            or not isinstance(cell.get('note', ''), str)):
        return None
    # Compare all cell metadata read at M01. Background is only read for
    # separate write diagnostics and is absent from the intake field mask.
    before = {k: cell[k] for k in ('userEnteredValue', 'effectiveValue', 'formattedValue',
              'note', 'hyperlink', 'dataValidation', 'textFormatRuns') if k in cell}
    for key in ('userEnteredFormat', 'effectiveFormat'):
        fmt = cell.get(key, {})
        if not isinstance(fmt, dict):
            return None
        if 'numberFormat' in fmt:
            before[key] = {'numberFormat': fmt['numberFormat']}
    return digest(before)


def _unconfirmed_checks(final, snapshot, rows, fields, seen, stale=frozenset()):
    reasons = {'Unit of Measure': 'SOLD_UNIT_SOURCE_REQUIRED',
               'Specification': 'PHYSICAL_PARAMETERS_EXCLUDED',
               **dict.fromkeys(('Length', 'Width', 'Height'), 'PHYSICAL_INPUT_OR_APPLICABILITY_REVIEW'),
               **dict.fromkeys(('Datasheets', 'Images'), 'INCOMPLETE_MEDIA_INVENTORY')}
    from product_mvp.writeback.owner_omissions import matches
    checks = []
    try:
        records = final['unconfirmedCells']
        if not isinstance(records, list) or not records:
            raise ValueError()
        selected = {r['sourceRow'] for r in final['rows']}
        dimensions = {}
        for record in records:
            number, column, field = record['sourceRow'], record['columnIndex'], record['field']
            if (set(record) != {'rowId', 'sourceRow', 'partNumber', 'field', 'columnIndex',
                                'reason', 'proofSha256', 'actorKind'}
                    or type(number) is not int or number not in selected
                    or type(column) is not int or fields.get(field) != column or (number, column) in seen
                    or not snapshot['columns'][column - 1].get('writable', True)
                    or record['partNumber'] != rows[number]['partNumber']
                    or not isinstance(record['rowId'], str) or not record['rowId']
                    or record['actorKind'] != 'SYSTEM'
                    or (record['reason'] != reasons[field] and not matches(final, record, digest))
                    or not re.fullmatch('[0-9a-f]{64}', record['proofSha256'])):
                raise ValueError()
            owner = snapshot['mutationScope']['rows'][str(number)]
            if str(column) in owner['proofs'] or not any(
                    g['field'] == field and g['columnIndex'] == column and g['operation'] == 'FILL_EMPTY'
                    for g in owner['scope']['goals']):
                raise ValueError()
            before = blank_preimage(rows[number]['cells'][str(column)])
            if before is None:
                raise ValueError()
            seen.add((number, column))
            if (number, column) not in stale:  # Our earlier value there is reported on its own.
                checks.append({**record, 'inputSha256': before})
            if field in ('Length', 'Width', 'Height'):
                dimensions.setdefault((number, record['rowId']), set()).add(field)
        if any(len(group) != 3 for group in dimensions.values()):
            raise ValueError()
    except (KeyError, IndexError, TypeError, ValueError):
        raise PlanError('UNCONFIRMED_CELL_INVALID') from None
    return checks


def typed_value(name, value):
    if name in NUMERIC_FIELDS:
        if isinstance(value, bool): raise PlanError('INVALID_NUMBER')
        try: value = float(value)
        except (ValueError, TypeError, OverflowError): raise PlanError('INVALID_NUMBER') from None
        if not math.isfinite(value) or value <= 0: raise PlanError('INVALID_NUMBER')
        return {'numberValue': value}
    if not isinstance(value, str) or len(value) > 50000: raise PlanError('INVALID_TEXT')
    return {'stringValue': value}

def valid_note(note):
    if not isinstance(note,dict) or digest({k:v for k,v in note.items() if k!='proofSha256'})!=note.get('proofSha256'):
        return False
    if note.get('kind')=='ROW_NOT_FOUND': return note.get('text')==NF_TEXT and bool(note.get('resolution'))
    if note.get('kind') == 'SPECIFICATION_SOURCE_CONFLICT':
        from product_mvp.fields.specification import is_owner_pdf_reference
        return (bool(note.get('runtimeRowId'))
                and is_owner_pdf_reference(note.get('specificationRef'))
                and re.fullmatch(r'[0-9a-f]{64}', str(note.get('specificationSha256', ''))) is not None
                and isinstance(note.get('text'), str) and note['text'].startswith('[Note] '))
    if note.get('kind') == 'DESCRIPTION_SOURCE_CONFLICT':
        return (bool(note.get('runtimeRowId'))
                and re.fullmatch(r'owner-pdf-description:[0-9a-f]{64}', str(note.get('descriptionRef', ''))) is not None
                and re.fullmatch(r'[0-9a-f]{64}', str(note.get('descriptionSha256', ''))) is not None
                and isinstance(note.get('text'), str) and note['text'].startswith('[Note] '))
    n=note.get('keptSourceRow')
    return (note.get('kind')=='EXCLUDED_COPY' and type(n) is int and n>0 and bool(note.get('selectionReceipt'))
        and note.get('text')==f'[Note] Повтор рядка {n} — дані в рядку {n}')


def task_write_coordinates(snapshot):
    """Cells the activated task may have filled itself, and rows it now leaves empty."""
    fields = {c['columnIndex']: c['canonicalField'] for c in snapshot['columns'] if c.get('canonicalField') in FIELDS}
    result = {}
    for number, item in (snapshot.get('mutationScope') or {}).get('rows', {}).items():
        for goal in item['scope']['goals']:
            if fields.get(goal['columnIndex']) == goal['field']:
                result[(int(number), goal['columnIndex'])] = goal['field'], goal['operation']
    for number in (snapshot.get('reportOnlyScope') or {}).get('rows', {}):
        result.update({(int(number), column): (field, None) for column, field in fields.items()})
    return result


def build_plan(project_id, request, final, snapshot, ownership=None, task_receipts=None):
    """task_receipts changes only the expected content of a cell this same task may already write."""
    ownership = ownership or {}
    selection=snapshot.get('selection')
    if selection is not None:
        if (final.get('selection')!=selection or not isinstance(selection,dict)
                or set(selection)!={'groupRef','scopeHash','partRef','runtimeRunId','number','count','rowCount'}
                or type(selection.get('count')) is not int or selection['count']<=1
                or not request['finalVersionRef'].startswith(selection['runtimeRunId']+'-release-')):
            raise PlanError('BRIDGE_PART_PROVENANCE_INVALID')
    elif final.get('selection') is not None:raise PlanError('BRIDGE_PART_PROVENANCE_INVALID')
    mutation_scope = snapshot.get('mutationScope')
    note_scope = snapshot.get('noteScope')
    report_scope = snapshot.get('reportOnlyScope')
    report_records = final.get('leftEmptyRows', [])
    left_empty_numbers = set()
    if report_scope is not None or report_records:
        try:
            if (not isinstance(report_scope,dict) or report_scope.get('format')!='M01_REPORT_ONLY_SCOPE_V1'
                    or report_scope.get('projectId')!=project_id or not isinstance(report_scope.get('rows'),dict)
                    or not report_scope['rows'] or digest({k:v for k,v in report_scope.items() if k!='sha256'})!=report_scope.get('sha256')
                    or not isinstance(report_records,list) or len(report_scope['rows'])!=len(report_records)
                    or report_scope['rows']!={str(r['sourceRow']):r for r in report_records}):
                raise ValueError()
            ids=set()
            for number,record in report_scope['rows'].items():
                p=record['rowResolutionProof']
                if (set(record)!={'rowId','sourceRow','partNumber','reasonCode','reason','rowResolutionProof'}
                        or type(record['sourceRow']) is not int or str(record['sourceRow'])!=number
                        or record['rowId'] in ids or record['sourceRow'] in left_empty_numbers
                        or p.get('action')!='ROW_LEAVE_EMPTY' or p.get('reasonCode')!=record['reasonCode']
                        or set(p)!={'decisionId','action','revisionBefore','cascadeDigest','basisDigest','reasonCode'}):
                    raise ValueError()
                ids.add(record['rowId']);left_empty_numbers.add(record['sourceRow'])
            if (set(report_scope['rows']) & (set((mutation_scope or {}).get('rows',{}))|set((note_scope or {}).get('rows',{})))
                    or any(r.get('sourceRow') in left_empty_numbers for r in final.get('rows',[]))
                    or any(n.get('sourceRow') in left_empty_numbers for n in final.get('notes',[]))):
                raise ValueError()
        except (ValueError,TypeError,KeyError,AttributeError):
            raise PlanError('M01_REPORT_ONLY_SCOPE_INVALID') from None
    if note_scope is not None:
        if (not isinstance(note_scope, dict) or note_scope.get('format') != 'M01_NOTE_SCOPE_V1'
                or note_scope.get('projectId') != project_id or not isinstance(note_scope.get('rows'), dict)
                or digest({k:v for k,v in note_scope.items() if k != 'sha256'}) != note_scope.get('sha256')
                or any(not isinstance(notes, list) or not notes or any(not valid_note(n)
                    or str(n.get('sourceRow')) != number for n in notes) for number,notes in note_scope['rows'].items())):
            raise PlanError('M01_NOTE_SCOPE_INVALID')
    if 'mutationScope' in snapshot and mutation_scope is None:
        raise PlanError('M01_WRITE_SCOPE_INVALID')
    if mutation_scope is not None:
        if (not isinstance(mutation_scope, dict) or mutation_scope.get('format') != 'M01_WRITE_SCOPE_V1'
                or mutation_scope.get('projectId') != project_id
                or digest({k: v for k, v in mutation_scope.items() if k != 'sha256'}) != mutation_scope.get('sha256')):
            raise PlanError('M01_WRITE_SCOPE_INVALID')
    if (final.get('projectId') != project_id or final.get('finalVersionRef') != request['finalVersionRef']
            or final.get('snapshotRef') != snapshot.get('snapshotRef') or not final.get('sourceToken')
            or snapshot.get('spreadsheetId') != request['spreadsheetId']
            or snapshot.get('sheetId') != request['sheetId']):
        raise PlanError('FINAL_SNAPSHOT_TARGET_MISMATCH')
    columns = snapshot['columns']
    if [c['columnIndex'] for c in columns] != list(range(1,len(columns)+1)) or not 1 <= len(columns) <= 1000:
        raise PlanError('INVALID_SNAPSHOT_COLUMNS')
    fields = {}
    for c in columns:
        name = c.get('canonicalField')
        if name in FIELDS | {'Part #','Comment'}:
            if name in fields: raise PlanError('AMBIGUOUS_COLUMN')
            fields[name] = c['columnIndex']
    if 'Part #' not in fields: raise PlanError('PART_COLUMN_MISSING')
    header_row = snapshot['headerRow']
    if type(header_row) is not int or header_row < 1 or not isinstance(snapshot['sheetTitle'],str):
        raise PlanError('INVALID_SNAPSHOT_STRUCTURE')
    rows = {r['sourceRow']:r for r in snapshot['rows']}
    if len(rows) != len(snapshot['rows']) or len(rows) > 5000: raise PlanError('INVALID_SNAPSHOT_ROWS')
    if any(type(number) is not int or number <= header_row for number in rows):
        raise PlanError('INVALID_SNAPSHOT_ROWS')
    if report_scope is not None:
        if any(n not in rows or rows[n]['partNumber']!=report_scope['rows'][str(n)]['partNumber'] for n in left_empty_numbers):
            raise PlanError('M01_REPORT_ONLY_SCOPE_INVALID')
        if set((mutation_scope or {}).get('rows',{})) | set((note_scope or {}).get('rows',{})) | set(report_scope['rows']) != {str(n) for n in rows}:
            raise PlanError('M01_REPORT_ONLY_SCOPE_INVALID')
    if mutation_scope is not None:
        from product_mvp.inputs.cell_scope import validate_scope
        try:
            if set(mutation_scope['rows']) | set((note_scope or {}).get('rows', {})) | set((report_scope or {}).get('rows',{})) != {str(n) for n in rows}:
                raise ValueError()
            ownership = {}
            for number, item in mutation_scope['rows'].items():
                scope = validate_scope(item['scope'])
                row = rows[int(number)]
                if (scope['sourceRow'] != int(number) or scope['partText'] != row['partNumber']
                        or scope['source'] != {k: request[k] for k in ('spreadsheetId', 'sheetId')}
                        or scope['preparedTaskRef']['snapshotId'] != snapshot['snapshotRef']
                        or not isinstance(item['proofs'], dict)):
                    raise ValueError()
                for column, proof in item['proofs'].items():
                    from product_mvp.writeback.ownership import validate_receipt_proof
                    validate_receipt_proof(proof)
                    if str(proof['columnIndex']) != column or proof['row'] != int(number):
                        raise ValueError()
                    if (not 1 <= proof['columnIndex'] <= len(columns)
                            or columns[proof['columnIndex']-1].get('canonicalField') != proof['field']
                            or proof['part'] != row['partNumber'] or proof['projectId'] != project_id
                            or proof['spreadsheetId'] != request['spreadsheetId'] or proof['sheetId'] != request['sheetId']
                            or proof['priorPartUnique'] is not True):
                        raise ValueError()
                    ownership[(int(number), int(column))] = proof
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            raise PlanError('M01_WRITE_SCOPE_INVALID') from None
    last_row = snapshot.get('lastRow', max(rows, default=header_row))
    if type(last_row) is not int or not header_row < last_row <= header_row + 100000:
        raise PlanError('INVALID_SNAPSHOT_ROWS')
    # The structural preimage covers the whole frozen Part column, including
    # excluded duplicates, unplanned rows and gaps between product rows.
    full_parts = snapshot.get('partColumnCells')
    if mutation_scope is not None and (not isinstance(full_parts, dict)
            or set(full_parts) != {str(n) for n in range(header_row + 1, last_row + 1)}):
        raise PlanError('M01_WRITE_SCOPE_INVALID')
    if full_parts is None:
        full_parts = {str(number): deepcopy(row['cells'].get(str(fields['Part #']), {})) for number, row in rows.items()}
    if (not isinstance(full_parts, dict) or any(not isinstance(value, dict) for value in full_parts.values())
            or any(not key.isdigit() or not header_row < int(key) <= last_row for key in full_parts)):
        raise PlanError('INVALID_SNAPSHOT_PART_COLUMN')
    part_cells = {str(number): deepcopy(full_parts.get(str(number), {})) for number in range(header_row + 1, last_row + 1)}
    part_counts = Counter(part_text(cell) for cell in part_cells.values())
    if mutation_scope is not None and any(part_counts[p['part']] != 1 for p in ownership.values()):
        raise PlanError('M01_WRITE_SCOPE_INVALID')
    task_own = {}
    if mutation_scope is not None or report_scope is not None:
        for (number, column), (field, operation) in task_write_coordinates(snapshot).items():
            proof = (task_receipts or {}).get((number, column))
            # A cell the task may update starts from its pinned value, any other from an empty one.
            starts = operation == 'UPDATE_OWN_UNCHANGED' or (
                ((number, column) not in ownership or mutation_scope is None) and number in rows
                and empty(rows[number]['cells'].get(str(column), {})))
            if starts and number in rows and same_task_receipt(proof, {
                    'projectId': project_id, 'spreadsheetId': request['spreadsheetId'], 'sheetId': request['sheetId'],
                    'row': number, 'columnIndex': column, 'part': rows[number]['partNumber'], 'field': field,
                    'snapshotRef': snapshot['snapshotRef']}):
                task_own[(number, column)] = proof
    cells, parts, seen = [], {}, set()
    def add(row,name,value,red=False,append=None,diagnostic=False):
        number = row['sourceRow']
        if number in left_empty_numbers: raise PlanError('ROW_LEAVE_EMPTY_VALUES_FORBIDDEN')
        if type(number) is not int or number <= header_row or name not in fields:
            raise PlanError('FINAL_COORDINATE_MISSING')
        column = fields[name]
        if (number,column) in seen or name not in FIELDS | {'Comment'}:
            raise PlanError('FIELD_OUTSIDE_WRITEBACK_SLICE')
        seen.add((number,column))
        raw = row['cells'].get(str(column))
        if not isinstance(raw,dict): raise PlanError('SNAPSHOT_CELL_MISSING')
        receipt = ownership.get((number,column))
        prior = None
        if identity_matches(receipt, {'part': row['partNumber'], 'field': name,
                'snapshotRef': snapshot['snapshotRef'], 'partUnique': part_counts[row['partNumber']] == 1,
                'projectId': project_id, 'spreadsheetId': request['spreadsheetId'],
                'sheetId': request['sheetId'], 'row': number, 'columnIndex': column},
                strict=mutation_scope is not None):
            prior = receipt.get('writtenValueSha256')
        own = None if append is not None else task_own.get((number,column))
        if own:
            prior = own['writtenValueSha256']
        cell = {'row':number,'column':name,'columnIndex':column,
                'expected':'OWN:'+prior if prior else 'EMPTY','snapshotEmpty':empty(raw),
                'value':entered(raw) if diagnostic else typed_value(name,value)}
        if own:
            cell['taskReceiptPlan'] = own['planId']
        if mutation_scope is not None:
            from product_mvp.inputs.cell_scope import allows
            scope = mutation_scope['rows'].get(str(number), {}).get('scope')
            if scope is None and append is None:
                raise PlanError('M01_WRITE_SCOPE_INVALID')
            goal = next((g for g in (scope or {}).get('goals', []) if g['columnIndex'] == column and g['field'] == name), None)
            if goal and goal['operation'] == 'UPDATE_OWN_UNCHANGED' and not prior:
                raise PlanError('M01_OWNED_PROOF_REQUIRED')
            note_allowed = append is not None and name == 'Comment' and str(number) in (note_scope or {}).get('rows', {})
            cell['scopeAction'] = ('WRITE' if not diagnostic and (note_allowed if append is not None
                else scope is not None and allows(scope, name, column)) else 'DIAGNOSTIC_ONLY')
            cell['scopeSha256'] = note_scope['sha256'] if note_allowed else scope['sha256'] if scope else ''
        if red:
            if name != 'Weight': raise PlanError('FORMAT_OUTSIDE_WEIGHT')
            cell['backgroundColor'] = RED.copy()
        if append is not None:
            from product_mvp.inputs.intake.marks import comment_text
            try: base = comment_text(raw)
            except ValueError: raise PlanError('COMMENT_UNSUPPORTED') from None
            full = base+('\n' if base else '')+append
            if len(full) > 50000: raise PlanError('COMMENT_TOO_LONG')
            cell.update(appendBase=deepcopy(raw),appendText=append, value={'stringValue':full})
        part = row['cells'].get(str(fields['Part #']))
        if (not isinstance(part, dict)
                or set(entered(part)) not in ({'stringValue'}, {'numberValue'})):
            raise PlanError('PART_SNAPSHOT_PREIMAGE_REQUIRED')
        cells.append(cell)
        parts[str(number)] = row['partNumber']
        if entered(part) != entered(part_cells[str(number)]):
            raise PlanError('PART_SNAPSHOT_PREIMAGE_REQUIRED')
    frozen_conflict_notes = [note for notes in (note_scope or {}).get('rows', {}).values()
                             for note in notes if note['kind'] in SOURCE_CONFLICT_FIELDS]
    if any(note not in final.get('notes', []) for note in frozen_conflict_notes):
        raise PlanError('SPECIFICATION_COMMENT_PAIR_REQUIRED')
    source_conflict_rows = {note['sourceRow'] for note in frozen_conflict_notes
                            if note['kind'] == 'DESCRIPTION_SOURCE_CONFLICT'}
    satisfied_conflict_fields = set()
    for note in frozen_conflict_notes:
        from product_mvp.inputs.intake.marks import comment_text
        number = note['sourceRow']
        row = rows.get(number)
        field = SOURCE_CONFLICT_FIELDS[note['kind']]
        hash_key = field.lower() + 'Sha256'
        if (not row or row['partNumber'] != note['partNumber']
                or field not in fields or 'Comment' not in fields
                or note.get('columnIndex') != fields['Comment']):
            raise PlanError('SPECIFICATION_COMMENT_PAIR_REQUIRED')
        comment_before = row['cells'].get(str(fields['Comment']))
        if note.get('baseSha256') != digest(comment_before):
            raise PlanError('INVALID_ROW_NOTE')
        try:
            comment_lines = comment_text(comment_before).split('\n')
        except ValueError:
            raise PlanError('COMMENT_UNSUPPORTED') from None
        if note['text'] in comment_lines:
            field_before = row['cells'].get(str(fields[field]), {})
            if digest(entered(field_before)) != note[hash_key]:
                raise PlanError('SPECIFICATION_COMMENT_PAIR_REQUIRED')
            satisfied_conflict_fields.add((number, field))

    for final_row in final.get('rows',[]):
        row = rows.get(final_row['sourceRow'])
        if not row or row['partNumber'] != final_row['partNumber']: raise PlanError('FINAL_ROW_MISMATCH')
        if any(n.get('kind') in {'ROW_NOT_FOUND','EXCLUDED_COPY'} for n in
                (note_scope or {}).get('rows', {}).get(str(final_row['sourceRow']), [])) and any(
                value not in ('',None) for value in final_row['values'].values()):
            raise PlanError('ROW_NOTE_VALUES_FORBIDDEN')
        for name,value in final_row['values'].items():
            if name not in FIELDS: raise PlanError('FIELD_OUTSIDE_WRITEBACK_SLICE')
            if value in ('',None): continue
            if (row['sourceRow'], name) in satisfied_conflict_fields:
                if typed_value(name, value) != entered(row['cells'][str(fields[name])]):
                    raise PlanError('SPECIFICATION_COMMENT_PAIR_REQUIRED')
                continue
            add(row,name,value,red=name=='Weight' and final_row.get('redWeight') is True)
    if mutation_scope is not None:
        # Empty/omitted final values do not erase a pinned customer-deletion
        # diagnostic. These cells are never eligible to enter send intent.
        not_found_numbers = {n['sourceRow'] for n in final.get('notes', []) if n.get('kind') == 'ROW_NOT_FOUND'}
        for (number, column), proof in sorted(ownership.items()):
            if number in not_found_numbers or number in left_empty_numbers:
                continue
            if (number, column) in seen or (number, proof['field']) in satisfied_conflict_fields:
                continue
            name = proof['field']
            if name not in FIELDS or fields.get(name) != column:
                raise PlanError('M01_WRITE_SCOPE_INVALID')
            add(rows[number], name, None, diagnostic=True)
    # An erased FINAL value never erases the sheet: the operator is told which
    # of our earlier values still stands there.
    stale = [{'row': number, 'column': proof['field'], 'columnIndex': column,
              'writtenValueSha256': proof['writtenValueSha256'], 'planId': proof['planId']}
             for (number, column), proof in sorted(task_own.items())
             if not any(c['row'] == number and c['columnIndex'] == column and c.get('scopeAction', 'WRITE') == 'WRITE' for c in cells)
             and (number, proof['field']) not in satisfied_conflict_fields]
    groups = {}
    specification_pairs = []
    source_groups = {}
    for note in final.get('notes',[]):
        row = rows.get(note['sourceRow'])
        if (not row or row['partNumber'] != note['partNumber'] or not isinstance(note.get('text'),str)
                or not note['text'].startswith('[Note]')): raise PlanError('INVALID_ROW_NOTE')
        if mutation_scope is not None or note_scope is not None:
            allowed_notes = (note_scope or {}).get('rows', {}).get(str(row['sourceRow']), [])
            if (note not in allowed_notes or note.get('columnIndex') != fields.get('Comment')
                    or note.get('baseSha256') != digest(row['cells'].get(str(fields.get('Comment'))))):
                raise PlanError('INVALID_ROW_NOTE')
        if note.get('kind') in SOURCE_CONFLICT_FIELDS:
            number = row['sourceRow']
            field = SOURCE_CONFLICT_FIELDS[note['kind']]
            hash_key = field.lower() + 'Sha256'
            if number in source_conflict_rows:
                source_groups.setdefault(number, set()).update((fields[field], fields['Comment']))
            if (number, field) in satisfied_conflict_fields:
                continue
            selected = next((c for c in cells if c['row'] == number and c['column'] == field), None)
            if (not valid_note(note) or selected is None or selected.get('scopeAction') != 'WRITE'
                    or digest(selected['value']) != note[hash_key]
                    or not note_scope or 'Comment' not in fields):
                raise PlanError('SPECIFICATION_COMMENT_PAIR_REQUIRED')
            if number not in source_conflict_rows:
                specification_pairs.append([number, fields[field], fields['Comment']])
        groups.setdefault(row['sourceRow'],[]).append(note['text'])
    for number,notes in groups.items():
        from product_mvp.inputs.intake.marks import comment_text
        if 'Comment' not in fields: raise PlanError('FINAL_COORDINATE_MISSING')
        try: base = comment_text(rows[number]['cells'].get(str(fields['Comment']), {}))
        except ValueError: raise PlanError('COMMENT_UNSUPPORTED') from None
        missing = [note for note in dict.fromkeys(notes) if note not in base.split('\n')]
        if missing:
            add(rows[number], 'Comment', '', append='\n'.join(missing))
        if any(pair[0] == number for pair in specification_pairs) and not missing:
            raise PlanError('SPECIFICATION_COMMENT_PAIR_REQUIRED')
    source_conflict_groups = []
    for number, group_columns in sorted(source_groups.items()):
        pending = {cell['columnIndex'] for cell in cells if cell['row'] == number}
        satisfied = [{'columnIndex': column, 'value': entered(rows[number]['cells'][str(column)])}
                     for column in sorted(group_columns - pending)]
        source_conflict_groups.append({'row': number, 'columns': sorted(group_columns), 'satisfied': satisfied})
    material = {'projectId':project_id,'request':deepcopy(request),'snapshotRef':snapshot['snapshotRef'],
        'sourceToken':final['sourceToken'],'snapshotSha256':digest(snapshot),'sheetTitle':snapshot['sheetTitle'],
        'headerRow':header_row,'headers':[c['rawHeader'] for c in columns],
        'partColumn':fields['Part #'],'parts':parts,'partCells':part_cells,'lastRow':last_row,'cells':cells}
    if specification_pairs:
        material['specificationCommentPairs'] = specification_pairs
    if source_conflict_groups:
        material['sourceConflictGroups'] = source_conflict_groups
    if note_scope is not None:
        material['noteScope'] = deepcopy(note_scope)
    if stale:
        material['staleOwnCells'] = stale
    if 'unconfirmedCells' in final:
        # Includes collisions with diagnostic cells for previously owned values.
        material['unconfirmedCells'] = _unconfirmed_checks(final, snapshot, rows, fields, seen,
            {(c['row'], c['columnIndex']) for c in stale})
    if final.get('emptySourceSummary'):
        material['emptySourceSummary'] = deepcopy(final['emptySourceSummary'])
    if mutation_scope is not None:
        material['mutationScope'] = deepcopy(mutation_scope)
    if report_scope is not None:
        if any(c['row'] in left_empty_numbers for c in cells): raise PlanError('ROW_LEAVE_EMPTY_VALUES_FORBIDDEN')
        material['reportOnlyScope'] = deepcopy(report_scope)
        material['leftEmptyRows'] = deepcopy(report_records)
    if selection is not None:material['selection']=deepcopy(selection)
    return {'id':digest(material),**material}
