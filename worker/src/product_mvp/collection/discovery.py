"""Pure, bounded discovery proposals; these helpers never grant access or fetch.

Addresses returned in ``restrictedAddresses`` MUST use restricted storage. All
parent/source references are supplied by a coordinator after closure validation.
Ranking is a scheduling hint and cannot assert source or product identity.
"""
from __future__ import annotations

import copy
import re
from collections import defaultdict, deque
from typing import Protocol
from urllib.parse import urlsplit

from .contracts import SLUG_POLICY, bounded_json, digest, fail, strict_integer
from .http_transport import TransportError, validate_url
from .domain_boundary import official_candidate, split_address
from . import discovery_input as inputs

VERSION = 'M02_DISCOVERY_PROPOSALS_V1'
LIMITS = {'rowSearches': 6, 'rowCandidates': 30, 'rowHtmlMaterials': 12,
          'rowDocuments': 5, 'rowMediaFiles': 20, 'navigationDepth': 4,
          'productLinkDepth': 2, 'paginationPages': 5}
MATERIAL_QUOTAS = {'HTML': 'rowHtmlMaterials', 'PDF': 'rowDocuments',
                   'IMAGE': 'rowMediaFiles'}


class SearchExecutor(Protocol):
    """Injected executor contract. An implementation is an installation concern."""
    def search(self, request: dict) -> dict: ...


def _text(value, name, maximum=2048):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        fail('INVALID_DISCOVERY_INPUT', 'Expected bounded original text.', path=name)
    return value


def discovery_limits(values):
    result = {}
    for name, ceiling in LIMITS.items():
        value = values.get(name, ceiling)
        if not strict_integer(value, 1, ceiling):
            fail('INVALID_DISCOVERY_LIMIT', 'Limit exceeds the agreed ceiling.', path=name)
        result[name] = value
    return result


def search_request(request, row, *, manufacturer, brands=(), provider_ref,
                   reservation_ref, scope=None, query_terms=None,
                   variation_reason=None, corporate=False, searches_used=0):
    """Preserve original SKU/name text; variations never replace row identity.

    A corporate bootstrap is a separately charged query with its own reason.
    No table cells, observations or expected answers enter this envelope.
    """
    limits = discovery_limits(request['effectiveLimits'])
    if not strict_integer(searches_used) or searches_used >= limits['rowSearches']:
        fail('ROW_SEARCH_LIMIT', 'Logical search budget is exhausted.')
    manufacturer = _text(manufacturer, 'manufacturer')
    part = _text(row['partText'], 'partText')
    if not isinstance(brands, (list, tuple)) or len(brands) > 32:
        fail('INVALID_DISCOVERY_INPUT', 'Supply bounded explicit brand names.')
    original = {'manufacturer': manufacturer, 'brands': [_text(x, 'brand') for x in brands],
                'partText': part}
    exact = [manufacturer, *original['brands'], part]
    terms = list(query_terms) if isinstance(query_terms, (tuple, list)) else None
    if query_terms is not None and terms is None:
        fail('INVALID_SEARCH_VARIATION', 'Query terms must be an explicit list.')
    if terms is None:
        terms = [manufacturer, *original['brands']] if corporate else exact
    if not 1 <= len(terms) <= 40:
        fail('INVALID_SEARCH_VARIATION', 'Query terms exceed the finite envelope.')
    terms = [_text(term, 'queryTerm') for term in terms]
    if (terms != exact or corporate) and not variation_reason:
        fail('SEARCH_VARIATION_REASON_REQUIRED', 'Retain the reason for every changed query.')
    if variation_reason is not None:
        _text(variation_reason, 'variationReason')
    if not provider_ref or not reservation_ref:
        fail('SEARCH_EXECUTOR_UNAVAILABLE', 'An installed executor and reservation are required.')
    body = {'format': 'M02_SEARCH_REQUEST_V1', 'requestFingerprint': request['fingerprint'],
            'rowId': row['rowId'], 'goalRefs': [g['goalId'] for g in row['goals']],
            'originalTerms': original, 'queryTerms': terms,
            'variationReason': variation_reason, 'scope': copy.deepcopy(scope),
            'route': 'CORPORATE_BOOTSTRAP' if corporate else 'EXACT_PRODUCT_SEARCH',
            'providerRef': copy.deepcopy(provider_ref),
            'reservationRef': copy.deepcopy(reservation_ref), 'searchOrdinal': searches_used + 1}
    body['searchId'] = digest(body)
    return body


def validate_search_result(search, result, *, maximum_candidates=30):
    """Validate a retained executor envelope; snippets remain hints only."""
    result = bounded_json(result, maximum=2_000_000)
    if not strict_integer(maximum_candidates, 1, 30):
        fail('INVALID_SEARCH_RESULT', 'Candidate ceiling must be bounded.')
    if (not isinstance(result, dict) or result.get('searchId') != search['searchId']
            or result.get('queryTerms') != search['queryTerms']
            or result.get('providerRef') != search['providerRef']
            or not result.get('executorVersion') or not result.get('searchedAt')
            or not result.get('restrictedEvidenceRef')
            or type(result.get('complete')) is not bool
            or type(result.get('remainingUnknown')) is not bool
            or 'paginationCursor' not in result
            or not isinstance(result.get('candidates'), list)
            or len(result['candidates']) > maximum_candidates):
        fail('INVALID_SEARCH_RESULT', 'Search result must bind the exact query and retained evidence.')
    for candidate in result['candidates']:
        if (not isinstance(candidate, dict) or not candidate.get('addressRef')
                or not strict_integer(candidate.get('rank'), 1)
                or not candidate.get('locator')):
            fail('INVALID_SEARCH_RESULT', 'Retain candidate address, original rank and locator.')
    if result['complete'] and (result['remainingUnknown'] or result['paginationCursor'] is not None):
        fail('INVALID_SEARCH_RESULT', 'A remaining cursor or unknown remainder is incomplete.')
    return copy.deepcopy(result) | {'observations': [], 'use': 'DISCOVERY_HINTS_ONLY'}


def initial_routes(request, source_urls, *, search_executor_available=False):
    """Describe all three entry routes without domain guessing or grant creation."""
    routes, gaps = [], []
    for row in request['rows']:
        if not row['goals']:
            continue
        if not source_urls:
            routes.append({'rowId': row['rowId'], 'route': 'EXACT_PRODUCT_SEARCH',
                           'partText': row['partText'], 'corporateFallback': 'IF_NO_PRODUCT_CANDIDATE'})
            if not search_executor_available:
                gaps.append({'rowId': row['rowId'], 'code': 'SEARCH_EXECUTOR_UNAVAILABLE',
                             'scope': 'EXTERNAL_DISCOVERY'})
        for ordinal, url in enumerate(source_urls):
            try:
                exact, anchor = split_address(url)
            except (TransportError, TypeError, ValueError):
                gaps.append({'rowId': row['rowId'], 'code': 'SOURCE_URL_UNSUPPORTED', 'ordinal': ordinal})
                continue
            path = urlsplit(exact).path
            material = 'PDF' if path.lower().endswith('.pdf') else (
                'IMAGE' if re.search(r'\.(png|jpe?g|webp|gif|tiff?)$', path, re.I) else 'HTML')
            routes.append({'rowId': row['rowId'], 'route': 'PROVIDED_DOMAIN' if path in ('', '/')
                           else 'PROVIDED_URL', 'addressRef': {'ordinal': ordinal, 'exactSha256': digest(exact)},
                           'anchor': anchor, 'intendedMaterial': material,
                           'nextRoutes': ['DECLARED_GET_SEARCH', 'CATALOG', 'SITEMAP'] if path in ('', '/') else [],
                           'reason': 'SOURCE_ACCESS_AND_TYPE_CHECK_REQUIRED'})
    return {'routes': routes, 'gaps': gaps, 'discoveryComplete': False}


