"""Private HTTP scheduling observations, never dispatch or source authority.

Tokens live only between trusted Python scheduler calls. They are deliberately
not serializable API payloads; SQL and all existing dispatch guards remain live.
"""
from dataclasses import dataclass
from hashlib import sha256
import json


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                             ensure_ascii=False).encode('utf-8')).hexdigest()


@dataclass(frozen=True, slots=True)
class _HttpScan:
    scope: tuple
    eligibility: str
    after: tuple | None


@dataclass(frozen=True, slots=True)
class _HttpSelection:
    prefix: _HttpScan
    key: tuple
    target: str


@dataclass(frozen=True, slots=True)
class _HttpInvalidated:
    """Deny-only scheduling result; final transaction reserved nothing."""
    pass


def _rejected(candidate):
    selection = candidate['_httpSelection']
    return _HttpScan(selection.prefix.scope, selection.prefix.eligibility, selection.key)


def _rank(work_id, bindings):
    """Bindings are (row id, first start or None); pauses never enter rank."""
    started = [(tick, row_id) for row_id, tick in bindings if tick is not None]
    if started:
        tick, row_id = min(started)
        return 0, tick, row_id, work_id
    return 1, 0, min((row_id for row_id, _ in bindings), default=''), work_id


def _scope(project_id, request, excluded):
    return (project_id, request['requestId'], request['requestVersion'],
            request['fingerprint'], tuple(sorted(set(excluded))))


def _resume(token, scope, eligibility):
    # Ordinary strings from the legacy lexical interface never certify a prefix.
    return (token.after if type(token) is _HttpScan
            and token.scope == scope and token.eligibility == eligibility else None)


def _page(metadata, scope, eligibility, token, limit):
    after = _resume(token, scope, eligibility)
    excluded = set(scope[-1])
    ranked = sorted((_rank(item['id'], item['bindings']), item['id'])
                    for item in metadata['work']
                    if item['runnable'] and item['due'] and item['id'] not in excluded)
    remaining = [(key, work_id) for key, work_id in ranked if after is None or key > after]
    return remaining[:limit], len(remaining) <= limit, after


# One fresh relational projection per page/final transaction. No full plan,
# package, event history, elapsed clock, reason, or publication revision digest.
# Immutable WORK definitions are digested below; no full plan is returned.
_OBSERVE_SQL = '''
WITH scoped AS (
 SELECT * FROM m02_work_items
 WHERE project_id=%(project)s AND request_id=%(request)s AND request_version=%(version)s
 AND body->>'stage' IN ('ROBOTS','HTML','SITEMAP','CATALOG','PDF','IMAGE','ITEM_JSON')
), latest_plan AS (
 SELECT body FROM m02_plan_versions
 WHERE project_id=%(project)s AND request_id=%(request)s AND request_version=%(version)s
 ORDER BY plan_revision DESC LIMIT 1
), attachments AS (
 SELECT 'proposal' AS kind, e.key AS identity, e.value->'workRef'->>'workId' AS work_id,
        e.value->'rowIds' AS bound_rows
 FROM latest_plan p CROSS JOIN LATERAL jsonb_each(COALESCE(p.body->'bindingsByProposalId','{}')) e
 UNION ALL
 SELECT 'dependency', e.key, e.key, e.value->'rowIds'
 FROM latest_plan p CROSS JOIN LATERAL jsonb_each(COALESCE(p.body->'dependencyBindingsByWorkId','{}')) e
 UNION ALL
 SELECT 'document', e.key, e.key, e.value->'rowIds'
 FROM latest_plan p CROSS JOIN LATERAL jsonb_each(COALESCE(p.body->'documentBindingsByWorkId','{}')) e
), captures AS (
 SELECT DISTINCT ON (work_id COLLATE "C") work_id,capture_id,body_sha256,response_ref,body
 FROM m02_http_captures
 WHERE project_id=%(project)s AND request_id=%(request)s AND request_version=%(version)s
 ORDER BY work_id COLLATE "C",created_at DESC,capture_id DESC
)
SELECT jsonb_build_object(
 'work', COALESCE((SELECT jsonb_agg(jsonb_build_object(
   'id',w.work_id,'definition',w.body,'originatingPlan',w.plan_revision,
   'runnable',w.state IN ('QUEUED','WAITING_DEPENDENCY','WAITING_RETRY'),
   'due',w.not_before<=%(now)s::timestamptz,
   'bindings',COALESCE((SELECT jsonb_agg(jsonb_build_array(b.row_id,r.first_start_tick_ms)
      ORDER BY b.row_id COLLATE "C") FROM m02_http_work_bindings b
      LEFT JOIN m02_http_row_clocks r USING(project_id,request_id,request_version,row_id)
      WHERE (b.project_id,b.request_id,b.request_version,b.work_id)=
            (w.project_id,w.request_id,w.request_version,w.work_id)),'[]'::jsonb),
   'acquisition',(SELECT jsonb_build_object('sha256',a.body_sha256,'sequence',a.sequence,
       'state',a.body->'state','target',a.body->'target',
       'dispatchTarget',CASE WHEN a.body->>'state'='WAITING_RETRY' THEN '{}'::jsonb
                            ELSE COALESCE(a.body->'target','{}'::jsonb) END,
       'retryDue',CASE WHEN a.body->>'state'='WAITING_RETRY'
          THEN (a.body->>'dueAt')::timestamptz<=%(now)s::timestamptz ELSE NULL END)
      FROM m02_acquisition_heads a WHERE (a.project_id,a.request_id,a.request_version,a.work_id)=
      (w.project_id,w.request_id,w.request_version,w.work_id)))
   ORDER BY w.work_id COLLATE "C") FROM scoped w),'[]'::jsonb),
 'attachments',COALESCE((SELECT jsonb_agg(jsonb_build_array(kind,identity,work_id,bound_rows)
    ORDER BY kind COLLATE "C",identity COLLATE "C") FROM attachments),'[]'::jsonb),
 'parents',COALESCE((SELECT jsonb_agg(jsonb_build_object('workId',work_id,
    'captureId',capture_id,'sha256',body_sha256,'responseRef',response_ref,
    'status',body->'status','bodyComplete',body->'bodyComplete','gaps',body->'gaps',
    'contentEncoding',body->'contentEncoding',
    'rawBlob',body->'rawBlob','decodedBlob',body->'decodedBlob',
    'grantRef',body->'grantRef','requestedAddress',body->'requestedAddress')
    ORDER BY work_id COLLATE "C") FROM captures),'[]'::jsonb),
 'grants',COALESCE((SELECT jsonb_agg(jsonb_build_array(h.grant_id,h.version,v.body_sha256,
    (v.body->>'validFrom')::timestamptz<=%(now)s::timestamptz,
    %(now)s::timestamptz<(v.body->>'validUntil')::timestamptz) ORDER BY h.grant_id COLLATE "C")
    FROM m02_http_access_heads h JOIN m02_http_access_versions v USING(project_id,grant_id,version)
    WHERE h.project_id=%(project)s),'[]'::jsonb),
 'activeScopes',COALESCE((SELECT jsonb_agg(jsonb_build_array(s.incident_id::text,
     s.package_id::text,s.revision,s.row_ids) ORDER BY s.incident_id,s.package_id,s.revision)
    FROM m02_integrity_scopes s JOIN m02_package_heads h
      ON (s.project_id,s.request_id,s.request_version,s.package_id,s.revision)=
         (h.project_id,h.request_id,h.request_version,h.package_id,h.revision)
    WHERE s.project_id=%(project)s AND s.request_id=%(request)s AND s.request_version=%(version)s),'[]'::jsonb)
)
'''


