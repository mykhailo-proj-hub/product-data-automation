"""Read-only cabinet status for an exact retained PDF with a historical UNKNOWN."""
from product_mvp.collection import contracts as c
from product_mvp.collection.retained_document_source import MODE
from product_mvp.operator.empty_source import FIELD_MATERIALS


REASON = 'RETAINED_COMMAND_OUTCOME_UNKNOWN'
LABEL = 'Неповне покриття PDF: результат читання не підтверджено.'
DOCUMENT_FIELDS = frozenset(field for field, materials in FIELD_MATERIALS.items() if 'DOCUMENT' in materials)


def read_coverage(connection, authority):
    rows = {item['m01RowId']: (row_id, item) for row_id, item in authority.items()
            if item.get('request', {}).get('executionMode') == MODE
            and item.get('current') and item.get('scopeVerified') and item.get('authorityCurrent')
            and item.get('terminal') and not item.get('integrityReason')
            and item.get('bridge', {}).get('outcome') == 'FOUND'
            and item['bridge'].get('identityStatus') == 'EXACT'}
    if not rows:
        return {}
    first = next(iter(rows.values()))[1]
    project = first['projectId']
    request = first['requestRef']
    found = {}
    for rid, dispatch, dh, result, rh, basis, bh, lineage_hash in connection.execute('''
        SELECT rr.row_id,d.body,d.body_sha256,x.body,x.body_sha256,b.body,b.body_sha256,s.body_sha256
        FROM m02_document_dispatches d
        JOIN m02_document_dispatch_results x USING(project_id,dispatch_id)
        JOIN m02_document_resource_rows rr USING(project_id,reservation_id,request_id,request_version)
        JOIN m02_document_authorities a USING(project_id,authority_id)
        JOIN m02_retained_document_inputs b USING(project_id,input_id,request_id,request_version)
        JOIN m02_retained_successors s USING(project_id,request_id,request_version)
        WHERE (d.project_id,d.request_id,d.request_version)=(%s,%s,%s)
          AND s.successor_run_id=%s AND x.reason_code=%s
        ORDER BY rr.row_id,d.dispatch_id
    ''', (project, request['requestId'], request['requestVersion'], first['runtimeRunId'], REASON)):
        if rid not in rows:
            continue
        row_id, a = rows[rid]
        if (a['projectId'] != project or a['requestRef'] != request
                or a['runtimeRunId'] != first['runtimeRunId']
                or any(c.digest(value) != sha for value, sha in ((dispatch, dh), (result, rh), (basis, bh)))):
            continue
        job = dispatch.get('job', {})
        if (dispatch.get('kind') != 'DOCUMENT' or job.get('requestFingerprint') != request['fingerprint']
                or job.get('retainedBasisRef') != {'kind': 'RETAINED_PROCESSING', 'inputId': basis.get('inputId'), 'sha256': bh}
                or basis.get('successorSha256') != lineage_hash or rid not in basis.get('rowIds', [])
                or basis.get('packageRef') != a['frozenBridge'].get('packageRef')
                or job.get('captureRef') != {'captureId': basis.get('captureId'), 'sha256': basis.get('captureSha256')}
                or result != {'format': 'M02_DOCUMENT_DISPATCH_RESULT_V1', 'projectId': project,
                              'dispatchId': dispatch.get('dispatchId'), 'completionSha256': None, 'admitted': False,
                              'reasonCode': REASON, 'reasonCodes': ['REQUEST_DEADLINE_EXCEEDED', REASON],
                              'checkpointRef': None, 'historical': True}):
            continue
        found.setdefault(row_id, set()).add(basis['captureId'])
    return {row: {'code': REASON, 'label': LABEL, 'affectedFields': sorted(DOCUMENT_FIELDS),
                  'documents': [{'captureId': capture, 'code': REASON} for capture in sorted(captures)]}
            for row, captures in found.items()}