def declared_get_search(template, terms):
    """Build a verified declared GET form; never invent an action or POST."""
    from urllib.parse import urlencode
    if (template.get('method') != 'GET' or not template.get('verifiedDeclarationRef')
            or not template.get('knownQuerySemanticsRef') or not template.get('actionAllowedRef')
            or not isinstance(template.get('queryParameter'), str)
            or not template['queryParameter']):
        fail('DECLARED_GET_SEARCH_REQUIRED', 'A permitted declared GET search and semantics are required.')
    action, anchor = split_address(template['action'])
    if anchor is not None:
        fail('DECLARED_GET_SEARCH_REQUIRED', 'Search action cannot contain an anchor.')
    query = urlencode([(template['queryParameter'], ' '.join(_text(x, 'term') for x in terms))])
    return action + ('&' if '?' in action and not action.endswith(('?', '&')) else '' if '?' in action else '?') + query


def _priority(edge, part):
    if edge.get('requiredDependency') or edge.get('knownContradiction'):
        return 0, 'REQUIRED_DEPENDENCY_OR_CONTRADICTION'
    context = ' '.join(str(edge.get(k, '')) for k in ('label', 'heading', 'modelContext'))
    # Filename/search rank alone is never an explicit contextual identity signal.
    if re.search(r'(?<![\w-])' + re.escape(part) + r'(?![\w-])', context, re.I):
        return 1, 'EXPLICIT_PART_CONTEXT'
    if edge.get('relevantMaterial'):
        return 2, 'RELEVANT_MATERIAL_CONTEXT'
    return 3, 'BOUNDED_EXPLORATION'


def _usage(request, plan):
    # Historical counters supplied by the durable ledger take precedence. Never
    # derive them from only successful captures (failed admissions also charge).
    if (plan.get('work') or plan.get('bindingsByProposalId') or plan.get('listingPagesByChainId')) and any(
            r['rowId'] not in plan.get('usageByRow', {}) for r in request['rows'] if r['goals']):
        fail('DISCOVERY_USAGE_REQUIRED', 'Existing plans require historical ledger attribution for every row.')
    rows = {r['rowId']: dict(plan.get('usageByRow', {}).get(r['rowId'], {})) for r in request['rows']}
    for usage in rows.values():
        for key in ('rowCandidates', *MATERIAL_QUOTAS.values()):
            usage.setdefault(key, 0)
            if not strict_integer(usage[key]):
                fail('INVALID_DISCOVERY_USAGE', 'Historical usage must be a nonnegative integer.')
    return rows


def _history(plan, rows):
    """Project immutable work plus durable additive bindings/page admissions.

    The coordinator must include all historical admissions, including failures.
    Full ``work`` can supply initial bindings/pages; later attachment events and
    compacted history use bindingsByProposalId/listingPagesByChainId explicitly.
    Neither row count nor a highest page ordinal can replace these identities.
    """
    existing, charged, listings = {}, {}, {}
    for row_id in rows:
        charged[row_id] = set(plan.get('chargedKeysByRow', {}).get(row_id, []))
    for chain, page_keys in plan.get('listingPagesByChainId', {}).items():
        if not isinstance(chain, str) or not isinstance(page_keys, list) or any(not isinstance(k, str) for k in page_keys):
            fail('INVALID_DISCOVERY_HISTORY', 'Listing history requires stable chains and distinct logical page keys.')
        listings[chain] = set(page_keys)
    records = list(plan.get('work', []))
    for pid, bindings in plan.get('bindingsByProposalId', {}).items():
        if not isinstance(bindings, dict):
            fail('INVALID_DISCOVERY_HISTORY', 'Historical proposal bindings must be objects.')
        records.append(bindings | {'proposalId': pid})
    for record in records:
        pid = record.get('proposalId')
        if not pid:
            continue
        history = existing.setdefault(pid, {'rowIds': set(), 'goalRefs': set(),
                                            'targetProposalRef': {'proposalId': pid}})
        row_ids, goals = record.get('rowIds', []), record.get('goalRefs', [])
        if (not isinstance(row_ids, list) or any(not isinstance(r, str) for r in row_ids)
                or not isinstance(goals, list) or any(not isinstance(g, dict)
                    or not isinstance(g.get('rowId'), str) or not isinstance(g.get('goalId'), str) for g in goals)):
            fail('INVALID_DISCOVERY_HISTORY', 'Historical row and goal bindings must retain their identities.')
        history['rowIds'].update(row_ids)
        history['goalRefs'].update((g['rowId'], g['goalId']) for g in goals)
        if record.get('workRef'):
            history['targetProposalRef'] = copy.deepcopy(record['workRef'])
        charge = record.get('logicalChargeKey')
        if row_ids and not charge:
            fail('DISCOVERY_CHARGE_HISTORY_REQUIRED', 'Historical bindings require their logical charge identity.')
        if charge:
            for row_id in row_ids:
                if row_id in charged:
                    charged[row_id].add(charge)
        chain = record.get('paginationChainId')
        if chain:
            if not charge:
                fail('DISCOVERY_LISTING_HISTORY_REQUIRED', 'Listing admissions require distinct historical logical page keys.')
            listings.setdefault(chain, set()).add(charge)
    return existing, charged, listings


def policy_continuation_ref(request, plan, parent_ref):
    """Bind writer-derived stage work without pretending it is extraction."""
    return {'kind': 'POLICY_CONTINUATION',
            'requestRef': {key: request[key] for key in ('requestId', 'requestVersion', 'fingerprint')},
            'parentRef': copy.deepcopy(parent_ref),
            'basisPlanRef': {'planRevision': plan['planRevision'], 'sha256': digest(plan)}}



