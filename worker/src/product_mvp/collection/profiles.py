"""Strict installation profiles for the bounded production HTTP composition.

The numbers here are the agreed ceilings, not defaults inferred from a host.
An installation may explicitly lower RESOURCE ceilings before activation.
"""
from __future__ import annotations

import copy
import json
from .authority import DEFAULTS
from .contracts import bounded_json, digest, fail, sha256, strict_integer
from .item_data import KEY as ITEM_REGISTRY, MATERIAL as ITEM_DATA, validate_registry as validate_item_registry

MIB = 1024 ** 2
GIB = 1024 ** 3
RESOURCE_CEILINGS = {
    'maxRows': 2000, 'navigationDepth': 4, 'productLinkDepth': 2, 'paginationPages': 5,
    'rowSearches': 6, 'rowCandidates': 30, 'rowHtmlMaterials': 12,
    'rowDocuments': 5, 'rowMediaFiles': 20, 'rowBrowserStates': 12,
    'rowRequests': 1000, 'rowBytes': 250 * MIB,
    'htmlBytes': 10 * MIB, 'pdfBytes': 50 * MIB, 'imageBytes': 20 * MIB,
    'rowDigitalPages': 100, 'rowHeavyPages': 40, 'rowOcrPages': 20,
    'requestRequestsCap': 100000, 'requestBytesCap': 20 * GIB,
    'requestHeavyPagesCap': 2000, 'requestOcrPagesCap': 500,
    'originConcurrentRequests': 2, 'globalConcurrentRequests': 8,
    'globalBrowserSessions': 2, 'globalHeavyJobs': 1,
    'global24hRequests': 200000, 'global24hBytes': 40 * GIB,
    'processMemoryBytes': 8 * GIB, 'heavyMemoryBytes': 4 * GIB,
    'temporaryBytes': 60 * GIB, 'logicalAttempts': 3, 'redirects': 5,
    'httpAttemptSeconds': 30, 'browserActionSeconds': 60, 'heavyJobSeconds': 300,
    'rowActiveSeconds': 600, 'rowWallSeconds': 1800,
    'requestWallSeconds': 86400, 'finalizationSeconds': 60,
}
COLLECTION = {
    'format': 'M02_HTTP_COLLECTION_POLICY_V1', 'methods': ['GET'],
    'goalMappingVersion': 1, 'sourceDiscovery': 'BOUNDED_PUBLIC_HTTP',
    'productionDispatch': True,
    'purposes': ['CANDIDATE_RESEARCH', 'PRODUCT', 'ROBOTS', 'SITEMAP', 'CATALOG', 'SEARCH'],
    'materialTypes': ['HTML', 'ROBOTS', 'SITEMAP'],
    'discoveryRoutes': ['PROVIDED_URL', 'PROVIDED_DOMAIN', 'DECLARED_GET_SEARCH', 'CATALOG', 'SITEMAP'],
    'robots': {'userAgent': 'ProductMVPCollector/1.0', 'policyVersion': 'RFC9309_V1',
               'failurePolicy': 'BLOCK', 'absenceStatuses': [404, 410],
               'denyStatuses': [401, 403], 'freshness': 'VALIDATE_EACH_REQUEST'},
}
FRESHNESS = {
    'format': 'M02_HTTP_FRESHNESS_POLICY_V1', 'requireCurrentProducer': True,
    'requireCurrentGrants': True, 'sameRequestReuse': 'VERIFIED_ORIGINAL_CAPTURE',
    'newRequestReuse': 'NETWORK_VALIDATION_REQUIRED', 'varyStarReuse': False,
    'noStoreCacheReuse': False, 'privateCacheReuse': False,
}
# Explicit installed policy for new MVP requests; legacy bodies remain intact.
FRESHNESS_FULL_GET_ONLY = {
    'format': 'M02_HTTP_FRESHNESS_POLICY_V2', 'requireCurrentProducer': True,
    'requireCurrentGrants': True, 'sameRequestReuse': 'VERIFIED_ORIGINAL_CAPTURE',
    'newRequestReuse': 'FULL_GET_ONLY', 'varyStarReuse': False,
    'noStoreCacheReuse': False, 'privateCacheReuse': False,
}
FRESHNESS_RETAINED_CAPTURE = {
    **FRESHNESS_FULL_GET_ONLY,
    'format': 'M02_HTTP_FRESHNESS_POLICY_V3',
    'newRequestReuse': 'VERIFIED_RETAINED_CAPTURE',
    'retainedCaptureMaxAgeSeconds': 7 * 86400,
}


