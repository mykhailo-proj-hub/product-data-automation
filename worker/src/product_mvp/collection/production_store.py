"""Production HTTP SQL boundary; socket and filesystem work lives outside it."""
from copy import deepcopy
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb
from . import contracts as c, origin_circuit
from .admission import build_request
from .item_data import KEY as ITEM_REGISTRY, MATERIAL as ITEM_DATA, body_ref, method_for, site_for
from .ledger import ResourceLedger
from .planner import seed_plan
from .production_authority import ProductionAuthority, require_immutable_basis
from .profiles import FRESHNESS_FULL_GET_ONLY, effective_limits, retained_capture_age
from .composition import require_composition
from .sources import require_access, source_role, _current
from .store import PostgresCollectionStore
from .discovery_store import DiscoveryStore, product_seed_plan
from .private_inputs import build_private_inputs
from .acquisition_store import AcquisitionStore
from .acquisition import acquisition_byte_cap
from .revalidation_store import RevalidationStore
from .cache_policy_store import CachePolicyStore
from .revalidation import effective_headers, checked_headers
from .document_store import DocumentStore
from .document_ledger import DocumentResourceLedger
from .preflight_denial import binding as denial_binding
from .exact_url import _SourceUrlReadScope, exact_url
from .retained_capture_store import RetainedCaptureStore
from .http_affinity import (_HttpScan, _HttpSelection, _HttpInvalidated,
                            _digest, _scope, _page, _rank, _observe)

# Nothing inside this request can change these answers: robots.txt is read once, a spent budget stays spent.
FINAL_REFUSALS = frozenset({'ROBOTS_DISALLOWED', 'ROBOTS_ACCESS_DENIED', 'ROBOTS_PARSE_LIMIT', 'ROBOTS_UNAVAILABLE',
                            'REDIRECT_TARGET_NOT_GRANTED', 'HTTP_CHAIN_DEADLINE', 'RESOURCE_LIMIT_EXCEEDED'})
# Files that only an administrator's resume could still bring; a finished project does not wait for them.
SUSPENDED_FILES = ('IMAGE', 'PDF', ITEM_DATA)


def production_gate(resolved, authority, guard, checked_at, request=None, *, active=True, purpose='DISPATCH', **_):
    if purpose not in {'DISPATCH','PUBLICATION','PRODUCER_READ'}:
        c.fail('INVALID_GATE_PURPOSE','Unknown internal collection gate purpose.',503)
    task = (resolved or {}).get('task') or {}
    aggregate = bool(task.get('admissible') and (resolved or {}).get('marksVerified'))
    reasons = []
    if guard['status'] != 'READY': reasons.append('RESTORE_NOT_READY')
    if authority.get('status') != 'ENABLED' or not authority.get('productionDispatch'):
        reasons.append(authority.get('diagnosticCode', 'EXECUTOR_DISABLED'))
    if request:
        try:
            require_immutable_basis(resolved, request, guard, active=active)
        except c.CollectionError as error:
            reasons.append(error.code)
        for kind, name in (('COLLECTION','collectionPolicyRef'),('RESOURCE','resourcePolicyRef'),
                           ('FRESHNESS','freshnessPolicyRef'),('EXECUTOR','executorProfileRef')):
            if request.get(name) != authority.get('refs',{}).get(kind): reasons.append('CONFIGURATION_CHANGED')
        if request.get('executionMode') not in {'HTTP_HTML_V1','HTTP_DOCUMENT_V2'}: reasons.append('EXECUTOR_PROFILE_NOT_BOUND')
        if request.get('executionMode') != authority.get('bodies',{}).get('EXECUTOR',{}).get('executor'):
            reasons.append('EXECUTOR_PROFILE_NOT_BOUND')
        finalization=request['effectiveLimits']['finalizationSeconds'] if purpose=='PUBLICATION' else 0
        if purpose!='PRODUCER_READ' and datetime.fromisoformat(checked_at) >= datetime.fromisoformat(request['createdAt']) + timedelta(
                seconds=request['effectiveLimits']['requestWallSeconds']+finalization):
            reasons.append('FINALIZATION_DEADLINE_EXCEEDED' if purpose=='PUBLICATION' else 'REQUEST_DEADLINE_EXCEEDED')
    elif (not aggregate or task.get('basisCurrent') is not True or task.get('membershipCurrent') is not True
          or task.get('taskId') != (resolved or {}).get('head',{}).get('activeTaskId')):
        reasons.append('M01_NOT_CURRENT')
    return {'aggregateCurrent': aggregate, 'operationScopes': task.get('rows',[]),
        'restoreState': guard['status'], 'currentRestoreGeneration': guard['restoreGeneration'],
        'configRevision': authority['configurationRevision'], 'grantRevision': authority['grantRevision'],
        'allowed': not reasons, 'admissionAllowed': not reasons and aggregate,
        'reasonCodes': list(dict.fromkeys(reasons)), 'checkedAt': checked_at,
        'productionDispatch': not reasons, 'productionPublication': False}