def preflight_input(request, result):
    """Validate all V2 edge shapes before interpreting an overflow as terminal.

    Ranking/pruning remains unchanged. This validates malformed scopes/locators
    without building or partially admitting any proposed work.
    """
    rows = {row['rowId'] for row in request['rows'] if row['goals']}
    allowed = result.get('rowIds')
    if not isinstance(allowed, list) or any(row not in rows for row in allowed):
        fail('INVALID_DISCOVERY_BINDING', 'Discovery must bind selected request rows.')
    if any(not strict_integer(result.get(key, 0)) for key in ('navigationDepth', 'productLinkDepth')):
        fail('INVALID_DISCOVERY_DEPTH', 'Parent depths must be explicit nonnegative integers.')
    for edge in result['linkProposals']:
        if not isinstance(edge, (dict, inputs.EdgeView)):
            fail('INVALID_DISCOVERY_EDGE', 'Every retained edge requires a proposal object.')
        if not edge.get('locator'):
            fail('DISCOVERY_LOCATOR_REQUIRED', 'Every retained edge requires an extraction locator.')
        bound = edge.get('rowIds', allowed)
        if not isinstance(bound, list) or not bound or any(row not in allowed for row in bound):
            fail('INVALID_DISCOVERY_BINDING', 'Edge cannot expand its parent row scope.')


