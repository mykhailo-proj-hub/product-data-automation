"""Bounded native catalog build runner; read proof lives below ledger/admin."""
from copy import deepcopy
from contextvars import ContextVar
import time
from uuid import uuid4

from .. import contracts as c
from ..historical_grant import checked
from ..ledger import WINDOW_MS, UNRESOLVED_SQL
from .catalog_index_build_read import (VERSION, WORK_KIND, invalid, build_reference, validate_build_spec,
    bind_catalog_index_plan, read_catalog_index_build, _read_binding, _capture_descriptor)
from .catalog_branch_provenance import verify_catalog_branch, open_catalog_capture
from .catalog_index import catalog_branch_urls
from .catalog_index_shape import PREFIX_BRANCH_KIND, STALE_MANIFEST, UNAVAILABLE_HTML_STATUS, catalog_manifest_stale
from .passport import build_passport, robots_allows

_RUN_BUILD_REF = ContextVar('catalog_index_build_run_ref', default=None)
_RUN_PREFIX_WORK = ContextVar('catalog_index_prefix_work', default=None)
_RUN_DISPATCH_CLOCK = ContextVar('catalog_index_dispatch_clock', default=None)


def _robot_interval(passport):
    value = passport.get('effectiveIntervalMilliseconds')
    if not c.strict_integer(value, 1, 86400000):
        invalid('CATALOG_INDEX_BUILD_ROBOTS')
    return max(5050, value)


def _fresh_robot_interval(origin, targets, retained):
    current = build_passport(origin, [retained])
    if retained['status'] != 200 or current['state'] != 'PROPOSED' or not all(robots_allows(current, url) for url in targets):
        invalid('CATALOG_INDEX_BUILD_ROBOTS')
    return _robot_interval(current)


def require_project_bootstrap(evidence, capture, read_plan, *, catalog_branch=None):
    """Bind the declared branch to the exact robots-first request."""
    direct = catalog_branch is not None
    if (direct and evidence['parent'] is not None or not direct and not evidence['parent']
            or evidence.get('reusedCaptures')):
        invalid('CATALOG_INDEX_BUILD_BRANCH_INCOMPLETE')
    keys = ('robots', 'branch') if direct else ('robots', 'parent', 'branch')
    members = [capture(evidence[key]['captureRef']) for key in keys]
    plan = read_plan(members[0][1])
    scope = plan.get('projectCatalog')
    if (not scope or scope.get('exactGrants') is not True or scope.get('build')
            or scope.get('catalogBranch') != catalog_branch
            or len({(body['requestId'], body['requestVersion']) for _, body in members}) != 1
            or [(w['workId'], w['addressRef']['exactSha256']) for w in plan['work']] != [
                (body['workId'], c.digest(ref['url'])) for ref, body in members]):
        invalid('CATALOG_INDEX_BUILD_BRANCH_INCOMPLETE')
    if direct and ([w['stage'] for w in plan['work']] != ['ROBOTS', 'SITEMAP']
                   or any(ref != evidence[key] for key, (ref, _) in zip(keys, members))):
        invalid('CATALOG_INDEX_BUILD_BRANCH_INCOMPLETE')


