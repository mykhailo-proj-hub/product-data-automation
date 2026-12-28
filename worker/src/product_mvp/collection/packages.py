"""Pure, content-addressed M02 material manifests. No field decisions live here.

The builder consumes admitted database envelopes and verified retained artifacts.
File verification is deliberately a separate stage: callers must close their SQL
transaction before reading files and re-admit the unchanged source afterwards.
"""
from __future__ import annotations

from .preflight_denial import verified_denial

import hashlib
import json
import time
import re
from .contracts import SERIALIZATION, CollectionError, digest, fail, sha256, strict_integer
from .blobs import BlobRef, BlobError
from .html_extract import CHANNELS, VERSION_PAIRS
from .sources import utc
from . import discovery_input as discovery_inputs
from .item_data import MATERIAL as ITEM_DATA, VERSION as ITEM_DATA_VERSION, method_for, valid_body_ref, validate_item
from .material_status import ACQUIRED_MATERIAL_STATUSES

SOURCE_VALUES = frozenset({'rawProperties', 'rawAttributes', 'attributes', 'rawEvidence',
                          'rawValue', 'rawText', 'rawLabel', 'rawUnit', 'directText'})


def check_finalization_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        fail('PACKAGE_FINALIZATION_TIMEOUT', 'Finite package finalization deadline exceeded.', 503)


def retained_json_ref(request, kind, pointer, value):
    """Controlled SQL reference; exact private JSON is never a public projection."""
    return {'format': 'M02_RETAINED_JSON_REF_V1', 'kind': kind,
        'projectId': request['projectId'], 'requestId': request['requestId'],
        'requestVersion': request['requestVersion'], 'pointer': pointer,
        'sha256': digest(value), 'serialization': SERIALIZATION, 'access': 'RESTRICTED'}


def safe_locator(value):
    # Source JSON pointer names can themselves contain a secret address. Keep
    # their exact value in the extraction and expose only its digest here.
    projected = {key: value[key] for key in ('captureSha256', 'inputSha256', 'inputRepresentation',
        'domVersion', 'nodeId', 'offsetUnit', 'start', 'startTagEnd', 'end', 'endStatus') if key in value}
    for name in ('path', 'propertyPointer', 'attribute'):
        if name in value:
            projected[name+'Sha256'] = digest(value[name])
    return projected


def safe_gap(value):
    return {key: value[key] for key in ('code', 'scope', 'workId', 'state', 'goalId', 'captureId', 'proposalId')
            if key in value} | ({'locator': safe_locator(value['locator'])} if isinstance(value.get('locator'), dict) else {})


def extraction_projection(extraction, extraction_ref):
    if extraction is None:
        return None
    if extraction.get('format') == 'M02_CATALOG_PAGE_V1':
        return {'version': extraction['format'], 'restrictedRef': extraction_ref,
            'channels': {'discovery': {'state': 'PARTIAL', 'scope': 'CATALOG',
                'remainingDependencies': ['COMPLETE_FEED_VALIDATION', 'CHILD_ACQUISITION']}},
            'pageNumber': extraction['pageNumber'], 'productCount': extraction['productCount'],
            'descriptorSha256': extraction['descriptorSha256'], 'bodySha256': extraction['bodySha256'],
            'observations': [], 'gaps': [safe_gap(g) for g in extraction['gaps']],
            'approvalStatus': 'NOT_EVALUATED', 'applicabilityStatus': 'NOT_EVALUATED'}
    if extraction.get('format') == ITEM_DATA_VERSION:
        return {'version': extraction['format'], 'restrictedRef': extraction_ref,
            'channels': {'structured': {'state': 'COMPLETE' if not extraction['gaps'] else 'PARTIAL', 'scope': 'ITEM_DATA'}},
            'bodySha256': extraction['bodySha256'], 'specificationCount': len(extraction['specifications']),
            'observations': [], 'gaps': [safe_gap(g) for g in extraction['gaps']],
            'approvalStatus': 'NOT_EVALUATED', 'applicabilityStatus': 'NOT_EVALUATED'}
    if extraction.get('format') == 'M02_SITEMAP_PROPOSALS_V1':
        return {'version': extraction['format'], 'restrictedRef': extraction_ref,
            'channels': {'discovery': {'state': 'PARTIAL', 'scope': 'SITEMAP',
                'linkProposalIds': [p['proposalId'] for p in extraction['linkProposals']],
                'remainingDependencies': ['DISCOVERY_EXPANSION', 'CHILD_ACQUISITION']}},
            'observations': [], 'gaps': [safe_gap(g) for g in extraction['gaps']],
            'approvalStatus': 'NOT_EVALUATED', 'applicabilityStatus': 'NOT_EVALUATED'}
    return {'version': extraction['version'], 'restrictedRef': extraction_ref,
        'channels': {name: {key: channel[key] for key in ('state', 'scope', 'observationIds',
            'structuredObjectIds', 'tableIds', 'linkProposalIds', 'remainingDependencies') if key in channel}
            for name, channel in extraction['channels'].items()},
        'observations': [{key: observation[key] for key in ('observationId', 'channel', 'method', 'structuralStatus')
                          if key in observation} | {'locator': safe_locator(observation['locator'])}
                         for observation in extraction['observations']],
        'gaps': [safe_gap(gap) for gap in extraction['gaps']],
        'approvalStatus': 'NOT_EVALUATED', 'applicabilityStatus': 'NOT_EVALUATED'}


def capture_projection(response):
    keys = ('format', 'responseId', 'projectId', 'requestId', 'requestVersion', 'requestFingerprint',
        'workId', 'assignmentGeneration', 'attemptId', 'reservationRef', 'acquiredAt', 'acquisitionKey',
        'method', 'status', 'responseHeadersRef', 'bodyAbsentReason', 'rawBlob', 'decodedBlob',
        'bodyComplete', 'transferredBytes', 'expandedBytes', 'validationRequired', 'declaredType',
        'contentEncoding', 'elapsedMilliseconds', 'extractionRef', 'intendedMaterialClass',
        'detectedType', 'materialStatus', 'readComplete', 'effectiveEncodedByteLimit', 'imageMetadata')
    declared = response['declaredType']
    encoding = response['contentEncoding']
    role = response.get('sourceRoleRef') or {}
    return {key: response[key] for key in keys if key in response} | {
        'requestedAddress': {key: response['requestedAddress'][key] for key in ('exactSha256', 'restrictedRef')},
        'finalAddress': {key: response['finalAddress'][key] for key in ('exactSha256', 'restrictedRef')},
        'grantBindingSha256': digest(response['grantRef']),
        'sourceRoleBindingSha256': digest(response['sourceRoleRef']),
        'sourceRole': {key: role[key] for key in ('role', 'status', 'productIdentity', 'reasonCode') if key in role},
        'declaredType': declared if re.fullmatch(r'[a-z0-9.+-]+/[a-z0-9.+-]+', declared) else 'UNRECOGNIZED',
        'declaredTypeSha256': digest(declared),
        'contentEncoding': encoding if encoding in {'', 'identity', 'gzip', 'deflate', 'br'} else 'UNSUPPORTED',
        'contentEncodingSha256': digest(encoding),
        'gaps': [safe_gap(gap) for gap in response['gaps']]}


def validate_capture(response, request):
    required = {'format', 'responseId', 'projectId', 'requestId', 'requestVersion', 'requestFingerprint',
        'workId', 'assignmentGeneration', 'attemptId', 'reservationRef', 'acquiredAt', 'acquisitionKey',
        'acquisitionIdentity', 'method', 'requestedAddress', 'finalAddress', 'status', 'connectedIp',
        'responseHeadersRef', 'redirectProposal', 'redirectChain', 'grantRef', 'sourceRoleRef',
        'bodyAbsentReason', 'rawBlob', 'bodyComplete', 'transferredBytes', 'expandedBytes',
        'validationRequired', 'gaps', 'declaredType', 'contentEncoding', 'elapsedMilliseconds', 'extractionRef'}
    if (not required <= set(response) or response.get('format') != 'M02_HTTP_RESPONSE_V1'
            or not strict_integer(response.get('status'), 100, 599)
            or not strict_integer(response.get('assignmentGeneration'), 1)
            or any(not strict_integer(response.get(key)) for key in
                   ('transferredBytes', 'expandedBytes', 'elapsedMilliseconds'))
            or response.get('method') != method_for(response.get('intendedMaterialClass')) or not isinstance(response.get('gaps'), list)
            or any(not isinstance(response.get(key), str) for key in ('declaredType', 'contentEncoding'))
            or not isinstance(response.get('redirectChain'), list)):
        fail('PACKAGE_CAPTURE_INVALID', 'Complete typed capture provenance is required.')
    utc(response['acquiredAt'])
    key = response['acquisitionIdentity']
    acquisition_required = {'format', 'method', 'requestedAddress', 'body', 'representationHeadersRef',
        'language', 'region', 'accessDomainHash', 'grantRef', 'collectionPolicyRef', 'transportCompositionRef'}
    if (not isinstance(key, dict) or not acquisition_required <= set(key) or digest(key) != response['acquisitionKey']
            or key.get('format') != 'M02_ACQUISITION_KEY_V1'
            or key.get('method') != response['method'] or not (valid_body_ref(key.get('body')) if response['method'] == 'POST' else key.get('body') == {'kind': 'NONE'})
            or key.get('requestedAddress') != response['requestedAddress']
            or key.get('collectionPolicyRef') != request['collectionPolicyRef']
            or key.get('grantRef') != response['grantRef']):
        fail('PACKAGE_ACQUISITION_INVALID', 'Capture acquisition identity is incomplete or inconsistent.')
    if response['rawBlob'] is None:
        if (not isinstance(response['bodyAbsentReason'], str) or not response['bodyAbsentReason']
                or response['bodyComplete'] is not None or response.get('decodedBlob') or response['extractionRef']):
            fail('PACKAGE_CAPTURE_INVALID', 'Absent bytes require an explicit reason and no derived observations.')
    elif type(response['bodyComplete']) is not bool or response['bodyAbsentReason'] is not None:
        fail('PACKAGE_CAPTURE_INVALID', 'Retained body completeness must be explicit.')
    if (type(response['validationRequired']) is not bool
            or response['validationRequired'] != (response['status'] == 304)):
        fail('PACKAGE_CAPTURE_INVALID', '304 is a validation event, never new body evidence.')
    if response['extractionRef'] and (response['bodyComplete'] is not True or not 200 <= response['status'] < 300):
        fail('PACKAGE_CAPTURE_INVALID', 'Incomplete or unsuccessful bodies cannot assert an extraction.')
    for address in (response['requestedAddress'], response['finalAddress']):
        if (not isinstance(address, dict) or not sha256(address.get('exactSha256'))
                or not address.get('restrictedRef')):
            fail('PACKAGE_CAPTURE_INVALID', 'Exact addresses require retained controlled references.')
    expected_refs = [response['responseHeadersRef'], key['representationHeadersRef'],
        response['requestedAddress']['restrictedRef'], response['finalAddress']['restrictedRef']]
    expected_refs.extend(response[name] for name in ('rawBlob', 'decodedBlob', 'extractionRef') if response.get(name))
    if any(not isinstance(ref, dict) or ref.get('format') != 'M02_BLOB_REF_V1' for ref in expected_refs):
        fail('PACKAGE_BLOB_REFERENCE_INVALID', 'Capture evidence requires typed retained references.')
    if not sha256(key['accessDomainHash']):
        fail('PACKAGE_ACCESS_DOMAIN_MISMATCH', 'Acquisition must bind its access domain.')
    if any(ref['accessDomainHash'] != key['accessDomainHash'] for ref in expected_refs):
        fail('PACKAGE_ACCESS_DOMAIN_MISMATCH', 'Acquisition evidence spans different access domains.')
    return response