def propose_expansion(request, plan, verified_result, *, policy_continuation=None, media_history=(),
                      media_alias_policy=None, media_alias_rows=None, image_has_access=None):
    """Rank retained edges fairly, returning bounded proposals and every pruning.

    ``verified_result`` has parentRef/extractionRef, rowIds, linkProposals and
    parent depths. The coordinator must verify those refs and historical row
    counters before this function and recheck admission atomically afterwards.
    ``bindingsByProposalId`` retains additive attachment history;
    ``listingPagesByChainId`` retains all admitted logical listing page keys.
    Outputs include physical proposals, typed additive bindingProposals, and
    projected charge/listing sets for the same atomic durable admission.
    No output here is dispatchable authority. All dependencies are typed.
    """
    compact = verified_result if verified_result.get('inputFormat') == inputs.VERSION else None
    if 'inputFormat' in verified_result and compact is None:
        fail('UNKNOWN_DISCOVERY_INPUT_FORMAT', 'Unsupported discovery input format.')
    if compact is None:
        result = bounded_json(verified_result, maximum=4_000_000)
    else:
        try:
            result = inputs.decode_input(compact)
            preflight_input(request, result)
            inputs.enforce_limits(compact)
        except inputs.DiscoveryInputError as error:
            fail(error.code, str(error), **error.details)
    if not result.get('parentRef'):
        fail('DISCOVERY_PARENT_REQUIRED', 'Verified parent capture and extraction references are required.')
    if policy_continuation is not None:
        # Only the installed writer supplies this after product_expansion has
        # projected policy links from a verified empty content-link input.
        expected = policy_continuation_ref(request, plan, result['parentRef'])
        if (result.get('discoveryOutcome') != 'NO_EXTRACTION'
                or 'extractionRef' not in result or result['extractionRef'] is not None
                or 'policyContinuationRef' in result
                or digest(policy_continuation) != digest(expected)):
            fail('DISCOVERY_PARENT_REQUIRED', 'Policy continuation requires exact typed request/parent/plan lineage.')
        result['policyContinuationRef'] = copy.deepcopy(policy_continuation)
    elif (not result.get('extractionRef') or 'discoveryOutcome' in result
            or 'policyContinuationRef' in result):
        fail('DISCOVERY_PARENT_REQUIRED', 'Verified parent capture and extraction references are required.')
    provenance = ({'policyContinuationRef': result['policyContinuationRef']} if policy_continuation is not None
                  else {'extractionRef': result['extractionRef']})
    links = result.get('linkProposals', [])
    if (compact is None and (not isinstance(links, list) or len(links) > 10000)):
        fail('DISCOVERY_EDGE_LIMIT', 'Extractor must provide at most 10000 retained edges and explicit remainder.')
    limits, usage = discovery_limits(request['effectiveLimits']), _usage(request, plan)
    rows = {row['rowId']: row for row in request['rows'] if row['goals']}
    allowed_rows = result.get('rowIds', list(rows))
    if not isinstance(allowed_rows, list) or any(r not in rows for r in allowed_rows):
        fail('INVALID_DISCOVERY_BINDING', 'Discovery must bind selected request rows.')
    depths = [result.get('navigationDepth', 0), result.get('productLinkDepth', 0)]
    if any(not strict_integer(x) for x in depths):
        fail('INVALID_DISCOVERY_DEPTH', 'Parent depths must be explicit nonnegative integers.')
    if any(not isinstance(edge, (dict, inputs.EdgeView) if compact is not None else dict) for edge in links):
        fail('INVALID_DISCOVERY_EDGE', 'Every retained edge requires a proposal object.')
    bindings = sum(len(edge.get('rowIds', allowed_rows))
                   if isinstance(edge.get('rowIds', allowed_rows), list) else 0 for edge in links)
    if bindings > 60000:
        fail('DISCOVERY_BINDING_LIMIT', 'Partition retained discovery edges before bounded expansion.',
             maximumBindings=60000, proposedBindings=bindings)
    rejected, addresses, ranked, admitted, attachments = [], {}, [], {}, {}
    source_ordinals = {}
    from functools import cache
    if image_has_access is not None:
        image_has_access = cache(image_has_access)
    from .gallery_representations import ANNOTATION as REPRESENTATION
    existing, charged, listings = _history(plan, rows)

    def slug_context(work):
        locator = work.get('locator')
        if isinstance(locator, dict) and locator.get('sitemapSelectionPolicyVersion') == SLUG_POLICY:
            material = work['materialClass']
            return (material, work.get('productDiscoveryStage'), work.get('productCandidate') is True,
                    locator if material == 'HTML' else None)
        return None

    # Mirror the durable writer's logical lookup. A shared address cannot
    # transfer a proposal onto a work definition with a different proof gate.
    charge_context = {work['logicalChargeKey']: slug_context(work)
                      for work in plan.get('work', ()) if work.get('logicalChargeKey')}
    for index, edge in enumerate(links):
        locator = edge.get('locator')
        if not locator:
            fail('DISCOVERY_LOCATOR_REQUIRED', 'Every retained edge requires an extraction locator.')
        kind = edge.get('materialClass') or {'document_links': 'PDF', 'media_links': 'IMAGE',
                                           'navigation_links': 'HTML'}.get(edge.get('kind'), 'HTML')
        try:
            value = edge.get('resolvedUrl')
            if kind == 'IMAGE' and media_alias_policy is not None and isinstance(value,str) and value.startswith('http://'):
                # Comparison-only HTTP occurrence. Validate every other URL
                # component under the same strict URL checks; never rewrite the
                # retained address or authorize an HTTP transport dispatch.
                exact, separator, fragment = value.partition('#')
                validate_url('https://' + exact[len('http://'):])
                anchor = fragment if separator else None
            else:
                exact, anchor = split_address(value)
        except (TransportError, TypeError, ValueError):
            rejected.append({'locator': locator, 'code': 'UNSUPPORTED_DISCOVERED_ADDRESS'})
            continue
        address_hash = digest(exact)
        pid = digest({'parentRef': result['parentRef'], **provenance,
                      'locator': locator, 'kind': kind, 'exactSha256': address_hash})
        bound = edge.get('rowIds', allowed_rows)
        if not isinstance(bound, list) or not bound or any(r not in allowed_rows for r in bound):
            fail('INVALID_DISCOVERY_BINDING', 'Edge cannot expand its parent row scope.')
        bound = sorted(set(bound))
        pagination = edge.get('paginationPage', 0)
        valid_pagination = strict_integer(pagination) and (not pagination or bool(edge.get('listingRef')))
        navigation = depths[0] if valid_pagination and pagination else depths[0] + 1
        product = depths[1] + int(bool(edge.get('productLink')))
        common = None
        if kind not in (*MATERIAL_QUOTAS, 'SITEMAP', 'ROBOTS', 'CATALOG_JSON', 'ITEM_JSON'):
            common = 'UNSUPPORTED_MATERIAL_CLASS'
        elif navigation > limits['navigationDepth']:
            common = 'NAVIGATION_DEPTH_LIMIT'
        elif product > limits['productLinkDepth']:
            common = 'PRODUCT_LINK_DEPTH_LIMIT'
        if not valid_pagination:
            common = 'PAGINATION_IDENTITY_REQUIRED'
        elif pagination > limits['paginationPages']:
            common = 'PAGINATION_PAGE_LIMIT'
        if common:
            rejected.append({'proposalId': pid, 'rowIds': bound, 'locator': locator, 'code': common})
            continue
        proposal = {'proposalId': pid, 'route': edge.get('route', 'CONTEXTUAL_LINK'),
                    'materialClass': kind, 'candidateRole': 'UNCONFIRMED_CANDIDATE',
                    'addressRef': {'kind': 'DISCOVERED_ADDRESS', 'exactSha256': address_hash},
                    'anchor': anchor, 'parentRef': result['parentRef'],
                    'extractionRef': result['extractionRef'], 'locator': locator,
                    'navigationDepth': navigation, 'productLinkDepth': product,
                    'paginationChainId': digest(edge['listingRef']) if edge.get('listingRef') else None,
                    'paginationPage': pagination, 'dependencyRefs': [
                        {'kind': 'DISCOVERY_PARENT', 'ref': result['parentRef']}],
                    'requiredChecks': ['CURRENT_ACCESS', 'ROBOTS', 'NETWORK', 'SOURCE_ROLE'],
                    'disposition': 'PROPOSED_ONLY', 'rowIds': [], 'goalRefs': []}
        if policy_continuation is not None:
            proposal['policyContinuationRef'] = copy.deepcopy(policy_continuation)
        logical = {'exactAddressSha256': address_hash}
        if edge.get('logicalAcquisitionRef') and edge.get('lineageRef'):
            logical = {'logicalAcquisitionRef': edge['logicalAcquisitionRef']}
            proposal['lineageRef'] = copy.deepcopy(edge['lineageRef'])
        proposal['logicalChargeKey'] = digest({'requestFingerprint': request['fingerprint'],
                                             'materialClass': kind, **logical})
        for product_key in ('productDiscoveryStage', 'productCandidate', 'genericAcquisition', 'productSourceStatus', 'passportRoute'):
            if product_key in edge:
                proposal[product_key] = copy.deepcopy(edge[product_key])
        for catalog_key in ('catalogFeedId', 'catalogDescriptorSha256', 'catalogPage'):
            if catalog_key in edge:
                proposal[catalog_key] = copy.deepcopy(edge[catalog_key])
        if edge.get('sourceProofRef'):
            proposal['dependencyRefs'].append({'kind': 'SOURCE_PROOF', 'ref': edge['sourceProofRef']})
        source_ordinals[pid] = getattr(edge, 'ordinal', index)
        addresses[address_hash] = {'exactSha256': address_hash, 'exactUrl': exact}
        for row_id in bound:
            priority, reason = _priority(edge, rows[row_id]['partText'])
            if (priority == 3 and kind in ('IMAGE', 'PDF') and row_id in edge.get('namedAsPageRows', ())
                    and result.get('productDecisions', {}).get(row_id, {}).get('decision') == 'ACCEPTED'):
                priority, reason = 2, 'NAMED_AS_PAGE_FILE'
            order = (2, '', '', index)
            if kind == 'IMAGE' and priority != 0:
                from .gallery_priority import tier
                image_tier, proof = tier(edge, rows[row_id], result)
                if image_tier < 2:
                    priority = 1
                    reason = 'EXPLICIT_PART_CONTEXT' if image_tier == 0 else 'SOURCE_BOUND_PROFILE_GALLERY'
                    order = (image_tier, exact, digest(locator), index)
                    if proof:
                        proposal.setdefault('priorityEvidenceByRow', {})[row_id] = copy.deepcopy(proof)
                if (row_id in edge.get('visiblePrimaryImageRows', ())
                        and result.get('productDecisions', {}).get(row_id, {}).get('decision') == 'ACCEPTED'):
                    priority, reason = 1, 'EXACT_OWNER_PRIMARY_IMAGE'
                    order = (-1, exact, digest(locator), index)
            value_for_row = proposal
            representation = None
            if kind == 'IMAGE' and media_alias_policy is not None and (
                    media_alias_rows is None or row_id in media_alias_rows):
                representation = edge.get(REPRESENTATION, {}).get(row_id)
            if representation and representation['parentRef'] == result['parentRef']:
                value_for_row = {**proposal, 'galleryRepresentation': representation}
                if representation['original'] == exact:
                    priority, reason = min(priority, 1), 'SELECTED_ITEM_GALLERY_ORIGINAL'
            ranked.append((priority, row_id, kind, order, pid, reason, value_for_row))
    from .media_alias import VERSION as ALIAS_VERSION
    if media_alias_policy is not None:
        if media_alias_policy != ALIAS_VERSION:
            fail('UNKNOWN_MEDIA_ALIAS_POLICY', 'Unknown IMAGE grouping policy.')
        # Qualify IMAGE identities by row before admitted[proposalId] combines them.
        # A row can already own a different immutable representative than its sibling.
        from .media_alias import groups, image_key, key_sha256, charge_key, proposal_id, VERSION as ALIAS_VERSION, PROPOSAL_VERSION
        image_buckets, ordinary = {}, []
        for item in ranked:
            if item[2] != 'IMAGE' or media_alias_rows is not None and item[1] not in media_alias_rows:
                ordinary.append(item)
                continue
            priority, row_id, kind, order, legacy, reason, value = item
            url = addresses[value['addressRef']['exactSha256']]['exactUrl']
            occurrence = {'url': url, 'ordinal': source_ordinals.get(legacy, order[-1]), 'item': item}
            image_buckets.setdefault(row_id, []).append(occurrence)
        ranked = ordinary
        for row_id, occurrences in image_buckets.items():
            originals = {x['url'] for x in occurrences if x['item'][5] == 'SELECTED_ITEM_GALLERY_ORIGINAL'}
            retained = []
            for occurrence in occurrences:
                proposal = occurrence['item'][6]
                representation = proposal.get('galleryRepresentation')
                if (representation and occurrence['url'] not in originals and representation['original'] in originals
                        and not (image_has_access and image_has_access(occurrence['url'])
                                 and not image_has_access(representation['original']))):
                    rejected.append({'proposalId': proposal['proposalId'], 'rowIds': [row_id],
                        'locator': proposal['locator'], 'code': 'GALLERY_LINKED_REPRESENTATION',
                        'galleryRepresentation': representation})
                else:
                    retained.append(occurrence)
            occurrences = retained
            keys = {image_key(x['url']) for x in occurrences}
            historical = [x for x in media_history if row_id in x['rowIds'] and image_key(x['url']) in keys]
            for representative, members, partition in groups([*occurrences, *historical], preferred=image_has_access):
                source_members = [x for x in members if 'item' in x]
                if not source_members:
                    continue
                leader = next((x for x in source_members if x['url'] == representative['url']), min(source_members, key=lambda x: x['ordinal']))
                leader_legacy = leader['item'][4]
                charge = representative.get('logicalChargeKey') or charge_key(request, representative['url'], partition)
                best_priority = min(x['item'][0] for x in source_members)
                primary = any(x['item'][3][0] == -1 for x in source_members)
                for member in source_members:
                    priority, _, kind, order, legacy, reason, original = member['item']
                    value = copy.deepcopy(original)
                    pid = proposal_id(legacy, row_id)
                    value.update(proposalId=pid, legacyProposalId=legacy,
                        mediaAliasPolicyVersion=ALIAS_VERSION, mediaAliasProposalVersion=PROPOSAL_VERSION,
                        logicalChargeKey=charge,
                        mediaAliasBinding={'comparisonKeySha256': key_sha256(member['url']),
                            'representativeAddressSha256': digest(representative['url']),
                            'representativeProposalId': proposal_id(leader_legacy, row_id),
                            'sourceOrdinal': member['ordinal'], 'sha256Partition': partition,
                            'isAlias': digest(member['url']) != digest(representative['url']) or legacy != leader_legacy,
                            **({'workRef': {'workId': representative['workId']}} if representative.get('workId') else {})})
                    # A representative precedes aliases even when an alias had a
                    # stronger gallery hint. Scheduling rank is never ownership.
                    ranked.append((best_priority, row_id, kind,
                        ((0 if primary else 2) + (0 if member is leader else 1),
                         '' if reason == 'SELECTED_ITEM_GALLERY_ORIGINAL' else representative['url'], '',
                         value['galleryRepresentation']['anchor']['start'] if reason == 'SELECTED_ITEM_GALLERY_ORIGINAL'
                         else member['ordinal']), pid, reason, value))
    def missing_image_access(item):
        if image_has_access is None or item[2] != 'IMAGE':
            return False
        proposal = item[6]
        alias = proposal.get('mediaAliasBinding', {})
        if alias.get('workRef'):
            return False  # Existing immutable representative, not new work.
        ref = alias.get('representativeAddressSha256', proposal['addressRef']['exactSha256'])
        return not image_has_access(addresses[ref]['exactUrl'])

    if image_has_access is not None:
        ranked = [(3 if missing_image_access(item) else item[0], *item[1:]) for item in ranked]
    # One row/class bucket per priority. Rotate buckets after each item so a
    # prolific gallery cannot starve another selected row's documents/catalog.
    for priority in range(4):
        buckets = defaultdict(deque)
        for item in sorted((x for x in ranked if x[0] == priority),
                           key=lambda x: (x[1], x[2], missing_image_access(x), x[3], x[4])):
            buckets[(item[1], item[2])].append(item)
        classes = {row_id: deque(sorted(key for key in buckets if key[0] == row_id))
                   for row_id in sorted({key[0] for key in buckets})}
        active = deque(sorted(classes))
        while active:
            active_row = active.popleft()
            key = classes[active_row].popleft()
            _, row_id, kind, _, pid, reason, proposal = buckets[key].popleft()
            if buckets[key]:
                classes[active_row].append(key)
            if classes[active_row]:
                active.append(active_row)
            if pid in admitted and row_id in admitted[pid]['rowIds']:
                continue
            row_goals = {(row_id, goal['goalId']) for goal in rows[row_id]['goals']}
            history = existing.get(pid)
            missing_goals = row_goals - history['goalRefs'] if history else row_goals
            if history and row_id in history['rowIds'] and not missing_goals:
                rejected.append({'proposalId': pid, 'rowIds': [row_id], 'locator': proposal['locator'],
                                 'code': 'PROPOSAL_BINDING_ALREADY_PRESENT'})
                continue
            logical_charge = proposal['logicalChargeKey']
            context = slug_context(proposal)
            if logical_charge in charge_context and charge_context[logical_charge] != context:
                rejected.append({'proposalId': pid, 'rowIds': [row_id], 'locator': proposal['locator'],
                                 'code': 'REVIEW_SITEMAP_SLUG_CONTEXT'})
                continue
            counter = usage[row_id]
            quota = MATERIAL_QUOTAS.get(kind)
            already_charged = proposal['logicalChargeKey'] in charged[row_id]
            chain = proposal['paginationChainId']
            pages = listings.setdefault(chain, set()) if chain else set()
            if chain and proposal['logicalChargeKey'] not in pages and len(pages) >= limits['paginationPages']:
                rejected.append({'proposalId': pid, 'rowIds': [row_id], 'locator': proposal['locator'],
                                 'paginationChainId': chain, 'code': 'PAGINATION_PAGE_LIMIT',
                                 'resource': 'paginationPages'})
                continue
            code = None if already_charged else 'ROW_CANDIDATE_LIMIT' if counter['rowCandidates'] >= limits['rowCandidates'] else (
                'ROW_MATERIAL_LIMIT' if quota and counter[quota] >= limits[quota] else None)
            if code:
                rejected.append({'proposalId': pid, 'rowIds': [row_id], 'locator': proposal['locator'],
                                 'code': code, 'resource': quota if code == 'ROW_MATERIAL_LIMIT' else 'rowCandidates',
                                 **({'galleryRepresentation': proposal['galleryRepresentation']}
                                    if reason == 'SELECTED_ITEM_GALLERY_ORIGINAL' else {})})
                continue
            if history:
                if pid not in attachments:
                    attachments[pid] = {'kind': 'ATTACH_ROW_GOALS', 'proposalId': pid,
                        'targetProposalRef': copy.deepcopy(history['targetProposalRef']),
                        'logicalChargeKey': proposal['logicalChargeKey'],
                        'rowIds': [], 'goalRefs': [], 'logicalChargeRowIds': [],
                        'dependencyRefs': copy.deepcopy(proposal['dependencyRefs']),
                        'requiredChecks': copy.deepcopy(proposal['requiredChecks']), 'disposition': 'PROPOSED_ONLY'}
                attachment = attachments[pid]
                attachment['rowIds'].append(row_id)
                attachment['goalRefs'].extend({'rowId': r, 'goalId': g} for r, g in sorted(missing_goals))
                if not already_charged:
                    attachment['logicalChargeRowIds'].append(row_id)
                history['rowIds'].add(row_id)
                history['goalRefs'].update(missing_goals)
            else:
                if pid not in admitted:
                    admitted[pid] = copy.deepcopy(proposal) | {'priority': priority, 'priorityReason': reason}
                admitted[pid]['rowIds'].append(row_id)
                admitted[pid]['goalRefs'].extend({'rowId': r, 'goalId': g} for r, g in sorted(row_goals))
            charge_context.setdefault(logical_charge, context)
            if chain:
                pages.add(proposal['logicalChargeKey'])
            if not already_charged:
                counter['rowCandidates'] += 1
                if quota:
                    counter[quota] += 1
                charged[row_id].add(proposal['logicalChargeKey'])
    selected_hashes = {p['addressRef']['exactSha256'] for p in admitted.values()}
    return {'format': VERSION, **({'mediaAliasPolicyVersion': ALIAS_VERSION, 'mediaAliasRowIds': sorted(rows if media_alias_rows is None else media_alias_rows)} if media_alias_policy else {}), 'inputDigest': inputs.input_digest(compact) if compact is not None else digest(result),
            'parentRef': result['parentRef'],
            'proposals': list(admitted.values()), 'rejectedEdges': rejected,
            'bindingProposals': list(attachments.values()),
            'restrictedAddresses': [addresses[h] for h in sorted(selected_hashes)],
            'projectedUsageByRow': usage,
            'projectedChargedKeysByRow': {r: sorted(keys) for r, keys in sorted(charged.items())},
            'projectedListingPagesByChainId': {c: sorted(keys) for c, keys in sorted(listings.items())},
            'coverageDeltas': [],
            'remainder': {'unknown': bool(result.get('remainingUnknown', True)),
                          'extractorRemainder': copy.deepcopy(result.get('remainder')),
                          'prunedEdges': len(rejected)}, 'discoveryComplete': False}