def _observe(connection, project_id, request, locked, resolved):
    """Deny-only fingerprint from this transaction's already verified basis.

    Selection time is exactly locked[4], including grant/due phases. It is NOT a
    later socket-start timestamp. Project/authority locks remain held through
    final dispatch; reserve's time/clock/resource guards are unchanged.
    """
    from . import contracts as c
    from .integrity import _verified_integrity_incidents
    metadata = connection.execute(_OBSERVE_SQL, {'project': project_id,
        'request': request['requestId'], 'version': request['requestVersion'],
        'now': locked[4]}).fetchone()[0]
    # The authority reader verified these exact heads/bodies under shared locks.
    expected = sorted((ref['grantId'], ref['version'], ref['sha256'])
                      for ref in locked[2]['grantRefs'])
    if [tuple(item[:3]) for item in metadata['grants']] != expected:
        c.fail('CORRUPT_SOURCE_AUTHORITY', 'Verified current grant identity changed.', 503)
    # Retain the existing exact incident/scopes verifier. No package snapshots.
    incidents = {body['incidentId']: body for body in
                 _verified_integrity_incidents(connection, project_id)}
    active = []
    for identity, package, revision, rows in metadata.pop('activeScopes'):
        body = incidents.get(identity)
        if body is None or not any((s['requestId'], s['requestVersion'], s['packageId'],
                s['revision'], s['rowIds']) == (request['requestId'], request['requestVersion'],
                package, revision, rows) for s in body['affectedScopes']):
            c.fail('CORRUPT_INTEGRITY_AUTHORITY', 'Active integrity scope lacks verified incident.', 503)
        active.append([identity, package, revision, rows])
    for item in metadata['work']:
        item['definition'] = _digest(item['definition'])
    metadata['fences'] = active
    metadata['m01'] = sorted((row['rowId'],
        bool(row.get('operations', {}).get('identity', {}).get('admissible')),
        bool(row.get('operations', {}).get('collection', {}).get('admissible')))
        for row in resolved['task']['rows'])
    metadata['basis'] = request['preparedTaskRef']
    metadata['configuration'] = locked[2]['refs']
    return metadata, _digest(metadata)
