"""Adapt the existing final export authority without inventing a source association.

snapshot_loader(project_id, final_version_ref, export_plan) must resolve the
persisted final/runtime -> M02 request -> prepared task -> exact M01 snapshot.
It returns snapshotRef, spreadsheetId, sheetId, sheetTitle, headerRow,
exportSchemaSha256, positional columns and rows with sourceRow, partNumber and
cells (string column index -> raw Google CellData). This is a trusted server
callback; the command cannot submit it. A missing association fails closed.
"""
from copy import deepcopy
from product_mvp.writeback.plan import FIELDS, PlanError, digest


_DEFAULT_LOADER = object()


class LocalFinalVersionLoader:
    def __init__(self, settings, *, snapshot_loader=_DEFAULT_LOADER, _reuse_load_state_base=False):
        if snapshot_loader is _DEFAULT_LOADER:
            from product_mvp.writeback.snapshot_binding import PersistedSnapshotLoader
            snapshot_loader = PersistedSnapshotLoader(settings)
        self.settings, self.snapshot_loader = settings, snapshot_loader
        self._reuse_load_state_base = _reuse_load_state_base

    def __call__(self, project_id, final_version_ref, *, connection=None, _loaded_plan=None, _base=None):
        from product_mvp.export import local
        from product_mvp.operator.final_values import RELEASE
        if not RELEASE.fullmatch(final_version_ref):
            raise PlanError('FINAL_VERSION_REQUIRED')
        load_options = {}
        if self._reuse_load_state_base:load_options['_reuse_base'] = True
        if connection is not None:load_options['connection'] = connection
        if _base is not None:load_options['_base'] = _base
        if _loaded_plan is None:
            plan = local.load_state(self.settings, final_version_ref, **load_options)
        else:
            # Internal catalogue reuse only: the source authority was calculated
            # for these exact inputs in the caller's current read-only snapshot.
            loaded_settings, loaded_run, loaded_connection, plan = _loaded_plan
            if (connection is None or loaded_connection is not connection
                    or loaded_settings is not self.settings or loaded_run != final_version_ref
                    or self._reuse_load_state_base or _base is not None):
                raise PlanError('UNRESOLVED_FINAL_GATES')
        if (plan.get('finalReview', {}).get('runId') != final_version_ref
                or plan.get('status') != 'ELIGIBLE' or plan.get('issues')
                or plan.get('readyForExport') is not True):
            raise PlanError('UNRESOLVED_FINAL_GATES')
        # load_state validates persisted source/final authority before producing
        # this projection. Rehashing that freshly produced token proves nothing
        # about persistence; saved writeback plans are checked on every resume.
        def estimated(proof):
            if isinstance(proof, dict):
                return (proof.get('method') in {'ENGINEERING_ESTIMATE', 'DERIVED_NET'}
                        or any(estimated(value) for value in proof.values()))
            return isinstance(proof, list) and any(estimated(value) for value in proof)
        for row in plan.get('provenance', []):
            for cell in row.get('cells', []):
                if cell.get('field') in FIELDS and estimated(cell.get('provenance', {})):
                    raise PlanError('ESTIMATE_OUTSIDE_SLICE')
        if self.snapshot_loader is None:
            raise PlanError('WRITEBACK_SNAPSHOT_BINDING_REQUIRED')
        if connection is None:
            snapshot = self.snapshot_loader(project_id, final_version_ref, deepcopy(plan))
        else:
            from product_mvp.writeback.snapshot_binding import resolve_snapshot
            snapshot=resolve_snapshot(connection,project_id,final_version_ref,deepcopy(plan))
        if (not isinstance(snapshot, dict) or snapshot.get('exportSchemaSha256') != plan.get('schemaSha256')
                or [c['rawHeader'] for c in snapshot.get('columns', [])] != plan.get('headers')):
            raise PlanError('WRITEBACK_SNAPSHOT_SCHEMA_MISMATCH')
        columns = snapshot['columns']
        frozen = {r['sourceRow']: r for r in snapshot['rows']}
        rows, unconfirmed = [], []
        for values, provenance in zip(plan['rows'], plan['provenance'], strict=True):
            number, part = provenance['sourceRow'], provenance['partNumber']
            if (number not in frozen or frozen[number]['partNumber'] != part or len(values) != len(columns)):
                raise PlanError('WRITEBACK_SNAPSHOT_ROW_MISMATCH')
            selected = {column['canonicalField']: value for column, value in zip(columns, values, strict=True)
                        if column.get('canonicalField') in FIELDS and column.get('writable', True)
                        and value not in ('', None)}
            rows.append({'sourceRow': number, 'partNumber': part, 'values': selected})
            # Empty values are absent from selected. Independently bind every
            # read-only coordinate to the positional CSV and its D5 proof.
            for cell in provenance.get('cells', []):
                proof = cell.get('provenance', {})
                if not isinstance(proof, dict) or proof.get('method') != 'VALUE_NOT_CONFIRMED':
                    continue
                index, field = cell.get('columnIndex'), cell.get('field')
                if (type(index) is not int or not 1 <= index <= len(columns)
                        or columns[index - 1].get('canonicalField') != field
                        or values[index - 1] != '' or cell.get('value') != ''
                        or not proof.get('rowId') or proof.get('rowId') != provenance.get('rowId')
                        or proof.get('field') != field
                        or proof.get('actorKind') != 'SYSTEM'):
                    raise PlanError('UNRESOLVED_FINAL_GATES')
                unconfirmed.append({'rowId': proof['rowId'], 'sourceRow': number, 'partNumber': part,
                    'columnIndex': index, 'field': field, 'actorKind': 'SYSTEM',
                    'reason': proof.get('reason'), 'proofSha256': digest(proof)})
        if (unconfirmed or 'unconfirmedCells' in plan) and digest(plan.get('unconfirmedCells')) != digest(unconfirmed):
            raise PlanError('UNRESOLVED_FINAL_GATES')
        final = {'projectId': project_id, 'finalVersionRef': final_version_ref,
                 'snapshotRef': snapshot['snapshotRef'], 'sourceToken': plan['planToken'],
                 'rows': rows, 'notes': deepcopy(plan.get('rowNotes', [])),
                 'notFoundRowIds': deepcopy(plan.get('notFoundRowIds', []))}
        outside = {}
        for row in plan['provenance']:
            for cell in row.get('cells', []):
                index = cell.get('columnIndex')
                if (type(index) is int and 1 <= index <= len(columns) and cell.get('value') not in ('', None)
                        and columns[index - 1].get('canonicalField') not in {'Part #', 'Comment'}
                        and (columns[index - 1].get('canonicalField') not in FIELDS or not columns[index - 1].get('writable', True))
                        and (cell.get('provenance') or {}).get('method') != 'PRESERVE_INPUT'):
                    header = columns[index - 1]['rawHeader']
                    outside[header] = outside.get(header, 0) + 1
        if outside:  # Approved values this write never carries; they are in the ZIP only.
            final['zipOnlyFields'] = outside
        if unconfirmed:
            final['unconfirmedCells'] = unconfirmed
            from product_mvp.writeback.owner_omissions import bind_omissions
            final = bind_omissions(final, digest)
        if plan.get('leftEmptyRows'):
            final['leftEmptyRows'] = deepcopy(plan['leftEmptyRows'])
        if plan.get('emptySourceSummary'):
            final['emptySourceSummary'] = deepcopy(plan['emptySourceSummary'])
        if plan.get('selection'):final['selection']=deepcopy(plan['selection'])
        return final, deepcopy(snapshot)