PRODUCT_ROUTES = ('COMMENT', 'SITEMAP', 'DECLARED_GET_SEARCH', 'TAVILY')


def product_source_policy(policy, comment_urls_by_row):
    """Explicit project URLs are authoritative; a unique Comment host is fallback.

    Conflicting Comment hosts cannot silently authorize several manufacturers.
    Retain row association and input provenance; this grants no network access.
    """
    from .search_tavily import official_domains
    result = copy.deepcopy(policy)
    urls = policy['sourceUrls']['value']
    def hosts(values):
        found = set()
        for url in values:
            try:
                host = validate_url(split_address(url)[0]).host
                official_domains({'officialDomains': [host]})
            except (TransportError, TypeError, ValueError):
                continue
            found.add(host)
        return sorted(found)
    domains = hosts(urls)
    origin = 'PROJECT_CONTEXT' if domains else 'COMMENT'
    if not domains:
        candidates = hosts(url for values in comment_urls_by_row.values() for url in values)
        domains = candidates if len(candidates) == 1 else []
    result['officialDomains'] = domains
    result['officialDomainBasis'] = origin if domains else 'UNRESOLVED'
    result['commentUrlsByRow'] = {row: list(dict.fromkeys(url for url in values
        if official_candidate(url, domains))) for row, values in comment_urls_by_row.items()}
    return result


