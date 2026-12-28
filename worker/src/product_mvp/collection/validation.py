"""Validate complete prepared input against independently resolved M01 objects."""
from __future__ import annotations

from .contracts import bounded_json, digest, strict_integer
from product_mvp.inputs.intake import workflow as m01
from product_mvp.inputs.intake.store import snapshot_content_hash


def validate_prepared(project_id, resolved):
    """No intersection, sorting, Part deduplication or partial admission."""
    defects = []
    def defect(path, code='BINDING_MISMATCH', row_id=None):
        defects.append({'path': path, 'code': code, **({'rowId': row_id} if row_id else {})})
    task, payload, snapshot = resolved['task'], resolved['payload'], resolved['snapshot']
    manifest = bounded_json(task['manifest'])
    if 'cellScopeFormat' in manifest and manifest['cellScopeFormat'] != 'M01_CELL_SCOPE_V1':
        defect('preparedTask.cellScopeFormat', 'UNSUPPORTED_FORMAT')
    if digest(manifest) != task['manifestSha256']:
        defect('preparedTask.manifestSha256', 'CORRUPT_TASK')
    if manifest.get('format') not in {'M01_PREPARED_TASK_V1', 'M01_PREPARED_TASK_V2'}:
        defect('preparedTask.format', 'UNSUPPORTED_FORMAT')
    for key, expected in [('projectId', project_id), ('taskId', task['taskId']),
                          ('taskRevision', task['taskRevision']), ('workflowRevision', task['workflowRevision'])]:
        if manifest.get(key) != expected or type(manifest.get(key)) is not type(expected):
            defect('preparedTask.' + key)
    if (snapshot_content_hash(snapshot) != payload['snapshotDigest']
            or snapshot.get('snapshotId') != payload['snapshotId']
            or snapshot.get('coherence', {}).get('verified') is not True):
        defect('snapshot', 'CORRUPT_SNAPSHOT')
    if digest(payload) != resolved['payloadSha256']:
        defect('workflow', 'CORRUPT_WORKFLOW')
    # Reconstruct exclusively from the captured applied workflow, never current
    # draft. Mark authority is supplied separately by M01's connection reader.
    try:
        reconstructed = m01.prepared_manifest(project_id, task['taskId'], task['workflowRevision'],
            payload, snapshot, {'producerGeneration': manifest['dependencyGeneration']},
            {'restoreGeneration': manifest['restoreGeneration']},
            trusted_owned_scope=resolved.get('trustedOwnedScope'), cell_scope_format=manifest.get('cellScopeFormat'))
    except (KeyError, TypeError, ValueError):
        defect('preparedTask', 'UNRESOLVABLE_BINDING')
        return defects
    # Historical tasks predate product discovery metadata. Preserve their exact
    # original three-field policy; partially supplied or forged metadata still
    # compares against the complete independently reconstructed policy below.
    discovery_keys = {'officialDomains', 'officialDomainBasis', 'commentUrlsByRow'}
    if not discovery_keys.intersection(manifest.get('sourcePolicy', {})):
        reconstructed['sourcePolicy'] = {key: value for key, value in reconstructed['sourcePolicy'].items()
                                         if key not in discovery_keys}
    for key in ('snapshot', 'appliedContext', 'rules', 'columnPolicy', 'selection', 'exclusions',
                'sourcePolicy', 'provenanceMode', 'dependencyScope'):
        if digest(manifest.get(key)) != digest(reconstructed.get(key)):
            defect('preparedTask.' + key)
    if ('ownedCellScope' in manifest or 'ownedCellScope' in reconstructed) and manifest.get('ownedCellScope') != reconstructed.get('ownedCellScope'):
        defect('preparedTask.ownedCellScope')
    if 'cellScopeFormat' in manifest and manifest['cellScopeFormat'] != reconstructed.get('cellScopeFormat'):
        defect('preparedTask.cellScopeFormat')
    if manifest.get('dispatchAuthorized') is not False or manifest.get('productApproved') is not False:
        defect('preparedTask.dispatchAuthorized', 'INVALID_AUTHORITY_CLAIM')
    if manifest.get('provenanceMode') != 'MANUAL_EXPLICIT_INPUT_CONTEXT':
        defect('preparedTask.provenanceMode', 'UNSUPPORTED_PROVENANCE')
    rows = manifest.get('rows')
    if not isinstance(rows, list):
        defect('rows', 'INVALID_ROWS'); return defects
    if len(rows) > 2000:
        defect('rows', 'ROW_LIMIT_EXCEEDED')
    ids = [r.get('rowId') for r in rows if isinstance(r, dict)]
    if len(ids) != len(rows) or any(not isinstance(i, str) for i in ids) or len(set(ids)) != len(ids):
        defect('rows', 'DUPLICATE_OR_INVALID_ROW_ID')
    if ids != payload['selection']['keptRowIds']:
        defect('rows', 'ORDERED_MEMBERSHIP_MISMATCH')
    expected_rows = reconstructed['rows']
    if len(rows) != len(expected_rows):
        defect('rows', 'ROW_COUNT_MISMATCH')
    for index, row in enumerate(rows):
        path = 'rows[' + str(index) + ']'
        if not isinstance(row, dict):
            defect(path, 'INVALID_ROW'); continue
        identity = row.get('rowId')
        if not isinstance(row.get('partText'), str) or not row['partText'] or len(row['partText']) > 4096:
            defect(path + '.partText', 'INVALID_PART', identity)
        if index < len(expected_rows):
            expected_row = expected_rows[index]
            if set(row) != set(expected_row):
                defect(path, 'INVALID_ROW_FIELDS', identity)
            for key in set(row) | set(expected_row):
                if digest(row.get(key)) != digest(expected_row.get(key)):
                    defect(path + '.' + key, row_id=identity)
        if not strict_integer(row.get('sourceRow'), 1):
            defect(path + '.sourceRow', 'INVALID_COORDINATE', identity)
    if not resolved.get('marksVerified', False):
        defect('markBinding', 'REQUIRED_MARKS_NOT_VERIFIED')
    return defects