def retained_capture_age(policy):
    seconds = policy.get('retainedCaptureMaxAgeSeconds')
    if (strict_integer(seconds, 1, FRESHNESS_RETAINED_CAPTURE['retainedCaptureMaxAgeSeconds'])
            and policy == FRESHNESS_RETAINED_CAPTURE | {'retainedCaptureMaxAgeSeconds': seconds}):
        return seconds
    return None
COLLECTION_ACQUISITION = copy.deepcopy(COLLECTION) | {
    'format':'M02_HTTP_COLLECTION_POLICY_V2','materialTypes':['HTML','ROBOTS','SITEMAP','PDF','IMAGE']}
COLLECTION_CATALOG = copy.deepcopy(COLLECTION_ACQUISITION) | {
    'format': 'M02_HTTP_COLLECTION_POLICY_V3',
    'catalog': {'pagePauseSeconds': 65},
    'materialTypes': ['HTML', 'ROBOTS', 'SITEMAP', 'PDF', 'IMAGE', 'CATALOG_JSON']}
# The only policy with a second method; grants bind it to exact item-data addresses.
COLLECTION_ITEM_DATA = copy.deepcopy(COLLECTION_ACQUISITION) | {
    'format': 'M02_HTTP_COLLECTION_POLICY_V4', 'methods': ['GET', 'POST'],
    'materialTypes': ['HTML', 'ROBOTS', 'SITEMAP', 'PDF', 'IMAGE', 'ITEM_JSON']}
DOCUMENT_CAPABILITIES=['HTTP_HTML_V1','DOCUMENT_INVENTORY','NATIVE_TEXT_V1','NATIVE_SIMPLE_TABLE_V1']
DOCUMENT_PURPOSE_POLICY={'format':'M02_DOCUMENT_PAGE_PURPOSE_POLICY_V1',
    'physicalHint':'TECHNICAL_CONTENT_WHEN_STRUCTURAL_GOAL','bookmark':'DOCUMENT_SEARCH',
    'index':'DOCUMENT_SEARCH','sequential':'DOCUMENT_SEARCH',
    'structuralGoalFields':['Weight','Length','Width','Height','Box Qty','Unit of Measure','Specification','Attributes','Accessories','Variants'],
    'nativePromotionSignals':['EXACT_REQUESTED_PART_TEXT','STRUCTURAL_GOAL_HEADING'],
    'signalsAreApplicabilityEvidence':False,'indexOnlyRequiresStructuralHeading':True}


def http_html_profiles(*, code_sha256, storage_root_id, dependencies_sha256, causal_policy=None):
    """Build reviewable configuration; this does not install or grant access."""
    result = {'COLLECTION': copy.deepcopy(COLLECTION),
        'RESOURCE': {'format': 'M02_RESOURCE_PROFILE_V1', **RESOURCE_CEILINGS,
            'originStartIntervalMilliseconds': 1000, 'retryPausesSeconds': [5, 20],
            'clockPolicyVersion': 'M02_DURABLE_CLOCK_V1',
            'availableCapabilities': ['HTTP_HTML_V1'], 'paidCalls': 0},
        'FRESHNESS': copy.deepcopy(FRESHNESS),
        'EXECUTOR': {'format': 'M02_HTTP_EXECUTOR_PROFILE_V1', 'executor': 'HTTP_HTML_V1',
            'enabled': True, 'productionDispatch': True, 'productionPublication': True,
            'codeSha256': code_sha256, 'dependenciesSha256': dependencies_sha256,
            'storageRootId': storage_root_id, 'capabilities': ['HTTP_HTML_V1'],
            'transport': 'PINNED_SINGLE_HOP_TLS_V1', 'leaseSeconds': 30,
            'heartbeatSeconds': 10, 'supervisor': 'FINITE_PROCESS_SOCKET_DEADLINE_V1'}}
    if causal_policy is not None:
        from .html_causal_policy import VERSION
        if causal_policy != VERSION: fail('UNSUPPORTED_CONFIGURATION', 'Unsupported causal policy.')
        result['COLLECTION']['causalPolicy'] = causal_policy
    return validate_profiles(result)


