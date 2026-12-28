"""Allowlisted execution registry. Acquisition lookups remain HTTP-specific."""
from . import contracts as c


def execution_dispatch(connection,project_id,dispatch_id):
    row=connection.execute('''SELECT kind,dispatch_sha256 FROM m02_execution_dispatches
        WHERE project_id=%s AND dispatch_id=%s''',(project_id,dispatch_id)).fetchone()
    if not row:return None
    table={'HTTP':'m02_http_dispatches','DOCUMENT':'m02_document_dispatches'}.get(row[0])
    if table is None:c.fail('CORRUPT_EXECUTION_KIND','Unknown retained execution kind.',503)
    body=connection.execute(f'SELECT body,body_sha256 FROM {table} WHERE project_id=%s AND dispatch_id=%s',
                            (project_id,dispatch_id)).fetchone()
    if not body or c.digest(body[0])!=body[1] or body[1]!=row[1]:
        c.fail('CORRUPT_EXECUTION_REGISTRY','Typed dispatch closure failed integrity.',503)
    return body[0]


def execution_result(connection,project_id,dispatch_id):
    intent=execution_dispatch(connection,project_id,dispatch_id)
    if not intent:return None
    table='m02_document_dispatch_results' if intent.get('kind')=='DOCUMENT' else 'm02_http_dispatch_results'
    row=connection.execute(f'SELECT body,body_sha256 FROM {table} WHERE project_id=%s AND dispatch_id=%s',
                           (project_id,dispatch_id)).fetchone()
    if row and c.digest(row[0])!=row[1]:c.fail('CORRUPT_EXECUTION_RESULT','Typed result integrity failed.',503)
    return row[0] if row else None