def contract_json(value, *, maximum=256_000_000):
    """Reject coercible Python values before canonical serialization."""
    stack = [(value, 0)]
    count = 0
    while stack:
        item, depth = stack.pop()
        count += 1
        if count > 2_000_000 or depth > 96:
            fail('PACKAGE_JSON_LIMIT', 'Package structure exceeds its finite limit.')
        if type(item) is dict:
            if any(type(key) is not str for key in item):
                fail('PACKAGE_JSON_INVALID', 'Package object keys must be strings.')
            stack.extend((child, depth+1) for child in item.values())
        elif type(item) is list:
            stack.extend((child, depth+1) for child in item)
        elif item is not None and type(item) not in (str, int, bool):
            fail('PACKAGE_JSON_INVALID', 'Contract values require strings, integers, booleans or null.')
    try:
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False).encode('utf8')
    except (ValueError, UnicodeError, TypeError, RecursionError):
        fail('PACKAGE_JSON_INVALID', 'Package must contain finite Unicode JSON.')
    if len(raw) > maximum:
        fail('PACKAGE_JSON_LIMIT', 'Package exceeds its finite serialization limit.')
    return value


def decode_artifact(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                fail('PACKAGE_ARTIFACT_INVALID', 'Duplicate JSON keys in retained artifact.')
            result[key] = value
        return result
    def invalid(_):
        fail('PACKAGE_ARTIFACT_INVALID', 'Nonfinite retained JSON value.')
    try:
        result = json.loads(raw.decode('utf8'), object_pairs_hook=pairs, parse_constant=invalid)
    except (ValueError, UnicodeError, RecursionError):
        fail('PACKAGE_ARTIFACT_INVALID', 'Retained artifact is invalid JSON.')
    return contract_json(result)


def blob_references(value):
    """Return the complete distinct controlled-file closure of an envelope."""
    found, stack = {}, [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if item.get('format') == 'M02_BLOB_REF_V1':
                if (set(item) != {'format', 'sha256', 'sizeBytes', 'accessDomainHash', 'storageKey'}
                        or not sha256(item['sha256']) or not sha256(item['accessDomainHash'])
                        or not strict_integer(item['sizeBytes'], 0, 20*1024**3)):
                    fail('PACKAGE_BLOB_REFERENCE_INVALID', 'Invalid retained blob reference.')
                ref = BlobRef(item['sha256'], item['sizeBytes'], item['accessDomainHash'])
                if ref.storage_key != item['storageKey']:
                    fail('PACKAGE_BLOB_REFERENCE_INVALID', 'Blob storage identity is inconsistent.')
                identity = (ref.access_domain_hash, ref.sha256)
                if identity in found and found[identity] != item:
                    fail('PACKAGE_BLOB_REFERENCE_INVALID', 'Conflicting retained blob sizes.')
                found[identity] = item
            else:
                stack.extend(value for key, value in item.items() if key not in SOURCE_VALUES)
        elif isinstance(item, list):
            stack.extend(item)
    return [found[key] for key in sorted(found)]


def validate_extraction(extraction, response):
    """Validate locators and every typed internal reference, including tables."""
    contract_json(extraction)
    original, decoded = response.get('rawBlob'), response.get('decodedBlob') or response.get('rawBlob')
    if extraction.get('format') == 'M02_CATALOG_PAGE_V1':
        from .catalog import validate_page, feed_id
        validate_page(extraction)
        context = extraction.get('sourceContext', {})
        if (not original or not decoded or response.get('intendedMaterialClass') != 'CATALOG_JSON'
                or response.get('declaredType') != 'application/json' or response.get('status') != 200
                or response.get('bodyComplete') is not True
                or extraction.get('captureId') != response.get('responseId')
                or extraction.get('captureOriginalSha256') != original['sha256']
                or extraction['bodySha256'] != decoded['sha256']
                or extraction.get('compositionRef') != response['acquisitionIdentity']['transportCompositionRef']
                or context != {'kind': 'CATALOG', 'feedId': feed_id({'fingerprint': response['requestFingerprint']}, extraction['descriptor']),
                    'descriptorSha256': extraction['descriptorSha256'], 'pageNumber': extraction['pageNumber']}
                or extraction['pageAddressSha256'] != response['requestedAddress']['exactSha256']
                or extraction['pageAddressSha256'] != response['finalAddress']['exactSha256']):
            fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Catalog artifact lacks exact retained capture/page/context closure.')
        return extraction
    if extraction.get('format') == ITEM_DATA_VERSION:
        try:
            validate_item(extraction, response['acquisitionIdentity']['body'])
        except (ValueError, TypeError, AttributeError, KeyError):
            fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Item data artifact is invalid.')
        if (not original or not decoded or response.get('intendedMaterialClass') != ITEM_DATA
                or response.get('declaredType') != 'application/json' or response.get('status') != 200
                or response.get('bodyComplete') is not True or extraction['captureId'] != response.get('responseId')
                or extraction['captureOriginalSha256'] != original['sha256'] or extraction['bodySha256'] != decoded['sha256']
                or extraction['compositionRef'] != response['acquisitionIdentity']['transportCompositionRef']
                or extraction['addressSha256'] != response['requestedAddress']['exactSha256']
                or extraction['addressSha256'] != response['finalAddress']['exactSha256']):
            fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Item data lacks exact retained capture/address closure.')
        return extraction
    if extraction.get('format') == 'M02_SITEMAP_PROPOSALS_V1':
        if (not original or not decoded or extraction.get('captureId') != response.get('responseId')
                or extraction.get('captureOriginalSha256') != original['sha256']
                or extraction.get('bodySha256') != decoded['sha256']
                or extraction.get('compositionRef') != response['acquisitionIdentity']['transportCompositionRef']
                or not extraction.get('sourceContext') or extraction.get('discoveryComplete') is not False
                or extraction.get('remainingUnknown') is not True
                or not isinstance(extraction.get('linkProposals'), list)
                or not isinstance(extraction.get('gaps'), list)
                or not strict_integer(extraction.get('examinedEntries'))):
            fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Sitemap proposals lack exact retained capture/context closure.')
        ids = set()
        from .discovery import split_address
        for proposal in extraction['linkProposals']:
            locator = proposal.get('locator') or {}
            try:
                address, anchor = split_address(proposal.get('resolvedUrl'))
            except (ValueError, TypeError):
                fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Sitemap proposal has invalid retained address.')
            if (anchor is not None or not strict_integer(locator.get('entryOrdinal'), 1, extraction['examinedEntries'])
                    or locator.get('xmlPath') not in {'/urlset/url/loc', '/sitemapindex/sitemap/loc'}
                    or proposal.get('addressRef', {}).get('exactSha256') != digest(address)
                    or proposal.get('proposalId') != digest({'sitemap': extraction['sitemapAddressSha256'],
                        'locator': locator, 'address': digest(address)})
                    or proposal['proposalId'] in ids):
                fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Sitemap proposal has invalid address/locator lineage.')
            ids.add(proposal['proposalId'])
        return extraction
    if (not original or not decoded or (extraction.get('version'), extraction.get('dom', {}).get('version')) not in VERSION_PAIRS
            or extraction.get('captureOriginalSha256') != original['sha256']
            or extraction.get('bodySha256') != decoded['sha256']
            or extraction.get('captureRef', {}).get('captureId') != response.get('responseId')
            or extraction.get('compositionRef') != response.get('acquisitionIdentity', {}).get('transportCompositionRef')
            or extraction.get('approvalStatus') != 'NOT_EVALUATED'
            or extraction.get('applicabilityStatus') != 'NOT_EVALUATED'):
        fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Extraction does not close over its exact admitted capture.')
    groups = {'observationId': extraction.get('observations'), 'objectId': extraction.get('structuredObjects'),
        'tableId': extraction.get('tables'), 'proposalId': extraction.get('linkProposals'),
        'nodeId': extraction.get('dom', {}).get('nodes')}
    ids = {}
    for key, values in groups.items():
        if not isinstance(values, list) or any(not isinstance(v, dict) or key not in v for v in values):
            fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Extraction identity collection is absent.')
        keys = [v[key] for v in values]
        if any(type(k) not in (str, int) for k in keys) or len(set(keys)) != len(keys):
            fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Duplicate extraction identity.')
        ids[key] = set(keys)
    cells = [cell for table in extraction['tables'] for cell in table.get('cells', [])]
    ids['cellId'] = {cell['cellId'] for cell in cells}
    if len(ids['cellId']) != len(cells):
        fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Duplicate table cell identity.')
    channels = extraction.get('channels')
    if not isinstance(channels, dict) or set(channels) != set(CHANNELS):
        fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Every independent extraction channel is required.')
    reference_keys = {'observationIds': 'observationId', 'structuredObjectIds': 'objectId',
        'tableIds': 'tableId', 'linkProposalIds': 'proposalId', 'headerCellIds': 'cellId',
        'childNodeIds': 'nodeId'}
    scalar_refs = {'parentObjectId': 'objectId', 'fromObjectId': 'objectId', 'toObjectId': 'objectId',
        'structuredObjectId': 'objectId', 'parentNodeId': 'nodeId'}
    stack = [extraction]
    nodes = {n['nodeId']: n for n in extraction['dom']['nodes']}
    from .html_causal_policy import VERSION as CAUSAL_VERSION, binding, eligible_final_url
    selection = response.get('acquisitionIdentity', {})
    configured = 'causalPolicy' in selection
    final_url = extraction.get('captureRef', {}).get('sourceUrl')
    if configured:
        final = response.get('finalAddress', {})
        if (selection['causalPolicy'] != CAUSAL_VERSION or not isinstance(final_url,str)
                or hashlib.sha256(final_url.encode('utf8')).hexdigest() != final.get('exactSha256')
                or final.get('syntaxStatus') != 'ABSOLUTE'):
            fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Configured profile must bind the exact safe final response URL.')
    has_policy = configured and eligible_final_url(final_url)
    if (has_policy != ('causalPolicy' in extraction) or has_policy != ('htmlCausalPolicy' in extraction)
            or has_policy and extraction['causalPolicy'] != CAUSAL_VERSION):
        fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Applied profile must agree with the configured selection and final URL.')
    decision = extraction.get('htmlCausalPolicy')
    if has_policy:
        required = {'version','sourceBinding','guards','gapDecisions','identitySafe','reasons',
            'productNodeId','effectiveCompleteNodeIds','valueHoldSpans'}
        if (not isinstance(decision, dict) or set(decision) != required
                or decision['version'] != CAUSAL_VERSION or decision['sourceBinding'] != binding(extraction)
                or type(decision['identitySafe']) is not bool or len(json.dumps(decision).encode('utf8')) > 1024*1024):
            fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Invalid writer decision or source binding.')
        for name, maximum in (('guards',128),('gapDecisions',2048),('reasons',128),
                              ('effectiveCompleteNodeIds',512),('valueHoldSpans',128)):
            if not isinstance(decision[name], list) or len(decision[name]) > maximum:
                fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Causal decision array exceeds its bound.')
        if any(not isinstance(reason,str) or not 1 <= len(reason) <= 128 for reason in decision['reasons']):
            fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Invalid causal reason.')
        if decision['identitySafe'] and (decision['reasons'] or decision['guards']):
            fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Safe identity cannot contain a veto.')
        root = decision['productNodeId']
        products = [o['locator']['nodeId'] for o in extraction['structuredObjects'] if o.get('channel') == 'microdata'
            and set((o.get('rawAttributes', {}).get('itemtype') or '').split()) & {'http://schema.org/Product','https://schema.org/Product'}]
        if (root is not None and (type(root) is not int or root not in nodes)
                or decision['identitySafe'] and products != [root]):
            fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Decision root differs from the single captured Product.')
        complete = decision['effectiveCompleteNodeIds']
        if len(set(complete)) != len(complete) or any(type(nid) is not int or nid not in nodes for nid in complete):
            fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Invalid effective completeness identities.')
        maximum = nodes.get(0, {}).get('locator', {}).get('end', decoded['sizeBytes'])
        for span in decision['valueHoldSpans']:
            if (not isinstance(span, dict) or set(span) != {'start','end','node','reason'}
                    or type(span['node']) is not int or span['node'] not in nodes
                    or not strict_integer(span['start']) or not strict_integer(span['end'])
                    or not 0 <= span['start'] <= span['end'] <= maximum
                    or span['start'] != nodes[span['node']]['locator']['start']
                    or span['end'] != nodes[span['node']]['locator']['end']
                    or not isinstance(span['reason'],str) or not 1 <= len(span['reason']) <= 128):
                fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Invalid value quarantine range.')
        ordinals = set()
        for item in decision['gapDecisions']:
            if (not isinstance(item,dict) or set(item) != {'gapIndex','code','offset','decision','reason'}
                    or not strict_integer(item['gapIndex'],0,len(extraction['gaps'])-1)
                    or item['gapIndex'] in ordinals or item['decision'] not in {'MATERIAL','NONMATERIAL'}
                    or not strict_integer(item['offset'],0,maximum)
                    or not isinstance(item['reason'],str) or not 1 <= len(item['reason']) <= 128):
                fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Invalid exact gap decision.')
            gap = extraction['gaps'][item['gapIndex']]
            if item['code'] != gap.get('code') or item['offset'] != gap.get('offset'):
                fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Gap decision differs from its original event.')
            ordinals.add(item['gapIndex'])
        if decision['identitySafe'] and (ordinals != {i for i,gap in enumerate(extraction['gaps'])
                if gap.get('code') in {'DUPLICATE_HTML_ATTRIBUTE','UNMATCHED_END_TAG','IMPLICIT_END_REPAIR'}}
                or any(item['decision'] != 'NONMATERIAL' for item in decision['gapDecisions'])):
            fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Safe identity requires an exact decision for every repair.')
        for guard in decision['guards']:
            if (not isinstance(guard,dict) or set(guard) != {'code','node'}
                    or not isinstance(guard['code'],str) or not 1 <= len(guard['code']) <= 128
                    or guard['node'] is not None and (type(guard['node']) is not int or guard['node'] not in nodes)):
                fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Invalid bounded causal guard.')
    for node in nodes.values():
        if 'synthetic' in node and (not has_policy or node['synthetic'] != 'RAW_END_TAG_TEXT_BOUNDARY'
                or node.get('tag') not in {'br','p'} or node.get('attributes') or node.get('directText')
                or node.get('childNodeIds') or node['locator']['endStatus'] != 'SYNTHETIC_TEXT_BOUNDARY'):
            fail('PACKAGE_CAUSAL_POLICY_INVALID', 'Synthetic boundaries cannot carry identity or content.')
    from .jsonld_media import image_records, KIND as JSONLD_IMAGE_KIND, VERSION as JSONLD_MEDIA_VERSION
    # Reconstruct only from the bounded model; no caller flags, second JSON
    # parse or relaxed ordinary locator whitelist can authorize a typed edge.
    try:
        image_leaves = {digest(image['locator']): image for image in image_records(extraction)[0]}
    except (KeyError, TypeError, ValueError, AttributeError):
        fail('PACKAGE_LOCATOR_INVALID', 'Malformed structured image source model.')
    objects = {obj['objectId']: obj for obj in extraction['structuredObjects']}
    for link in extraction['linkProposals']:
        if link.get('locator', {}).get('kind') == JSONLD_IMAGE_KIND:
            leaf = image_leaves.get(digest(link['locator']))
            if (not leaf or link.get('rawUrl') != leaf['rawUrl'] or link.get('resolvedUrl') != leaf['rawUrl']
                    or link.get('kind') != 'media_links' or link.get('materialClass') != 'IMAGE'):
                fail('PACKAGE_LOCATOR_INVALID', 'Structured image target differs from its literal leaf.')
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if 'captureSha256' in item:
                node = nodes.get(item.get('nodeId'))
                anchor = node.get('locator', {}) if node else {}
                boundaries = ('start', 'startTagEnd', 'end', 'endStatus', 'offsetUnit',
                              'domVersion', 'inputRepresentation')
                locator_keys = {'captureSha256', 'inputSha256', 'inputRepresentation', 'domVersion',
                    'path', 'nodeId', 'offsetUnit', 'start', 'startTagEnd', 'end', 'endStatus',
                    'attribute', 'propertyPointer'}
                if item.get('kind') == JSONLD_IMAGE_KIND:
                    owner = objects.get(item.get('ownerObjectId'), {})
                    if (extraction.get('jsonldMediaVersion') != JSONLD_MEDIA_VERSION
                            or digest(item) not in image_leaves or owner.get('channel') != 'jsonld'
                            or owner.get('locator', {}).get('nodeId') != item.get('nodeId')
                            or not node or node.get('tag') != 'script'
                            or str(node.get('attributes', {}).get('type', '')).split(';')[0].strip().lower()
                                != 'application/ld+json'):
                        fail('PACKAGE_LOCATOR_INVALID', 'Structured image owner/leaf does not close over its script.')
                    locator_keys |= {'kind', 'ownerObjectId', 'ownerPointer', 'skuPointer', 'ownerSku'}
                if (item.get('captureSha256') != original['sha256'] or item.get('inputSha256') != decoded['sha256']
                        or not node or item.get('path') != anchor.get('path')
                        or set(item)-locator_keys or not strict_integer(item.get('nodeId'))
                        or not strict_integer(item.get('start')) or not strict_integer(item.get('end'))
                        or not strict_integer(item.get('startTagEnd'))
                        or not 0 <= item['start'] <= item['startTagEnd'] <= item['end'] <= decoded['sizeBytes']
                        or any(item.get(key) != anchor.get(key) for key in boundaries)
                        or item.get('offsetUnit') != 'DECODED_UNICODE_CHARACTER'
                        or item.get('domVersion') != extraction['dom']['version']):
                    fail('PACKAGE_LOCATOR_INVALID', 'Source locator does not close over the retained DOM and bytes.')
                # V1 supports an entire retained node, an attribute selector or
                # an RFC6901 property selector. No implicit substring ranges.
                if ('attribute' in item and (not isinstance(item['attribute'], str) or not item['attribute'])
                        or 'propertyPointer' in item and (not isinstance(item['propertyPointer'], str)
                            or item['propertyPointer'] and not item['propertyPointer'].startswith('/')
                            or re.search(r'~(?![01])', item['propertyPointer']))):
                    fail('PACKAGE_LOCATOR_INVALID', 'Unsupported retained-node selector.')
            for key, kind in reference_keys.items():
                if key in item and (not isinstance(item[key], list) or any(v not in ids[kind] for v in item[key])):
                    fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Dangling extraction list reference.', path=key)
            for key, kind in scalar_refs.items():
                if item.get(key) is not None and item[key] not in ids[kind]:
                    fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Dangling extraction object reference.', path=key)
            # These are identities on records and references on observations.
            for key in ('tableId', 'cellId', 'proposalId'):
                if key in item and item[key] not in ids[key]:
                    fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Dangling extraction reference.', path=key)
            # Source dictionaries may legally contain keys such as tableId or
            # captureSha256. Only our typed structure owns reference semantics.
            stack.extend(value for key, value in item.items() if key not in SOURCE_VALUES)
        elif isinstance(item, list):
            stack.extend(item)
    for table in extraction['tables']:
        local = {cell['cellId'] for cell in table['cells']}
        if (any(value is not None and value not in local for row in table['grid'] for value in row)
                or any(ref not in local for cell in table['cells'] for ref in cell['headerCellIds'])):
            fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Table grid contains a foreign cell.')
    for name, channel in channels.items():
        if channel.get('state') not in {'RESULT', 'EMPTY_IN_SCOPE', 'PARTIAL', 'UNSUPPORTED', 'BLOCKED'}:
            fail('PACKAGE_CHANNEL_INVALID', 'Unknown extraction channel state.', channel=name)
        expected = {o['observationId'] for o in extraction['observations'] if o['channel'] == name}
        if set(channel.get('observationIds', [])) != expected:
            fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Channel observation membership is incomplete.')
    for observation in extraction['observations']:
        if observation.get('channel') not in channels or not observation.get('method') or not observation.get('locator'):
            fail('PACKAGE_OBSERVATION_INVALID', 'Observation method, channel and exact locator are required.')
    return extraction


def verify_capture_materials(blob_store, captures, *, deadline_monotonic=None):
    """Read and verify installed bytes outside every SQL transaction."""
    verified = {}
    for capture in captures:
        check_finalization_deadline(deadline_monotonic)
        response = capture['body']
        domain = capture['accessDomain']
        domain_hash = hashlib.sha256(domain.encode('utf8')).hexdigest()
        refs = blob_references([response, capture['responseRef']])
        extraction = None
        headers = request_headers = None
        for value in refs:
            if value['accessDomainHash'] != domain_hash:
                fail('PACKAGE_ACCESS_DOMAIN_MISMATCH', 'Evidence belongs to another access domain.', 403)
            cap=(64*1024*1024 if value==response.get('extractionRef') else
                 50*1024*1024 if value in (response.get('rawBlob'),response.get('decodedBlob')) else 1024*1024)
            if type(value.get('sizeBytes')) is not int or not 0<=value['sizeBytes']<=cap:
                fail('PACKAGE_BLOB_LIMIT','Retained closure exceeds its fixed material/artifact cap.',503,blobRef=value)
            ref = BlobRef(value['sha256'], value['sizeBytes'], value['accessDomainHash'])
            try:
                with blob_store.open_verified(ref, access_domain=domain, byte_limit=max(1, ref.size_bytes),
                                              deadline_monotonic=deadline_monotonic) as stream:
                    if value == capture['responseRef']:
                        if decode_artifact(stream.read()) != response:
                            fail('PACKAGE_CAPTURE_HASH_MISMATCH', 'Retained capture envelope differs from admitted metadata.', 503)
                    if value == response.get('extractionRef'):
                        stream.seek(0)
                        extraction = validate_extraction(decode_artifact(stream.read()), response)
                    if value == response.get('responseHeadersRef'):
                        stream.seek(0)
                        retained_headers = decode_artifact(stream.read())
                        headers = (retained_headers.get('headers') if isinstance(retained_headers, dict)
                                   and set(retained_headers) == {'headers'} else retained_headers)
                        if not isinstance(headers, list) or any(not isinstance(pair, list) or len(pair) != 2
                                or any(not isinstance(v, str) for v in pair) for pair in headers):
                            fail('PACKAGE_RESPONSE_HEADERS_INVALID', 'Retained headers require exact typed header pairs.')
                    if value == response.get('acquisitionIdentity', {}).get('representationHeadersRef'):
                        stream.seek(0)
                        retained_request = decode_artifact(stream.read())
                        # Historical empty fixture envelopes predate the direct
                        # request-header mapping written by the HTTP executor.
                        if retained_request == {'headers': []}:
                            retained_request = {}
                        if not isinstance(retained_request, dict) or any(
                                not isinstance(name, str) or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name)
                                or not isinstance(value, str) for name, value in retained_request.items()):
                            fail('PACKAGE_REQUEST_HEADERS_INVALID', 'Retained request headers require exact string pairs.')
                        request_headers = {name.lower(): value for name, value in retained_request.items()}
                        if len(request_headers) != len(retained_request):
                            fail('PACKAGE_REQUEST_HEADERS_INVALID', 'Retained request header names must be unambiguous.')
            except BlobError as error:
                if error.code == 'STORAGE_DEADLINE_EXCEEDED':
                    fail('PACKAGE_FINALIZATION_TIMEOUT', 'Finite package finalization deadline exceeded.', 503)
                fail(error.code, 'Required package bytes are unavailable or corrupt.', 503, blobRef=value)
            except CollectionError as error:
                error.details.setdefault('blobRef', value)
                raise
        if response.get('extractionRef') and extraction is None:
            fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Required extraction was not verified.', 503)
        # Extracted artifacts currently contain locators, not new binary refs.
        # Future formats must verify their extra closure, never just list it.
        if extraction and blob_references(extraction):
            fail('PACKAGE_EXTRACTION_CLOSURE_INVALID', 'Unsupported nested binary dependency.', 503)
        if capture['captureId'] in verified:
            fail('PACKAGE_CAPTURE_INVALID', 'Duplicate capture identity in verified material closure.')
        verified[capture['captureId']] = {'extraction': extraction, 'blobRefs': refs,
            'responseHeaders': headers, 'requestHeaders': request_headers}
    check_finalization_deadline(deadline_monotonic)
    return verified


def _build_manifest_v1(request, work_items, captures, *, bindings=None, verified_materials=None, deadline_monotonic=None):
    """Build stable content only; publication time/version never cause a revision."""
    contract_json([request, work_items, captures, bindings or [], verified_materials or {}])
    check_finalization_deadline(deadline_monotonic)
    if (request.get('executionMode') not in ('HTTP_HTML_V1', 'HTTP_DOCUMENT_V2')
            or request.get('fixtureProfile') is not None
            or digest({k: v for k, v in request.items() if k != 'fingerprint'}) != request.get('fingerprint')):
        fail('PACKAGE_REQUEST_INVALID', 'Only an intact production request can publish material.')
    rows = request['rows']
    row_ids = [row['rowId'] for row in rows]
    if len(set(row_ids)) != len(row_ids):
        fail('PACKAGE_MEMBERSHIP_INVALID', 'Duplicate request row identity.')
    works = {work['workId']: work for work in work_items}
    if len(works) != len(work_items):
        fail('PACKAGE_WORK_INVALID', 'Duplicate physical work identity.')
    row_work = {row_id: set() for row_id in row_ids}
    for work in work_items:
        if work['rowId'] not in row_work or work['state'] == 'FIXTURE_COMPLETED':
            fail('PACKAGE_WORK_INVALID', 'Foreign or synthetic work cannot become production material.')
        row_work[work['rowId']].add(work['workId'])
    for binding in bindings or []:
        if binding['rowId'] not in row_work or binding['workId'] not in works:
            fail('PACKAGE_MEMBERSHIP_INVALID', 'Shared work binding lacks an exact request member.')
        row_work[binding['rowId']].add(binding['workId'])
    material = []
    seen = set()
    for capture in sorted(captures, key=lambda value: value['captureId']):
        response = capture['body']
        retained_use = capture.get('retainedUse')
        source_request = request
        provenance = {}
        if retained_use is not None and capture['workId'] in works:
            from .retained_capture_reuse import projection, require_binding
            source_request = capture.get('request', {})
            require_binding(retained_use, capture, request, works[capture['workId']]['body'])
            provenance = projection(retained_use)
        original_work = provenance.get('originalWorkId', capture['workId'])
        if (capture['captureId'] in seen or capture['workId'] not in works
                or response.get('format') != 'M02_HTTP_RESPONSE_V1'
                or response.get('projectId') != request['projectId']
                or response.get('requestId') != source_request.get('requestId')
                or response.get('requestVersion') != source_request.get('requestVersion')
                or response.get('requestFingerprint') != source_request.get('fingerprint')
                or response.get('workId') != original_work):
            fail('PACKAGE_CAPTURE_INVALID', 'Capture is outside the exact admitted request/work lineage.')
        seen.add(capture['captureId'])
        validate_capture(response, source_request)
        verified = (verified_materials or {}).get(capture['captureId'])
        if verified is None:
            fail('PACKAGE_UNVERIFIED_CLOSURE', 'Every included capture requires verified installed bytes.')
        extraction = verified['extraction']
        if extraction:
            validate_extraction(extraction, response)
        material.append({'captureId': capture['captureId'], 'workId': capture['workId'],
            'materialClass': works[capture['workId']]['body'].get('materialClass'),
            'capture': capture_projection(response), 'responseRef': capture['responseRef'],
            'extraction': extraction_projection(extraction, response['extractionRef']),
            'blobRefs': verified['blobRefs'], 'identityStatus': 'SOURCE_SIGNALS_ONLY',
            'sameProduct': 'NOT_EVALUATED', 'approvalStatus': 'NOT_EVALUATED', **provenance})
    result_rows = []
    for row_index, row in enumerate(rows):
        check_finalization_deadline(deadline_monotonic)
        bound = sorted(row_work[row['rowId']])
        materials = [m for m in material if m['workId'] in bound]
        gaps = [{'code': 'BROWSER_AUDIT_NOT_PERFORMED', 'scope': 'ROW'},
                {'code': 'EXTERNAL_DISCOVERY_NOT_IMPLEMENTED', 'scope': 'ROW'}]
        for work_id in bound:
            work = works[work_id]
            if work['state'] != 'SUCCEEDED':
                gap = {'code': work['reason'], 'workId': work_id, 'scope': 'WORK', 'state': work['state']}
                denial = verified_denial(request, work)
                if denial is not None:
                    gap.update(resourceId=denial['body']['resourceId'], materialClass=denial['body']['materialClass'],
                        addressRef=denial['body']['addressRef'], scopeRef=denial['body']['scopeRef'],
                        preflightDenialRef=denial['ref'])
                gaps.append(gap)
        goals = []
        for goal in row['goals']:
            matching = [w for w in bound if works[w]['body'].get('materialClass') in goal['materialClasses']]
            goal_materials = [m['captureId'] for m in materials if m['workId'] in matching]
            goals.append({'goal': goal, 'workIds': matching, 'captureIds': goal_materials,
                          'coverage': 'PARTIAL' if goal_materials else 'PENDING'})
            if not matching:
                gaps.append({'code': 'GOAL_WORK_BINDING_UNAVAILABLE', 'goalId': goal['goalId'], 'scope': 'GOAL'})
        for item in materials:
            gaps.extend({'captureId': item['captureId'], **gap} for gap in item['capture'].get('gaps', []))
            if item['extraction']:
                gaps.extend({'captureId': item['captureId'], **gap} for gap in item['extraction']['gaps'])
            else:
                gaps.append({'code': 'EXTRACTION_UNAVAILABLE', 'captureId': item['captureId'], 'scope': 'CAPTURE'})
        states = {works[w]['state'] for w in bound}
        state = ('ACTIVE' if states & {'RUNNING', 'QUEUED'} else
                 'WAITING' if states & {'WAITING_DEPENDENCY', 'WAITING_RETRY', 'RECONCILIATION_REQUIRED'} or not states else
                 'PARTIAL' if materials else 'TERMINAL_WITH_GAPS')
        channels = [{'captureId': item['captureId'], 'channels': item['extraction']['channels']}
                    for item in materials if item['extraction']]
        result_rows.append({'rowId': row['rowId'], 'partText': row['partText'],
            'inputRowRef': retained_json_ref(request, 'COLLECTION_REQUEST', '/rows/'+str(row_index), row),
            'state': state, 'goals': goals, 'workIds': bound, 'captureIds': [m['captureId'] for m in materials],
            'channelCoverage': channels, 'gaps': gaps, 'identityStatus': 'UNRESOLVED',
            'coverage': 'PARTIAL' if materials else 'PENDING', 'approvalStatus': 'NOT_EVALUATED'})
    result = {'format': 'M02_PACKAGE_CONTENT_V1', 'serialization': SERIALIZATION,
        'projectId': request['projectId'], 'requestRef': {key: request[key] for key in
            ('requestId', 'requestVersion', 'fingerprint')}, 'preparedTaskRef': request['preparedTaskRef'],
        'inputBindingsRef': retained_json_ref(request, 'COLLECTION_REQUEST', '/inputBindings', request['inputBindings']),
        'profileRefs': {key: request[key] for key in
            ('collectionPolicyRef', 'resourcePolicyRef', 'freshnessPolicyRef', 'executorProfileRef')},
        'rows': result_rows, 'work': [{key: work[key] for key in ('workId', 'rowId', 'state', 'reason',
            'assignmentGeneration', 'attemptCount', 'planRevision') if key in work} | {
                'bodyRef': retained_json_ref(request, 'WORK_ITEM', '/work/'+work['workId'], work['body'])} | (
                    {'preflightDenial': verified_denial(request, work)} if work.get('preflightDenial') is not None else {})
            for work in sorted(work_items, key=lambda w: w['workId'])], 'materials': material,
        'coverage': 'PARTIAL' if material else 'PENDING', 'approvalStatus': 'NOT_EVALUATED',
        'unavailableCapabilities': ['BROWSER', 'PDF', 'OCR', 'MEDIA_ACQUISITION', 'EXTERNAL_DISCOVERY']}
    check_finalization_deadline(deadline_monotonic)
    return result


def _snapshot_records(snapshot, name, request):
    """Validate immutable read-side envelopes; their private bodies stay private."""
    records = snapshot.get(name, [])
    if not isinstance(records, list):
        fail('PACKAGE_DISCOVERY_INVALID', 'Discovery snapshot collections must be explicit lists.')
    seen = set()
    for record in records:
        if (not isinstance(record, dict) or not isinstance(record.get('body'), dict)
                or digest(record['body']) != record.get('sha256')
                or not isinstance(record.get('identity'), str) or not record['identity']
                or record['identity'] in seen):
            fail('PACKAGE_DISCOVERY_INVALID', 'Discovery record lacks a unique verified retained identity.')
        seen.add(record['identity'])
        if any(record['body'].get(key, request[key]) != request[key]
               for key in ('projectId', 'requestId', 'requestVersion')):
            fail('PACKAGE_DISCOVERY_INVALID', 'Discovery record is outside the exact request.')
    return records


def _record_projection(request, kind, record):
    return {'identity': record['identity'], 'restrictedRef': retained_json_ref(request, kind,
        '/'+kind+'/'+record['identity'], record['body'])}


def _validate_package_plans(plans, request, works):
    if not isinstance(plans, list) or not plans:
        fail('PACKAGE_PLAN_CLOSURE_INVALID', 'Version two requires complete retained plan history.')
    previous = None
    for ordinal, plan in enumerate(plans, 1):
        if (plan.get('format') != 'M02_PLAN_V1' or plan.get('planRevision') != ordinal
                or plan.get('requestFingerprint') != request['fingerprint']
                or plan.get('compatibilityDigest') != digest({k: v for k, v in plan.items() if k != 'compatibilityDigest'})
                or plan.get('previousRef') != previous):
            fail('PACKAGE_PLAN_CLOSURE_INVALID', 'Plan history is incomplete or has invalid immutable lineage.')
        previous = {'planRevision': ordinal, 'sha256': digest(plan)}
    definitions = {w['workId']: w for w in plans[-1]['work']}
    if len(definitions) != len(plans[-1]['work']) or set(definitions) != set(works):
        fail('PACKAGE_PLAN_CLOSURE_INVALID', 'Latest plan and physical work membership disagree.')
    for work_id, work in works.items():
        # Additional row consumers live in bindings, never rewrite the original
        # definition retained by the originating plan/dispatch.
        definition = definitions[work_id]
        projected = dict(work['body'])
        definition_hash = projected.pop('workDefinitionSha256', digest(definition))
        projected['rowIds'] = definition.get('rowIds', projected.get('rowIds'))
        if projected != definition or definition_hash != digest(definition):
            fail('PACKAGE_PLAN_CLOSURE_INVALID', 'Work differs from its retained plan definition.')
    return plans[-1]


def no_expansion_continuation(request, work, capture, receipt, basis, consumed_plan, receipt_sha):
    """Validate the no-content kind for publication and metadata-only readers.

    Callers supply retained, hash-checked plans/capture and current work bindings.
    This validates metadata lineage, never promotes the trigger to source facts.
    """
    from .discovery import policy_continuation_ref
    try:
        discovery_inputs.receipt_input_format(receipt)
    except discovery_inputs.DiscoveryInputError:
        fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Unknown discovery input format.')
    rows = {row['rowId'] for row in request['rows']}
    revision = receipt.get('planRevision')
    parent = {'captureId': capture.get('responseId'), 'sha256': digest(capture)}
    if (receipt.get('format') != 'M02_DISCOVERY_NO_EXPANSION_V1'
            or receipt.get('outcome') != 'NO_EXTRACTION'
            or capture.get('extractionRef') is not None
            or (work.get('stage'), work.get('materialClass')) == ('ROBOTS', 'ROBOTS')
            or type(capture.get('status')) is not int or capture['status'] >= 400
            or capture.get('workId') != work.get('workId')
            or any(capture.get(key) != request[key] for key in ('projectId', 'requestId', 'requestVersion'))
            or capture.get('requestFingerprint') != request['fingerprint']
            or receipt.get('captureId') != capture.get('responseId')
            or receipt.get('parentRef') != parent or digest(receipt) != receipt_sha
            or 'extractionRef' not in receipt or receipt['extractionRef'] is not None
            or not strict_integer(revision, 2)
            or basis.get('planRevision') != revision-1 or consumed_plan.get('planRevision') != revision
            or any(plan.get('requestFingerprint') != request['fingerprint']
                   or digest({k: v for k, v in plan.items() if k != 'compatibilityDigest'}) != plan.get('compatibilityDigest')
                   for plan in (basis, consumed_plan))
            or any(receipt.get(name) != [] for name in ('proposals', 'bindingProposals', 'rejectedEdges'))):
        fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'No-expansion outcome requires exact retained lineage and empty content edges.')
    expected = policy_continuation_ref(request, basis, parent)
    continuation = receipt.get('policyContinuation')
    row_ids = receipt.get('rowIds')
    remainder = receipt.get('remainder')
    if (digest(receipt.get('requestRef')) != digest(expected['requestRef'])
            or digest(receipt.get('basisPlanRef')) != digest(expected['basisPlanRef'])
            or digest(consumed_plan.get('previousRef')) != digest(expected['basisPlanRef'])
            or not isinstance(row_ids, list) or not row_ids
            or any(not isinstance(rid, str) or rid not in rows or rid not in work.get('rowIds', []) for rid in row_ids)
            or len(set(row_ids)) != len(row_ids)
            or not isinstance(remainder, dict) or remainder.get('unknown') is not True
            or type(remainder.get('prunedEdges')) is not int or remainder['prunedEdges'] != 0
            or not isinstance(continuation, dict) or continuation.get('format') != 'M02_POLICY_CONTINUATION_V1'
            or digest(continuation.get('ref')) != digest(expected)
            or 'extractionRef' not in continuation or continuation['extractionRef'] is not None
            or continuation.get('rowIds') != row_ids):
        fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Policy continuation lacks exact request, parent, basis plan or row scope.')
    history_ref = {'kind': 'DISCOVERY_CONSUMPTION', 'captureId': receipt['captureId'], 'sha256': receipt_sha}
    if (history_ref in basis.get('expansionRefs', [])
            or consumed_plan.get('expansionRefs') != basis.get('expansionRefs', []) + [history_ref]):
        fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'No-expansion outcome is not appended by its retained plan revision.')
    for name in ('proposals', 'bindingProposals', 'rejectedEdges'):
        values = continuation.get(name)
        if not isinstance(values, list):
            fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Every policy disposition collection must be retained.')
        for value in values:
            if (not isinstance(value, dict) or not isinstance(value.get('rowIds', []), list)
                    or any(rid not in row_ids for rid in value.get('rowIds', []))
                    or (name == 'proposals' and ('extractionRef' not in value or value['extractionRef'] is not None
                        or value.get('parentRef') != parent
                        or digest(value.get('policyContinuationRef')) != digest(expected)))):
                fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Policy proposal differs from its no-content lineage or row scope.')
    return continuation