def http_acquisition_profiles(*, catalog=False, item_data=None, **kwargs):
    """Explicit new profile; historical V1 bodies/hashes remain unchanged."""
    profiles=http_html_profiles(**kwargs)
    selection = profiles['COLLECTION'].get('causalPolicy')
    if catalog and item_data: fail('UNSUPPORTED_CONFIGURATION', 'Catalog pages and item data need separate installations.')
    profiles['COLLECTION']=copy.deepcopy(COLLECTION_CATALOG if catalog else COLLECTION_ITEM_DATA if item_data else COLLECTION_ACQUISITION)
    if item_data: profiles['COLLECTION'][ITEM_REGISTRY] = copy.deepcopy(item_data)
    if selection is not None: profiles['COLLECTION']['causalPolicy'] = selection
    return validate_profiles(profiles)


def http_document_profiles(*,document_compositions,broker_installation_ref,
                          http_memory_bytes=2*GIB,document_memory_bytes=4*GIB,parent_memory_bytes=2*GIB,document_job_memory_bytes=GIB,**kwargs):
    """New explicit installed capability; no historical profile is rewritten."""
    profiles=http_acquisition_profiles(**kwargs)
    profiles['RESOURCE'].update(format='M02_RESOURCE_PROFILE_V2',availableCapabilities=DOCUMENT_CAPABILITIES[:],
        httpMemoryBytes=http_memory_bytes,documentMemoryBytes=document_memory_bytes,parentMemoryBytes=parent_memory_bytes,
        documentJobMemoryBytes=document_job_memory_bytes,
        documentAccountingPolicy='CONSERVATIVE_OCCUPIED_INTERVAL_V1')
    profiles['EXECUTOR'].update(format='M02_HTTP_DOCUMENT_EXECUTOR_PROFILE_V2',executor='HTTP_DOCUMENT_V2',
        capabilities=DOCUMENT_CAPABILITIES[:],documentCompositions=copy.deepcopy(document_compositions),
        brokerInstallationRef=copy.deepcopy(broker_installation_ref),documentPagePurposePolicy=copy.deepcopy(DOCUMENT_PURPOSE_POLICY))
    return validate_profiles(profiles)


def http_mvp_profiles(*, catalog=False, item_data=None, **kwargs):
    """Explicit new MVP recipe; full GET only, without installing any policy."""
    profiles = http_acquisition_profiles(catalog=catalog, item_data=item_data, **kwargs)
    profiles['FRESHNESS'] = copy.deepcopy(FRESHNESS_FULL_GET_ONLY)
    return validate_profiles(profiles)


def decode_profiles(data):
    """Decode before hashing so duplicate keys are rejected, including nested ones."""
    if not isinstance(data, (str, bytes)) or len(data) > 128000:
        fail('INVALID_CONFIGURATION', 'Configuration file exceeds its finite envelope.')
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                fail('DUPLICATE_JSON_KEY', 'Duplicate JSON configuration key.')
            result[key] = value
        return result
    try:
        return validate_profiles(json.loads(data, object_pairs_hook=unique,
            parse_constant=lambda _: fail('INVALID_CONFIGURATION', 'Nonfinite JSON number.')))
    except (ValueError, TypeError, RecursionError) as error:
        if hasattr(error, 'code'):
            raise
        fail('INVALID_CONFIGURATION', 'Configuration must be finite JSON.')


