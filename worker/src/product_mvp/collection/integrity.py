"""Standalone connection-bound M02 integrity authority; no store composition."""
from . import contracts as c


def _verified_integrity_incidents(connection, project_id, blob_refs=None):
    clauses, parameters = '', [project_id]
    if blob_refs is not None:
        keys = sorted({(ref['accessDomainHash'], ref['sha256']) for ref in blob_refs})
        if not keys:
            return []
        clauses = ''' AND (access_domain_hash,blob_sha256) IN
            (SELECT domain_hash,blob_hash FROM unnest(%s::text[],%s::text[]) AS refs(domain_hash,blob_hash))'''
        parameters.extend(([key[0] for key in keys], [key[1] for key in keys]))
    incidents = connection.execute('''SELECT incident_id,access_domain_hash,blob_sha256,body,body_sha256
        FROM m02_integrity_incidents WHERE project_id=%s'''+clauses+' ORDER BY incident_id', parameters).fetchall()
    result = []
    for incident_id, domain, blob_hash, body, body_hash in incidents:
        if (c.digest(body) != body_hash or body.get('format') != 'M02_INTEGRITY_INCIDENT_V1'
                or body.get('projectId') != project_id or body.get('incidentId') != str(incident_id)
                or body.get('state') != 'RECONCILIATION_REQUIRED'
                or body.get('blobRef', {}).get('sha256') != blob_hash
                or body.get('blobRef', {}).get('accessDomainHash') != domain):
            c.fail('CORRUPT_INTEGRITY_AUTHORITY', 'Integrity incident failed canonical authority verification.', 503)
        scopes = []
        revisions = []
        for request_id, version, package_id, revision, row_ids, fingerprint in connection.execute('''
                SELECT s.request_id,s.request_version,s.package_id,s.revision,s.row_ids,p.fingerprint
                FROM m02_integrity_scopes s JOIN m02_package_revisions p USING(project_id,package_id,revision)
                WHERE s.project_id=%s AND s.incident_id=%s
                ORDER BY s.request_id,s.request_version,s.revision''', (project_id, incident_id)):
            scopes.append({'requestId': str(request_id), 'requestVersion': version, 'packageId': str(package_id),
                           'revision': revision, 'rowIds': row_ids})
            revisions.append({'packageId': str(package_id), 'revision': revision, 'fingerprint': fingerprint})
        if (not scopes or scopes != body.get('affectedScopes') or revisions != body.get('affectedRevisions')):
            c.fail('CORRUPT_INTEGRITY_AUTHORITY', 'Integrity scopes disagree with the immutable canonical incident.', 503)
        result.append(body)
    return result


def require_no_blob_integrity_fence(connection, project_id, blob_refs):
    """An incident follows exact bytes/access domain into every successor use.

    Restoring identical bytes is not an audited repair or an authority event.
    This check deliberately does not depend on an existing package head/scope.
    """
    incidents = _verified_integrity_incidents(connection, project_id, blob_refs)
    if incidents:
        c.fail('M02_INTEGRITY_RECONCILIATION_REQUIRED', 'Referenced bytes have an unresolved integrity incident.', 503,
               incidentId=incidents[0]['incidentId'])


def require_no_integrity_fence(connection, project_id, request_id, request_version, *, row_ids=None):
    for incident in _verified_integrity_incidents(connection, project_id):
        for scope in incident['affectedScopes']:
            if (scope['requestId'], scope['requestVersion']) != (request_id, request_version):
                continue
            active = connection.execute('''SELECT 1 FROM m02_package_heads WHERE project_id=%s
                AND request_id=%s AND request_version=%s AND package_id=%s AND revision=%s''',
                (project_id, request_id, request_version, scope['packageId'], scope['revision'])).fetchone()
            if active and (row_ids is None or set(row_ids) & set(scope['rowIds'])):
                c.fail('M02_INTEGRITY_RECONCILIATION_REQUIRED', 'Published evidence has an unresolved integrity incident.', 503,
                       incidentId=incident['incidentId'], affectedRowIds=scope['rowIds'])


