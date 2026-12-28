"""Execution, currentness and publication are independent projections."""
from datetime import datetime, timedelta


def gate(resolved, authority, guard, checked_at, request=None, *, fixture_enabled=False, active=True):
    task = resolved.get('task') if resolved else None
    reasons = []
    aggregate = bool(task and task.get('admissible') and resolved.get('marksVerified')
                     and resolved.get('head', {}).get('activeTaskId') == task['taskId'])
    if guard['status'] != 'READY': reasons.append('RESTORE_NOT_READY')
    if not aggregate: reasons.append('M01_NOT_CURRENT')
    if not active: reasons.append('REQUEST_SUPERSEDED')
    if request:
        ref = request['preparedTaskRef']
        if ref['restoreGeneration'] != guard['restoreGeneration']: reasons.append('RESTORE_GENERATION_CHANGED')
        if not task or task['taskId'] != ref['taskId'] or task['manifestSha256'] != ref['manifestSha256']:
            reasons.append('M01_BINDING_CHANGED')
        if request['configurationRevision'] != authority['configurationRevision']:
            reasons.append('CONFIGURATION_CHANGED')
        if request['grantRevision'] != authority['grantRevision']: reasons.append('GRANT_CHANGED')
        if fixture_enabled and request.get('executionMode') != 'SYNTHETIC_TEST_ONLY':
            reasons.append('EXECUTOR_PROFILE_NOT_BOUND')
        try:
            created = datetime.fromisoformat(request['createdAt'])
            checked = datetime.fromisoformat(checked_at)
            if created.tzinfo is None or checked.tzinfo is None:
                raise ValueError()
            if checked >= created + timedelta(seconds=request['effectiveLimits']['requestWallSeconds']):
                reasons.append('REQUEST_DEADLINE_EXCEEDED')
        except (ValueError, TypeError, KeyError):
            reasons.append('INVALID_ABSOLUTE_DEADLINE')
    if authority['status'] != 'DISABLED': reasons.append('UNSUPPORTED_AUTHORITY_CONFIGURATION')
    if authority.get('diagnosticCode'): reasons.append(authority['diagnosticCode'])
    if resolved and resolved.get('diagnosticCode'): reasons.append(resolved['diagnosticCode'])
    input_reasons = list(reasons)
    if not fixture_enabled:
        reasons.extend(['EXECUTOR_DISABLED', 'SOURCE_GRANT_UNAVAILABLE', 'PRODUCTION_RESOURCE_LEDGER_UNAVAILABLE'])
    return {'aggregateCurrent': aggregate, 'operationScopes': task.get('rows', []) if task else [],
        'restoreState': guard['status'], 'currentRestoreGeneration': guard['restoreGeneration'],
        'configRevision': authority['configurationRevision'], 'grantRevision': authority['grantRevision'],
        'allowed': not reasons, 'admissionAllowed': not input_reasons,
        'reasonCodes': list(dict.fromkeys(reasons)), 'checkedAt': checked_at,
        'productionDispatch': False, 'productionPublication': False}


def project_status(request, counts, current_gate):
    total = sum(counts.values())
    terminal = next((state for state in ('FAILED', 'STOPPED_LIMIT', 'STOPPED_OPERATOR')
                     if total and counts.get(state) == total), 'PARTIAL_TERMINAL' if total else 'NO_COLLECTION_WORK')
    return {'executionState': ('NOT_ADMITTED' if request is None else
        'STOPPED_LIMIT' if 'REQUEST_DEADLINE_EXCEEDED' in current_gate['reasonCodes'] else
        'RECONCILIATION_REQUIRED' if counts.get('RECONCILIATION_REQUIRED') else
        'RUNNING' if counts.get('RUNNING') else 'WAITING_DEPENDENCY' if counts.get('WAITING_DEPENDENCY') else
        'QUEUED' if counts.get('QUEUED') else 'WAITING_RETRY' if counts.get('WAITING_RETRY') else
        'FIXTURE_COMPLETED' if total and counts.get('FIXTURE_COMPLETED') == total
        else terminal),
        'rowCount': len(request['rows']) if request else 0, 'totalRows': len(request['rows']) if request else 0,
        'queued': counts.get('QUEUED', 0), 'running': counts.get('RUNNING', 0),
        'waiting': sum(counts.get(state, 0) for state in ('WAITING_DEPENDENCY', 'WAITING_RETRY', 'RECONCILIATION_REQUIRED')),
        'completed': counts.get('FIXTURE_COMPLETED', 0), 'failed': counts.get('FAILED', 0) + counts.get('STOPPED_LIMIT', 0),
        'stoppedOperator': counts.get('STOPPED_OPERATOR', 0),
        'workCount': total, 'workStates': counts,
        'coverageState': 'NOT_ASSESSED', 'packageState': 'UNAVAILABLE', 'm03Delivery': 'UNAVAILABLE',
        'productionDispatch': False, 'productionPublication': False,
        'reasonCodes': current_gate['reasonCodes']}