def validate_profiles(profiles):
    profiles = bounded_json(profiles, maximum=128000)
    if not isinstance(profiles, dict) or set(profiles) != set(DEFAULTS):
        fail('INVALID_CONFIGURATION', 'Supply all four configuration kinds.')
    if digest(profiles) == digest(DEFAULTS):
        return copy.deepcopy(profiles)
    from .html_causal_policy import VERSION as CAUSAL_VERSION
    known = (COLLECTION, COLLECTION_ACQUISITION, COLLECTION_CATALOG, COLLECTION_ITEM_DATA)
    supported = {digest(body) for body in known} | {digest(body | {'causalPolicy': CAUSAL_VERSION}) for body in known}
    collection = profiles['COLLECTION']
    from .search.profile_shape import KEY, validate_registry
    from .search.catalog_index_shape import KEY as CATALOG_INDEX, validate_catalog_value
    from .catalog_profile_shape import KEY as VERIFIED_CATALOG, validate_registry as validate_catalog_registry
    if isinstance(collection, dict) and VERIFIED_CATALOG in collection:
        registry = validate_catalog_registry(collection[VERIFIED_CATALOG], legacy_catalog=VERIFIED_CATALOG_FEED)
        search_hosts = set(validate_registry(collection[KEY])['entries']) if KEY in collection else set()
        index = collection.get(CATALOG_INDEX)
        if index is not None:
            validate_catalog_value(index)
        index_host = (index.get('origin', index.get('passport', {}).get('origin', ''))[8:]
            if index is not None else '')
        if 'CATALOG_JSON' not in collection.get('materialTypes', []):
            fail('INVALID_VERIFIED_CATALOG', 'An installed catalog requires the stock catalog capability.')
        if search_hosts.intersection(registry['entries']) or index_host in registry['entries']:
            fail('INVALID_VERIFIED_CATALOG', 'An installed catalog cannot replace another installed route.')
        collection = {key: value for key, value in collection.items() if key != VERIFIED_CATALOG}
    if isinstance(collection, dict) and CATALOG_INDEX in collection:
        validate_catalog_value(collection[CATALOG_INDEX])
        collection = {key: value for key, value in collection.items() if key != CATALOG_INDEX}
    if isinstance(collection, dict) and KEY in collection:
        validate_registry(collection[KEY])
        collection = {key: value for key, value in collection.items() if key != KEY}
    if isinstance(collection, dict) and (ITEM_REGISTRY in collection or ITEM_DATA in collection.get('materialTypes', [])):
        try:
            validate_item_registry(collection.get(ITEM_REGISTRY))
        except ValueError:
            fail('INVALID_VERIFIED_ITEM_DATA', 'Item data needs a closed human-verified site description.')
        if collection.get('materialTypes') != COLLECTION_ITEM_DATA['materialTypes']:
            fail('INVALID_VERIFIED_ITEM_DATA', 'An installed site description requires the item data capability.')
        collection = {key: value for key, value in collection.items() if key != ITEM_REGISTRY}
    retained_age = retained_capture_age(profiles['FRESHNESS']) if isinstance(profiles['FRESHNESS'], dict) else None
    if (digest(collection) not in supported or (retained_age is None
            and digest(profiles['FRESHNESS']) not in {digest(FRESHNESS), digest(FRESHNESS_FULL_GET_ONLY)})):
        fail('UNSUPPORTED_CONFIGURATION', 'Unsupported collection or freshness policy.')
    resource = profiles['RESOURCE']
    document=resource.get('format')=='M02_RESOURCE_PROFILE_V2'
    if document and retained_age is not None:
        fail('UNSUPPORTED_CONFIGURATION', 'Retained capture reuse requires the HTTP HTML executor.')
    fixed = {'format': 'M02_RESOURCE_PROFILE_V1', 'retryPausesSeconds': [5, 20],
        'clockPolicyVersion': 'M02_DURABLE_CLOCK_V1',
        'availableCapabilities': ['HTTP_HTML_V1'], 'paidCalls': 0}
    additional=set()
    if document:
        fixed.update(format='M02_RESOURCE_PROFILE_V2',availableCapabilities=DOCUMENT_CAPABILITIES[:],
            documentAccountingPolicy='CONSERVATIVE_OCCUPIED_INTERVAL_V1')
        additional={'httpMemoryBytes','documentMemoryBytes','parentMemoryBytes','documentJobMemoryBytes'}
    if (not isinstance(resource, dict) or set(resource) != set(RESOURCE_CEILINGS) | set(fixed) | {'originStartIntervalMilliseconds'} | additional
            or any(resource.get(k) != v or type(resource.get(k)) is not type(v) for k, v in fixed.items())):
        fail('INVALID_RESOURCE_PROFILE', 'Complete supported resource profile required.')
    for key, ceiling in RESOURCE_CEILINGS.items():
        if not strict_integer(resource[key], 1, ceiling):
            fail('INVALID_RESOURCE_PROFILE', 'Resource must be a positive integer within the agreed ceiling.', path=key)
    if resource['heavyMemoryBytes'] > resource['processMemoryBytes']:
        fail('INVALID_RESOURCE_PROFILE', 'A heavy job memory cap cannot exceed the entire process-tree cap.', path='heavyMemoryBytes')
    if document and (any(not strict_integer(resource[k],1,resource['processMemoryBytes']) for k in additional)
            or resource['httpMemoryBytes']+resource['documentMemoryBytes']+resource['parentMemoryBytes']>resource['processMemoryBytes']
            or resource['heavyMemoryBytes']>resource['documentMemoryBytes']
            or resource['documentJobMemoryBytes']>min(resource['documentMemoryBytes'],resource['heavyMemoryBytes'])):
        fail('INVALID_RESOURCE_PROFILE','Finite HTTP tree and document pool must fit one process memory envelope.')
    if not strict_integer(resource['originStartIntervalMilliseconds'], 1000, 86400000):
        fail('INVALID_RESOURCE_PROFILE', 'Origin starts must be at least one second apart.')
    if KEY in profiles['COLLECTION'] and resource['originStartIntervalMilliseconds'] < max(
            entry['passport']['effectiveIntervalMilliseconds']
            for entry in profiles['COLLECTION'][KEY]['entries'].values()):
        fail('INVALID_RESOURCE_PROFILE', 'Installed passport intervals must fit the explicit origin start policy.')
    if CATALOG_INDEX in profiles['COLLECTION'] and resource['originStartIntervalMilliseconds'] < 5050:
        fail('INVALID_RESOURCE_PROFILE', 'Catalog indexing requires at least 5050 ms between origin starts.')
    executor = profiles['EXECUTOR']
    expected = {'format': 'M02_HTTP_EXECUTOR_PROFILE_V1', 'executor': 'HTTP_HTML_V1',
        'enabled': True, 'productionDispatch': True, 'productionPublication': True,
        'capabilities': ['HTTP_HTML_V1'], 'transport': 'PINNED_SINGLE_HOP_TLS_V1',
        'leaseSeconds': 30, 'heartbeatSeconds': 10,
        'supervisor': 'FINITE_PROCESS_SOCKET_DEADLINE_V1'}
    executor_extra=set()
    if document:
        expected.update(format='M02_HTTP_DOCUMENT_EXECUTOR_PROFILE_V2',executor='HTTP_DOCUMENT_V2',capabilities=DOCUMENT_CAPABILITIES[:],
            documentPagePurposePolicy=DOCUMENT_PURPOSE_POLICY)
        executor_extra={'documentCompositions','brokerInstallationRef'}
    if (not isinstance(executor, dict) or set(executor) != set(expected) | {'codeSha256', 'dependenciesSha256', 'storageRootId'} | executor_extra
            or any(executor.get(k) != v or type(executor.get(k)) is not type(v) for k, v in expected.items())
            or not sha256(executor['codeSha256']) or not sha256(executor['dependenciesSha256'])
            or not isinstance(executor['storageRootId'], str) or not 1 <= len(executor['storageRootId']) <= 128):
        fail('INVALID_EXECUTOR_PROFILE', 'Pinned complete HTTP executor composition required.')
    if document:
        from .document_runtime_contract import validate_composition_manifest
        manifests=executor['documentCompositions']
        if not isinstance(manifests,dict) or set(manifests)!={'NATIVE_TEXT_V1','NATIVE_SIMPLE_TABLE_V1'}:
            fail('INVALID_EXECUTOR_PROFILE','Both explicit native manifests are required.')
        for capability,manifest in manifests.items():
            checked=validate_composition_manifest(manifest)
            if checked['capability']!=capability:fail('INVALID_EXECUTOR_PROFILE','Manifest capability mismatch.')
        ref=executor['brokerInstallationRef']
        if not isinstance(ref,dict) or set(ref)!={'id','sha256'} or not isinstance(ref['id'],str) or not sha256(ref['sha256']):
            fail('INVALID_EXECUTOR_PROFILE','Pinned installed broker descriptor reference required.')
    return copy.deepcopy(profiles)