class ProductionCollectionStore(DocumentStore, CachePolicyStore, RevalidationStore, RetainedCaptureStore,
                                DiscoveryStore, AcquisitionStore, PostgresCollectionStore):
    def __init__(self, database_url, *, connection_factory=None, producer_reader=None, runtime_context_settings=None):
        super().__init__(database_url, connection_factory=connection_factory,
                         producer_reader=producer_reader, authority=ProductionAuthority())
        self.ledger = ResourceLedger()
        self.document_ledger=DocumentResourceLedger()
        self.runtime_context_settings = runtime_context_settings

    def _before_new_admission(self, connection, project_id, resolved):
        from product_mvp.inputs.context_resolver import ContextResolutionError
        from .runtime_base import runtime_base_mismatch
        try:
            mismatch = runtime_base_mismatch(self.runtime_context_settings, project_id, resolved, require_columns=True)
        except ContextResolutionError as error:
            c.fail(error.code, 'Approved installation runtime context is unavailable.', 503)
        if mismatch:
            c.fail(mismatch['reasonCode'], 'Prepared manufacturer differs from installation runtime base.',
                409, runtimeBaseMismatch=mismatch)

    def _gate(self, *args, **kwargs):
        return production_gate(*args, **kwargs)

    def _build_request(self, project_id, resolved, authority, now, *, connection=None, **kwargs):
        request, _ = build_request(project_id, resolved, authority, now, **kwargs)
        source = resolved['task']['manifest']
        request.update(executionMode=authority['bodies']['EXECUTOR']['executor'], fixtureProfile=None,
            manufacturer=source['appliedContext']['payload']['manufacturer'],
            region=source['appliedContext']['payload']['draft']['fields']['targetMarket']['value'],
            effectiveLimits=effective_limits(authority['bodies']['RESOURCE'], len(request['rows'])),
            availableMethods=deepcopy(authority['bodies']['EXECUTOR']['capabilities']))
        if retained_capture_age(authority['bodies']['FRESHNESS']) is not None:
            request['requiresExactResourceGrants'] = True
        from .search.profile_installation import is_profile, read_profile
        profile_ref = authority['refs']['COLLECTION']
        search_args = {}
        if is_profile(profile_ref):
            if connection is None:
                c.fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Persisted installation profile is required for admission.', 409)
            search_args = {'search_profile_ref': profile_ref,
                'search_passports': read_profile(connection, project_id, profile_ref,
                    source['sourcePolicy'].get('officialDomains', []),
                    parts=tuple(row['partText'] for row in request['rows']))}
        if is_profile(profile_ref):
            from .catalog_profile import read_profile as read_catalog_profile
            search_args['catalog_feeds'] = read_catalog_profile(connection, project_id, profile_ref,
                source['sourcePolicy'].get('officialDomains', []))
        private = build_private_inputs(request, source['sourcePolicy'], **search_args)
        seed_urls = private['seedUrls']
        private_ref={'kind':'M02_PRIVATE_INPUTS','projectId':project_id,'requestId':request['requestId'],
                     'requestVersion':request['requestVersion'],'sha256':c.digest(private)}
        def reference(path,value): return {'privateInputRef':private_ref,'path':path,'sha256':c.digest(value)}
        request['privateInputRef']=private_ref
        request['sourcePolicy']=reference(['sourcePolicy'],private['sourcePolicy'])
        request['inputBindings']={key:reference(['inputBindings',key],value) for key,value in private['inputBindings'].items()}
        for row in request['rows']:
            for key in ('cellRefs','protectedValues'):
                row[key]=reference(['rows',row['rowId'],key],private['rows'][row['rowId']][key])
        request['fingerprint'] = c.digest({k:v for k,v in request.items() if k!='fingerprint'})
        if connection is not None:
            connection.execute('''INSERT INTO m02_http_private_inputs(project_id,request_id,request_version,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s)''',(project_id,request['requestId'],request['requestVersion'],Jsonb(private),c.digest(private)))
        plan, final_urls = product_seed_plan(request, private['sourcePolicy'], catalog_feeds=private['catalogFeeds'],
            **({'search_passports': private.get('searchPassports', {})} if search_args else {}))
        if final_urls != seed_urls:
            c.fail('CORRUPT_SOURCE_REFERENCE', 'Seed address projection changed during admission.', 503)
        if any(work.get('locator', {}).get('kind') == 'PASSPORT_ROUTE' for work in plan['work']):
            from .search.context import approved_domains, narrow_seed
            domains = approved_domains(connection, self.runtime_context_settings, project_id, request)
            plan = narrow_seed(request, plan, domains)
        return request, plan

    def _initial_work_state(self, request, work):
        from .search.seeding import terminal_unavailable
        if terminal_unavailable(work):
            return 'FAILED', work['reason']
        return ('QUEUED','SOURCE_ACCESS_CHECK_REQUIRED') if work['stage'] in {'HTML','ROBOTS','SITEMAP','CATALOG','PDF','IMAGE'} else ('WAITING_DEPENDENCY',work['reason'])

    def _insert_request(self, connection, project_id, request, plan):
        super()._insert_request(connection, project_id, request, plan)
        with connection.cursor() as cursor:
            cursor.executemany('''INSERT INTO m02_http_work_bindings
                (project_id,request_id,request_version,work_id,row_id) VALUES(%s,%s,%s,%s,%s)''',
                [(project_id,request['requestId'],request['requestVersion'],work['workId'],row_id)
                 for work in plan['work'] for row_id in work['rowIds']])
        from .search.installation import snapshot as search_snapshot
        from .search.resolver import resolve
        passports = {}
        if any(work.get('locator', {}).get('kind') == 'PASSPORT_ROUTE' for work in plan['work']):
            domains = self.product_source_policy(connection, project_id, request).get('officialDomains', [])
            from .search.profile_installation import frozen_snapshot, is_profile
            passports = frozen_snapshot(connection, project_id, request, domains)[0] if is_profile(
                request.get('collectionPolicyRef')) else search_snapshot(domains)
        for entry in passports.values():
            for row in request['rows']:
                for candidate in resolve(entry['passport'], row['partText'])['candidates']:
                    url = candidate['url']
                    if not any(w.get('locator', {}).get('kind') == 'PASSPORT_ROUTE'
                            and w.get('addressRef', {}).get('exactSha256') == c.digest(url) for w in plan['work']):
                        continue
                    address = {'format': 'M02_PRIVATE_DISCOVERED_ADDRESS_V1', 'exactSha256': c.digest(url), 'exactUrl': url}
                    connection.execute('''INSERT INTO m02_discovery_addresses
                        (project_id,request_id,request_version,exact_sha256,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s)
                        ON CONFLICT DO NOTHING''', (project_id,request['requestId'],request['requestVersion'],c.digest(url),Jsonb(address),c.digest(address)))
        for work in plan['work']:
            if work['stage'] in {'HTML','PDF','IMAGE','SITEMAP','CATALOG'}:
                for row_id in work['rowIds']:
                    self._charge(connection,project_id,request,row_id,work['logicalChargeKey'],work['materialClass'])

    def read_project(self, project_id):
        result = super().read_project(project_id)
        # Dispatch availability is not an assertion that a URL has a grant.
        result['capabilities'].update(productionExecution=result['currentGate']['allowed'],
            canExecute=result['currentGate']['allowed'], fixtureExecution=False)
        result['currentStatus']['productionDispatch'] = result['currentGate']['productionDispatch']
        if result['activeRequest']:
            from .integrity import require_no_integrity_fence
            with self.connect() as connection:
                self._lock(connection,project_id)
                try:
                    ref=result['activeRequest']
                    require_no_integrity_fence(connection,project_id,ref['requestId'],ref['requestVersion'])
                except c.CollectionError as error:
                    if error.code!='M02_INTEGRITY_RECONCILIATION_REQUIRED':raise
                    result['capabilities']['partialBlockReasons']=[error.code]
        return result

    def _basis(self, connection, project_id, request, locked, work=None, *, purpose='DISPATCH',
               _observation=None, _resolved=None):
        guard, producer, authority, head, now = locked
        if _resolved is None:
            resolved, defects = self._resolve(connection,project_id,request['preparedTaskRef']['taskId'],guard,producer)
        else:
            resolved = _resolved
        if _observation is not None:
            _observation['resolved'] = resolved
        require_immutable_basis(resolved,request,guard,
            active=(head['requestId'],head['requestVersion'])==(request['requestId'],request['requestVersion']))
        gate = self._gate(resolved,authority,guard,now,request,purpose=purpose)
        if gate['reasonCodes']: c.fail(gate['reasonCodes'][0],'Current authority fences HTTP work.',409)
        if work:
            locator = work.get('locator', {})
            if locator.get('kind') == 'PASSPORT_ROUTE':
                from .search.installation import snapshot as search_snapshot
                domains = resolved['task']['manifest']['sourcePolicy'].get('officialDomains', [])
                from .search.profile_installation import frozen_snapshot, is_profile
                passports = frozen_snapshot(connection, project_id, request, domains)[0] if is_profile(
                    request.get('collectionPolicyRef')) else search_snapshot(domains)
                installed = next((entry for entry in passports.values()
                    if entry['passportSha256'] == locator.get('passportSha256')
                    and entry['installedRef'] == locator.get('installedRef')), None)
                if installed is None:
                    c.fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Installed passport differs from admitted work.', 409)
                if locator.get('route') == 'sitemap_catalog_index' and work['stage'] == 'HTML':
                    from .search.resolver import resolve as resolve_passport
                    parts = {row['rowId']: row['partText'] for row in request['rows']}
                    for rid in work['rowIds']:
                        candidate = resolve_passport(installed['passport'], parts[rid])
                        if (candidate['route'] != 'sitemap_catalog_index' or len(candidate['candidates']) != 1
                                or c.digest(candidate['candidates'][0]['url']) != work['addressRef']['exactSha256']):
                            c.fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Catalog index no longer binds the exact target.', 409)
                from .search.context import approved_domains
                if urlsplit(work['origin']).hostname not in approved_domains(connection, self.runtime_context_settings, project_id, request):
                    c.fail('TARGET_DOMAIN_NOT_APPROVED', 'Passport target is outside the exact approved official domains.', 409)
            if work.get('stage') in {'HTML','ROBOTS','SITEMAP','CATALOG','PDF','IMAGE','ITEM_JSON'} and work['materialClass'] not in authority['bodies']['COLLECTION']['materialTypes']:
                c.fail('MATERIAL_CAPABILITY_UNAVAILABLE','Installed versioned collection profile lacks this material capability.',409)
            scopes = {row['rowId']:row for row in resolved['task']['rows']}
            if any(not scopes.get(rid,{}).get('operations',{}).get(op,{}).get('admissible')
                   for rid in work['rowIds'] for op in ('identity','collection')):
                c.fail('M01_OPERATION_SCOPE_CHANGED','Affected rows need current producer evidence.',409)
        if work:
            from .integrity import require_no_integrity_fence
            require_no_integrity_fence(connection,project_id,request['requestId'],request['requestVersion'],row_ids=work['rowIds'])
        return authority

    @staticmethod
    def _exact_url(connection, project_id, request, work, *, source_url_scope=None):
        from .discovery import split_address
        return exact_url(connection, project_id, request, work, source_url_scope=source_url_scope, split=split_address)

    @staticmethod
    def _work(connection, project_id, request, work_id, *, verified_plan_index=None):
        params = (project_id,request['requestId'],request['requestVersion'])
        row = connection.execute('''SELECT body,state,revision,assignment_generation,attempt_count,plan_revision,
            lease_expires_at>clock_timestamp(),attempt_id,worker_identity
            FROM m02_work_items WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s FOR UPDATE''',
            (*params,work_id)).fetchone()
        if not row: c.fail('WORK_NOT_FOUND','HTTP work is missing.',404)
        if verified_plan_index is None:
            plan = connection.execute('''SELECT body,body_sha256 FROM m02_plan_versions
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND plan_revision=%s''',(*params,row[5])).fetchone()
            valid = bool(plan and c.digest(plan[0]) == plan[1] and any(w == row[0] for w in plan[0]['work']))
        else:
            # This index belongs to one fully validated package snapshot, never
            # an authority cache or a value reused across publication stages.
            body = verified_plan_index['plans'].get(row[5])
            plan = (body, None)
            valid = bool(body and any(w == row[0] for w in
                verified_plan_index['definitions'].get(row[5], {}).get(work_id, [])))
        if not valid:
            c.fail('CORRUPT_PLAN','HTTP work is not retained by its immutable plan.',503)
        bindings = [r[0] for r in connection.execute('''SELECT row_id FROM m02_http_work_bindings
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s ORDER BY row_id''',(*params,work_id))]
        latest=(DiscoveryStore.latest_plan(connection,project_id,request) if verified_plan_index is None
                else verified_plan_index['latest'])
        expected=set(row[0]['rowIds'])
        for attachment in latest.get('bindingsByProposalId',{}).values():
            if attachment.get('workRef',{}).get('workId')==work_id:expected.update(attachment['rowIds'])
        expected.update(latest.get('dependencyBindingsByWorkId',{}).get(work_id,{}).get('rowIds',[]))
        expected.update(latest.get('documentBindingsByWorkId',{}).get(work_id,{}).get('rowIds',[]))
        if bindings != sorted(expected): c.fail('CORRUPT_WORK_BINDING','HTTP consumer rows disagree with immutable attachment history.',503)
        # Keep the originating definition immutable; row attachments are an
        # additive projection and do not invalidate a running assignment.
        effective={**row[0],'rowIds':bindings,'workDefinitionSha256':c.digest(row[0])}
        row=(effective,*row[1:])
        return row, plan[0]

    def captured_work(self, connection, project_id, request, work, capture, *, source_url_scope=None):
        """Recover the exact admitted hop target, independently of newer hops."""
        dispatch_id=connection.execute('''SELECT dispatch_id FROM m02_http_captures
            WHERE project_id=%s AND capture_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
            (project_id,capture['responseId'],request['requestId'],request['requestVersion'],work['workId'])).fetchone()
        intent=self._dispatch(connection,project_id,str(dispatch_id[0])) if dispatch_id else None
        if (not intent or intent['requestFingerprint']!=request['fingerprint']
                or intent['workId']!=work['workId'] or intent['access']!=capture['grantRef']):
            c.fail('CORRUPT_CAPTURE','Capture lacks its exact immutable dispatch target.',503)
        target={**work,**intent.get('acquisitionTarget',{})}
        import hashlib
        if capture['requestedAddress']['exactSha256']!=hashlib.sha256(
                self._exact_url(connection,project_id,request,target,
                    **({'source_url_scope': source_url_scope} if source_url_scope is not None else {})).encode()).hexdigest():
            c.fail('CORRUPT_CAPTURE','Capture address differs from its immutable dispatch target.',503)
        return target

    @staticmethod
    def _capture(connection, project_id, request, work_id):
        row = connection.execute('''SELECT body,body_sha256,response_ref FROM m02_http_captures
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
            ORDER BY created_at DESC,capture_id DESC LIMIT 1''',
            (project_id,request['requestId'],request['requestVersion'],work_id)).fetchone()
        if not row: return None
        if c.digest(row[0]) != row[1]: c.fail('CORRUPT_CAPTURE','Stored capture envelope failed integrity.',503)
        return {'body':row[0],'sha256':row[1],'responseRef':row[2]}

    def _access(self, connection, project_id, request, work, now, *, source_url_scope=None):
        # The access context originates in trusted grant versions, never the URL.
        kwargs = {'manufacturer':request['manufacturer'], 'origin':work['origin'],
            'path':urlsplit(self._exact_url(connection,project_id,request,work,
                **({'source_url_scope': source_url_scope} if source_url_scope is not None else {}))).path or '/', 'resource_id':work['resourceId'],
            'purpose':work['purpose'], 'material_type':work['materialClass'], 'method':method_for(work['materialClass']), 'now':now}
        if request.get('requiresExactResourceGrants'):
            kwargs['exact_resource'] = True
        contexts = sorted({body['accessContextVersion'] for body,_ in _current(connection,project_id,'access')})
        for context in contexts:
            try:
                read = require_access(connection,project_id,**kwargs,access_context_version=context,action='READ')
                archive = require_access(connection,project_id,**kwargs,access_context_version=context,action='ARCHIVE')
                if read['originGroup'] != archive['originGroup']:
                    c.fail('INCONSISTENT_ACCESS_SCOPE','Read and retention origin groups disagree.',403)
                return {'read':read,'archive':archive,'accessContextVersion':context}
            except c.CollectionError as error:
                if error.code != 'SOURCE_ACCESS_DENIED': raise
        c.fail('SOURCE_ACCESS_DENIED','Current read and archive grants are required.',403)

    def inspect_next_http(self, project_id, *, exclude_work_ids=(), after_work_id=None, scan_limit=32, with_cursor=False,
                          _row_affinity=False):
        """Return a candidate for off-transaction blob/robots verification."""
        if not c.strict_integer(scan_limit,1,128):c.fail('INVALID_SCAN_LIMIT','Bounded candidate page required.')
        if _row_affinity:
            return self._inspect_affinity_http(project_id, exclude_work_ids=exclude_work_ids,
                token=after_work_id, scan_limit=scan_limit, with_cursor=with_cursor)
        def page(candidate,cursor,exhausted):
            return {'candidate':candidate,'cursor':cursor,'exhausted':exhausted} if with_cursor else candidate
        with self.connect() as connection:
            locked = self._lock(connection,project_id)
            if not locked[3]['requestId']: return page(None,None,True)
            request = self._request(connection,project_id,locked[3]['requestId'],locked[3]['requestVersion'])
            authority = self._basis(connection,project_id,request,locked)
            candidates = connection.execute('''SELECT work_id FROM m02_work_items
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND state IN ('QUEUED','WAITING_DEPENDENCY','WAITING_RETRY')
                AND not_before<=clock_timestamp()
                AND body->>'stage' IN ('ROBOTS','HTML','SITEMAP','CATALOG','PDF','IMAGE','ITEM_JSON') AND (%s::text IS NULL OR work_id>%s) ORDER BY work_id LIMIT %s''',
                (project_id,request['requestId'],request['requestVersion'],after_work_id,after_work_id,scan_limit)).fetchall()
            for (work_id,) in candidates:
                if work_id in exclude_work_ids: continue
                row, plan = self._work(connection,project_id,request,work_id)
                work = row[0]
                acquisition_head=self.acquisition_head(connection,project_id,request,work_id)
                target=self.target_work(work,acquisition_head)
                try:
                    self._basis(connection,project_id,request,locked,work)
                except c.CollectionError as error:
                    if error.status >= 500 and error.code!='M02_INTEGRITY_RECONCILIATION_REQUIRED': raise
                    self._wait(connection,project_id,request,work,error.code)
                    continue
                try:
                    access = self._access(connection,project_id,request,target,locked[4])
                except c.CollectionError as error:
                    if error.status >= 500: raise
                    self._wait(connection,project_id,request,work,error.code,access_denial=error)
                    continue
                parents = [self._capture(connection,project_id,request,parent) for parent in target['parents']]
                if self._robots_pending(connection, project_id, request, work, target['parents'], parents): continue
                return page({'request':request,'work':work,'authority':authority,'access':access,'parents':parents,
                        'targetWork':target,'forceFullGet':bool(acquisition_head and acquisition_head.get('forceFullGet')),'exactUrl':self._exact_url(connection,project_id,request,target)},work_id,False)
            return page(None,candidates[-1][0] if candidates else None,len(candidates)<scan_limit)

    @staticmethod
    def _origin_scan_hint(connection, target):
        return origin_circuit.scan_hint(connection, target['origin'])

    def _inspect_affinity_http(self, project_id, *, exclude_work_ids, token, scan_limit, with_cursor):
        def page(candidate, cursor, exhausted):
            return {'candidate': candidate, 'cursor': cursor, 'exhausted': exhausted} if with_cursor else candidate
        with self.connect() as connection:
            locked = self._lock(connection, project_id)
            if not locked[3]['requestId']:
                return page(None, None, True)
            request = self._request(connection, project_id, locked[3]['requestId'], locked[3]['requestVersion'])
            observation = {}
            authority = self._basis(connection, project_id, request, locked, _observation=observation)
            metadata, eligibility = _observe(connection, project_id, request, locked, observation['resolved'])
            scope = _scope(project_id, request, exclude_work_ids)
            candidates, exhausted, after = _page(metadata, scope, eligibility, token, scan_limit)
            for key, work_id in candidates:
                row, plan = self._work(connection, project_id, request, work_id)
                work = row[0]
                acquisition_head = self.acquisition_head(connection, project_id, request, work_id)
                target = self.target_work(work, {'target': self.dispatch_target(acquisition_head)})
                try:
                    self._basis(connection, project_id, request, locked, work,
                                _resolved=observation['resolved'])
                except c.CollectionError as error:
                    if error.status >= 500 and error.code != 'M02_INTEGRITY_RECONCILIATION_REQUIRED':
                        raise
                    self._wait(connection, project_id, request, work, error.code)
                    after = key
                    continue
                try:
                    access = self._access(connection, project_id, request, target, locked[4])
                except c.CollectionError as error:
                    if error.status >= 500: raise
                    self._wait(connection, project_id, request, work, error.code, access_denial=error)
                    after = key
                    continue
                parents = [self._capture(connection, project_id, request, parent) for parent in target['parents']]
                if self._robots_pending(connection, project_id, request, work, target['parents'], parents):
                    after = key
                    continue
                # A candidate is NOT rejected yet. Its cursor certifies only
                # the checked prefix, including denials earlier on this page.
                prefix = _HttpScan(scope, eligibility, after)
                candidate = {'request': request, 'work': work, 'authority': authority,
                    'access': access, 'parents': parents, 'targetWork': target,
                    'forceFullGet': bool(acquisition_head and acquisition_head.get('forceFullGet')),
                    'exactUrl': self._exact_url(connection, project_id, request, target),
                    '_httpSelection': _HttpSelection(prefix, key, _digest(target))}
                origin_hint = getattr(self, '_origin_scan_hint', None)
                if origin_hint is not None:
                    hint = origin_hint(connection, target)
                    if hint is not None:
                        candidate['originBlockHint'] = hint
                return page(candidate, prefix, False)
            return page(None, _HttpScan(scope, eligibility, after), exhausted)

    @staticmethod
    def _preflight_history(connection, project_id, request, work_id):
        params = (project_id, request['requestId'], request['requestVersion'], work_id)
        return connection.execute('''SELECT EXISTS(
            SELECT 1 FROM m02_http_dispatches WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
            UNION ALL SELECT 1 FROM m02_execution_dispatches WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
            UNION ALL SELECT 1 FROM m02_http_captures WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
            UNION ALL SELECT 1 FROM m02_acquisition_events WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
            UNION ALL SELECT 1 FROM m02_work_events WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
                AND (body ?| ARRAY['attemptId','reservationId','dispatchId'] OR kind='HTTP_DISPATCHED')
            UNION ALL SELECT 1 FROM m02_http_resource_reservations r WHERE project_id=%s AND request_id=%s AND request_version=%s
                AND (body->>'workId'=%s OR attempt_id IN (SELECT attempt_id FROM m02_work_items
                    WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s)))''',
            params * 7).fetchone()[0]

    def _deny_preflight(self, connection, project_id, request, work, error):
        if type(error) is not c.CollectionError or error.code != 'SOURCE_ACCESS_DENIED' or error.status != 403:
            return False
        row, _ = self._work(connection, project_id, request, work['workId'])
        if (row[1] not in {'QUEUED','WAITING_DEPENDENCY','WAITING_RETRY'}
                or row[3] != 0 or row[4] != 0 or row[7] is not None or row[8] is not None
                or self._preflight_history(connection, project_id, request, work['workId'])):
            return False
        refs = [{'grantId': body['grantId'], 'version': body['version'], 'sha256': sha}
            for body, sha in _current(connection, project_id, 'access')]
        body = denial_binding(request, row[0]) | {
            'currentGrantRefs': sorted(refs, key=lambda r: (r['grantId'], r['version'], r['sha256'])),
            'checkedAt': connection.execute('SELECT clock_timestamp()').fetchone()[0].isoformat()}
        connection.execute('''UPDATE m02_work_items SET state='FAILED',reason='SOURCE_ACCESS_DENIED',revision=revision+1
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
            (project_id, request['requestId'], request['requestVersion'], work['workId']))
        self._event(connection, project_id, request, 'SOURCE_ACCESS_DENIED', body, work_id=work['workId'])
        self.fail_product_work(connection, project_id, request, row[0], 'SOURCE_ACCESS_DENIED')
        return True

    def _robots_pending(self, connection, project_id, request, work, parents, captures):
        """True while robots.txt may still answer; an ended robots work without an answer refuses its material."""
        states = {row[0] for row in connection.execute('''SELECT state FROM m02_work_items WHERE project_id=%s
            AND request_id=%s AND request_version=%s AND work_id=ANY(%s)''',
            (project_id, request['requestId'], request['requestVersion'], list(parents)))}
        if states & {'QUEUED', 'RUNNING', 'WAITING_RETRY', 'WAITING_DEPENDENCY', 'RECONCILIATION_REQUIRED'}:
            return True
        if any(capture is None for capture in captures):
            self._wait(connection, project_id, request, work, 'ROBOTS_UNAVAILABLE')
            return True
        return False

    @staticmethod
    def _only_files_left(connection, project_id, request):
        return connection.execute('''SELECT NOT EXISTS(SELECT 1 FROM m02_work_items WHERE project_id=%s
            AND request_id=%s AND request_version=%s AND NOT (body->>'materialClass'=ANY(%s))
            AND state NOT IN ('SUCCEEDED','FAILED','STOPPED_LIMIT','STOPPED_OPERATOR')
            AND NOT (state='WAITING_DEPENDENCY' AND reason='MATERIAL_READER_PENDING' AND body->>'stage'='UNAVAILABLE'))''',
            (project_id, request['requestId'], request['requestVersion'], list(SUSPENDED_FILES))).fetchone()[0]

    def _wait(self, connection, project_id, request, work, code, *, access_denial=None, origin_block=None):
        """True when the work ended here; otherwise it waits."""
        if code == 'SOURCE_ACCESS_DENIED' and access_denial is not None:
            head = self.acquisition_head(connection, project_id, request, work['workId'])
            if head and head['state'] == 'PROPOSE_HOP':
                code, access_denial = 'REDIRECT_TARGET_NOT_GRANTED', None  # The 30-second chain cannot wait for a grant.
        # A final refusal leaves its own field empty; the rest of the project must not wait for it.
        refused = code in FINAL_REFUSALS or (code == 'ORIGIN_SUSPENDED' and work.get('materialClass') in SUSPENDED_FILES
            and self._only_files_left(connection, project_id, request))
        if refused or code == 'TARGET_DOMAIN_NOT_APPROVED' and work.get('locator', {}).get('kind') == 'PASSPORT_ROUTE':
            row, _ = self._work(connection, project_id, request, work['workId'])
            if (row[1] in {'QUEUED','WAITING_DEPENDENCY','WAITING_RETRY'} and (refused or row[3] == 0 and row[4] == 0
                    and not self._preflight_history(connection, project_id, request, work['workId']))):
                connection.execute('''UPDATE m02_work_items SET state='FAILED',reason=%s,revision=revision+1
                    WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
                    (code,project_id,request['requestId'],request['requestVersion'],work['workId']))
                self._event(connection,project_id,request,'HTTP_REFUSED' if refused else 'SEARCH_TARGET_NOT_APPROVED',
                    {'reason':code} | ({'originCircuit':origin_block} if origin_block is not None else {}),work_id=work['workId'])
                self.fail_product_work(connection,project_id,request,work,code)
                return True
        if access_denial is not None and self._deny_preflight(connection, project_id, request, work, access_denial):
            return True
        changed = connection.execute('''UPDATE m02_work_items SET state='WAITING_DEPENDENCY',reason=%s,revision=revision+1
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
            AND (state,reason) IS DISTINCT FROM ('WAITING_DEPENDENCY',%s)''',
            (code,project_id,request['requestId'],request['requestVersion'],work['workId'],code))
        if changed.rowcount:
            evidence = {'code': code}
            if origin_block is not None:
                evidence['originCircuit'] = origin_block
            self._event(connection,project_id,request,'HTTP_WAITING',evidence,work_id=work['workId'])
            if origin_block is None:
                self.fail_product_work(connection,project_id,request,work,code)

    def dispatch_http(self, project_id, candidate, *, worker_identity, dispatch_id, clock, robots_proofs,
                      composition_receipt, register_http=None):
        dispatch_id = str(UUID(dispatch_id))
        if not isinstance(worker_identity,str) or not 1<=len(worker_identity)<=128:
            c.fail('INVALID_WORKER','Bounded worker identity required.')
        late_clock = callable(clock)
        catalog = candidate['work'].get('locator', {}).get('kind') == 'CATALOG_INDEX_BUILD'
        late_supervised = late_clock and register_http is not None and not catalog
        if late_clock and not late_supervised:
            source = getattr(self, '_catalog_dispatch_clock_source', None)
            if source is None:
                c.fail('CATALOG_INDEX_BUILD_RUNNER_REQUIRED', 'Only the exact catalog runner supplies a clock source.', 409)
            if source(project_id, candidate['request'], candidate['work'], worker_identity=worker_identity, clock=clock) is not clock:
                c.fail('CATALOG_INDEX_BUILD_CLOCK_SOURCE', 'Catalog clock source differs from its runner.', 409)
        with self.connect() as connection:
            locked = self._lock(connection,project_id)
            prior = self._dispatch(connection,project_id,dispatch_id)
            if prior:
                if prior['workerIdentity'] != worker_identity:
                    c.fail('DISPATCH_KEY_CONFLICT','Dispatch ID belongs to another worker.',409)
                return {'replayed':True,'intent':prior,'result':self._result(connection,project_id,dispatch_id)}
            request = self._request(connection,project_id,candidate['request']['requestId'],candidate['request']['requestVersion'])
            row, plan = self._work(connection,project_id,request,candidate['work']['workId'])
            work = row[0]
            catalog_guard = getattr(self, '_check_catalog_build_dispatch', None)
            if catalog_guard is not None:
                catalog_guard(connection, project_id, request, work, plan, worker_identity=worker_identity)
            elif ('catalogIndexBuild' in plan or 'catalogOperationSha256' in plan
                  or work.get('locator', {}).get('kind') == 'CATALOG_INDEX_BUILD'):
                c.fail('CATALOG_INDEX_BUILD_RUNNER_REQUIRED', 'Exact catalog build runner authority is required.', 409)
            observation = {}
            authority = self._basis(connection,project_id,request,locked,work, _observation=observation)
            require_composition(authority['bodies']['EXECUTOR'],composition_receipt)
            freshness = authority['bodies']['FRESHNESS']
            if ((freshness == FRESHNESS_FULL_GET_ONLY or retained_capture_age(freshness) is not None)
                    and any(candidate.get(key) is not None for key in ('conditionalRevalidation','stalePriorIntent'))):
                c.fail('FULL_GET_ONLY_REQUIRED','Installed MVP freshness policy forbids conditional or stale bindings.',409)
            if row[1] not in {'QUEUED','WAITING_DEPENDENCY','WAITING_RETRY'}:
                c.fail('WORK_ALREADY_ASSIGNED','HTTP work has already been assigned or completed.',409)
            ticks = None
            if late_clock:
                if not late_supervised:
                    source(project_id, request, work, worker_identity=worker_identity, clock=clock)
                head = self.acquisition_head(connection, project_id, request, work['workId'])
                target = self.target_work(work, {'target': self.dispatch_target(head)})
            else:
                ticks = self.ledger.sample_reconciled_http_clock(connection, clock)
                logical,chain_remaining=self.prepare_logical_attempt(connection,project_id,request,work,
                    now=ticks['wall'].isoformat() if ticks else locked[4],clock=clock,
                    retry_not_before_wall=locked[4] if ticks else None)
                target=self.target_work(work,logical)
            selection = candidate.get('_httpSelection')
            if selection is not None:
                # No new authority: this branch can only restart selection.
                # All original access/parent/reserve guards follow unchanged.
                if type(selection) is not _HttpSelection:
                    return _HttpInvalidated()
                metadata, eligibility = _observe(connection, project_id, request, locked, observation['resolved'])
                first, _, _ = _page(metadata, selection.prefix.scope, eligibility, selection.prefix, 1)
                item = next((item for item in metadata['work'] if item['id'] == work['workId']), None)
                if (selection.prefix.scope != _scope(project_id, request, selection.prefix.scope[-1])
                        or selection.prefix.eligibility != eligibility or item is None
                        or not item['runnable'] or not item['due']
                        or selection.key != _rank(work['workId'], item['bindings'])
                        or (selection.prefix.after is not None and selection.key <= selection.prefix.after)
                        or not first or first[0][0] != selection.key
                        or selection.target != _digest(target)):
                    return _HttpInvalidated()
            try:
                access = self._access(connection,project_id,request,target,locked[4])
            except ValueError as error:
                if self._deny_preflight(connection, project_id, request, work, error):
                    return _HttpInvalidated()
                raise
            if access != candidate['access']: c.fail('SOURCE_AUTHORITY_CHANGED','Access changed before dispatch.',409)
            if 'projectCatalog' in plan:
                from .search.catalog_seed import require_exact_access
                require_exact_access(_current(connection, project_id, 'access'), request['manufacturer'], work,
                    target, self._exact_url(connection, project_id, request, target), access, locked[4])
            if late_clock and not late_supervised:
                # The exact catalog guard, basis and access have completed under
                # the same locks. Reuse this one sample for preparation/reserve.
                clock = clock()
                ticks = self.ledger.sample_reconciled_http_clock(connection, clock)
                logical,chain_remaining=self.prepare_logical_attempt(connection,project_id,request,work,
                    now=ticks['wall'].isoformat() if ticks else locked[4],clock=clock,
                    retry_not_before_wall=locked[4] if ticks else None)
                if self.target_work(work, logical) != target:
                    c.fail('CATALOG_INDEX_BUILD_HOP', 'Prepared target differs from its checked catalog preview.', 409)
            parents = [self._capture(connection,project_id,request,parent) for parent in target['parents']]
            if ([p['sha256'] if p else None for p in parents] != [p['captureSha256'] for p in robots_proofs]
                    or any(p.get('allowed') is not True or p.get('urlSha256') != target['addressRef']['exactSha256'] for p in robots_proofs)):
                c.fail('ROBOTS_NOT_PERMITTED','Verified current robots result is required.',409)
            from .integrity import require_no_blob_integrity_fence
            from .packages import blob_references
            require_no_blob_integrity_fence(connection,project_id,blob_references(parents))
            for parent in target['parents']:
                parent_row,_ = self._work(connection,project_id,request,parent)
                parent_target=self.target_work(parent_row[0],self.acquisition_head(connection,project_id,request,parent))
                parent_access = self._access(connection,project_id,request,parent_target,locked[4])
                parent_capture = self._capture(connection,project_id,request,parent)
                if parent_capture['body']['grantRef'] != parent_access:
                    c.fail('ROBOTS_AUTHORITY_CHANGED','Robots capture belongs to an older access context.',409)
            attempt, reservation = str(uuid4()), str(uuid4())
            if connection.execute('SELECT EXISTS(SELECT 1 FROM m02_http_origin_blocks WHERE origin_group=%s)',
                    (access['read']['originGroup'],)).fetchone()[0]:
                c.fail('ORIGIN_RECONCILIATION_REQUIRED','Unrepresentable origin Retry-After requires explicit reconciliation.',409)
            exact_origin = origin_circuit.canonical_origin(target['origin'])
            reconciled = bool(ticks)
            if late_supervised:
                # Start the logical attempt on the same clock sample as the
                # reservation, after selection, authority and robots checks.
                self.ledger._lock(connection)
                clock = clock()
                wall = connection.execute('SELECT clock_timestamp()').fetchone()[0].isoformat()
                ticks = self.ledger.sample_reconciled_http_clock(connection, clock)
                reconciled = bool(ticks)
                if ticks is None:
                    ticks = self.ledger.sample_clock(connection, clock)
                logical, chain_remaining = self.prepare_logical_attempt(connection, project_id, request, work,
                    now=ticks['wall'].isoformat(), clock=clock, retry_not_before_wall=wall)
                if self.target_work(work, logical) != target:
                    c.fail('SOURCE_AUTHORITY_CHANGED', 'Prepared HTTP target differs from its checked preview.', 409)
            reserved = self.ledger.reserve(connection,project_id,request,reservation_id=reservation,attempt_id=attempt,
                row_ids=work['rowIds'],origin_group=access['read']['originGroup'],
                byte_allowance=acquisition_byte_cap(work['materialClass'],request['effectiveLimits']),
                active_milliseconds=min(chain_remaining,request['effectiveLimits']['httpAttemptSeconds']*1000),
                material_class=work['materialClass'],clock=clock,cap_to_remaining=True,
                origin_guard=lambda tick: origin_circuit.check(connection, exact_origin, tick), _sampled_clock=ticks)
            duration=reserved['activeMilliseconds']
            duration=min(duration,int((datetime.fromisoformat(logical['attempt']['deadlineAt'])-
                                       datetime.fromisoformat(reserved['reservedAt'])).total_seconds()*1000))
            request_left=int((datetime.fromisoformat(request['createdAt'])+timedelta(seconds=request['effectiveLimits']['requestWallSeconds'])
                -datetime.fromisoformat(reserved['reservedAt'])).total_seconds()*1000)
            duration=min(duration,request_left)
            for rid in work['rowIds']:
                row_clock=self.ledger._row_clock(connection,(project_id,request['requestId'],request['requestVersion']),rid)
                if row_clock is None and work['materialClass']=='ROBOTS':
                    continue  # Host prechecks have no first-start clock for queued rows.
                duration=min(duration,request['effectiveLimits']['rowWallSeconds']*1000-
                    (reserved['elapsedTick']-row_clock['firstStartTick']-row_clock['humanPauseMilliseconds']))
            if duration<=0:c.fail('REQUEST_DEADLINE_EXCEEDED','No bounded attempt time remains.',409)
            attempt_deadline=datetime.fromisoformat(reserved['reservedAt'])+timedelta(milliseconds=duration)
            exact_url=self._exact_url(connection,project_id,request,target)
            role = source_role(connection,project_id,manufacturer=request['manufacturer'],origin=target['origin'],
                               path=urlsplit(exact_url).path or '/',resource_id=target['resourceId'])
            headers=effective_headers(authority['bodies']['COLLECTION']['robots']['userAgent'],request.get('language'))
            conditional=candidate.get('conditionalRevalidation')
            stale=candidate.get('stalePriorIntent')
            if stale:
                self.cache_reuse_policy(connection,project_id,stale['priorCaptureRef'],stale['representationKey'])
                original=self.resolve_prior_capture(connection,project_id,request,target,stale['priorCaptureRef'],locked)
                if (original['responseRef']!=stale['priorResponseRef']
                        or stale['verifiedBytesRef']!=(original['body'].get('decodedBlob') or original['body'].get('rawBlob'))
                        or stale['representationKey']['language']!=request.get('language')
                        or stale['representationKey']['region']!=request.get('region')
                        or stale['representationKey']['accessScopeRef']!=access
                        or checked_headers(stale['effectiveRequestHeaders'])!=headers
                        or c.digest(headers)!=stale['effectiveRequestHeadersSha256']):
                    c.fail('REVALIDATION_CANDIDATE_CHANGED','Stale prior authority/representation changed before dispatch.',409)
            if conditional:
                self.cache_reuse_policy(connection,project_id,conditional['priorCaptureRef'],conditional['representationKey'])
                prior_capture=self.resolve_prior_capture(connection,project_id,request,target,conditional['priorCaptureRef'],locked)
                if (prior_capture['responseRef']!=conditional['priorResponseRef']
                        or conditional['representationKey']['language']!=request.get('language')
                        or conditional['representationKey']['region']!=request.get('region')
                        or conditional['representationKey']['accessScopeRef']!=access
                        or (logical.get('forceFullGet'))):
                    c.fail('REVALIDATION_CANDIDATE_CHANGED','Prior authority changed before dispatch.',409)
                headers=checked_headers(conditional['effectiveRequestHeaders'])
                base={k:v for k,v in headers.items() if k not in ('if-none-match','if-modified-since')}
                if base!=effective_headers(authority['bodies']['COLLECTION']['robots']['userAgent'],request.get('language')):
                    c.fail('REVALIDATION_CANDIDATE_CHANGED','Effective representation changed before dispatch.',409)
            acquisition_ref=self.acquisition_event(connection,project_id,request,work['workId'],logical)
            intent = {'format':'M02_HTTP_DISPATCH_V1','projectId':project_id,'dispatchId':dispatch_id,
                'requestId':request['requestId'],'requestVersion':request['requestVersion'],
                'requestFingerprint':request['fingerprint'],'workId':work['workId'],'work':work,
                'attemptId':attempt,'reservationId':reservation,'assignmentGeneration':row[3]+1,
                'workDefinitionSha256':work['workDefinitionSha256'],
                'logicalAcquisitionId':logical['logicalAcquisitionId'],'logicalAttempt':logical['attempt'],
                'hopOrdinal':logical['attempt']['hopOrdinal'],'acquisitionRef':acquisition_ref,
                'acquisitionTarget':logical['target'],
                'workerIdentity':worker_identity,'planRevision':row[5],'compatibilityDigest':plan['compatibilityDigest'],
                'access':access,'sourceRole':role,'reservation':reserved,'createdAt':locked[4],
                'accessDomain':'m02:'+project_id+':'+c.digest(access),
                'language':request.get('language'),'region':request['region'],
                'effectiveRequestHeaders':headers,'effectiveRequestHeadersSha256':c.digest(headers),
                'conditionalRevalidation':conditional,'stalePriorIntent':stale,
                'cacheReuseExclusion':candidate.get('cacheReuseExclusion'),'attemptDeadlineAt':attempt_deadline.isoformat(),
                'attemptDeadlineMonotonicMilliseconds':min(clock['monotonicMilliseconds']+duration,
                    logical['attemptDeadlineMonotonicMilliseconds']),'hostBootId':clock['bootId'],
                'restoreGeneration':locked[0]['restoreGeneration'],'executorProfileRef':request['executorProfileRef']}
            if work['materialClass'] == ITEM_DATA:
                intent['requestBody'] = body_ref(exact_url, site_for(authority['bodies']['COLLECTION'][ITEM_REGISTRY], exact_url))
            if reconciled:
                intent['reconciledClock'] = True
            if register_http is not None:
                intent['supervisorRunId'] = register_http[0]
            connection.execute('''INSERT INTO m02_http_dispatches
                (project_id,dispatch_id,request_id,request_version,work_id,attempt_id,reservation_id,assignment_generation,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                (project_id,dispatch_id,request['requestId'],request['requestVersion'],work['workId'],attempt,reservation,row[3]+1,Jsonb(intent),c.digest(intent)))
            self.insert_execution_dispatch(connection,intent,'HTTP')
            connection.execute('''UPDATE m02_work_items SET state='RUNNING',reason='HTTP_DISPATCH_INTENT',revision=revision+1,
                assignment_generation=assignment_generation+1,attempt_count=%s,worker_identity=%s,attempt_id=%s,
                first_started_at=COALESCE(first_started_at,clock_timestamp()),lease_expires_at=LEAST(clock_timestamp()+interval '30 seconds',%s::timestamptz)
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s''',
                (logical['attempt']['attemptOrdinal'],worker_identity,attempt,attempt_deadline,project_id,request['requestId'],request['requestVersion'],work['workId']))
            self._event(connection,project_id,request,'HTTP_DISPATCH_INTENT',
                {'dispatchId':dispatch_id,'attemptId':attempt,'reservationId':reservation},work_id=work['workId'])
            catalog_context = self.catalog_context(connection, project_id, request, plan, locked,
                include_history=False) if work['stage'] == 'CATALOG' else {}
            run = {'run': register_http[1](connection, intent)} if register_http is not None else {}
            return {'replayed':False,'intent':intent,'request':request,'authority':authority,'exactUrl':exact_url,
                    **catalog_context, **run}

    @staticmethod
    def _dispatch(connection, project_id, dispatch_id):
        row = connection.execute('SELECT body,body_sha256 FROM m02_http_dispatches WHERE project_id=%s AND dispatch_id=%s',
                                 (project_id,dispatch_id)).fetchone()
        if row and c.digest(row[0]) != row[1]: c.fail('CORRUPT_DISPATCH','Dispatch intent failed integrity.',503)
        return row[0] if row else None

    @staticmethod
    def _result(connection, project_id, dispatch_id):
        row = connection.execute('SELECT body,body_sha256 FROM m02_http_dispatch_results WHERE project_id=%s AND dispatch_id=%s',
                                 (project_id,dispatch_id)).fetchone()
        if row and c.digest(row[0]) != row[1]: c.fail('CORRUPT_RESULT','Dispatch result failed integrity.',503)
        return row[0] if row else None

    def replay_http(self, project_id, dispatch_id, worker_identity):
        with self.connect() as connection:
            self._lock(connection,project_id)
            intent = self._dispatch(connection,project_id,str(UUID(dispatch_id)))
            if not intent: return None
            if intent['workerIdentity'] != worker_identity: c.fail('DISPATCH_KEY_CONFLICT','Dispatch worker differs.',409)
            return {'replayed':True,'intent':intent,'result':self._result(connection,project_id,dispatch_id)}

    def wait_http(self, project_id, candidate, code, *, origin_block=None):
        with self.connect() as connection:
            locked=self._lock(connection,project_id)
            request=self._request(connection,project_id,candidate['request']['requestId'],candidate['request']['requestVersion'])
            row,_=self._work(connection,project_id,request,candidate['work']['workId'])
            self._basis(connection,project_id,request,locked,row[0])
            if row[1] not in {'QUEUED','WAITING_DEPENDENCY','WAITING_RETRY'}:
                return
            if origin_block is not None:
                head = self.acquisition_head(connection, project_id, request, row[0]['workId'])
                target = self.target_work(row[0], {'target': self.dispatch_target(head)})
                if origin_circuit.canonical_origin(target['origin']) != origin_block['origin']:
                    return  # The work moved after the hint or the dispatch refusal.
            return self._wait(connection,project_id,request,row[0],code,origin_block=origin_block)

    def publication_checkpoint(self, project_id):
        from .publication_cadence import read_checkpoint
        with self.connect() as connection:
            locked = self._lock(connection, project_id)
            if not locked[3]['requestId']:
                return None
            request = self._request(connection, project_id, locked[3]['requestId'], locked[3]['requestVersion'])
            return read_checkpoint(self, connection, project_id, request)

    def finalize_expired_http(self, project_id):
        with self.connect() as connection:
            locked=self._lock(connection,project_id)
            request=self._request(connection,project_id,locked[3]['requestId'],locked[3]['requestVersion'])
            self._basis(connection,project_id,request,locked,purpose='PRODUCER_READ')
            deadline=datetime.fromisoformat(request['createdAt'])+timedelta(seconds=request['effectiveLimits']['requestWallSeconds'])
            if datetime.fromisoformat(locked[4])<deadline:
                c.fail('REQUEST_NOT_EXPIRED','Finalization cannot prematurely stop active work.',409)
            changed=connection.execute('''UPDATE m02_work_items SET
                state=CASE WHEN state='RUNNING' THEN 'RECONCILIATION_REQUIRED' ELSE 'STOPPED_LIMIT' END,
                reason='REQUEST_DEADLINE_EXCEEDED',revision=revision+1,assignment_generation=assignment_generation+1
                WHERE project_id=%s AND request_id=%s AND request_version=%s
                AND state IN ('QUEUED','WAITING_DEPENDENCY','WAITING_RETRY','RUNNING')
                AND NOT (state='WAITING_DEPENDENCY' AND reason='MATERIAL_READER_PENDING' AND body->>'stage'='UNAVAILABLE')
                RETURNING work_id''',
                (project_id,request['requestId'],request['requestVersion'])).fetchall()
            connection.execute('''UPDATE m02_revalidation_pending SET completed=true
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND NOT completed''',
                (project_id,request['requestId'],request['requestVersion']))
            if changed:
                plan=self.latest_plan(connection,project_id,request)
                remaining=set(plan.get('productDiscovery',{}))
                affected={str(r[0]) for r in changed}
                for work in plan['work']:
                    if work['workId'] in affected and work['stage'] in {'ROBOTS','HTML','SITEMAP','CATALOG'} and remaining.intersection(work['rowIds']):
                        self.fail_product_work(connection,project_id,request,work,'REQUEST_DEADLINE_EXCEEDED')
                        remaining.difference_update(work['rowIds'])
                self._event(connection,project_id,request,'HTTP_REQUEST_DEADLINE',{'affectedWorkIds':[r[0] for r in changed]})
            return request

    def finish_http(self, project_id, dispatch_id, *, result, failure_code=None, retry_after=None, clock=None,
                    observed_http_status=None, response_headers=(), redirect_address=None):
        """Only the installed coordinator supplies verified blob closure/results.

        Late observations still settle known actual usage and remain historical;
        missing transport telemetry retains full reservation and unknown outcome.
        """
        if observed_http_status is not None and (type(observed_http_status) is not int or observed_http_status!=429):
            c.fail('INVALID_HTTP_OBSERVATION','Only an independently observed 429 is supported without a retained response.')
        with self.connect() as connection:
            locked = self._lock(connection,project_id)
            intent = self._dispatch(connection,project_id,dispatch_id)
            if not intent: c.fail('DISPATCH_NOT_FOUND','Durable dispatch is required.',404)
            prior = self._result(connection,project_id,dispatch_id)
            if prior: return prior
            request = self._request(connection,project_id,intent['requestId'],intent['requestVersion'])
            row, plan = self._work(connection,project_id,request,intent['workId'])
            response = result['response'] if result else None
            reasons = []
            target={**row[0],**intent.get('acquisitionTarget',{})}
            try:
                self._basis(connection,project_id,request,locked,row[0])
                if self._access(connection,project_id,request,target,locked[4]) != intent['access']:
                    c.fail('SOURCE_AUTHORITY_CHANGED','Captured access grant is no longer current.',409)
                if (row[1] != 'RUNNING' or row[3] != intent['assignmentGeneration'] or row[6] is not True
                        or str(row[7]) != intent['attemptId'] or row[8] != intent['workerIdentity']):
                    c.fail('ASSIGNMENT_CHANGED','Result belongs to a superseded assignment.',409)
                if response:
                    from .integrity import require_no_blob_integrity_fence
                    from .packages import blob_references
                    require_no_blob_integrity_fence(connection,project_id,blob_references(result))
                    expected = {'projectId':project_id,'requestId':request['requestId'],'requestVersion':request['requestVersion'],
                        'requestFingerprint':request['fingerprint'],'workId':intent['workId'],
                        'attemptId':intent['attemptId'],'assignmentGeneration':intent['assignmentGeneration'],
                        'reservationRef':intent['reservationId'],'grantRef':intent['access'],
                        'sourceRoleRef':intent['sourceRole']}
                    if (intent.get('effectiveRequestHeadersSha256') and response['acquisitionIdentity']['representationHeadersRef']['sha256']
                            !=intent['effectiveRequestHeadersSha256']):
                        c.fail('CAPTURE_REQUEST_HEADERS_MISMATCH','Actual request headers differ from immutable dispatch.',409)
                    if any(response.get(k)!=v or type(response.get(k)) is not type(v) for k,v in expected.items()):
                        c.fail('CAPTURE_LINEAGE_MISMATCH','Capture lineage differs from dispatch.',409)
            except c.CollectionError as error:
                if error.status >= 500 and error.code!='M02_INTEGRITY_RECONCILIATION_REQUIRED': raise
                reasons.append(error.code)
            if failure_code: reasons.append(failure_code)
            admitted = bool(response and not reasons)
            telemetry = {'transferred_bytes':response['transferredBytes'] if response else 0,
                'expanded_bytes':response['expandedBytes'] if response else 0,
                'active_milliseconds':response['elapsedMilliseconds'] if response else 0,
                'outcome_known':response is not None,
                'evidence_refs':['closed-http-result:'+c.digest(result)] if result else ['dispatch-outcome-unknown:'+dispatch_id]}
            settlement = self.ledger.settle(connection,project_id,reservation_id=intent['reservationId'],**telemetry)
            observed_ticks = None
            if response and response['status']==429 or observed_http_status==429:
                if retry_after is None or clock is None:
                    c.fail('RETRY_AFTER_EVIDENCE_REQUIRED','429 origin delay must be retained atomically with settlement.',503)
                observed_ticks = self.ledger.impose_retry_after(connection,intent['access']['read']['originGroup'],
                    delay_milliseconds=retry_after['delayMilliseconds'],clock=clock)
                if retry_after['requiresReconciliation']:
                    connection.execute('''INSERT INTO m02_http_origin_blocks(origin_group,project_id,dispatch_id,body,body_sha256)
                        VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING''',(intent['access']['read']['originGroup'],project_id,dispatch_id,
                        Jsonb(retry_after),c.digest(retry_after)))
            if settlement['limitExceeded']:
                reasons.append('RESOURCE_OVERRUN_RECONCILIATION_REQUIRED'); admitted=False
            if admitted:
                connection.execute('''INSERT INTO m02_http_captures
                    (project_id,capture_id,request_id,request_version,work_id,dispatch_id,response_ref,body,body_sha256)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                    (project_id,response['responseId'],request['requestId'],request['requestVersion'],intent['workId'],
                     dispatch_id,Jsonb(result['responseRef']),Jsonb(response),c.digest(response)))
                self.record_cache_restriction(connection,project_id,intent,response,result['responseRef'],response_headers,
                    private_cache_reuse=locked[2]['bodies']['FRESHNESS']['privateCacheReuse'])
                self.mark_discovery_pending(connection,project_id,request,row[0],response)
                if response['status']==304 and response['method']=='GET' or ((intent.get('conditionalRevalidation') or intent.get('stalePriorIntent')) and response['status'] not in (200,301,302,303,307,308)):
                    connection.execute('''INSERT INTO m02_revalidation_pending(project_id,dispatch_id,request_id,request_version)
                        VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
                        (project_id,dispatch_id,request['requestId'],request['requestVersion']))
            logical_completion=None
            if not reasons and intent.get('logicalAttempt'):
                logical_completion=self.finish_logical_attempt(connection,project_id,request,row[0],intent,response,
                    headers=response_headers,redirect_address=redirect_address,clock=clock)
            body = {'format':'M02_HTTP_DISPATCH_RESULT_V1','dispatchId':dispatch_id,'admitted':admitted,
                'historical':not admitted,'reasonCodes':reasons,'captureId':response['responseId'] if admitted else None,
                'result':result,'settlement':settlement,'retryAfter':retry_after,
                'observedHttpStatus':response['status'] if response else observed_http_status,'productionPackageEligible':False}
            body['acquisitionDecision']=logical_completion
            connection.execute('INSERT INTO m02_http_dispatch_results(project_id,dispatch_id,body,body_sha256,admitted) VALUES(%s,%s,%s,%s,%s)',
                               (project_id,dispatch_id,Jsonb(body),c.digest(body),admitted))
            observation = origin_circuit.classify(response if admitted else None, failure_code)
            if observation == 'RATE_LIMIT' and retry_after['requiresReconciliation']:
                observation = None  # Existing durable reconciliation guard remains authoritative.
            if observation is not None:
                exact_origin = origin_circuit.canonical_origin(target['origin'])
                if observation != 'RESET_STREAK' or origin_circuit.needs_reset(connection, exact_origin):
                    if clock is None:
                        c.fail('ORIGIN_CIRCUIT_CLOCK_REQUIRED', 'Verified outcome requires a ledger clock sample.', 503)
                    ticks = observed_ticks or self.ledger.sample_clock(connection, clock)
                    origin_circuit.record(connection, exact_origin, ticks['usageTick'], project_id,
                        dispatch_id, observation, retry_after_ms=retry_after['delayMilliseconds'] if retry_after else 0)
            if not response and (intent.get('conditionalRevalidation') or intent.get('stalePriorIntent')):
                connection.execute('''INSERT INTO m02_revalidation_pending(project_id,dispatch_id,request_id,request_version)
                    VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING''',
                    (project_id,dispatch_id,request['requestId'],request['requestVersion']))
            state = logical_completion['state'] if logical_completion else 'RECONCILIATION_REQUIRED'
            due=logical_completion['decision'].get('dueAt') if logical_completion else None
            connection.execute('''UPDATE m02_work_items SET state=%s,reason=%s,revision=revision+1,lease_expires_at=NULL
                ,not_before=COALESCE(%s::timestamptz,not_before)
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s
                AND assignment_generation=%s AND state='RUNNING' ''',
                (state,logical_completion['reason'] if logical_completion else reasons[0] if reasons else 'HTTP_OUTCOME_UNKNOWN',due,
                 project_id,request['requestId'],request['requestVersion'],intent['workId'],intent['assignmentGeneration']))
            if state in {'FAILED','RECONCILIATION_REQUIRED','STOPPED_LIMIT'}:
                self.fail_product_work(connection,project_id,request,row[0],logical_completion['reason'] if logical_completion else 'FETCH_FAILED')
            self._event(connection,project_id,request,'HTTP_RESULT',{'dispatchId':dispatch_id,'admitted':admitted,
                'captureId':body['captureId'],'reasonCodes':reasons},work_id=intent['workId'])
            return body
