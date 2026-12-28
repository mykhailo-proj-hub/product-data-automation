"""Explicit opt-in catalog build composition; ordinary supervisors stay unchanged.

Construction/admission still requires an owner-authorized M01 prepared task,
trusted BlobStore branch evidence and the normal production SQL authority.
Importing this module creates no connection, worker, input, grant or dispatch.
"""
from psycopg.types.json import Jsonb

from .contracts import digest
from .production_store import ProductionCollectionStore
from .search.catalog_index_build_read import invalid
from .search.catalog_seed import approved_branch, bootstrap_plan, require_exact_access, _scope
from .sources import _current
from .search.catalog_index_build import CatalogIndexBuildStore


class CatalogIndexBootstrapRuntimeStore(ProductionCollectionStore):
    """Explicitly start a catalog from the official origin's robots declaration."""
    def _build_request(self, project_id, resolved, authority, now, **kwargs):
        request, _ = super()._build_request(project_id, resolved, authority, now, **kwargs)
        policy = resolved['task']['manifest']['sourcePolicy']
        branch = approved_branch(self.runtime_context_settings, request['manufacturer'], _scope(policy)['origin'])
        return request, bootstrap_plan(request, policy, catalog_branch=branch)


class CatalogIndexBuildRuntimeStore(CatalogIndexBuildStore, ProductionCollectionStore):
    """Production store for the explicit, verified catalog manifest."""

    def _insert_request(self, connection, project_id, request, plan):
        super()._insert_request(connection, project_id, request, plan)
        if not plan.get('projectCatalog', {}).get('build'):
            return
        # Same admission transaction as the immutable plan. One missing grant
        # rolls back every address, charge and work item before any dispatch.
        for url in self._catalog_build_spec['manifest']:
            address = {'format': 'M02_PRIVATE_DISCOVERED_ADDRESS_V1', 'exactUrl': url, 'exactSha256': digest(url)}
            connection.execute('''INSERT INTO m02_discovery_addresses
                (project_id,request_id,request_version,exact_sha256,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s)''', (project_id, request['requestId'], request['requestVersion'],
                    address['exactSha256'], Jsonb(address), digest(address)))
        groups = set()
        grants = list(_current(connection, project_id, 'access'))
        for work in plan['work']:
            access = self._access(connection, project_id, request, work, request['createdAt'])
            url = self._exact_url(connection, project_id, request, work)
            require_exact_access(grants, request['manufacturer'], work, work, url, access, request['createdAt'])
            groups.add(access['read']['originGroup'])
        if len(groups) != 1:
            invalid('CATALOG_INDEX_BUILD_ORIGIN_GROUP')