def effective_limits(resource, row_count):
    if not strict_integer(row_count, 1, resource['maxRows']):
        fail('INVALID_ROW_COUNT', 'Selected row count exceeds the installed profile.')
    return copy.deepcopy(resource) | {
        'requestRequests': min(resource['rowRequests'] * row_count, resource['requestRequestsCap']),
        'requestBytes': min(resource['rowBytes'] * row_count, resource['requestBytesCap']),
        'requestHeavyPages': min(resource['rowHeavyPages'] * row_count, resource['requestHeavyPagesCap']),
        'requestOcrPages': min(resource['rowOcrPages'] * row_count, resource['requestOcrPagesCap'])}


def check_deployment(resource, *, memory_bytes, temporary_bytes, retained_headroom_bytes,parent_partition=None):
    """Supervisor supplied measurements; no I/O while SQL authority is locked."""
    required=resource['httpMemoryBytes']+resource['parentMemoryBytes'] if resource.get('format')=='M02_RESOURCE_PROFILE_V2' else resource['processMemoryBytes']
    if parent_partition is not None:
        from .document_execution_model import validate_resource_partition
        partition=validate_resource_partition(parent_partition)
        required=partition['httpMemoryBytes']+partition['parentMemoryBytes']
    if (not strict_integer(memory_bytes, required)
            or not strict_integer(temporary_bytes, resource['temporaryBytes'])
            or not strict_integer(retained_headroom_bytes, resource['htmlBytes'])):
        fail('DEPLOYMENT_CAPACITY_UNAVAILABLE', 'Install a narrower profile or supply the required capacity.', 503)

