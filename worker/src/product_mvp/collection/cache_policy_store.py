"""Indexed immutable restriction evidence, ordered with capture/use admission."""
from psycopg.types.json import Jsonb
from . import contracts as c
from .cache_policy import restriction_body, require_reuse_policy
from .discovery_store import checked, scope


class CachePolicyStore:
    @staticmethod
    def next_cache_observation(connection):
        return connection.execute("SELECT nextval('m02_cache_observation_sequence')").fetchone()[0]

    def record_cache_restriction(self, connection, project_id, intent, response, response_ref, headers, *, private_cache_reuse):
        if response.get('status')==304 and (intent.get('conditionalRevalidation') or intent.get('stalePriorIntent')):
            if c.digest(headers)!=response['responseHeadersRef']['sha256']:
                c.fail('CACHE_RESTRICTION_HEADERS_REQUIRED','304 admission requires exact retained response policy headers.',503)
        sequence=connection.execute('SELECT cache_observation_sequence FROM m02_http_captures WHERE project_id=%s AND capture_id=%s',
            (project_id,response['responseId'])).fetchone()[0]
        body=restriction_body(intent,response,response_ref,headers,sequence,private_cache_reuse=private_cache_reuse)
        if body is None:return
        identity=c.digest(body)
        connection.execute('''INSERT INTO m02_cache_reuse_restrictions
            (project_id,restriction_id,representation_sha256,observation_sequence,capture_id,body,body_sha256)
            VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
            (project_id,identity,body['representationKey']['keySha256'],sequence,response['responseId'],Jsonb(body),identity))

    def cache_restriction(self, connection, project_id, row):
        identity,key,sequence,capture_id,body,sha=row;checked(body,sha,'CORRUPT_CACHE_RESTRICTION')
        capture=connection.execute('''SELECT body,body_sha256,response_ref,dispatch_id,cache_observation_sequence,
            request_id,request_version FROM m02_http_captures WHERE project_id=%s AND capture_id=%s''',
            (project_id,capture_id)).fetchone()
        dispatch=self._dispatch(connection,project_id,str(capture[3])) if capture else None
        result=self._result(connection,project_id,str(capture[3])) if capture else None
        binding=dispatch.get(body.get('bindingKind')) if dispatch else None
        original=connection.execute('''SELECT body,body_sha256,cache_observation_sequence FROM m02_http_captures
            WHERE project_id=%s AND capture_id=%s''',(project_id,body.get('priorCaptureRef',{}).get('captureId'))).fetchone()
        if (not capture or c.digest(capture[0])!=capture[1] or identity!=sha or identity!=c.digest(body)
                or body.get('projectId')!=project_id or body.get('observationSequence')!=sequence or capture[4]!=sequence
                or body.get('representationKey',{}).get('keySha256')!=key or not binding
                or not original or c.digest(original[0])!=original[1] or original[1]!=body.get('priorCaptureRef',{}).get('sha256')
                or original[2]>=sequence or original[0].get('status')!=200 or original[0].get('bodyComplete') is not True
                or original[0].get('grantRef')!=body['representationKey']['accessScopeRef']
                or binding.get('representationKey')!=body['representationKey'] or c.digest(binding)!=body.get('bindingSha256')
                or binding.get('priorCaptureRef')!=body.get('priorCaptureRef')
                or body.get('dispatchRef')!={'dispatchId':str(capture[3]),'sha256':c.digest(dispatch)}
                or body.get('captureRef')!={'captureId':str(capture_id),'sha256':capture[1]}
                or capture[0].get('status')!=304 or body.get('responseRef')!=capture[2]
                or not result or not result.get('admitted') or result.get('captureId')!=str(capture_id)
                or result['result']['response']!=capture[0] or result['result']['responseRef']!=capture[2]
                or capture[0]['grantRef']!=body['representationKey']['accessScopeRef']):
            c.fail('CORRUPT_CACHE_RESTRICTION','Restriction lacks actual immutable admitted source lineage.',503)
        return {'restrictionId':identity,'sha256':sha,'body':body,
            'capture':{'captureId':str(capture_id),'workId':capture[0]['workId'],'body':capture[0],
                'responseRef':capture[2],'accessDomain':dispatch['accessDomain'],'cacheObservationSequence':sequence}}

    def cache_reuse_policy(self, connection, project_id, prior_ref, representation, *, as_of=None, enforce=True):
        prior=connection.execute('''SELECT body_sha256,cache_observation_sequence FROM m02_http_captures
            WHERE project_id=%s AND capture_id=%s''',(project_id,prior_ref['captureId'])).fetchone()
        if not prior or prior[0]!=prior_ref['sha256']:c.fail('PRIOR_CAPTURE_MISMATCH','Cache order requires exact original capture.',503)
        installed=connection.execute('SELECT body,body_sha256 FROM m02_cache_policy_installation WHERE singleton=true').fetchone()
        policy=checked(*installed,'CORRUPT_CACHE_POLICY_INSTALLATION') if installed else None
        if (not policy or policy.get('format')!='M02_CACHE_POLICY_INSTALLATION_V1'
                or type(policy.get('legacyCaptureCutoff')) is not int or policy['legacyCaptureCutoff']<0):
            c.fail('CORRUPT_CACHE_POLICY_INSTALLATION','Durable cache-policy cutover is unavailable.',503)
        cutoff='' if as_of is None else ' AND observation_sequence<=%s'
        parameters=(project_id,representation['keySha256'])+(() if as_of is None else (as_of,))
        row=connection.execute('''SELECT restriction_id,representation_sha256,observation_sequence,capture_id,body,body_sha256
            FROM m02_cache_reuse_restrictions WHERE project_id=%s AND representation_sha256=%s'''+cutoff+
            ' ORDER BY observation_sequence DESC LIMIT 1',parameters).fetchone()
        restriction=self.cache_restriction(connection,project_id,row) if row else None
        proof={'format':'M02_CACHE_REUSE_POLICY_CHECK_V1','projectId':project_id,'priorCaptureRef':prior_ref,
            'representationKeySha256':representation['keySha256'],'priorObservationSequence':prior[1],
            'asOfObservationSequence':as_of,'legacyCaptureCutoff':policy['legacyCaptureCutoff'],
            'restrictionRef':{'restrictionId':restriction['restrictionId'],'sha256':restriction['sha256']} if restriction else None}
        if enforce:require_reuse_policy(proof,prior_ref,representation,accepted_sequence=as_of,restriction=restriction)
        return {'proof':proof,'restriction':restriction}

    def inspect_cache_reuse_policy(self, project_id, prior_ref, representation):
        with self.connect() as connection:
            self._lock(connection,project_id)
            return self.cache_reuse_policy(connection,project_id,prior_ref,representation)

    @staticmethod
    def existing_dispatch_material_use(connection, project_id, request, work_id, dispatch_id):
        row=connection.execute('''SELECT use_id,body,body_sha256 FROM m02_material_uses
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s AND body ? 'dispatchId' AND body->>'dispatchId'=%s LIMIT 1''',
            (*scope(project_id,request),work_id,dispatch_id)).fetchone()
        if row:checked(row[1],row[2],'CORRUPT_MATERIAL_USE')
        return row