class CatalogIndexBuildStore:
    """Explicit normal-admission subtype; no synthetic input or row writer."""
    def __init__(self, *args, catalog_build=None, catalog_blob_store=None, catalog_branch_evidence=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._catalog_build_spec = validate_build_spec(catalog_build) if catalog_build is not None else None
        self._catalog_blob_store = catalog_blob_store
        self._catalog_branch_evidence = deepcopy(catalog_branch_evidence)

    def _access(self, connection, project_id, request, work, now, *, source_url_scope=None):
        access = super()._access(connection, project_id, request, work, now, source_url_scope=source_url_scope)
        if work.get('locator', {}).get('kind') == WORK_KIND:
            for operation in ('read', 'archive'):
                ref = access[operation]
                row = connection.execute('''SELECT body,body_sha256 FROM m02_http_access_versions
                    WHERE project_id=%s AND grant_id=%s AND version=%s''',
                    (project_id, ref['grantId'], ref['version'])).fetchone()
                if (not row or row[1] != ref['sha256']
                        or checked(*row, 'CORRUPT_GRANT').get('resourceId') != work['resourceId']):
                    invalid('CATALOG_INDEX_BUILD_EXACT_GRANT_REQUIRED')
            groups = connection.execute('''SELECT DISTINCT origin_group FROM m02_http_resource_reservations
                WHERE project_id=%s AND request_id=%s AND request_version=%s''',
                (project_id, request['requestId'], request['requestVersion'])).fetchall()
            if any(group[0] != access['read']['originGroup'] for group in groups):
                invalid('CATALOG_INDEX_BUILD_ORIGIN_GROUP')
        return access

    def _build_request(self, *args, **kwargs):
        if self._catalog_build_spec is None:
            invalid('CATALOG_INDEX_BUILD_SPEC_REQUIRED')
        request, plan = super()._build_request(*args, **kwargs)
        connection = kwargs.get('connection')
        if connection is None:
            invalid()
        if request['effectiveLimits']['originStartIntervalMilliseconds'] < 5050:
            invalid('CATALOG_INDEX_BUILD_INTERVAL')
        project = request['projectId']; spec = self._catalog_build_spec
        branch, _ = _capture_descriptor(connection, project, spec['branch']['captureRef'])
        if branch['captureSha256'] != spec['branch']['captureSha256'] or branch['url'] != spec['branch']['url']:
            invalid()
        evidence = self._catalog_branch_evidence
        if not isinstance(evidence, dict) or set(evidence) not in (
                {'robots', 'branch', 'parent'}, {'robots', 'branch', 'parent', 'reusedCaptures'}):
            invalid('CATALOG_INDEX_BUILD_BRANCH')
        trusted, passport, members = verify_catalog_branch(connection, project, self._catalog_blob_store,
            spec['origin'], spec['branch']['productPathPrefix'], evidence['robots'], evidence['branch'], evidence['parent'],
            branch_kind=spec['branch'].get('branchKind'))
        if request['effectiveLimits']['originStartIntervalMilliseconds'] < _robot_interval(passport):
            invalid('CATALOG_INDEX_BUILD_INTERVAL')
        if (trusted['captureRef'] != spec['branch']['captureRef']
                or evidence['branch']['captureSha256'] != spec['branch']['captureSha256']):
            invalid('CATALOG_INDEX_BUILD_BRANCH')
        ordered = catalog_branch_urls(spec['origin'], trusted)
        if spec['manifest'] != [url for url in ordered if url in set(spec['manifest'])]:
            invalid('CATALOG_INDEX_BUILD_BRANCH')
        reused = evidence.get('reusedCaptures', [])
        if not isinstance(reused, list) or len(reused) > 32:
            invalid('CATALOG_INDEX_BUILD_REUSE')
        reused_urls, reused_refs, reused_ids = set(), [], set()
        for descriptor in reused:
            retained = open_catalog_capture(connection, project, self._catalog_blob_store, spec['origin'], descriptor, 'HTML')
            url = retained['url']; capture_id = retained['captureRef']
            if url in reused_urls or capture_id in reused_ids or url in spec['manifest'] or url not in members:
                invalid('CATALOG_INDEX_BUILD_REUSE')
            reused_urls.add(url); reused_ids.add(capture_id)
            reused_refs.append({'captureRef': capture_id, 'captureSha256': descriptor['captureSha256'], 'exactSha256': c.digest(url)})
        if set(spec['manifest']) | reused_urls != set(members):
            invalid('CATALOG_INDEX_BUILD_BRANCH_INCOMPLETE')
        from .catalog_seed import approved_branch, project_input, project_plan
        policy = self.product_source_policy(connection, project, request)
        catalog_branch = None
        if spec['branch'].get('branchKind') == PREFIX_BRANCH_KIND:
            catalog_branch = approved_branch(self.runtime_context_settings, request['manufacturer'], spec['origin'])
            if (not catalog_branch or spec['branch']['productPathPrefix'] != catalog_branch['productPathPrefix']
                    or not project_input(policy) or spec['manifest'] != list(ordered)):
                invalid('CATALOG_INDEX_BUILD_BRANCH_INCOMPLETE')
        if project_input(policy):
            def bootstrap_plan(body):
                if catalog_branch:
                    bootstrap = self._request(connection, project, body['requestId'], body['requestVersion'])
                    if any(bootstrap['preparedTaskRef'][key] != request['preparedTaskRef'][key]
                           for key in ('snapshotId', 'snapshotHash', 'restoreGeneration')):
                        invalid('CATALOG_INDEX_BUILD_BRANCH_INCOMPLETE')
                return self.latest_plan(connection, project, body)

            require_project_bootstrap(evidence, lambda ref: _capture_descriptor(connection, project, ref),
                                      bootstrap_plan, catalog_branch=catalog_branch)
            declared = evidence['branch' if catalog_branch else 'parent']['url']
            plan, urls = project_plan(request, policy, spec, declared, passport['robots']['sitemaps'],
                                      catalog_branch=catalog_branch)
        else:
            urls = {work['workId']: self._exact_url(connection, project, request, work)
                for work in plan['work'] if work['stage'] != 'UNAVAILABLE'}
        branch_evidence = {key: evidence[key] for key in ('robots', 'branch', 'parent')}
        return request, bind_catalog_index_plan(request, plan, spec, urls,
            branch_evidence_sha256=c.digest(branch_evidence), reused_captures_sha256=c.digest(reused), reused_capture_refs=reused_refs)

    def _catalog_dispatch_clock_source(self, project_id, request, work, *, worker_identity, clock=None):
        """Authorize the runner's exact source without observing its clock yet."""
        runner = _RUN_BUILD_REF.get()
        pinned = _RUN_DISPATCH_CLOCK.get()
        if (runner != (self, project_id, build_reference(request), worker_identity)
                or pinned is None or pinned[0] != runner):
            invalid('CATALOG_INDEX_BUILD_RUN_REF')
        if not isinstance(work, dict) or work.get('locator', {}).get('kind') != WORK_KIND:
            invalid('CATALOG_INDEX_BUILD_SCOPE')
        source = pinned[1]
        if not callable(source) or clock is not None and clock is not source:
            invalid('CATALOG_INDEX_BUILD_CLOCK_SOURCE')
        return source

    def _check_catalog_build_dispatch(self, connection, project_id, request, work, plan, *, worker_identity):
        expected = _RUN_BUILD_REF.get()
        if expected != (self, project_id, build_reference(request), worker_identity):
            invalid('CATALOG_INDEX_BUILD_RUN_REF')
        if plan.get('catalogIndexBuild', {}).get('buildRef') != build_reference(request):
            invalid('CATALOG_INDEX_BUILD_SCOPE')
        if work is not None:
            _, _, spec, active, urls, states, reused_html_statuses = _read_binding(
                connection, project_id, build_reference(request))
            if any(states[item['workId']][1] in {'RUNNING', 'RECONCILIATION_REQUIRED'} for item in active):
                invalid('CATALOG_INDEX_BUILD_IN_FLIGHT')
            html_ids = [item['workId'] for item in active if item['materialClass'] == 'HTML']
            rows = connection.execute('''SELECT body->>'status' FROM m02_http_captures
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=ANY(%s)''',
                (project_id, request['requestId'], request['requestVersion'], html_ids)).fetchall()
            # The settlement path only inserts admitted captures. Recheck
            # under the existing lock so a completed response between the
            # outside inspection and this dispatch can still stop the build.
            unavailable_codes = {str(status) for status in UNAVAILABLE_HTML_STATUS}
            unavailable = sum(status in unavailable_codes for status, in rows)
            unavailable += sum(status in UNAVAILABLE_HTML_STATUS for status in reused_html_statuses)
            if catalog_manifest_stale(unavailable, len(html_ids) + len(reused_html_statuses)):
                invalid(STALE_MANIFEST)
            frozen = next((item for item in active if item['workId'] == work['workId']), None)
            if frozen is None or work.get('locator') != frozen['locator']:
                invalid('CATALOG_INDEX_BUILD_SCOPE')
            target = self.target_work(work, self.acquisition_head(connection, project_id, request, work['workId']))
            if self._exact_url(connection, project_id, request, target) != urls[work['workId']]:
                invalid('CATALOG_INDEX_BUILD_HOP')
            if states[work['workId']][1] in {'QUEUED', 'WAITING_RETRY', 'WAITING_DEPENDENCY'}:
                prior = connection.execute('''SELECT EXISTS(SELECT 1 FROM m02_http_dispatches
                    WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s)''',
                    (project_id, request['requestId'], request['requestVersion'], work['workId'])).fetchone()[0]
                if prior:
                    invalid('CATALOG_INDEX_BUILD_ALREADY_ATTEMPTED')

    def inspect_next_http(self, project_id, *, exclude_work_ids=(), **options):
        scoped = _RUN_PREFIX_WORK.get()
        if scoped is not None:
            runner, frozen_ids = scoped
            if runner[0] is self and runner[1] == project_id and runner == _RUN_BUILD_REF.get():
                ref = runner[2]
                with self.connect() as connection:
                    others = connection.execute('''SELECT work_id FROM m02_work_items
                        WHERE project_id=%s AND request_id=%s AND request_version=%s
                        AND NOT (work_id=ANY(%s))''',
                        (project_id, ref['requestId'], ref['requestVersion'], list(frozen_ids))).fetchall()
                # Narrow the normal selector. The final locked dispatch check
                # still denies new work if it appeared after this observation.
                exclude_work_ids = (*exclude_work_ids, *(row[0] for row in others))
        return super().inspect_next_http(project_id, exclude_work_ids=exclude_work_ids, **options)

    def inspect_catalog_index_build(self, project_id, build_ref, *, clock):
        with self.connect() as connection:
            locked = self._lock(connection, project_id)
            request = self._request(connection, project_id, build_ref['requestId'], build_ref['requestVersion'])
            if build_reference(request) != build_ref:
                invalid()
            self._basis(connection, project_id, request, locked)
            result = read_catalog_index_build(connection, project_id, build_ref)
            # Resolve the live clock after potentially slow authority and manifest reads.
            clock = clock() if callable(clock) else clock
            ticks = self.ledger.sample_clock(connection, clock)
            limits = request['effectiveLimits']
            params = (project_id, request['requestId'], request['requestVersion'])
            used = self.ledger._usage(connection, 'r.project_id=%s AND r.request_id=%s AND r.request_version=%s', params)
            global_used = self.ledger._usage(connection, '(r.usage_tick_ms>%s OR ' + UNRESOLVED_SQL + ')',
                (ticks['usageTick'] - WINDOW_MS,))
            result['remainingRequests'] = min(limits['requestRequests'] - used[0], limits['global24hRequests'] - global_used[0])
            _, _, _, active, urls, *_ = _read_binding(connection, project_id, build_ref)
            runner = _RUN_BUILD_REF.get()
            if (runner is not None and runner[:3] == (self, project_id, build_ref)
                    and result['branch'].get('branchKind') == PREFIX_BRANCH_KIND):
                # Work returned by _read_binding belongs to immutable revision 1.
                _RUN_PREFIX_WORK.set((runner, tuple(work['workId'] for work in active)))
            completed = {item['url'] for item in result['captures']}
            result['rowCapacityAvailable'] = True
            result['originGroupReady'] = True
            result['robotsReady'] = True
            fresh_robots = [item for item in result['captures'] if item['materialStatus'] == 'ROBOTS']
            ready = ticks['usageTick']
            groups = set()
            for work in active:
                if urls[work['workId']] in completed:
                    continue
                try:
                    access = self._access(connection, project_id, request, work, locked[4])
                except c.CollectionError as error:
                    if error.code != 'CATALOG_INDEX_BUILD_ORIGIN_GROUP':
                        raise
                    result['originGroupReady'] = False
                    continue
                groups.add(access['read']['originGroup'])
                origin = self.ledger._origin(connection, access['read']['originGroup'])
                ready = max(ready, origin['nextStartTick'], origin['retryAfterTick'])
            if len(groups) > 1:
                result['originGroupReady'] = False
            result['readyAtMonotonicMilliseconds'] = clock['monotonicMilliseconds'] + max(0, ready - ticks['usageTick'])
            for row in request['rows']:
                needed = sum(row['rowId'] in work['rowIds'] and urls[work['workId']] not in completed for work in active)
                row_used = self.ledger._usage(connection, '''r.project_id=%s AND r.request_id=%s AND r.request_version=%s
                    AND EXISTS(SELECT 1 FROM m02_http_resource_rows binding WHERE binding.project_id=r.project_id
                        AND binding.reservation_id=r.reservation_id AND binding.row_id=%s)''', (*params, row['rowId']))
                if limits['rowRequests'] - row_used[0] < needed:
                    result['rowCapacityAvailable'] = False
        # Native owner/resource locks are released before archive reads/parsing.
        # Final dispatch still rechecks the exact request, grant and parent.
        if fresh_robots:
            try:
                with self.connect() as proof_connection:
                    proof_connection.execute('SET TRANSACTION READ ONLY')
                    observed = open_catalog_capture(proof_connection, project_id, self._catalog_blob_store,
                        result['origin'], fresh_robots[0], 'ROBOTS')
                required_interval = _fresh_robot_interval(result['origin'], result['manifest'], observed)
                if limits['originStartIntervalMilliseconds'] < required_interval:
                    result['robotsReady'] = False
            except c.CollectionError as error:
                result['robotsReady'] = False
                result['robotsReason'] = error.code
            if not result['robotsReady']:
                result.update(status='INCOMPLETE', robotsReason=result.get('robotsReason', 'CATALOG_INDEX_BUILD_ROBOTS_INTERVAL'))
        return result


def _run_catalog_index_build(coordinator, project_id, build_ref, *, worker_identity, sleep, max_dispatches,
                             observe_retained):
    """Bounded synchronous pass. Native quota/cadence refusals never erase work."""
    def snapshot():
        return coordinator.store.inspect_catalog_index_build(project_id, build_ref, clock=coordinator.clock_sample)
    current = snapshot()
    bound = len(current['manifest']) + 1
    if max_dispatches is not None:
        if not c.strict_integer(max_dispatches, 1, bound):
            invalid('CATALOG_INDEX_BUILD_PASS_BOUND')
        bound = max_dispatches
    for _ in range(bound):
        if current['status'] == 'COMPLETE':
            return current
        if current.get('originGroupReady') is False:
            return {**current, 'reason': 'CATALOG_INDEX_BUILD_ORIGIN_GROUP'}
        if current.get('robotsReady') is False:
            return {**current, 'reason': current['robotsReason']}
        if current.get('failures'):
            return {**current, 'reason': current.get('reason') or 'CATALOG_INDEX_BUILD_CAPTURE_INCOMPLETE'}
        if current['inFlight']:
            return {**current, 'reason': 'CATALOG_INDEX_BUILD_IN_FLIGHT'}
        if current['remainingRequests'] < current['requiredRequests'] or current.get('rowCapacityAvailable') is False:
            return {**current, 'reason': 'BUDGET_INSUFFICIENT' if current['attemptedRequests'] == 0 else 'RESOURCE_LIMIT_EXCEEDED'}
        try:
            remaining_ms = current.get('readyAtMonotonicMilliseconds', 0) - coordinator.clock_sample()['monotonicMilliseconds']
            if remaining_ms > 0:
                sleep(remaining_ms / 1000)
            completion = coordinator.run_next_http(project_id, worker_identity=worker_identity, dispatch_id=str(uuid4()))
        except c.CollectionError as error:
            if error.status >= 500:
                raise
            return {**snapshot(), 'status': 'INCOMPLETE', 'reason': error.code}
        following = snapshot()
        if completion['state'] != 'CAPTURE_RETAINED' or following['requiredRequests'] >= current['requiredRequests']:
            return {**following, 'status': 'INCOMPLETE', 'reason': completion.get('reasonCode', completion['state'])}
        if observe_retained is not None:
            observe_retained(deepcopy(following))
        current = following
    if current['status'] == 'COMPLETE' or current.get('failures'):
        return current
    return {**current, 'reason': 'CATALOG_INDEX_BUILD_YIELD'}


def run_catalog_index_build(coordinator, project_id, build_ref, *, worker_identity, sleep=time.sleep,
                            max_dispatches=None, observe_retained=None):
    """Bind the build and optionally observe each retained result before the next dispatch.

    The observer sees a copy of the post-dispatch snapshot. Its exception stops the pass.
    """
    source = coordinator.clock_sample
    runner = (coordinator.store, project_id, deepcopy(build_ref), worker_identity)
    token = _RUN_BUILD_REF.set(runner)
    clock_token = _RUN_DISPATCH_CLOCK.set((runner, source))
    prefix_token = _RUN_PREFIX_WORK.set(None)
    try:
        return _run_catalog_index_build(coordinator, project_id, build_ref, worker_identity=worker_identity,
            sleep=sleep, max_dispatches=max_dispatches, observe_retained=observe_retained)
    finally:
        _RUN_PREFIX_WORK.reset(prefix_token)
        _RUN_DISPATCH_CLOCK.reset(clock_token)
        _RUN_BUILD_REF.reset(token)