def product_search_queries(part):
    """The only paid variation is the original part with separators removed."""
    part = _text(part, 'partText')
    compact = re.sub(r'[\s\W_]+', '', part)
    return [[part]] + ([[compact]] if compact and compact != part else [])


def product_discovery_step(*, official_domains, history=(), search_enabled=False):
    """Pure next-step policy over verified retained route outcomes.

    Callers must verify closure, complete coverage and current authority before
    supplying an outcome. This function neither fetches nor persists a result.
    A failed/incomplete channel permanently prevents a negative conclusion.
    """
    from .search_tavily import official_domains as validate_domains
    if not official_domains:
        return {'state': 'BLOCKED', 'reasonCode': 'SEARCH_SCOPE_REQUIRED', 'nextRoute': None,
                'candidates': [], 'notFoundInCheckedScope': False}
    domains = validate_domains({'officialDomains': official_domains})
    if not isinstance(history, (tuple, list)) or len(history) > len(PRODUCT_ROUTES):
        fail('INVALID_PRODUCT_DISCOVERY_HISTORY', 'A bounded ordered cascade is required.')
    candidates = []
    complete = True
    for index, outcome in enumerate(history):
        if not isinstance(outcome, dict) or outcome.get('route') != PRODUCT_ROUTES[index]:
            fail('INVALID_PRODUCT_DISCOVERY_HISTORY', 'Routes must retain their original cascade order.')
        values = outcome.get('candidates', [])
        if not isinstance(values, list) or len(values) > 30:
            fail('INVALID_PRODUCT_DISCOVERY_HISTORY', 'Candidate outcomes must be bounded lists.')
        candidates.extend(url for url in values if official_candidate(url, domains))
        complete &= (outcome.get('complete') is True and outcome.get('remainingUnknown') is False
                     and outcome.get('gaps') == [] and not outcome.get('failureCode'))
    if candidates:
        return {'state': 'CANDIDATE', 'nextRoute': None, 'candidates': list(dict.fromkeys(candidates)),
                'notFoundInCheckedScope': False}
    if len(history) == len(PRODUCT_ROUTES):
        return {'state': 'CHECKED_SCOPE_NOT_FOUND' if complete else 'INCOMPLETE', 'nextRoute': None,
                'candidates': [], 'notFoundInCheckedScope': bool(complete)}
    route = PRODUCT_ROUTES[len(history)]
    if route == 'TAVILY' and search_enabled is not True:
        return {'state': 'NOT_FOUND_WITHOUT_FALLBACK' if complete else 'INCOMPLETE',
                'reasonCode': 'SEARCH_DISABLED', 'needsOperator': True, 'nextRoute': None,
                'candidates': [], 'notFoundInCheckedScope': False}
    return {'state': 'PENDING', 'nextRoute': route, 'candidates': [], 'notFoundInCheckedScope': False}


def product_search_request(request, row, *, manufacturer, brands=(), provider_ref,
                           reservation_ref, scope=None, searches_used=0):
    """Only exact part then separator variation; the general budget remains six.

    Historical ordinal must come from durable accounting before dispatch. This
    helper constructs an envelope; it cannot reserve or authorize a paid call.
    """
    queries = product_search_queries(row['partText'])
    if not strict_integer(searches_used) or searches_used >= len(queries):
        fail('ROW_SEARCH_LIMIT', 'The paid product search budget is exhausted.')
    from .search_tavily import official_domains
    official_domains(scope)
    if not isinstance(brands, (list, tuple)):
        fail('INVALID_DISCOVERY_INPUT', 'Supply explicit brand names.')
    terms = [manufacturer, *brands, *queries[searches_used]]
    return search_request(request, row, manufacturer=manufacturer, brands=brands,
        provider_ref=provider_ref, reservation_ref=reservation_ref, scope=scope,
        searches_used=searches_used, query_terms=terms,
        variation_reason='PART_SEPARATORS_REMOVED' if searches_used else None)

