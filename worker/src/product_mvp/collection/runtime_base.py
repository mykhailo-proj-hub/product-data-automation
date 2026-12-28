"""Deny-only comparison with the existing installation-approved runtime base.

No base assignment, approval, source permission, mutation or context bypass.
Callers own the current M01 snapshot/locks; diagnostics contain names only.
"""
from .contracts import digest, fail
from .validation import validate_prepared
from product_mvp.inputs.context_resolver import _file_context, _fail
from product_mvp.inputs.intake.context_card import AppliedContextCard


def runtime_base_mismatch(settings, project_id, resolved, *, require_columns=False):
    task = (resolved or {}).get('task') or {}
    head = (resolved or {}).get('head') or {}
    guard = (resolved or {}).get('guard') or {}
    if (guard.get('status') != 'READY' or task.get('admissible') is not True
            or task.get('basisCurrent') is not True or task.get('membershipCurrent') is not True
            or task.get('taskId') != head.get('activeTaskId') or not resolved.get('marksVerified')
            or validate_prepared(project_id, resolved)):
        _fail('M01_RUNTIME_CONTEXT_REQUIRED')
    card = AppliedContextCard.from_payload(task['manifest']['appliedContext']['payload'])
    if card.draft.project_id != project_id:
        _fail('M01_RUNTIME_CONTEXT_REQUIRED')
    base_id = getattr(settings, 'm01_runtime_base_context', '')
    if not base_id:
        _fail('M01_RUNTIME_BASE_CONTEXT_REQUIRED')
    base = _file_context(settings, base_id)
    manufacturer = card.to_payload()['manufacturer']
    installed = base.payload.identity.manufacturer
    if manufacturer == installed:
        if require_columns:
            from product_mvp.inputs.headers import normalize_header
            bindings = task['manifest']['columnPolicy']['bindings']
            mapped = {column['canonicalField'] for column in bindings}
            physical = {normalize_header(column['rawHeader']) for column in bindings}
            absent = {item.field for item in base.payload.absent_field_policy or ()
                      if normalize_header(item.field) not in physical}
            missing = sorted(field.name for field in base.payload.fields
                if field.requirement == 'REQUIRED' and field.name != 'Keywords'
                and field.name not in mapped and field.name not in absent)
            if missing:
                fail('MISSING_REQUIRED_COLUMN', 'Approved required columns are missing from the prepared input.',
                     409, canonicalFields=missing)
        return None
    return {'reasonCode': 'M01_RUNTIME_BASE_CONTEXT_MISMATCH', 'basis': 'PREPARED_TASK',
        'requestManufacturer': manufacturer, 'installationBaseManufacturer': installed}


def read_runtime_base_mismatch(connection, settings, project_id, prepared_ref, request_ref=None):
    """Read only the exact current owner; stale/historical views get no names.

    The caller owns REPEATABLE READ, READ ONLY. An old active request does not
    replace a newer prepared candidate; basis labels that candidate explicitly.
    """
    from product_mvp.inputs.prepared import resolve_prepared_readonly
    from .store import PostgresCollectionStore
    from .production_authority import require_immutable_basis
    if not prepared_ref:
        return None
    resolved = resolve_prepared_readonly(connection, project_id, prepared_ref['taskId'])
    task = resolved.get('task') or {}
    if task.get('taskId') != resolved['head'].get('activeTaskId'):
        return None
    expected = {key: task[key] for key in ('taskId', 'taskRevision', 'manifestSha256')}
    if digest(prepared_ref) != digest(expected):
        return None
    head = connection.execute('SELECT active_request_id,active_request_version FROM m02_collection_heads '
        'WHERE project_id=%s', (project_id,)).fetchone()
    request = None
    if request_ref:
        if not head or (str(head[0]), head[1]) != (request_ref['requestId'], request_ref['requestVersion']):
            return None
        request = PostgresCollectionStore._request(connection, project_id, request_ref['requestId'], request_ref['requestVersion'])
        if request['fingerprint'] != request_ref['fingerprint']:
            return None
    elif not head or head[0] is not None:
        return None
    if (resolved['guard'].get('status') != 'READY' or task.get('admissible') is not True
            or task.get('basisCurrent') is not True or task.get('membershipCurrent') is not True
            or not resolved.get('marksVerified')):
        return None
    bound_request = request and request['preparedTaskRef']['taskId'] == task['taskId']
    if bound_request:
        require_immutable_basis(resolved, request, resolved['guard'])
        if request.get('manufacturer') != task['manifest']['appliedContext']['payload']['manufacturer']:
            fail('CORRUPT_REQUEST', 'Exact request manufacturer binding is unavailable.', 503)
    mismatch = runtime_base_mismatch(settings, project_id, resolved)
    if mismatch and bound_request:
        mismatch['basis'] = 'ACTIVE_REQUEST'
    return mismatch