def _discovery_content(result, request, work_items, captures, snapshot, verified_materials):
    """Close the durable graph, then project only controlled references.

    Snapshot inputs are obtained by PostgresPackageStore under its existing
    authority locks, verified outside SQL, and readmitted before atomic commit.
    Merely passing a previous capture or a 304 cannot create a material use.
    """
    works = {w['workId']: w for w in work_items}
    capture_map = {value['captureId']: value for value in captures}
    private_cache_reuse = snapshot.get('privateCacheReuse', False)
    if type(private_cache_reuse) is not bool:
        fail('INVALID_FRESHNESS_POLICY', 'Private cache reuse policy must be an explicit boolean.')
    plan = _validate_package_plans(snapshot.get('plans'), request, works)
    rows = {row['rowId']: row for row in result['rows']}
    groups = {name: _snapshot_records(snapshot, name, request) for name in (
        'pendingExpansions', 'consumptions', 'acquisitionEvents', 'validations', 'materialUses')}
    verified_refs = {digest(ref) for value in (verified_materials or {}).values() for ref in value['blobRefs']}
    if any(digest(ref) not in verified_refs for ref in blob_references([work_items, snapshot])):
        fail('PACKAGE_UNVERIFIED_CLOSURE', 'Every durable graph binary dependency requires verified installed bytes.')
    for records in groups.values():
        for record in records:
            if record.get('workId') is not None and record['workId'] not in works:
                fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Discovery record references foreign work.')
            if record['body'].get('workId', record.get('workId')) != record.get('workId'):
                fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Discovery body disagrees with retained work membership.')
    consumed = {record.get('captureId'): record for record in groups['consumptions']}
    for record in groups['pendingExpansions'] + groups['consumptions']:
        if record.get('captureId') not in capture_map:
            fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Expansion is missing its retained parent capture.')
        if record['body'].get('captureId') != record['captureId']:
            fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Expansion body disagrees with retained capture membership.')
    for record in groups['pendingExpansions']:
        capture = capture_map[record['captureId']]
        if (record['body'].get('captureSha256') != digest(capture['body'])
                or record['body'].get('extractionRef') != capture['body'].get('extractionRef')):
            fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Pending expansion lacks exact parent envelope/extraction closure.')
    expected_expansions = [{'kind': 'DISCOVERY_CONSUMPTION', 'captureId': record['captureId'],
                            'sha256': record['sha256']} for record in groups['consumptions']]
    if sorted(plan.get('expansionRefs', []), key=digest) != sorted(expected_expansions, key=digest):
        fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Plan expansion references differ from durable consumption history.')
    dispositions = []
    for record in groups['consumptions']:
        body = record['body']; capture = capture_map[record['captureId']]
        extraction_ref = capture['body'].get('extractionRef')
        if (extraction_ref is None and works[capture['workId']]['body'].get('stage') == 'ROBOTS'
                and works[capture['workId']]['body'].get('materialClass') == 'ROBOTS'):
            # ROBOTS declarations are read directly from retained response text;
            # consumption binds its verified envelope, never a new extraction.
            extraction_ref = capture['responseRef']
        if (body.get('parentRef') != {'captureId': record['captureId'], 'sha256': digest(capture['body'])}
                or body.get('extractionRef') != extraction_ref
                or not strict_integer(body.get('planRevision'), 1, len(snapshot['plans']))):
            fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Consumed expansion lacks exact parent and plan lineage.')
        try:
            discovery_inputs.receipt_input_format(body)
        except discovery_inputs.DiscoveryInputError:
            fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Unknown discovery input format.')
        if (body.get('format') not in {'M02_DISCOVERY_CONSUMPTION_V1', 'M02_DISCOVERY_NO_EXPANSION_V1', discovery_inputs.LIMIT_RECEIPT}
                and not ('format' not in body and 'inputFormat' not in body)):
            fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Unknown discovery consumption kind.')
        from .link_admission import validate_receipt as validate_html_admission
        validate_html_admission(body,row_ids=set(rows))
        disposition_body = body
        disposition_path = '/consumptions/'+record['identity']
        no_expansion = body.get('format') == 'M02_DISCOVERY_NO_EXPANSION_V1'
        input_limit = body.get('format') == discovery_inputs.LIMIT_RECEIPT
        if input_limit:
            if body['planRevision'] < 2:
                fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Terminal input limit requires a preceding plan.')
            try:
                discovery_inputs.validate_limit_receipt(body,request=request,work=works[capture['workId']]['body'],
                    capture=capture['body'],basis=snapshot['plans'][body['planRevision']-2],
                    consumed_plan=snapshot['plans'][body['planRevision']-1])
            except discovery_inputs.DiscoveryInputError:
                fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Terminal input limit lacks atomic plan/row closure.')
        elif extraction_ref is None or no_expansion:
            if body['planRevision'] < 2:
                fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'No-expansion outcome requires a preceding retained plan.')
            disposition_body = no_expansion_continuation(request, works[capture['workId']]['body'],
                capture['body'], body, snapshot['plans'][body['planRevision']-2],
                snapshot['plans'][body['planRevision']-1], record['sha256'])
            disposition_path += '/policyContinuation'
        elif 'policyContinuation' in body or body.get('outcome') == 'NO_EXTRACTION':
            fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Policy continuation requires the explicit no-expansion outcome kind.')
        for name, disposition in (('proposals', 'PROPOSED'), ('bindingProposals', 'ATTACHMENT'), ('rejectedEdges', 'REJECTED')):
            values = disposition_body.get(name)
            if not isinstance(values, list):
                fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Every proposal disposition collection must be retained.')
            for ordinal, value in enumerate(values):
                if not isinstance(value, dict) or any(rid not in rows for rid in value.get('rowIds', [])):
                    fail('PACKAGE_DISCOVERY_CLOSURE_INVALID', 'Proposal disposition references foreign row scope.')
                from .media_alias import validate_versions
                validate_versions(value)
                public = {key: value[key] for key in ('proposalId', 'rowIds', 'materialClass',
                    'route', 'code', 'disposition', 'logicalChargeKey') if key in value}
                if value.get('route') == 'HTML_PLAN_ADMISSION':
                    public.update({k:value[k] for k in ('policyVersion','sourceOrdinal','locatorSha256')})
                if no_expansion:
                    public['basis'] = 'POLICY_CONTINUATION'
                public.update(outcome=disposition, parentCaptureId=record['captureId'],
                    restrictedRef=retained_json_ref(request, 'DISCOVERY_PROPOSAL',
                        disposition_path+'/'+name+'/'+str(ordinal), value))
                dispositions.append(public)
    pending = [r for r in groups['pendingExpansions'] if r.get('captureId') not in consumed]
    dependencies = []
    for work_id, work in sorted(works.items()):
        refs = work['body'].get('dependencyRefs', [])
        if not isinstance(refs, list):
            fail('PACKAGE_DEPENDENCY_INVALID', 'Typed dependencies must be an explicit collection.')
        for dependency_index, ref in enumerate(refs):
            if not isinstance(ref, dict) or ref.get('kind') not in {
                    'ROBOTS', 'DISCOVERY_PARENT', 'SOURCE_PROOF', 'ACQUISITION', 'REVALIDATION'}:
                fail('PACKAGE_DEPENDENCY_INVALID', 'Unknown discovery dependency kind.')
            target = ref.get('ref')
            if ref['kind'] == 'ROBOTS':
                parent_id = target.get('workId') if isinstance(target, dict) else target
                if parent_id not in works or works[parent_id]['body'].get('stage') != 'ROBOTS':
                    fail('PACKAGE_DEPENDENCY_INVALID', 'Robots dependencies must reference robots work.')
            elif ref['kind'] == 'DISCOVERY_PARENT':
                parent_id = target.get('captureId') if isinstance(target, dict) else None
                parent = capture_map.get(parent_id)
                if not parent or target.get('sha256') not in {
                        digest(parent['body']), (parent['body'].get('rawBlob') or {}).get('sha256')}:
                    fail('PACKAGE_DEPENDENCY_INVALID', 'Discovery parent lacks exact capture hash closure.')
            elif not isinstance(target, dict) or not sha256(target.get('sha256')):
                fail('PACKAGE_DEPENDENCY_INVALID', 'Authority dependencies require a retained hashed reference.')
            elif ref['kind'] == 'SOURCE_PROOF':
                if not any(all(target.get(key) == known.get(key) for key in ('sourceId', 'version', 'sha256'))
                        for known in snapshot.get('sourceProofRefs', [])):
                    fail('PACKAGE_DEPENDENCY_INVALID', 'Source proof does not resolve to current retained source authority.')
            elif ref['kind'] == 'REVALIDATION':
                if not any(target.get('validationId') == r['identity'] and target['sha256'] == r['sha256']
                        for r in groups['validations']):
                    fail('PACKAGE_DEPENDENCY_INVALID', 'Revalidation dependency lacks a retained validation event.')
            elif ref['kind'] == 'ACQUISITION':
                parent = capture_map.get(target.get('captureId'))
                if not ((parent and digest(parent['body']) == target['sha256']) or any(
                        target.get('workId') == r['workId'] and r['identity'] == target.get('workId', '')+':'+str(target.get('sequence'))
                        and target['sha256'] == r['sha256'] for r in groups['acquisitionEvents'])):
                    fail('PACKAGE_DEPENDENCY_INVALID', 'Acquisition dependency lacks retained capture or event closure.')
            dependencies.append({'workId': work_id, 'kind': ref['kind'],
                'restrictedRef': retained_json_ref(request, 'WORK_DEPENDENCY',
                    '/work/'+work_id+'/dependencyRefs/'+str(dependency_index), ref)})
    # Refuse disconnected revalidation records. Reuse is included only when a
    # verified original capture AND a retained network-validation event close.
    validations = {r['identity']: r for r in groups['validations']}
    prior_captures = {value['captureId']: value for value in snapshot.get('priorCaptures', [])}
    if len(prior_captures) != len(snapshot.get('priorCaptures', [])):
        fail('PACKAGE_MATERIAL_USE_INVALID', 'Original capture identities must be unique.')
    material_uses = []
    used_prior = set()
    used_validations = set()
    from .cache_policy import verify_restriction, require_reuse_policy
    restrictions={}
    for restriction in snapshot.get('cacheRestrictions',[]):
        identity=restriction.get('restrictionId')
        if identity in restrictions:fail('PACKAGE_MATERIAL_USE_INVALID','Duplicate cache restriction evidence.')
        verify_restriction(restriction,verified_materials[restriction['capture']['captureId']])
        restrictions[identity]=restriction
    policy_checks={item.get('useId'):item for item in snapshot.get('cacheReuseChecks',[])}
    if len(policy_checks)!=len(snapshot.get('cacheReuseChecks',[])) or set(policy_checks)!={r['identity'] for r in groups['materialUses']}:
        fail('PACKAGE_MATERIAL_USE_INVALID','Every material use requires an independent current source-policy check.')
    from bisect import bisect_right
    restriction_groups={}
    for value in restrictions.values():
        restriction_groups.setdefault(value['body']['representationKey']['keySha256'],[]).append(value)
    for values in restriction_groups.values():values.sort(key=lambda value:value['body']['observationSequence'])
    restriction_orders={key:[value['body']['observationSequence'] for value in values] for key,values in restriction_groups.items()}
    def latest_restriction(representation,as_of=None):
        values=restriction_groups.get(representation['keySha256'],[])
        if not values:return None
        index=len(values)-1 if as_of is None else bisect_right(restriction_orders[representation['keySha256']],as_of)-1
        return values[index] if index>=0 else None
    exclusions=[]
    def exclude_use(record,prior_id,reason,restriction_ref):
        exclusions.append({'workId':record['workId'],'priorCaptureId':prior_id,'materialUseId':record['identity'],
            'reasonCode':reason,'restrictionRef':restriction_ref})
        for row in rows.values():
            if record['workId'] in row['workIds']:
                row['gaps'].append({'code':reason,'scope':'WORK','workId':record['workId'],'captureId':prior_id})
    for record in groups['materialUses']:
        body = record['body']
        decision = body.get('decision', body)
        stale=decision.get('disposition')=='STALE_PRIOR_ONLY'
        if decision.get('disposition') not in ('USE_VALIDATED_PRIOR','STALE_PRIOR_ONLY'):
            fail('PACKAGE_MATERIAL_USE_INVALID', 'Unsupported material-use decision cannot acquire evidence.')
        prior_ref = decision.get('priorCaptureRef') or {}
        prior_id = prior_ref.get('captureId')
        prior = prior_captures.get(prior_id)
        validation_ref = decision.get('validationRef') or {}
        validation = validations.get(validation_ref.get('validationId'))
        verified = (verified_materials or {}).get(prior_id)
        work_id = record.get('workId')
        if (not prior or not verified or work_id not in works
                or (not stale and (not validation or validation_ref.get('sha256') != validation['sha256']))
                or prior_ref.get('sha256') != digest(prior['body'])
                or decision.get('verifiedBytesRef') != (prior['body'].get('decodedBlob') or prior['body'].get('rawBlob'))
                or decision.get('acquiredAt') != prior['body'].get('acquiredAt')
                or decision.get('newBody') is not False
                or decision.get('freshness') != ('STALE_UNCERTAIN' if stale else 'NETWORK_VALIDATED')):
            fail('PACKAGE_MATERIAL_USE_INVALID', 'Material use lacks original bytes and exact retained network closure.')
        if policy_checks[record['identity']].get('legacy'):
            if 'reuseObservationSequence' in body or body.get('format')!='M02_MATERIAL_USE_V1' or stale or not validation:
                fail('PACKAGE_MATERIAL_USE_INVALID','Only unordered legacy validated archive records may require refresh.')
            key=validation['body'].get('representationKey');legacy_current=capture_map.get(validation['body'].get('captureId'))
            if (not isinstance(key,dict) or not legacy_current or legacy_current['workId']!=work_id
                    or legacy_current['body'].get('status')!=304 or validation['body'].get('priorCaptureRef')!=prior_ref
                    or key!=prior.get('representationKey') or decision.get('currentGrantRefs')!=prior.get('currentGrantRefs')):
                fail('PACKAGE_MATERIAL_USE_INVALID','Legacy archive closure is inconsistent.')
            from .acquisition import representation_key
            for archived in (prior,legacy_current):
                response=archived['body'];identity=response['acquisitionIdentity'];headers=verified_materials[archived['captureId']]['requestHeaders']
                try:
                    represented=representation_key(project_id=response['projectId'],access_scope_ref=response['grantRef'],
                        exact_address_sha256=response['requestedAddress']['exactSha256'],method=response['method'],
                        language=identity['language'],region=identity['region'],
                        vary_request_values={name:headers[name] for name in key['varyRequestValues']})
                except (KeyError,TypeError):fail('PACKAGE_MATERIAL_USE_INVALID','Legacy archive representation is incomplete.')
                if represented!=key:fail('PACKAGE_MATERIAL_USE_INVALID','Legacy archive representation differs.')
            proof=policy_checks[record['identity']]['current'];restriction=latest_restriction(key)
            try:require_reuse_policy(proof,prior_ref,key,restriction=restriction)
            except CollectionError as error:
                if error.code not in ('CACHE_REUSE_RESTRICTED','CACHE_REUSE_LEGACY_REFRESH_REQUIRED'):fail('PACKAGE_MATERIAL_USE_INVALID','Legacy policy evidence is invalid.')
            used_prior.add(prior_id);used_validations.add(validation['identity'])
            exclude_use(record,prior_id,'LEGACY_CACHE_REUSE_REVALIDATION_REQUIRED',proof.get('restrictionRef'))
            continue
        validation_body = body if stale else validation['body']
        conditional=(validation_body.get('priorIntent') or validation_body.get('conditionalIntent')) if stale else validation_body.get('conditionalIntent')
        representation=conditional.get('representationKey') if isinstance(conditional,dict) else None
        current_id=(body.get('failedCaptureRef') or {}).get('captureId') if stale else validation_body.get('captureId')
        current = capture_map.get(current_id)
        unknown=bool(stale and body.get('failedDispatchRef'))
        failure=next((v for v in snapshot.get('failedRevalidations',[]) if v.get('dispatchId')==body.get('dispatchId')),None) if unknown else None
        if unknown:
            if (not failure or failure.get('sha256')!=digest(failure.get('result'))
                    or failure['result']['settlement'].get('outcomeKnown') or failure['result'].get('result') is not None
                    or body['failedDispatchRef']!={'dispatchId':failure['dispatchId'],'resultSha256':failure['sha256']}
                    or (failure['intent'].get('stalePriorIntent') or failure['intent'].get('conditionalRevalidation'))!=conditional
                    or failure['intent'].get('workId')!=work_id):
                fail('PACKAGE_MATERIAL_USE_INVALID','Unknown refresh requires immutable failed dispatch closure.')
            if body.get('assignmentFence'):
                from .revalidation import require_unknown_fence
                try:require_unknown_fence(body['assignmentFence'],failure['intent'])
                except CollectionError:fail('PACKAGE_MATERIAL_USE_INVALID','Unknown stale assignment fence differs from dispatch.')
        if ((not current and not unknown) or (current and current['workId'] != work_id)
                or (stale and not unknown and current['body'].get('status') in (200,304))
                or (not stale and (current['body'].get('status') != 304 or current['body'].get('rawBlob') is not None))
                or not conditional or conditional.get('priorCaptureRef')!=prior_ref
                or (stale and not unknown and body['failedCaptureRef'].get('sha256')!=digest(current['body']))
                or (not stale and (validation_body.get('priorCaptureRef') != prior_ref
                    or validation_body.get('representationKeySha256') != decision.get('representationKeySha256')
                    or not decision.get('currentGrantRefs') or prior.get('currentGrantRefs') != decision['currentGrantRefs']))):
            fail('PACKAGE_MATERIAL_USE_INVALID', 'Network observation must close over current rights and exact conditional intent.')
        validate_capture(prior['body'], prior['request'])
        if any(prior['body'].get(key) != prior['request'].get(key) for key in
               ('projectId', 'requestId', 'requestVersion')) or prior['body'].get('requestFingerprint') != prior['request'].get('fingerprint'):
            fail('PACKAGE_MATERIAL_USE_INVALID', 'Original capture must retain its own exact request identity.')
        from .acquisition import freshness_decision, representation_key
        from .revalidation import require_intent, require_stale_intent, validator
        if not isinstance(representation, dict) or not isinstance(representation.get('varyRequestValues'), dict):
            fail('PACKAGE_MATERIAL_USE_INVALID', 'Validation requires a complete representation identity.')
        current_verified=verified_materials[current['captureId']] if current else {'requestHeaders':failure['intent']['effectiveRequestHeaders'],'responseHeaders':[]}
        try:
            if stale:
                actual=current_verified['requestHeaders']
                bound_intent=(failure['intent'] if unknown else current.get('dispatch')) or {
                    'stalePriorIntent':conditional if conditional.get('format')=='M02_STALE_PRIOR_INTENT_V1' else None,
                    'conditionalRevalidation':conditional if conditional.get('format')!='M02_STALE_PRIOR_INTENT_V1' else None,
                    'effectiveRequestHeaders':actual,'effectiveRequestHeadersSha256':digest(actual)}
                require_stale_intent(bound_intent,prior_ref,representation,actual)
            else:
                require_intent({'conditionalRevalidation':conditional,'effectiveRequestHeaders':conditional['effectiveRequestHeaders']},
                    prior_ref,representation,current_verified['requestHeaders'],current_verified['responseHeaders'])
        except CollectionError:
            fail('PACKAGE_MATERIAL_USE_INVALID','Verified request differs from conditional dispatch intent.')
        if not stale and validator(verified['responseHeaders'])!=conditional['validator']:
            fail('PACKAGE_MATERIAL_USE_INVALID', 'Selected validator must derive from original verified headers.')
        for capture in ((prior,current) if current else (prior,)):
            response = capture['body']
            acquisition = response['acquisitionIdentity']
            headers = verified_materials[capture['captureId']].get('requestHeaders')
            if not isinstance(headers, dict) or any(name not in headers for name in representation['varyRequestValues']):
                fail('PACKAGE_MATERIAL_USE_INVALID', 'Validation requires verified request representation headers.')
            expected_representation = representation_key(project_id=response['projectId'],
                access_scope_ref=acquisition['grantRef'], exact_address_sha256=response['requestedAddress']['exactSha256'],
                method=acquisition['method'], body_sha256=None, language=acquisition['language'], region=acquisition['region'],
                vary_request_values={name: headers[name] for name in representation['varyRequestValues']})
            if (expected_representation != representation or (current and acquisition['accessDomainHash'] !=
                    current['body']['acquisitionIdentity']['accessDomainHash'])):
                fail('PACKAGE_MATERIAL_USE_INVALID', 'Network observation and original capture must bind the same representation.')
        expected = freshness_decision(representation, {
            'representationKey': prior.get('representationKey'), 'captureRef': prior_ref,
            'verifiedBytesRef': prior['body'].get('decodedBlob') or prior['body']['rawBlob'], 'acquiredAt': prior['body']['acquiredAt'],
            'requestId': prior['body']['requestId'], 'responseHeaders': verified['responseHeaders']},
            request_id=request['requestId'], current_grant_refs=prior['currentGrantRefs'], status=current['body']['status'] if current else None,validation_failed=unknown,
            response_headers=current_verified['responseHeaders'], validation_ref=validation_ref if not stale else None,
            allow_stale=stale,private_cache_reuse=private_cache_reuse)
        if decision != expected:
            fail('PACKAGE_MATERIAL_USE_INVALID', 'Material-use decision differs from verified response/cache policy.')
        check=policy_checks[record['identity']];order=body.get('reuseObservationSequence')
        if (order!=check.get('acceptedSequence') or body.get('cachePolicyProof')!=check.get('admission')
                or check['admission'].get('priorObservationSequence')!=prior.get('cacheObservationSequence')):
            fail('PACKAGE_MATERIAL_USE_INVALID','Material use admission order/source policy was substituted.')
        try:
            require_reuse_policy(check['admission'],prior_ref,representation,accepted_sequence=order,
                restriction=latest_restriction(representation,order))
            blocked=False
            try:
                if check['current'].get('priorObservationSequence')!=prior.get('cacheObservationSequence'):
                    fail('PACKAGE_MATERIAL_USE_INVALID','Current source order differs from retained original.')
                require_reuse_policy(check['current'],prior_ref,representation,restriction=latest_restriction(representation))
            except CollectionError as error:
                if error.code!='CACHE_REUSE_RESTRICTED':raise
                blocked=True
        except CollectionError:
            fail('PACKAGE_MATERIAL_USE_INVALID','Material use lacks valid ordered source restriction closure.')
        used_prior.add(prior_id)
        if not stale:used_validations.add(validation['identity'])
        if blocked:
            exclude_use(record,prior_id,'CACHE_REUSE_RESTRICTED',check['current']['restrictionRef'])
            continue
        use = _record_projection(request, 'MATERIAL_USE', record) | {
            'workId': work_id, 'priorCaptureId': prior_id, 'validationId': None if stale else validation['identity'],
            'acquiredAt': prior['body']['acquiredAt'], 'validatedAt': None if stale else current['body']['acquiredAt'],
            'failedAt': (current['body']['acquiredAt'] if current else failure['intent']['createdAt']) if stale else None,
            'freshness': 'STALE_UNCERTAIN' if stale else 'NETWORK_VALIDATED', 'newBody': False}
        material_uses.append(use)
        # The original source object keeps its request/work identities. Only
        # materialUse supplies the new request's row/work binding.
        if not any(m['captureId'] == prior_id for m in result['materials']):
            extraction = verified['extraction']
            result['materials'].append({'captureId': prior_id, 'workId': prior['workId'],
                'materialClass': works[work_id]['body'].get('materialClass'),
                'capture': capture_projection(prior['body']), 'responseRef': prior['responseRef'],
                'extraction': extraction_projection(extraction, prior['body']['extractionRef']) if extraction else None,
                'blobRefs': verified['blobRefs'], 'identityStatus': 'SOURCE_SIGNALS_ONLY',
                'sameProduct': 'NOT_EVALUATED', 'approvalStatus': 'NOT_EVALUATED',
                'origin': 'PRIOR_CAPTURE', 'materialUseIds': []})
        material = next(m for m in result['materials'] if m['captureId'] == prior_id)
        material.setdefault('materialUseIds', []).append(record['identity'])
        for row in rows.values():
            if work_id in row['workIds'] and prior_id not in row['captureIds']:
                row['captureIds'].append(prior_id)
    excluded_ids={item['priorCaptureId'] for item in exclusions}
    result['materials']=[item for item in result['materials'] if item['captureId'] not in excluded_ids]
    for row in rows.values():row['captureIds']=[identity for identity in row['captureIds'] if identity not in excluded_ids]
    result['cacheReuseExclusions']=exclusions
    if set(prior_captures) != used_prior or set(validations) != used_validations:
        fail('PACKAGE_MATERIAL_USE_INVALID', 'Unbound original captures or validation events cannot enter package evidence.')
    # Capability states come from installed configuration and resolved runtime
    # availability, never from the existence of an isolated helper or fixture.
    capabilities = snapshot.get('capabilities')
    if (not isinstance(capabilities, dict) or any(not re.fullmatch('[A-Z][A-Z0-9_]*', name)
            or value not in {'SUPPORTED', 'UNAVAILABLE', 'NOT_CONFIGURED', 'READER_PENDING'}
            for name, value in capabilities.items())):
        fail('PACKAGE_CAPABILITY_INVALID', 'Installed capability status must be explicit.')
    result['format'] = 'M02_PACKAGE_CONTENT_V2'
    result['planRefs'] = [retained_json_ref(request, 'PLAN_VERSION',
        '/planVersions/'+str(value['planRevision']), value) for value in snapshot['plans']]
    result['planRef'] = result['planRefs'][-1]
    result['discovery'] = {'state': plan.get('discoveryState'), 'planRevision': plan['planRevision'],
        'proposalDispositions': dispositions,
        'consumptions': [_record_projection(request, 'DISCOVERY_CONSUMPTION', r) for r in groups['consumptions']],
        'pendingExpansions': [_record_projection(request, 'DISCOVERY_PENDING', r) | {
            'captureId': r['captureId'], 'workId': r['workId']} for r in pending],
        'proposalDispositionsRef': retained_json_ref(request, 'PLAN_DISCOVERY', '/discovery', {
            key: plan.get(key) for key in ('expansionRefs', 'bindingsByProposalId', 'usageByRow',
                'chargedKeysByRow', 'listingPagesByChainId', 'discoveryRemainders')}),
        'remainderStatus': 'UNKNOWN_REMAINDER' if plan.get('discoveryRemainders') else 'NO_RECORDED_REMAINDER'}
    html_admissions=[{'captureId':r['captureId'],'policyVersion':r['body']['htmlPlanAdmissionPolicyVersion'],
        'rejectedCounts':r['body']['htmlPlanAdmission']['rejectedCounts'],
        'rejectedByRow':r['body']['htmlPlanAdmission']['rejectedByRow'],
        'restrictedRef':retained_json_ref(request,'HTML_PLAN_ADMISSION',
            '/consumptions/'+r['identity']+'/htmlPlanAdmission',r['body']['htmlPlanAdmission'])}
        for r in groups['consumptions'] if 'htmlPlanAdmissionPolicyVersion' in r['body']]
    if html_admissions: result['discovery']['htmlPlanAdmissions']=html_admissions
    unofficial=plan.get('productSourceStatusByCaptureId',{})
    photo_policy={r['captureId']:r['body']['photoPolicyVersion'] for r in groups['consumptions'] if 'photoPolicyVersion' in r['body']}
    for material in result['materials']:
        if material['captureId'] in photo_policy:
            material['photoPolicyVersion']=photo_policy[material['captureId']]
        if unofficial.get(material['captureId'])=='UNOFFICIAL_SOURCE':
            material['productSourceStatus']='UNOFFICIAL_SOURCE'
            material['productCandidate']=False
    product_states = plan.get('productDiscovery', {})
    from .http_transport import redact_url
    for row in result['rows']:
        state = product_states.get(row['rowId'])
        if state is not None:
            public_state = json.loads(json.dumps(state))
            addresses = [candidate for stage in public_state['stages'] for candidate in stage['candidates']]
            if public_state['selected']:
                addresses.append(public_state['selected'])
            for address in addresses:
                address['url'] = redact_url(address['url'], address_sha256=address['addressRef']['exactSha256'])
            row['productDiscovery'] = public_state
            row['needsOperator'] = state['outcome'] in {'INCOMPLETE','NOT_FOUND_WITHOUT_FALLBACK'}
            if row['needsOperator']:
                row['gaps'].append({'code':state['outcome'],'scope':'PRODUCT_DISCOVERY','needsOperator':True})
    result['dependencies'] = dependencies
    result['acquisitionEvents'] = []
    from .acquisition import start_attempt
    for record in groups['acquisitionEvents']:
        body = record['body']; attempt = body.get('attempt')
        if not isinstance(attempt, dict):
            fail('PACKAGE_ACQUISITION_CLOSURE_INVALID', 'Every acquisition event must retain its logical attempt.')
        expected = start_attempt(body.get('logicalAcquisitionId'), ordinal=attempt.get('attemptOrdinal'),
            started_at=attempt.get('startedAt'), request_deadline=attempt.get('requestDeadlineAt'),
            attempt_seconds=request.get('effectiveLimits', {}).get('httpAttemptSeconds', 30))
        if ({**attempt, 'hopOrdinal': 0} != expected or not strict_integer(attempt.get('hopOrdinal'), 0, 5)
                or body.get('state') not in {'RUNNING', 'WAITING_RETRY', 'PROPOSE_HOP', 'VERIFY_NEW_CAPTURE',
                    'VALIDATE_PRIOR_REPRESENTATION', 'USE_VALIDATED_PRIOR', 'GAP', 'RECONCILIATION_REQUIRED'}):
            fail('PACKAGE_ACQUISITION_CLOSURE_INVALID', 'Logical attempt/hop provenance is inconsistent.')
        decision = body.get('decision') or {}
        if body.get('state')=='USE_VALIDATED_PRIOR':
            use_ref=body.get('materialUseRef') or {};validation_ref=body.get('validationRef') or {}
            use=next((v for v in groups['materialUses'] if v['identity']==use_ref.get('useId')
                and v['sha256']==use_ref.get('sha256') and v['workId']==record['workId']),None)
            validation=validations.get(validation_ref.get('validationId'))
            if (not use or not validation or validation['sha256']!=validation_ref.get('sha256')
                    or use['body'].get('decision')!=decision or decision.get('disposition')!='USE_VALIDATED_PRIOR'
                    or decision.get('validationRef')!=validation_ref
                    or validation['body'].get('captureId')!=body.get('lastCaptureId')
                    or validation['workId']!=record['workId']):
                fail('PACKAGE_ACQUISITION_CLOSURE_INVALID','Resolved attempt requires exact retained material use and validation.')
        result['acquisitionEvents'].append(_record_projection(request, 'ACQUISITION_EVENT', record) | {
            'workId': record['workId'], 'logicalAcquisitionId': body['logicalAcquisitionId'],
            'attemptRef': {'attemptId': attempt['attemptId'], 'attemptOrdinal': attempt['attemptOrdinal'],
                'hopOrdinal': attempt['hopOrdinal'], 'startedAt': attempt['startedAt'], 'deadlineAt': attempt['deadlineAt']},
            'state': body['state'], 'decision': {k: decision[k] for k in ('disposition', 'code', 'dueAt') if k in decision}})
    for public_work in result['work']:
        definition = next(w for w in plan['work'] if w['workId'] == public_work['workId'])
        public_work['bodyRef'] = retained_json_ref(request, 'PLAN_WORK_DEFINITION',
            '/planVersions/'+str(plan['planRevision'])+'/work/'+public_work['workId'], definition)
    result['validationEvents'] = [_record_projection(request, 'REPRESENTATION_VALIDATION', r)
                                  for r in groups['validations']]
    result['materialUses'] = material_uses
    result['capabilities'] = dict(sorted(capabilities.items()))
    result['unavailableCapabilities'] = [name for name, state in sorted(capabilities.items())
                                        if state in {'UNAVAILABLE', 'NOT_CONFIGURED'}]
    material_map = {m['captureId']: m for m in result['materials']}
    remainders = [r for r in plan.get('discoveryRemainders', [])
        if r.get('unknown', True) or r.get('prunedEdges') or r.get('extractorRemainder')]
    for material in result['materials']:
        capture = material['capture']
        material['readStatus'] = 'READ_IN_SCOPE' if material['extraction'] else 'UNREAD'
        if material['extraction'] and material['extraction'].get('version') in {'M02_SITEMAP_PROPOSALS_V1','M02_CATALOG_PAGE_V1'}:
            material['readStatus'] = 'DISCOVERY_HINTS_ONLY'
        material['acquisitionStatus'] = ('ACQUIRED' if capture['rawBlob'] and capture['bodyComplete'] is True
            and 200 <= capture['status'] < 300 and capture.get('materialStatus', 'ACQUIRED') in ACQUIRED_MATERIAL_STATUSES
            else 'RETAINED_RESPONSE_ONLY')
        if material['materialClass'] in {'PDF', 'IMAGE', 'DOCUMENT', 'MEDIA'}:
            material['readStatus'] = 'UNREAD'
    def usable(capture_id):
        material = material_map[capture_id]
        return material['acquisitionStatus'] == 'ACQUIRED' and material['materialClass'] not in {'ROBOTS', 'SITEMAP', 'CATALOG_JSON', ITEM_DATA}
    for row in rows.values():
        row['gaps'] = [g for g in row['gaps'] if g['code'] != 'EXTERNAL_DISCOVERY_NOT_IMPLEMENTED']
        for record in pending:
            if record['workId'] in row['workIds']:
                row['state'] = 'ACTIVE'
                row['gaps'].append({'code': 'DISCOVERY_EXPANSION_PENDING', 'scope': 'WORK',
                    'workId': record['workId'], 'captureId': record['captureId']})
        for gap in plan.get('gaps', []):
            if not gap.get('rowIds') or row['rowId'] in gap['rowIds']:
                row['gaps'].append(safe_gap(gap) | {'scope': gap.get('scope', 'DISCOVERY')})
        relevant_remainders = [r for r in remainders if (not r.get('rowIds') or row['rowId'] in r['rowIds'])
            and (r.get('captureId') not in capture_map or capture_map[r['captureId']]['workId'] in row['workIds'])]
        if relevant_remainders:
            row['gaps'].append({'code': 'DISCOVERY_REMAINDER_UNEXAMINED', 'scope': 'DISCOVERY'})
        for capture_id in row['captureIds']:
            material = material_map[capture_id]
            if material['materialClass'] in {'PDF', 'IMAGE', 'DOCUMENT', 'MEDIA'}:
                row['gaps'].append({'code': 'MATERIAL_READER_PENDING', 'scope': 'CAPTURE', 'captureId': capture_id})
        # Acquired documents, hints and pending expansion never prove complete
        # reading, product identity or the downstream field decision.
        row['coverage'] = 'PARTIAL' if any(usable(c) for c in row['captureIds']) else 'PENDING'
        for goal in row['goals']:
            classes = set(goal['goal']['materialClasses'])
            if 'DOCUMENT' in classes: classes.add('PDF')
            if 'MEDIA' in classes: classes.add('IMAGE')
            goal['workIds'] = [wid for wid in row['workIds'] if works[wid]['body'].get('materialClass') in classes]
            goal['captureIds'] = sorted({capture_id for capture_id in row['captureIds']
                if usable(capture_id) and (material_map[capture_id]['workId'] in goal['workIds'] or any(
                    use.get('priorCaptureId') == capture_id and use.get('workId') in goal['workIds']
                    for use in material_uses))})
            goal['coverage'] = 'PARTIAL' if goal['captureIds'] else 'PENDING'
            goal['readStatus'] = 'PENDING' if any(material_map[c]['readStatus'] == 'UNREAD'
                for c in goal['captureIds']) or not goal['captureIds'] else 'READ_IN_SCOPE'
    result['coverage'] = 'PARTIAL' if any(usable(c) for c in material_map) else 'PENDING'
    return result


def build_manifest(request, work_items, captures, *, bindings=None, verified_materials=None,
                   discovery_snapshot=None, document_snapshot=None,verified_documents=None,deadline_monotonic=None):
    """Versioned builder; omitted snapshot retains the historical V1 contract."""
    result = _build_manifest_v1(request, work_items, captures, bindings=bindings,
        verified_materials=verified_materials, deadline_monotonic=deadline_monotonic)
    if discovery_snapshot is not None:
        contract_json(discovery_snapshot)
        result = _discovery_content(result, request, work_items, captures, discovery_snapshot, verified_materials)
    if document_snapshot is not None:
        from .document_package import integrate_document_manifest
        result=integrate_document_manifest(result,request,document_snapshot,verified_documents)
    check_finalization_deadline(deadline_monotonic)
    return result