PRODUCT_STAGES = ('COMMENT', 'CATALOG', 'SITEMAP', 'SITE_SEARCH')
SITEMAP_COVERAGE_CODES = frozenset({'SITEMAP_BRANCH_UNEXAMINED',
    'SITEMAP_RELEVANCE_NOT_ESTABLISHED', 'SITEMAP_PROPOSAL_LIMIT', 'SITEMAP_ENTRY_LIMIT',
    'NAVIGATION_DEPTH_LIMIT', 'SITEMAP_CYCLE', 'SITEMAP_CHILD_DOMAIN_REVIEW',
    'SITEMAP_INVALID_LOCATION'})  # One unusable <loc>: partial coverage, never proof of absence.
PRODUCT_DEPENDENCY_GAPS = frozenset({'HTML5_REPAIR_AND_RENDERING_NOT_PERFORMED',
    'BROWSER_STATE_NOT_OBSERVED','BROWSER_AUDIT_NOT_PERFORMED','LINKED_RESOURCE_NOT_ACQUIRED_OR_READ',
    'EXECUTABLE_SCRIPT_NOT_EVALUATED', 'LAZY_SRCSET_NOT_PARSED', 'SRCSET_NOT_PARSED',
    'PROPERTY_OWNER_UNKNOWN', 'LAZY_MEDIA_ATTRIBUTE_UNSUPPORTED', 'NON_HTTP_OR_UNRESOLVED_LINK'})
PRODUCT_DOM_REPAIR_GAPS = frozenset({'DUPLICATE_HTML_ATTRIBUTE', 'UNMATCHED_END_TAG',
    'IMPLICIT_END_REPAIR', 'INVALID_JSON'})


def has_unread_frame(extracted):
    """No iframe is read by the inert extractor, including srcdoc/no-src nodes."""
    return bool(extracted) and (
        any(gap.get('code') == 'FRAME_CONTENT_NOT_READ' for gap in extracted.get('gaps', ())
            if isinstance(gap, dict))
        or any(node.get('tag') == 'iframe' for node in extracted.get('dom', {}).get('nodes', ())
               if isinstance(node, dict)))


def product_extraction_failure(extracted, response_gaps=(), *, structured_exact=False, heading_table=False, causal=None):
    """One gap policy for candidate selection and durable discovery consumption.

    Repairs cannot move a structured SKU, but can move a heading/table cell.
    Unknown gaps and finite-envelope failures always retain incompleteness.
    Nonproduct pages can be rejected without interpreting repaired table facts.
    """
    if extracted is None or response_gaps or has_unread_frame(extracted) and not structured_exact:
        return 'EXTRACTION_INCOMPLETE'
    from .html_causal_policy import selected, nonmaterial
    causal = causal if causal is not None and causal == selected(extracted) else None
    for ordinal, gap in enumerate(extracted.get('gaps', [])):
        if nonmaterial(causal, ordinal, gap): continue
        code = gap.get('code') if isinstance(gap, dict) else None
        if code in PRODUCT_DEPENDENCY_GAPS or code == 'FRAME_CONTENT_NOT_READ' and structured_exact:
            continue
        if code in PRODUCT_DOM_REPAIR_GAPS and (structured_exact or not heading_table):
            continue
        return 'EXTRACTION_INCOMPLETE'
    return None


def new_product_discovery(*, has_comment):
    stages = [{'stage': stage, 'status': 'PENDING', 'candidates': [], 'reason': None} for stage in PRODUCT_STAGES]
    if not has_comment:
        stages[0].update(status='SKIPPED', reason='NO_COMMENT_LINK')
    return {'format': 'M02_PRODUCT_DISCOVERY_V1', 'stages': stages, 'selected': None, 'outcome': 'RUNNING'}


def transition_product_discovery(state, stage, *, status, candidates=(), reason=None, coverage=None):
    """Immutable ordered stage transition; exact address references deduplicate."""
    result = copy.deepcopy(state)
    if stage not in PRODUCT_STAGES or status not in {'PENDING', 'RUNNING', 'COMPLETED', 'SKIPPED', 'FAILED'}:
        fail('INVALID_PRODUCT_DISCOVERY_STATE', 'Supported stage and status required.')
    index = PRODUCT_STAGES.index(stage)
    if any(s['status'] not in {'COMPLETED', 'SKIPPED'} or any(c['decision']=='ACCEPTED' for c in s['candidates'])
           for s in result['stages'][:index]):
        fail('PRODUCT_DISCOVERY_ORDER', 'An earlier stage is not exhausted.')
    if result['outcome'] == 'INCOMPLETE':
        return result
    target = result['stages'][index]
    if coverage is not None:
        codes = coverage.get('reasonCodes') if isinstance(coverage, dict) else None
        if (stage != 'SITEMAP' or not isinstance(coverage, dict) or set(coverage) != {'incomplete', 'reasonCodes'}
                or coverage['incomplete'] is not True or not isinstance(codes, list) or not codes
                or any(not isinstance(code, str) or code not in SITEMAP_COVERAGE_CODES for code in codes)):
            fail('INVALID_SITEMAP_COVERAGE', 'Verified finite sitemap coverage codes required.')
        previous = target.get('coverage', {}).get('reasonCodes', [])
        target['coverage'] = {'incomplete': True, 'reasonCodes': sorted(set(previous) | set(codes))}
    if result['selected'] and result['selected']['stage'] != stage:
        return result
    for candidate in candidates:
        if (set(candidate) != {'url','addressRef','decision','reason'} or not candidate['addressRef']
                or candidate['decision'] not in {'ACCEPTED','REJECTED'} or not candidate['reason']):
            fail('INVALID_PRODUCT_DISCOVERY_CANDIDATE', 'Retained decision and address evidence required.')
        if not any(c['addressRef'] == candidate['addressRef'] for c in target['candidates']):
            target['candidates'].append(copy.deepcopy(candidate))
    if stage == 'SITEMAP' and status in {'COMPLETED', 'SKIPPED'} and target.get('coverage', {}).get('incomplete'):
        # Coverage blocks only a negative conclusion. Retained exact HTML can
        # finish successfully after all admitted work and captures have drained.
        status = 'COMPLETED' if any(c['decision'] == 'ACCEPTED' for c in target['candidates']) else 'FAILED'
        reason = 'SITEMAP_INCOMPLETE'
    target.update(status=status, reason=reason)
    if any(s['status']=='FAILED' for s in result['stages']):
        result['outcome']='INCOMPLETE'
        return result
    accepted = next((c for c in target['candidates'] if c['decision']=='ACCEPTED'), None)
    if accepted:
        result['selected'] = result['selected'] or {'stage':stage, 'url':accepted['url'], 'addressRef':accepted['addressRef']}
        for later in result['stages'][index+1:]:
            later.update(status='SKIPPED', reason='EARLIER_STAGE_ACCEPTED')
        result['outcome']='FOUND' if status=='COMPLETED' else 'RUNNING'
    elif all(s['status'] in {'COMPLETED','SKIPPED'} for s in result['stages']):
        result['outcome']='NOT_FOUND_WITHOUT_FALLBACK'
    return result