# Installation-owned, human-reviewed only. No template inference or default maker.
VERIFIED_SITE_SEARCH: dict[str, dict] = {}

# Owner approval enables only registry discovery. Explicit installed capability,
# current READ/ARCHIVE grants and robots remain mandatory for every request.
VERIFIED_CATALOG_FEED = {
    'merrillmfg.com': {
        'template': 'https://merrillmfg.com/products.json?limit=250&page={page}',
        'format': 'SHOPIFY_PRODUCTS_JSON_V1', 'maxPages': 20,
        'verifiedBy': 'owner', 'verifiedAt': '2026-11-05',
        'note': 'Owner approved 05.11.2026; retained captures 09.09.2026: 3 pages, 630 products',
    },
}

# Parser selection is installation-owned and keyed only by trusted final host.
# This grants neither HTTP access nor approval of any extracted claim.
SITE_PARSERS = {'merrillmfg.com': 'MERRILL_SHOPIFY_V1'}


def site_search_url(host, part, *, registry=None):
    from datetime import date
    from urllib.parse import quote, urlsplit
    from .http_transport import validate_url
    registry = VERIFIED_SITE_SEARCH if registry is None else registry
    normalized = validate_url('https://' + host + '/').host
    entry = registry.get(normalized)
    if entry is None:
        return None
    template = entry.get('template', '')
    if (entry.get('method') != 'GET' or not entry.get('verifiedBy') or not entry.get('note')
            or not isinstance(template,str) or template.count('{part}') != 1
            or '{' in template.replace('{part}','') or '}' in template.replace('{part}','')
            or not isinstance(part,str) or not part or len(part)>2048):
        fail('INVALID_VERIFIED_SITE_SEARCH', 'A human-verified GET template with one part placeholder is required.')
    try:
        if date.fromisoformat(entry['verifiedAt']).isoformat()!=entry['verifiedAt']:
            raise ValueError('Noncanonical verification date')
    except (ValueError, KeyError, TypeError):
        fail('INVALID_VERIFIED_SITE_SEARCH', 'A verification date is required.')
    url = template.replace('{part}',quote(part,safe=''))
    checked = validate_url(url)
    if checked.host != normalized or '{part}' not in urlsplit(template).query:
        fail('INVALID_VERIFIED_SITE_SEARCH', 'The exact official host and query placeholder are required.')
    return url