def product_page_decision(part, url, address_ref, response, extracted, domains, route=None):
    """Discovery selection requires retained current bytes and product structure.

    Selection is a collection candidate decision; field applicability remains M03.
    URL spelling alone never establishes the requested part or a product page.
    """
    valid = validate_url(split_address(url)[0])
    reason = None
    if not official_candidate(url, domains): reason='NOT_OFFICIAL_DOMAIN'
    elif (not address_ref or not extracted or response.get('bodyComplete') is not True
          or not (response.get('rawBlob') or response.get('decodedBlob')) or not response.get('extractionRef')):
        reason='FETCH_FAILED'
    elif response.get('status') != 200: reason='FETCH_FAILED' if response.get('status',500)>=500 else 'NOT_PRODUCT_PAGE'
    else:
        product_types = ('Product', 'https://schema.org/Product')
        # JSON arrays retain property pointers in rawProperties; their scalar
        # observations preserve the exact owning structured object identity.
        typed_objects = {o.get('structuredObjectId') for o in extracted.get('observations', [])
            if o.get('rawLabel') == '@type' and o.get('rawValue') in product_types
            and isinstance(o.get('structuredObjectId'), str)}
        def is_product(obj):
            kind = obj.get('rawProperties', {}).get('@type')
            kinds = kind if isinstance(kind, (list, tuple)) else [kind]
            return obj.get('objectId') in typed_objects or any(value in product_types for value in kinds)
        nodes = {node['nodeId']: node for node in extracted.get('dom', {}).get('nodes', ())}
        def in_main_document(obj):
            node = nodes.get(obj.get('locator', {}).get('nodeId'))
            seen = set()
            while node is not None and node['nodeId'] not in seen:
                if node.get('tag') == 'iframe':
                    return False
                seen.add(node['nodeId'])
                node = nodes.get(node.get('parentNodeId'))
            return True
        products = [o.get('rawProperties', {}) for o in extracted.get('structuredObjects', [])
            if is_product(o) and in_main_document(o)]
        from product_mvp.adapter_contract import part_numbers_match
        identifiers = [value for product in products for key in ('sku','mpn','productID')
                       if isinstance(value := product.get(key), (str,int))
                       and not isinstance(value,bool) and str(value).strip()]
        exact = any(part_numbers_match(str(value),part) for value in identifiers)
        headings = [o for o in extracted.get('observations',[]) if o.get('textRole')=='HEADING'
                    and not o.get('hiddenSignals') and o.get('contentRole')!='UI_SOURCE_CONTENT']
        from product_mvp.adapter_contract import normalize_part_number
        def heading_matches(text):
            if not isinstance(text, str): return False
            match = re.search(r'(?<![\w./-])'+re.escape(normalize_part_number(part))+r'(?![\w./-])',
                normalize_part_number(text))
            return bool(match and part_numbers_match(match.group(), part))
        matches = [o for o in headings if heading_matches(o.get('rawText'))]
        failure = product_extraction_failure(extracted, response.get('gaps', []),
            structured_exact=exact, heading_table=bool(matches and extracted.get('tables')))
        if failure: reason=failure
        elif exact: reason='EXACT_PART_STRUCTURED_PRODUCT'
        elif identifiers: reason='PART_MISMATCH'
        elif not products and not extracted.get('tables'): reason='NOT_PRODUCT_PAGE'
        elif not matches: reason='PART_MISMATCH'
        elif extracted.get('tables'): reason='REVIEW_HEADING_ONLY' if route == 'PASSPORT_ROUTE' else 'EXACT_PART_PRODUCT_HEADING'
        else: reason='NOT_PRODUCT_PAGE'
        # Old accepted identities and every existing failure keep their result.
        # Only the empty rawProperties identity route has an additive fallback.
        if not identifiers and not exact and not reason.startswith('EXACT_PART_'):
            from .microdata_owner import resolve
            from .html_causal_policy import selected
            causal = selected(extracted)
            # B1 keeps its old result first; B2 can admit only the same exact
            # literal owner whose capture-wide writer proof covers every repair.
            if causal is not None:
                owner = resolve(extracted, nodes, part, causal=causal)
                owner_failure = product_extraction_failure(extracted, response.get('gaps', []),
                    heading_table=bool(matches and extracted.get('tables')), causal=causal)
                if owner['exact'] and not owner_failure:
                    reason = 'EXACT_PART_' + owner['version']
            if (reason in {'EXTRACTION_INCOMPLETE', 'NOT_PRODUCT_PAGE', 'PART_MISMATCH'} and not response.get('gaps')
                    and route != 'PASSPORT_ROUTE'):
                from .selected_item import METHOD, selected_item_proof
                from .series_row import METHOD as SERIES_ROW, series_row_proof
                if selected_item_proof(extracted, url, part):
                    reason = METHOD
                elif series_row_proof(extracted, url, part):
                    reason = SERIES_ROW
        if route == 'PASSPORT_ROUTE' and reason.startswith('EXACT_PART_'):
            # Passport candidates carry no operator identity authority. A family
            # or listing never becomes an exact product through one child SKU.
            main_objects = [obj for obj in extracted.get('structuredObjects', []) if in_main_document(obj)]
            main_ids = {obj.get('objectId') for obj in main_objects}
            kinds = {o.get('rawValue') for o in extracted.get('observations', [])
                if o.get('rawLabel') == '@type' and o.get('structuredObjectId') in main_ids
                and isinstance(o.get('rawValue'), str)}
            for obj in main_objects:
                kind = obj.get('rawProperties', {}).get('@type')
                kinds.update(value for value in (kind if isinstance(kind, (list, tuple)) else [kind])
                    if isinstance(value, str))
            product_ids = {obj.get('objectId') for obj in main_objects if is_product(obj)}
            skus = [value for product in products if isinstance(value := product.get('sku'), (str, int))
                and not isinstance(value, bool) and str(value).strip()]
            skus.extend(o['rawValue'] for o in extracted.get('observations', [])
                if o.get('rawLabel') == 'sku' and o.get('structuredObjectId') in product_ids
                and isinstance(o.get('rawValue'), (str, int)) and not isinstance(o.get('rawValue'), bool)
                and str(o['rawValue']).strip())
            if kinds & {'ProductGroup', 'https://schema.org/ProductGroup', 'http://schema.org/ProductGroup'}:
                reason = 'REVIEW_PRODUCT_GROUP'
            elif kinds & {'ItemList', 'https://schema.org/ItemList', 'http://schema.org/ItemList',
                    'CollectionPage', 'https://schema.org/CollectionPage', 'http://schema.org/CollectionPage'}:
                reason = 'REVIEW_LISTING'
            elif len({normalize_part_number(str(value)) for value in skus}) > 1:
                reason = 'REVIEW_MULTIPLE_STRUCTURED_SKUS'
    return {'url':valid.safe_url, 'addressRef':copy.deepcopy(address_ref),
            'decision':'ACCEPTED' if reason.startswith('EXACT_PART_') else 'REJECTED', 'reason':reason}
