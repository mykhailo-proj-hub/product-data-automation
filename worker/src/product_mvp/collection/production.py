"""Installed single-hop production coordinator; no API-supplied executor code."""
from pathlib import Path
import json
import time
from uuid import UUID
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import re

from . import contracts as c
from .blobs import BlobRef
from .http_executor import CaptureContext, collect_http_hop
from .item_data import KEY as ITEM_REGISTRY, MATERIAL as ITEM_DATA, item_link, method_for, site_for
from .http_transport import DispatchPermit, SingleHopHttpTransport, TlsCertificateVerificationFailed
from .profiles import FRESHNESS_FULL_GET_ONLY, check_deployment, retained_capture_age
from .robots import robots_response
from .sitemap import SLUG_POLICY
from .composition import inspect_composition, recheck_composition, require_composition
from .document_coordinator import DocumentCoordinator
from .http_affinity import _HttpInvalidated, _rejected


def product_search_executor(*, search_enabled=False, client=None, sink=None):
    """Fail closed at installation until typed durable search accounting exists.

    SEARCH_ENABLED alone cannot authorize a paid call. The existing physical
    HTTP resource reservations cannot account provider credits or unknown costs.
    Client/sink injection is reserved for the pending accounting integration;
    neither a live client nor a secret file is opened at this boundary.
    """
    if search_enabled is not True and search_enabled != 'true':
        return None
    c.fail('SEARCH_ACCOUNTING_UNAVAILABLE',
           'Paid product discovery requires durable query reservations and credit accounting.', 503)


def host_clock_sample():
    """Linux host/container monotonic boot identity, never a per-worker UUID.

    Other installations must inject a trusted platform equivalent. A missing
    identity is a deployment error, not permission to reset persisted clocks.
    """
    try:
        boot = str(UUID(Path('/proc/sys/kernel/random/boot_id').read_text().strip()))
    except (OSError, ValueError):
        c.fail('TRUSTED_CLOCK_UNAVAILABLE','A stable host boot identity is required.',503)
    return {'bootId':boot,'monotonicMilliseconds':time.monotonic_ns()//1000000}


def _slug_self_canonical(extracted, exact_url):
    """A canonical must be a unique link declaration in the document head."""
    nodes = extracted.get('dom', {}).get('nodes', ())
    document_parents = {node['nodeId'] for node in nodes if node['tag'] == '#document'}
    head_parents = document_parents | {node['nodeId'] for node in nodes
        if node['tag'] == 'html' and node['parentNodeId'] in document_parents}
    heads = {node['nodeId'] for node in nodes if node['tag'] == 'head' and node['parentNodeId'] in head_parents}
    canonical_nodes = {node['nodeId'] for node in nodes if node['tag'] == 'link'
        and node['parentNodeId'] in heads
        and 'canonical' in (node['attributes'].get('rel') or '').casefold().split()}
    if len(heads) != 1 or len(canonical_nodes) != 1:
        return False
    return [link['resolvedUrl'] for link in extracted['linkProposals']
            if link.get('locator', {}).get('nodeId') in canonical_nodes] == [exact_url]


def _ref(payload):
    return BlobRef(payload['sha256'],payload['sizeBytes'],payload['accessDomainHash'])


def retry_after_policy(headers, *, now, fallback_seconds=5):
    """Preserve longest server delay; invalid/unrepresentable values block origin."""
    values=[value.strip() for key,value in headers if key.lower()=='retry-after']
    delays=[]
    for value in values:
        try:
            if value.isascii() and value.isdigit() and len(value)<=15:
                delay=int(value)*1000
            else:
                target=parsedate_to_datetime(value)
                if target.tzinfo is None: raise ValueError()
                delay=max(0,math.ceil((target-now).total_seconds()*1000))
            if delay>10**15: raise ValueError()
            delays.append(delay)
        except (ValueError,TypeError,OverflowError):
            return {'delayMilliseconds':0,'requiresReconciliation':True,'reason':'INVALID_OR_UNREPRESENTABLE_RETRY_AFTER',
                    'headersSha256':c.digest(headers),'parsedAt':now.isoformat()}
    return {'delayMilliseconds':max(delays) if delays else fallback_seconds*1000,
            'requiresReconciliation':False,'reason':'SERVER_RETRY_AFTER' if delays else 'DEFAULT_429_BACKOFF',
            'headersSha256':c.digest(headers),'parsedAt':now.isoformat()}


class ProductionCoordinator(DocumentCoordinator):
    def __init__(self, store, blob_store, *, storage_root_id, deployment, composition_receipt=None,
                 transport=None, clock_sample=host_clock_sample, search_enabled=False):
        self.search_executor=product_search_executor(search_enabled=search_enabled)
        self.store,self.blobs=store,blob_store
        self._http_scans = {}
        self.composition=composition_receipt or inspect_composition()
        self.storage_root_id=storage_root_id
        self.deployment=deployment
        self.transport=transport or SingleHopHttpTransport()
        self.clock_sample=clock_sample

    def _read(self, ref, domain, maximum, *, deadline_monotonic=None):
        with self.blobs.open_verified(_ref(ref),access_domain=domain,byte_limit=maximum,
                deadline_monotonic=deadline_monotonic) as stream:
            return stream.read(maximum+1)

    @staticmethod
    def _catalog_deadline(request):
        remaining = request['effectiveLimits'].get('finalizationSeconds', 60)
        if request.get('createdAt'):
            from datetime import timedelta
            end = datetime.fromisoformat(request['createdAt']) + timedelta(seconds=request['effectiveLimits']['requestWallSeconds'])
            remaining = min(remaining, (end - datetime.now(timezone.utc)).total_seconds())
        return time.monotonic() + max(0, min(60, remaining))

    def _composition(self, candidate):
        profile=candidate['authority']['bodies']['EXECUTOR']
        recheck_composition(self.composition)
        require_composition(profile,self.composition)
        if self.storage_root_id != profile['storageRootId']:
            c.fail('EXECUTOR_COMPOSITION_MISMATCH','Installed binary/storage composition differs from activated profile.',503)
        check_deployment(candidate['request']['effectiveLimits'],**self.deployment,parent_partition=getattr(self,'resource_partition',None))
        if getattr(self,'execution_admission',None):self.execution_admission(candidate,'HTTP')

    def _robots(self, candidate):
        proofs=[]
        work=candidate.get('targetWork',candidate['work'])
        token=candidate['authority']['bodies']['COLLECTION']['robots']['userAgent'].split('/',1)[0]
        for capture in candidate['parents']:
            body=capture['body']
            domain='m02:'+candidate['request']['projectId']+':'+c.digest(body['grantRef'])
            stored=json.loads(self._read(capture['responseRef'],domain,1024*1024))
            if stored!=body or c.digest(stored)!=capture['sha256']:
                c.fail('CORRUPT_CAPTURE','Robots envelope differs from retained bytes.',503)
            payload=b''
            ref=body.get('decodedBlob') or (body.get('rawBlob') if body.get('contentEncoding') in ('','identity') else None)
            if ref: payload=self._read(ref,domain,candidate['request']['effectiveLimits']['htmlBytes'])
            complete=body.get('bodyComplete') is True and not any(g['scope']=='CONTENT_DECODING' for g in body['gaps'])
            if body['status'] in (404,410) and body.get('challengeDetected') is True:
                complete=False
            rules=robots_response(body['status'],payload,token,complete=complete)
            # An item-data address leaves as its bare path; the rules must allow both forms.
            sent=[candidate['exactUrl']]+([candidate['exactUrl'].partition('?')[0]] if work.get('materialClass')==ITEM_DATA else [])
            if not all(rules.allowed(address) for address in sent):
                return [],'ROBOTS_DISALLOWED' if rules.state=='RULES' else rules.reason
            proofs.append({'captureSha256':capture['sha256'],'urlSha256':work['addressRef']['exactSha256'],'allowed':True})
        return proofs,None

    def _catalog_evidence(self, candidate):
        """Validate finite retained pages outside SQL, never emit early matches."""
        from .catalog import (descriptor_for_work, effective_cap, feed_id, parse_catalog_page,
                              validate_feed, MAX_ARTIFACT, check_deadline)
        from .discovery_store import catalog_page_reference
        from .packages import validate_extraction
        request = candidate['request']
        deadline = candidate.get('catalogDeadlineMonotonic')
        if deadline is None:
            deadline = self._catalog_deadline(request)
        feeds = candidate.get('catalogFeeds', {})
        histories = list(candidate.get('catalogHistory', []))
        deferred = candidate.get('catalogDeferred', False)
        if candidate['work']['stage'] == 'CATALOG' and not deferred:
            histories.append({'feedId': candidate['work']['catalogFeedId'], 'work': candidate['work'],
                'capture': candidate['capture'], 'exactUrl': candidate['exactUrl'],
                'ref': catalog_page_reference(candidate['work'], candidate['capture']['body'], candidate['capture']['sha256'])})
        result = {}
        for descriptor in feeds.values():
            identity = feed_id(request, descriptor)
            selected = [item for item in histories if item['feedId'] == identity]
            # One ordinal/capture is immutable. Same page re-consumption is not
            # another catalog page; a conflicting capture cannot replace it.
            refs, by_ordinal = [], {}
            proof = {'descriptorSha256': c.digest(descriptor), 'pages': refs,
                     'complete': False, 'nextPage': 1, 'matchesByRow': {}, 'failureCode': None}
            result[identity] = proof
            try:
                if candidate.get('catalogFailure'):
                    c.fail('CATALOG_INCOMPLETE', 'A prior page grant is no longer current.')
                def pages():
                    for item in selected:
                        check_deadline(deadline)
                        body = item['capture']['body']; work = item['work']
                        ordinal = work['catalogPage']
                        if ordinal in by_ordinal:
                            if by_ordinal[ordinal] == item['ref']:
                                continue
                            c.fail('CATALOG_INCOMPLETE', 'Logical page has conflicting captures.')
                        by_ordinal[ordinal] = item['ref']; refs.append(item['ref'])
                        descriptor_for_work(request, feeds, work)
                        if (body.get('bodyComplete') is not True or body.get('status') != 200 or body.get('gaps')
                                or body.get('declaredType') != 'application/json' or not body.get('extractionRef')):
                            c.fail('CATALOG_INCOMPLETE', 'Configured feed needs complete JSON with a parser artifact.')
                        domain = 'm02:' + body['projectId'] + ':' + c.digest(body['grantRef'])
                        retained = json.loads(self._read(item['capture']['responseRef'], domain, 1024*1024, deadline_monotonic=deadline))
                        if retained != body or c.digest(retained) != item['capture']['sha256']:
                            c.fail('CORRUPT_CATALOG_HISTORY', 'Retained catalog capture differs.', 503)
                        extracted = json.loads(self._read(body['extractionRef'], domain, MAX_ARTIFACT, deadline_monotonic=deadline))
                        validate_extraction(extracted, body)
                        raw_ref = body.get('decodedBlob') or body.get('rawBlob')
                        payload = self._read(raw_ref, domain, min(request['effectiveLimits']['htmlBytes'], 10*1024**2), deadline_monotonic=deadline)
                        parsed = parse_catalog_page(payload, page_url=item['exactUrl'], feed_descriptor=descriptor,
                            page_number=ordinal, source_context=extracted['sourceContext'],
                            byte_limit=min(request['effectiveLimits']['htmlBytes'], 10*1024**2))
                        if any(parsed[key] != extracted.get(key) for key in parsed):
                            c.fail('CATALOG_INCOMPLETE', 'Catalog extraction differs from its retained body.')
                        check_deadline(deadline)
                        yield parsed
                summary = validate_feed(pages(), descriptor=descriptor,
                    cap=effective_cap(descriptor, request['effectiveLimits']), rows=request['rows'], deadline_monotonic=deadline)
                proof.update({key: summary[key] for key in ('complete', 'nextPage', 'matchesByRow')})
            except (c.CollectionError, ValueError, RecursionError, RuntimeError) as error:
                # Blob integrity and globally corrupt envelopes still fence the
                # request; a semantic catalog failure terminates only its stage.
                if ((getattr(error, 'details', {}).get('blobRef') and getattr(error, 'code', '') != 'STORAGE_DEADLINE_EXCEEDED')
                        or getattr(error, 'code', '').startswith('CORRUPT_')
                        or isinstance(error, RuntimeError) and getattr(error, 'code', '') != 'STORAGE_DEADLINE_EXCEEDED'):
                    raise
                proof.update(failureCode='CATALOG_INCOMPLETE', complete=False, nextPage=None, matchesByRow={})
                # Preserve every capture reference even when parsing an early
                # page failed, so the failure receipt cannot hide later pages.
                proof['pages'] = [item['ref'] for item in selected]
        try:
            c.bounded_json(result, maximum=3_000_000)
        except c.CollectionError:
            for proof in result.values():
                proof.update(failureCode='CATALOG_INCOMPLETE', complete=False, nextPage=None, matchesByRow={})
        return result

    def _catalog_html_replays(self, project_id, candidate, evidence):
        from .catalog import check_deadline
        from .discovery import product_page_decision
        from .packages import verify_capture_materials
        request = candidate['request']; deadline = candidate['catalogDeadlineMonotonic']
        if not evidence or not all(proof['complete'] and not proof['failureCode'] for proof in evidence.values()):
            return {}
        matches = {}
        for row in request['rows']:
            check_deadline(deadline)
            if candidate['plan'].get('productDiscovery', {}).get(row['rowId'], {}).get('outcome') != 'RUNNING':
                continue
            values = {match['identitySha256']: match for proof in evidence.values()
                for match in proof['matchesByRow'].get(row['rowId'], [])}
            if len(values) == 1:
                matches[row['rowId']] = next(iter(values.values()))['url']
        if not matches:
            return {}
        retained = self.store.inspect_catalog_html(project_id, request, sorted(set(matches.values())),
            current_capture_id=candidate['capture']['body']['responseId'], deadline_monotonic=deadline)
        rows = {row['rowId']: row for row in request['rows']}
        groups, result = {}, {}
        for rid, url in matches.items():
            groups.setdefault(url, []).append(rid)
        for url, row_ids in groups.items():
            check_deadline(deadline)
            item = retained.get(url)
            if item is None:
                continue
            capture = item['capture']; body = capture['body']; work = item['work']
            capture_id = body['responseId']
            if (capture_id == candidate['capture']['body']['responseId'] and work.get('productDiscoveryStage') == 'CATALOG'
                    and work.get('productCandidate') is True and not work.get('genericAcquisition')):
                continue  # its current own-stage productDecisions lifecycle already covers every effective binding
            record = {**capture, 'captureId': capture_id,
                'accessDomain': 'm02:' + project_id + ':' + c.digest(body['grantRef'])}
            closed = verify_capture_materials(self.blobs, [record], deadline_monotonic=deadline)
            extraction = closed[capture_id]['extraction']
            for rid in row_ids:
                check_deadline(deadline)
                decision = product_page_decision(rows[rid]['partText'], item['exactUrl'], work['addressRef'],
                    body, extraction, candidate['sourcePolicy']['officialDomains'],
                    route='PASSPORT_ROUTE' if work.get('locator', {}).get('kind') == 'PASSPORT_ROUTE' else None)
                if item['workState'] != 'SUCCEEDED':
                    decision.update(decision='REJECTED', reason='FETCH_FAILED')
                ref = {'captureId': capture_id, 'sha256': capture['sha256']}
                replay = {'requestFingerprint': request['fingerprint'], 'rowId': rid, 'stage': 'CATALOG',
                    'partSha256': c.digest(rows[rid]['partText']), 'workId': work['workId'], 'captureRef': ref}
                result[rid] = {**replay, 'replayId': c.digest(replay), 'url': url, 'decision': decision}
            del extraction, closed
        return result

    def consume_discovery(self, project_id, *, maximum=8):
        """Recover capture-before-expansion crashes before declaring an idle queue.

        Restricted extraction and body bytes are verified outside SQL locks.
        Sitemap filtering occurs here for every bound row, avoiding a huge child
        pipe payload and retaining unexamined branches as explicit unknowns.
        """
        receipts=[]
        for _ in range(maximum):
            candidate=self.store.inspect_pending_expansion(project_id)
            if candidate is None:break
            capture=candidate['capture'];body=capture['body'];work=candidate['work'];request=candidate['request']
            domain='m02:'+project_id+':'+c.digest(body['grantRef'])
            retained=json.loads(self._read(capture['responseRef'],domain,1024*1024))
            if retained!=body or c.digest(retained)!=capture['sha256']:
                c.fail('CORRUPT_DISCOVERY_PARENT','Capture envelope differs from verified bytes.',503)
            if (body['status'] >= 400 and not body.get('extractionRef')
                    and (work['stage'], work['materialClass']) != ('ROBOTS', 'ROBOTS')):
                c.fail('DISCOVERY_FAILED_HTTP_WITHOUT_EXTRACTION','Failed non-ROBOTS capture has no discovery extraction evidence.',409)
            extracted=None; parsed=None
            links=[];remainder={'unknown':True};extraction_ref=body.get('extractionRef')
            sitemap_proof = None
            robots_work=(work['stage'],work['materialClass'])==('ROBOTS','ROBOTS')
            robots_absent=(robots_work and candidate.get('workState')=='SUCCEEDED'
                and not 200 <= body['status'] < 300 and body.get('challengeDetected') is not True
                and robots_response(body['status'],b'', '',complete=body.get('bodyComplete') is True
                    and not any(gap.get('scope')=='CONTENT_DECODING' for gap in body.get('gaps',[]))).state=='NO_RULES')
            if extraction_ref is None and robots_work:
                extraction_ref=capture['responseRef']
            no_extraction=extraction_ref is None
            if body.get('extractionRef'):
                extracted=json.loads(self._read(body['extractionRef'],domain,64*1024*1024))
                from .jsonld_media import scope_links
                links=scope_links(extracted.get('linkProposals',[]), request['rows'], work['rowIds'], extraction=extracted)
                remainder=extracted.get('remainder',{'unknown':True,'extractorGaps':extracted.get('gaps',[])})
                if work['stage']=='SITEMAP' and 'selectionPolicyVersion' in extracted:
                    # Versioned structural links become usable only after the
                    # complete HTTP200 provenance check and private-row reparse.
                    links=[]
            if robots_work and body['status']==200 and body.get('bodyComplete') is True:
                ref=body.get('decodedBlob') or body.get('rawBlob')
                text=self._read(ref,domain,request['effectiveLimits']['htmlBytes']).decode('utf-8','replace') if ref else ''
                if 'projectCatalog' in candidate['plan']:
                    from .search.catalog_seed import robots_text
                    text = robots_text(candidate['plan']['projectCatalog'], text)
                # Declarations are discovery hints. Each exact sitemap still
                # needs an installed source grant and robots/network gate.
                slug_plan = any(item['stage'] == 'SITEMAP' and item['origin'] == work['origin']
                                and item.get('locator', {}).get('sitemapSelectionPolicyVersion') == SLUG_POLICY
                                for item in candidate['plan'].get('work', ()))
                for ordinal,line in enumerate(text.splitlines()):
                    match=re.match(r'\s*sitemap\s*:\s*(\S+)\s*(?:#.*)?$',line,re.I)
                    if match:
                        locator = {'kind': 'ROBOTS_SITEMAP', 'line': ordinal+1}
                        if slug_plan:
                            locator['sitemapSelectionPolicyVersion'] = SLUG_POLICY
                        links.append({'resolvedUrl':match.group(1),'materialClass':'SITEMAP',
                                      'route':'SITEMAP','locator':locator,'requiredDependency':True})
            elif (work['stage']=='SITEMAP' and extracted is not None
                    and body.get('bodyComplete') is True and body['status']==200):
                from .sitemap import parse_sitemap, part_path_candidate, SELECTION_POLICIES, LEGACY_POLICY
                from hashlib import sha256
                ref=body.get('decodedBlob') or body.get('rawBlob')
                payload=self._read(ref,domain,request['effectiveLimits']['htmlBytes']) if ref else b''
                # Exact URL is contained only in the restricted requested-address blob.
                exact=json.loads(self._read(body['requestedAddress']['restrictedRef'],domain,1024*1024))
                exact=exact.get('exactUrl',exact.get('url')) if isinstance(exact,dict) else exact
                policy = extracted.get('selectionPolicyVersion', LEGACY_POLICY)
                source=work.get('sourceRef', {})
                locator=source.get('locator', {})
                source_context={'kind':'ROBOTS' if locator.get('kind') == 'ROBOTS_SITEMAP' else 'SITEMAP',
                    'parentRef':source.get('parentRef'), 'locator':locator}
                if (extracted.get('format') != 'M02_SITEMAP_PROPOSALS_V1'
                        or policy not in SELECTION_POLICIES
                        or policy == SLUG_POLICY and work.get('locator', {}).get('sitemapSelectionPolicyVersion') != SLUG_POLICY):
                    c.fail('UNSUPPORTED_SITEMAP_SELECTION_POLICY','Retained sitemap policy is unsupported.',503)
                if (extracted.get('captureId') != body['responseId']
                        or extracted.get('bodySha256') != sha256(payload).hexdigest()
                        or extracted.get('captureOriginalSha256') != body.get('rawBlob', {}).get('sha256')
                        or extracted.get('sitemapAddressSha256') != c.digest(exact)
                        or extracted.get('sourceContext') != source_context):
                    c.fail('CORRUPT_SITEMAP_EXTRACTION','Retained sitemap provenance differs from its capture.',503)
                sitemap_rows=[r for r in request['rows'] if r['rowId'] in work['rowIds']]
                parsed=parse_sitemap(payload,sitemap_url=exact,
                    part_terms=[r['partText'] for r in sitemap_rows], policy_version=policy,
                    navigation_depth=work.get('navigationDepth',0),limits=request['effectiveLimits'])
                links=parsed['proposals'];remainder=parsed['remainder']
                catalog_scope = candidate['plan'].get('projectCatalog', {})
                if catalog_scope.get('catalogBranch') and not catalog_scope.get('build'):
                    from .search.catalog_index import catalog_branch_urls
                    choice = catalog_scope['catalogBranch']
                    try:
                        catalog_branch_urls(catalog_scope['origin'], {
                            'url': exact, 'captureRef': body['responseId'], 'sourceSha256': extracted['bodySha256'],
                            'body': payload, 'status': body['status'], 'bodyComplete': body['bodyComplete'],
                            'challenge': body.get('challengeDetected'), 'responseGaps': body.get('gaps'),
                            **{key: choice[key] for key in ('branchKind', 'productPathPrefix')}})
                    except ValueError:
                        sitemap_proof = False
                    else:
                        sitemap_proof = parsed['documentKind'] == 'URLSET' and parsed['parseComplete']
                if policy != LEGACY_POLICY:
                    for link in links:
                        if link['materialClass'] == 'HTML':
                            link['rowIds']=[sitemap_rows[i]['rowId'] for i in link.pop('partTermIndexes')]
                from .discovery import SITEMAP_COVERAGE_CODES
                codes = {entry['code'] for entry in parsed['gaps'] + parsed['rejectedEntries']}
                if policy == SLUG_POLICY:
                    # Draining a V3 URLSET or index cannot establish product absence.
                    codes.add('SITEMAP_RELEVANCE_NOT_ESTABLISHED')
                coverage_codes = sorted(codes & SITEMAP_COVERAGE_CODES)
                if coverage_codes:
                    remainder['sitemapCoverage'] = {'incomplete': True, 'reasonCodes': coverage_codes}
                # Selection uses the union of parent Parts. A retained path
                # relevant to another row cannot prove absence for this row.
                row_coverage = {row['rowId']: {'incomplete': True,
                    'reasonCodes': ['SITEMAP_RELEVANCE_NOT_ESTABLISHED']}
                    for row in request['rows'] if row['rowId'] in work['rowIds'] and any(
                        link['materialClass'] == 'HTML' and not part_path_candidate(
                            link['resolvedUrl'], row['partText'], policy_version=policy)
                        for link in parsed['proposals'])}
                if row_coverage:
                    remainder['sitemapCoverageByRow'] = row_coverage
            links=[{**link,'label':link.get('label',link.get('rawLabel','')),
                    'heading':link.get('heading',link.get('headingText',''))} for link in links]
            verified={'parentRef':{'captureId':body['responseId'],'sha256':capture['sha256']},
                      'extractionRef':extraction_ref,'rowIds':work['rowIds'],'linkProposals':links,
                      'navigationDepth':work.get('navigationDepth',0),'productLinkDepth':work.get('productLinkDepth',0),
                      'remainingUnknown':True,'remainder':remainder}
            if sitemap_proof is not None:
                verified['catalogSitemapProof'] = sitemap_proof
            if no_extraction:
                # Stage progress may schedule policy work, but this capture
                # contributes no extracted source-content edges.
                verified['discoveryOutcome']='NO_EXTRACTION'
            if candidate.get('catalogFeeds'):
                candidate['catalogDeadlineMonotonic'] = self._catalog_deadline(request)
                verified['catalogEvidence'] = self._catalog_evidence(candidate)
                verified['catalogBaseDigest'] = candidate['catalogBaseDigest']
                verified['catalogDeferred'] = candidate.get('catalogDeferred', False)
                try:
                    verified['catalogReplays'] = self._catalog_html_replays(project_id, candidate, verified['catalogEvidence'])
                except c.CollectionError as error:
                    if error.code not in {'CATALOG_INCOMPLETE','PACKAGE_FINALIZATION_TIMEOUT'}:
                        raise
                    verified['catalogReplays'] = {}
                    for proof in verified['catalogEvidence'].values():
                        proof.update(complete=False, nextPage=None, matchesByRow={}, failureCode='CATALOG_INCOMPLETE')
            if candidate['plan'].get('productDiscovery'):
                from .discovery import product_page_decision, product_extraction_failure, official_candidate
                failure = None
                if (body['status']>=400 and body['status'] not in (404,410)) or body.get('bodyComplete') is not True:
                    failure='FETCH_FAILED'
                    if work['stage'] == 'CATALOG' and candidate.get('workState') not in {'WAITING_RETRY','QUEUED','RUNNING','WAITING_DEPENDENCY'}:
                        failure='CATALOG_INCOMPLETE'
                elif work['stage'] == 'CATALOG' and (body['status'] != 200 or not extracted or body.get('gaps')):
                    failure='CATALOG_INCOMPLETE'
                elif robots_work and body['status']!=200 and not robots_absent:
                    failure='ROBOTS_FAILED'
                elif (work['stage']=='SITEMAP' and extracted is not None
                        and 'selectionPolicyVersion' in extracted and body['status'] not in (200,404,410)):
                    failure='SITEMAP_INCOMPLETE'
                elif parsed and (any(e['code'] not in SITEMAP_COVERAGE_CODES for e in parsed['gaps'] + parsed['rejectedEntries'])
                        or 0 < parsed['examinedEntries'] <= sum(
                            e['code'] == 'SITEMAP_INVALID_LOCATION' for e in parsed['rejectedEntries'])):
                    failure='SITEMAP_INCOMPLETE'
                elif body['status']==200 and (no_extraction or body.get('gaps') or (work['stage']=='HTML' and
                        product_extraction_failure(extracted, body.get('gaps', [])))):
                    failure='EXTRACTION_INCOMPLETE'
                domains=candidate['sourcePolicy'].get('officialDomains',[])
                unofficial=bool(domains and work['stage']=='HTML' and not official_candidate(candidate['exactUrl'],domains))
                verified['unofficialCapture']=unofficial
                if unofficial and body['status']==200 and body.get('bodyComplete') is True:
                    failure=None
                verified['productFailure']=failure
                verified['productDecisions']={}
                if work['stage']=='HTML' and work.get('productCandidate'):
                    slug = (work.get('productDiscoveryStage') == 'SITEMAP'
                            and work.get('locator', {}).get('sitemapSelectionPolicyVersion') == SLUG_POLICY)
                    passport = work.get('locator', {}).get('kind') == 'PASSPORT_ROUTE'
                    exact_url = candidate['exactUrl']
                    canonical = not slug or (extracted is not None and _slug_self_canonical(extracted, exact_url))
                    from .search.visible_label import METHOD, current_visible_label_proof
                    from .visible_label_replay import visible_owner_images
                    visible_extracted, visible_scan_attempted = None, False
                    visible_images = {}
                    for row in request['rows']:
                        if row['rowId'] in work['rowIds']:
                            decision=product_page_decision(row['partText'],
                                candidate['exactUrl'],work['addressRef'],body,extracted,
                                domains,
                                route='PASSPORT_ROUTE' if passport or slug else None)
                            if (canonical and row['rowId'] in candidate.get('visibleLabelRows', ())
                                    and decision['reason'] in {'EXTRACTION_INCOMPLETE', 'NOT_PRODUCT_PAGE', 'REVIEW_HEADING_ONLY'}):
                                if not visible_scan_attempted:
                                    visible_scan_attempted = True
                                    from .html_extract import ordered_extraction, HtmlExtractionOptions
                                    scan_ref = body.get('decodedBlob')
                                    if not scan_ref and body.get('contentEncoding') in ('', 'identity'):
                                        scan_ref = body.get('rawBlob')
                                    if (scan_ref and extracted and body.get('bodyComplete') is True
                                            and body.get('status') == 200 and not body.get('challengeDetected')
                                            and scan_ref.get('sha256') == extracted.get('bodySha256')
                                            and body.get('rawBlob', {}).get('sha256') == extracted.get('captureOriginalSha256')):
                                        try:
                                            options = HtmlExtractionOptions.from_value(extracted['options'])
                                            request_limit = request['effectiveLimits']['htmlBytes']
                                            if type(request_limit) is not int or request_limit <= 0:
                                                raise ValueError('INVALID_VISIBLE_SCAN_LIMIT')
                                            scan_limit = min(request_limit, options.max_bytes)
                                            payload = self._read(scan_ref, domain, scan_limit)
                                            if len(payload) > scan_limit:
                                                raise ValueError('VISIBLE_SCAN_LIMIT')
                                            visible_extracted = ordered_extraction(extracted, payload)
                                        except (ValueError, TypeError, KeyError):
                                            visible_extracted = None
                                proof = current_visible_label_proof(candidate, body, visible_extracted, row['partText'])
                                if proof:
                                    decision.update(decision='ACCEPTED', reason=METHOD)
                                    visible_images[row['rowId']] = visible_owner_images(visible_extracted, proof)
                            if not canonical and decision['decision'] == 'ACCEPTED':
                                decision.update(decision='REJECTED', reason='PRODUCT_CANONICAL_NOT_EXACT')
                            if decision['reason']=='NOT_OFFICIAL_DOMAIN':
                                from .http_transport import validate_url
                                decision['url']=validate_url(candidate['originalExactUrl']).safe_url
                            verified['productDecisions'][row['rowId']]=decision
                    if visible_images:
                        verified['linkProposals'] = scope_links(verified['linkProposals'], request['rows'],
                            work['rowIds'], extraction=extracted, visible_images=visible_images)
                    # A positive main-document exact SKU can tolerate unread
                    # frames (307); other rows still consume their own rejection.
                    # Preserve coarse failures for every transport/fatal case.
                    from .discovery import has_unread_frame
                    from .selected_item import METHOD as SELECTED_ITEM
                    from .series_row import METHOD as SERIES_ROW, mark_page_files
                    verified['linkProposals'] = mark_page_files(verified['linkProposals'], exact_url, verified['productDecisions'])
                    accepted = {row['rowId']: row['partText'] for row in request['rows']
                                if verified['productDecisions'].get(row['rowId'], {}).get('decision') == 'ACCEPTED'}
                    if accepted and extracted is not None:
                        from .photo_place import VERSION as PHOTO_PLACE, mark_item_photos
                        verified['photoPolicyVersion'] = PHOTO_PLACE
                        verified['linkProposals'] = mark_item_photos(verified['linkProposals'], extracted, exact_url, accepted)
                    if (failure == 'EXTRACTION_INCOMPLETE'
                            and any(decision['decision'] == 'ACCEPTED'
                                    and (decision['reason'] in {METHOD, SELECTED_ITEM, SERIES_ROW} or
                                         decision['reason'] == 'EXACT_PART_STRUCTURED_PRODUCT' and has_unread_frame(extracted))
                                    for decision in verified['productDecisions'].values())):
                        verified['productFailure'] = None
                    if candidate.get('itemDataSites') and extracted is not None:
                        verified['linkProposals'] = verified['linkProposals'] + [link for link in (
                            item_link(extracted, exact_url, row['partText'], row['rowId'], candidate['itemDataSites']) for row in request['rows']
                            if verified['productDecisions'].get(row['rowId'], {}).get('reason') == SELECTED_ITEM) if link]
            from .search.get_result import search_work, classify as classify_search_result
            if search_work(work):
                verified['searchGetDeferred'] = candidate.get('searchGetDeferred', True)
                verified['searchGetResults'] = {}
                selected = {}
                for row in request['rows']:
                    if row['rowId'] not in work['rowIds']:
                        continue
                    classification = classify_search_result(extracted, work['origin'], row['partText'])
                    if work.get('searchQueryPart') != row['partText']:
                        classification.update(decision='REVIEW', reason='REVIEW_SEARCH_RESULT_CONTEXT', links=[])
                    record = {key: classification[key] for key in ('version', 'queryPart', 'decision', 'reason')}
                    record['sourceSha256'] = extracted.get('bodySha256') if extracted else None
                    if classification['decision'] == 'CANDIDATE' and not verified.get('productFailure'):
                        link = classification['links'][0]
                        record.update(resultLocatorSha256=c.digest(link['locator']),
                            resultUrlSha256=c.digest(link['resolvedUrl'].partition('#')[0]))
                        key = (link['proposalId'], c.digest(link['locator']))
                        selected.setdefault(key, []).append(row['rowId'])
                    verified['searchGetResults'][row['rowId']] = record
                # A result page cannot fall through ordinary HTML/navigation or
                # media expansion. Only the separately classified exact link
                # occurrences remain in the original retained source view.
                verified['linkProposals'] = [{**link, 'rowIds': selected[(link['proposalId'], c.digest(link['locator']))]}
                    for link in links if (link.get('proposalId'), c.digest(link.get('locator'))) in selected]
            if (extracted is not None and work['stage'] == 'HTML' and body['status'] == 200
                    and body.get('bodyComplete') is True and body.get('rawBlob')
                    and body.get('declaredType', '').split(';')[0].lower() in ('text/html', 'application/xhtml+xml')):
                from .gallery_priority import suitable_profile
                from .gallery_membership import annotate
                from product_mvp.adapter_contract import SourceDocument
                def exact_address(address):
                    value=json.loads(self._read(address['restrictedRef'],domain,1024*1024))
                    return value.get('exactUrl',value.get('url')) if isinstance(value,dict) else value
                final_url=exact_address(body['finalAddress'])
                profile = suitable_profile(final_url)
                if profile or (any(decision['decision'] == 'ACCEPTED'
                                   for decision in verified.get('productDecisions', {}).values())
                               and any(node.get('tag') == 'img'
                                       and (node.get('attributes', {}).get('data-large_image') or '').strip()
                                       for node in extracted.get('dom', {}).get('nodes', ()))):
                    requested_url=exact_address(body['requestedAddress'])
                    original=self._read(body['rawBlob'],domain,request['effectiveLimits']['htmlBytes'])
                    decoded=body.get('decodedBlob') or body['rawBlob']
                    source=original if decoded==body['rawBlob'] else self._read(decoded,domain,request['effectiveLimits']['htmlBytes'])
                    document=SourceDocument.from_bytes(requested_url=requested_url,final_url=final_url,
                        status_code=body['status'],content_type=body['declaredType'],body=source,fetched_at=body['acquiredAt'])
                    if profile:
                        verified=annotate(verified,document=document,extraction=extracted,request=request,work=work,
                            domains=candidate['sourcePolicy'].get('officialDomains',[]),
                            composition_ref=self.composition.to_payload(),source_sha256=body['rawBlob']['sha256'])
                    else:
                        from .gallery_representations import annotate_originals
                        verified=annotate_originals(verified, document=document, extraction=extracted,
                            request=request, work=work, source_sha256=body['rawBlob']['sha256'])
            receipts.append(self.store.append_plan_expansion(project_id,candidate,verified,clock=self.clock_sample()))
        return receipts

    def _verify_result(self, result, intent):
        domain=intent['accessDomain']
        response=result['response']
        expected={'projectId':intent['projectId'],'requestId':intent['requestId'],
            'requestVersion':intent['requestVersion'],'requestFingerprint':intent['requestFingerprint'],
            'workId':intent['workId'],'attemptId':intent['attemptId'],
            'assignmentGeneration':intent['assignmentGeneration'],'reservationRef':intent['reservationId'],
            'grantRef':intent['access'],'sourceRoleRef':intent['sourceRole']}
        if any(response.get(key)!=value or type(response.get(key)) is not type(value) for key,value in expected.items()):
            c.fail('CAPTURE_LINEAGE_MISMATCH','Retained completion lineage differs from dispatch.',409)
        if intent.get('effectiveRequestHeadersSha256'):
            actual=json.loads(self._read(response['acquisitionIdentity']['representationHeadersRef'],domain,128*1024))
            if actual!=intent['effectiveRequestHeaders'] or c.digest(actual)!=intent['effectiveRequestHeadersSha256']:
                c.fail('CAPTURE_REQUEST_HEADERS_MISMATCH','Actual request differs from immutable header plan.',409)
        # The body was fixed before dispatch; the capture must name the same one.
        if (response['method'] != method_for(intent.get('work', {}).get('materialClass'))
                or response['acquisitionIdentity']['body'] != intent.get('requestBody', {'kind': 'NONE'})):
            c.fail('CAPTURE_REQUEST_BODY_MISMATCH','Actual request differs from its immutable dispatch.',409)
        retained=json.loads(self._read(result['responseRef'],domain,1024*1024))
        if retained!=response: c.fail('CAPTURE_REFERENCE_MISMATCH','Retained response differs from result.',503)
        mandatory=[response['responseHeadersRef'],response['acquisitionIdentity']['representationHeadersRef'],
            response['requestedAddress']['restrictedRef'],response['finalAddress']['restrictedRef'],
            response['acquisitionIdentity']['requestedAddress']['restrictedRef']]
        if response.get('redirectProposal'):mandatory.append(response['redirectProposal']['restrictedRef'])
        for ref in mandatory:
            with self.blobs.open_verified(_ref(ref),access_domain=domain,byte_limit=1024*1024):pass
        for key in ('rawBlob','decodedBlob','extractionRef'):
            ref=response.get(key)
            if ref:
                # Streaming checksum verification precedes SQL admission. Do
                # not materialize a 60 MiB extraction merely to verify its hash.
                with self.blobs.open_verified(_ref(ref),access_domain=domain,
                        byte_limit=64*1024*1024 if key=='extractionRef' else intent['reservation']['byteAllowance']):
                    pass

    def _publish(self, project_id, request, transition):
        defer = getattr(self, 'defer_http_publication', None)
        if defer is not None and request.get('executionMode') == 'HTTP_HTML_V1':
            defer(project_id, request, transition)
            return {'state': 'DEFERRED'}
        return self._publish_now(project_id, request, transition)

    def _publish_now(self, project_id, request, transition):
        from .package_store import PostgresPackageStore
        from .publication_cadence import DIAGNOSTIC_PREFIXES, PublicationClosurePending, publish_boundary
        metrics = getattr(self, 'publication_metrics', {})
        self.publication_metrics = metrics
        snapshots = getattr(self, 'publication_snapshot_metrics', [])
        self.publication_snapshot_metrics = snapshots
        publisher = PostgresPackageStore(self.store, self.blobs)
        original_publish, original_snapshot = publisher.publish, publisher._snapshot
        diagnostic = transition.startswith(DIAGNOSTIC_PREFIXES)
        stage = 0
        def measured_snapshot(*args, **kwargs):
            nonlocal stage
            if kwargs.get('purpose') == 'PRODUCER_READ':
                phase = 'FINAL_CURRENT_CHECK'
            else:
                stage += 1
                phase = 'PUBLICATION_STAGE_'+str(stage)
            started = time.monotonic()
            try:
                return original_snapshot(*args, **kwargs)
            finally:
                snapshots.append({'requestId': request['requestId'], 'phase': phase,
                                  'kind': 'DIAGNOSTIC_INCOMPLETE' if diagnostic else 'POSITIVE',
                                  'seconds': time.monotonic()-started})
        def counted_publish(*args, **kwargs):
            key = 'diagnosticAttempts' if diagnostic else 'positiveAttempts'
            metrics[key] = metrics.get(key, 0) + 1
            return original_publish(*args, **kwargs)
        publisher._snapshot, publisher.publish = measured_snapshot, counted_publish
        try:
            if not diagnostic:
                # Captures are already durable. Recover expansion before testing
                # the row boundary; checkpoint still tests ALL pending records.
                self.consume_discovery(project_id)
                if request.get('executionMode') == 'HTTP_DOCUMENT_V2':
                    self.consume_document_inputs(project_id)
            result = publish_boundary(self.store, publisher, project_id, request, transition)
            cadence = result.get('cadence', {})
            kind = cadence.get('kind')
            if cadence.get('attempted'):
                metrics[kind] = metrics.get(kind, 0) + 1
            for key in ('receiptReplay', 'unchangedContent', 'committedRevision'):
                if cadence.get(key):
                    metrics[key] = metrics.get(key, 0) + 1
            self.publication_metrics = metrics
            return result
        except PublicationClosurePending as error:
            metrics['positiveGuardDeferrals'] = metrics.get('positiveGuardDeferrals', 0) + 1
            return {'state': 'DEFERRED', 'reasonCode': error.code}
        except c.CollectionError as error:
            return {'state': 'BLOCKED', 'reasonCode': error.code}

    def _verify_prior(self, project_id, prior):
        from .packages import verify_capture_materials
        from .package_store import PostgresPackageStore
        try:
            # The same closure verifier used at publication checks bounded
            # retained body/header/envelope/extraction inputs outside SQL locks.
            return verify_capture_materials(self.blobs,[prior],deadline_monotonic=time.monotonic()+10)[prior['captureId']]
        except c.CollectionError as error:
            PostgresPackageStore(self.store,self.blobs)._record_integrity_failure(project_id,error,time.monotonic()+5)
            raise

    def _conditional_candidate(self, project_id, candidate):
        freshness = candidate['authority']['bodies']['FRESHNESS']
        if freshness == FRESHNESS_FULL_GET_ONLY or retained_capture_age(freshness) is not None:
            for key in ('conditionalRevalidation','stalePriorIntent','cacheReuseExclusion'):
                candidate.pop(key, None)
            return None
        from .revalidation import effective_headers, plan, prior_material_plan
        if candidate['work']['stage'] in {'CATALOG', 'ITEM_JSON'}:
            for key in ('conditionalRevalidation','stalePriorIntent','cacheReuseExclusion'):
                candidate.pop(key, None)
            return None
        if candidate['work']['stage']=='ROBOTS':return None
        headers=effective_headers(candidate['authority']['bodies']['COLLECTION']['robots']['userAgent'],candidate['request'].get('language'))
        for prior in self.store.inspect_revalidation_candidates(project_id,candidate):
            try:verified=self._verify_prior(project_id,prior)
            except c.CollectionError:continue
            stale=prior_material_plan(prior,verified,headers,candidate['request'],
                private_cache_reuse=candidate['authority']['bodies']['FRESHNESS']['privateCacheReuse'])
            if stale:
                try:self.store.inspect_cache_reuse_policy(project_id,stale['priorCaptureRef'],stale['representationKey'])
                except c.CollectionError as error:
                    if error.code not in ('CACHE_REUSE_RESTRICTED','CACHE_REUSE_LEGACY_REFRESH_REQUIRED'):raise
                    candidate['cacheReuseExclusion']={'priorCaptureRef':stale['priorCaptureRef'],
                        'representationKey':stale['representationKey'],'restrictionRef':error.details.get('restrictionRef'),
                        'reasonCode':error.code}
                    continue
                candidate.pop('cacheReuseExclusion',None)
                candidate['stalePriorIntent']=stale
                if candidate.get('forceFullGet'):return None
                return plan(prior,verified,headers,candidate['request'],
                    private_cache_reuse=candidate['authority']['bodies']['FRESHNESS']['privateCacheReuse'])
        return None

    def _reuse_retained_capture(self, project_id, candidate, robots):
        freshness = candidate['authority']['bodies']['FRESHNESS']
        if retained_capture_age(freshness) is None:
            return None
        prior = self.store.inspect_retained_original(project_id, candidate)
        if not prior:
            return None
        verified_ref = self._verified_retained_body(candidate, prior)
        if not verified_ref:
            return None
        return self.store.record_retained_capture(project_id, candidate, prior, robots,
                                                  verified_body_ref=verified_ref)

    def _verified_retained_body(self, candidate, prior):
        from .packages import verify_capture_materials
        from .revalidation import effective_headers, prior_material_plan
        try:
            checked = verify_capture_materials(self.blobs, [prior],
                deadline_monotonic=time.monotonic() + 10)[prior['captureId']]
        except c.CollectionError:
            return None
        headers = effective_headers(candidate['authority']['bodies']['COLLECTION']['robots']['userAgent'],
                                    candidate['request'].get('language'))
        representation = prior_material_plan(prior, checked, headers, candidate['request'])
        return representation['verifiedBytesRef'] if representation else None

    def consume_revalidation(self, project_id, *, maximum=8):
        """Resume retained captures before dispatch; never performs network IO."""
        if not c.strict_integer(maximum,1,32):c.fail('INVALID_SCAN_LIMIT','Bounded recovery required.')
        receipts=[];cursor=None
        for _ in range(maximum):
            candidate=self.store.inspect_pending_revalidation(project_id,after_dispatch_id=cursor)
            if candidate is None:break
            intent=candidate['intent'];result=candidate['result'];cursor=intent['dispatchId']
            try:
                prior=self.store.resolve_pending_revalidation(project_id,candidate)
                unknown=bool(result and not result['settlement'].get('outcomeKnown') and result.get('result') is None)
                if not result or (not result.get('admitted') and not unknown):c.fail('CONDITIONAL_INTENT_REQUIRED','Admitted or durable unknown completion required.',409)
                response=result['result']['response'] if not unknown else None
                if response:self._verify_result(result['result'],intent)
                if prior is None:c.fail('CONDITIONAL_INTENT_REQUIRED','Unsolicited 304 cannot validate bytes.',409)
                verified=self._verify_prior(project_id,prior)
                headers=json.loads(self._read(response['responseHeadersRef'],intent['accessDomain'],128*1024)) if response else []
                request_headers=(json.loads(self._read(response['acquisitionIdentity']['representationHeadersRef'],intent['accessDomain'],128*1024))
                    if response else intent['effectiveRequestHeaders'])
                binding=intent.get('conditionalRevalidation') or intent.get('stalePriorIntent')
                args={'prior_capture_ref':binding['priorCaptureRef'],
                    'representation':binding['representationKey'],
                    'prior_headers':verified['responseHeaders'],
                    'current_capture_ref':{'captureId':response['responseId'],'sha256':c.digest(response)} if response else None,
                    'response_headers':headers,'verified_bytes_ref':prior['body'].get('decodedBlob') or prior['body']['rawBlob'],
                    'prior_request_headers':verified['requestHeaders'],'current_request_headers':request_headers}
                if response and response['status']==304:receipt=self.store.record_material_use(project_id,candidate,**args)
                else:receipt=self.store.record_stale_material_use(project_id,candidate,**args)
            except c.CollectionError as error:
                if error.code=='FINALIZATION_DEADLINE_EXCEEDED':
                    # No acceptance after the allowance. This transition only
                    # closes pending work and preserves all historical captures.
                    self.store.finalize_expired_http(project_id)
                    return receipts+[{'state':'STOPPED_LIMIT','reasonCode':error.code}]
                scoped={'SOURCE_ACCESS_DENIED','SOURCE_AUTHORITY_CHANGED','SOURCE_ROLE_CHANGED',
                    'PRIOR_CAPTURE_NOT_REUSABLE','M02_INTEGRITY_RECONCILIATION_REQUIRED',
                    'REVALIDATION_ASSIGNMENT_SUPERSEDED','STALE_PRIOR_INTENT_REQUIRED'}
                invalid={'CACHE_REUSE_RESTRICTED','CACHE_REUSE_LEGACY_REFRESH_REQUIRED','CONDITIONAL_INTENT_REQUIRED','CONDITIONAL_VALIDATOR_MISMATCH',
                    'MATERIAL_USE_MISMATCH','MATERIAL_REVALIDATION_REJECTED'}
                if error.code in scoped or error.details.get('blobRef'):
                    receipt=self.store.abandon_revalidation(project_id,candidate,error.code)
                elif error.code in invalid:
                    receipt=self.store.reject_revalidation(project_id,candidate,error.code)
                else:raise  # Global restore/basis/history authority still stops.
            self.store.refresh_product_failure(project_id,candidate['request'],intent['workId'])
            receipts.append(receipt)
            self._publish(project_id,candidate['request'],'REVALIDATION:'+intent['dispatchId'])
        return receipts

    def prepare_http(self, project_id, *, worker_identity, dispatch_id, after_work_id=None, scan_limit=32,
                     _legacy_origin_throttle=False, http_registration=None):
        dispatch_id=str(UUID(dispatch_id))
        try:
            self.consume_revalidation(project_id)
        except c.CollectionError as error:
            if error.code not in ('REQUEST_DEADLINE_EXCEEDED','FINALIZATION_DEADLINE_EXCEEDED'):raise
            request=self.store.finalize_expired_http(project_id)
            return {'state':'STOPPED_LIMIT','dispatchId':None,'replayed':False,
                'publication':self._publish(project_id,request,'DEADLINE:'+request['requestId'])}
        previous=self.store.replay_http(project_id,dispatch_id,worker_identity)
        if previous:
            # Missing completion is uncertain, never a retry token.
            return {'state':'REPLAYED' if previous['result'] else 'RECONCILIATION_REQUIRED',
                    'dispatchId':dispatch_id,'replayed':True,'result':previous['result'],
                    'publication':self._publish(project_id,previous['intent'],
                        ('RESULT:' if previous['result']['settlement'].get('outcomeKnown') else 'UNKNOWN:')+dispatch_id) if previous['result'] else None}
        discovery_consumed=False
        for _ in range(scan_limit):
            try:
                if not discovery_consumed:
                    self.consume_discovery(project_id)
                    discovery_consumed=True
                page=self.store.inspect_next_http(project_id,
                    after_work_id=after_work_id,scan_limit=scan_limit,with_cursor=True,_row_affinity=True)
                candidate=page['candidate']
            except c.CollectionError as error:
                if error.code!='REQUEST_DEADLINE_EXCEEDED':raise
                request=self.store.finalize_expired_http(project_id)
                return {'state':'STOPPED_LIMIT','dispatchId':None,'replayed':False,
                    'publication':self._publish(project_id,request,'DEADLINE:'+request['requestId'])}
            if not candidate and not page['exhausted']:
                return {'state':'SCAN_YIELDED','dispatchId':None,'scanCursor':page['cursor'],'replayed':False}
            if not candidate:
                checkpoint=self.store.publication_checkpoint(project_id)
                return {'state':'WAITING_OR_FINISHED','dispatchId':None,'replayed':False,
                    'publication':self._publish(project_id,checkpoint['request'],'STATE:'+checkpoint['transition']) if checkpoint else None}
            catalog_work = candidate['work'].get('locator', {}).get('kind') == 'CATALOG_INDEX_BUILD'
            try:
                hint = candidate.get('originBlockHint')
                if hint is not None and (not _legacy_origin_throttle or catalog_work):
                    raise hint
                self._composition(candidate)
                proofs,blocked=self._robots(candidate)
                if blocked:
                    if self.store.wait_http(project_id,candidate,blocked) is not True:
                        self._publish(project_id,candidate['request'],'WAIT:'+candidate['work']['workId']+':'+blocked)
                    after_work_id=_rejected(candidate)
                    continue
                if candidate['request'].get('requiresExactResourceGrants'):
                    reused = self._reuse_retained_capture(project_id, candidate, proofs)
                    if reused:
                        self.consume_discovery(project_id)
                        return {'state':'RETAINED_CAPTURE_REUSED','dispatchId':None,'useId':reused,
                                'publication':self._publish(project_id,candidate['request'],'REUSE:'+reused)}
                candidate['conditionalRevalidation']=self._conditional_candidate(project_id,candidate)
                catalog_clock = getattr(self.store, '_catalog_dispatch_clock_source', None) if catalog_work else None
                if catalog_clock is not None:
                    clock = catalog_clock(project_id, candidate['request'], candidate['work'], worker_identity=worker_identity)
                else:
                    clock = self.clock_sample if http_registration is not None and not catalog_work else self.clock_sample()
                registration = {'register_http': http_registration()} if http_registration is not None else {}
                claimed=self.store.dispatch_http(project_id,candidate,worker_identity=worker_identity,
                    dispatch_id=dispatch_id,clock=clock,robots_proofs=proofs,composition_receipt=self.composition,
                    **registration)
            except c.CollectionError as error:
                if not catalog_work and (getattr(error, 'code', None) == 'HTTP_CHAIN_DEADLINE'
                        or getattr(error, 'details', {}).get('limitScope')):
                    self.store.wait_http(project_id, candidate, error.code)  # Ends this work, not the project.
                    after_work_id = _rejected(candidate)
                    continue
                if getattr(error, 'code', None) not in {'ORIGIN_SUSPENDED', 'RATE_LIMITED'}:
                    raise
                if _legacy_origin_throttle and not catalog_work and error.details.get('legacyThrottleMilliseconds'):
                    c.fail('ORIGIN_THROTTLED', 'Origin group remains throttled or waiting for Retry-After.', 409,
                           retryAfterMilliseconds=error.details['legacyThrottleMilliseconds'])
                block = {key: error.details[key] for key in ('origin', 'revision', 'blockedUntilTick')}
                ended = self.store.wait_http(project_id, candidate, error.code, origin_block=block) is True
                publication=None if ended else self._publish(project_id,candidate['request'],'WAIT:'+candidate['work']['workId']+':'+error.code)
                if catalog_work:
                    return {'state':'BLOCKED','dispatchId':None,'replayed':False,
                            'reasonCode':error.code,'absencePower':'NONE','publication':publication}
                after_work_id=_rejected(candidate)
                continue
            if type(claimed) is _HttpInvalidated:
                after_work_id=None
                continue
            if claimed['replayed']:
                return {'state':'REPLAYED' if claimed['result'] else 'RECONCILIATION_REQUIRED',
                        'dispatchId':dispatch_id,'replayed':True,'result':claimed['result']}
            break
        else:
            return {'state':'SCAN_YIELDED','dispatchId':None,'scanCursor':after_work_id,'replayed':False}
        return {'state':'DISPATCHED','dispatchId':dispatch_id,'prepared':claimed,'scanCursor':None}

    def acquisition_context(self, claimed):
        """Private one-use child input; never put this value in argv or logs."""
        intent=claimed['intent']; request=claimed['request']
        work=intent['work']
        material_context=None
        if work['materialClass']=='SITEMAP':
            source=work.get('sourceRef',{})
            locator=source.get('locator',{})
            material_context={'sourceContext':{'kind':'ROBOTS' if locator.get('kind')=='ROBOTS_SITEMAP' else 'SITEMAP',
                              'parentRef':source.get('parentRef'),'locator':locator},
                              'navigationDepth':work.get('navigationDepth',0),'partTerms':[],
                              'limits':{key:request['effectiveLimits'][key] for key in
                                  ('navigationDepth','productLinkDepth','paginationPages','rowCandidates')}}
            if work.get('locator', {}).get('sitemapSelectionPolicyVersion') == SLUG_POLICY:
                material_context['sitemapSelectionPolicyVersion'] = SLUG_POLICY
        elif work['materialClass'] == 'CATALOG_JSON':
            from .catalog import descriptor_for_work
            feeds = claimed.get('catalogFeeds')
            if feeds is None:
                c.fail('CATALOG_CONTEXT_REQUIRED', 'Pinned catalog context must be admitted with dispatch.', 503)
            descriptor = descriptor_for_work(request, feeds, work)
            material_context = {'descriptor': descriptor, 'pageNumber': work['catalogPage'],
                'sourceContext': {'kind': 'CATALOG', 'feedId': work['catalogFeedId'],
                    'descriptorSha256': work['catalogDescriptorSha256'], 'pageNumber': work['catalogPage']}}
        elif work['materialClass'] == ITEM_DATA:
            material_context = {'itemSite': site_for(claimed['authority']['bodies']['COLLECTION'][ITEM_REGISTRY], claimed['exactUrl'])}
        # The child only needs single-hop lineage and caps. Immutable row/goal
        # bindings and full plan/acquisition history stay in the parent/SQL;
        # shared 2000-row work must fit the finite private stdin envelope.
        child_intent={key:intent[key] for key in ('projectId','dispatchId','requestId','requestVersion',
            'requestFingerprint','workId','attemptId','reservationId','assignmentGeneration','accessDomain',
            'access','sourceRole','region','hostBootId','attemptDeadlineMonotonicMilliseconds')}
        child_intent['reservation']={'byteAllowance':intent['reservation']['byteAllowance']}
        child_intent['language']=intent.get('language')
        child_intent['effectiveRequestHeaders']=intent['effectiveRequestHeaders']
        child_intent['effectiveRequestHeadersSha256']=intent['effectiveRequestHeadersSha256']
        return {'intent':child_intent,'intendedMaterialClass':work['materialClass'],'materialContext':material_context,
            **({'causalPolicy': claimed['authority']['bodies']['COLLECTION']['causalPolicy']}
                if 'causalPolicy' in claimed['authority']['bodies']['COLLECTION'] else {}),
            'request':{key:request[key] for key in
            ('requestId','requestVersion','fingerprint','collectionPolicyRef')},
            'exactUrl':claimed['exactUrl'],'userAgent':claimed['authority']['bodies']['COLLECTION']['robots']['userAgent'],
            'composition':self.composition.to_payload() | {'storageRootId':self.storage_root_id}}

    def finish_prepared_http(self, claimed, result, *, failure_code=None):
        """Parent verifies retained bytes and current SQL authority after isolation."""
        intent=claimed['intent'];request=claimed['request']
        project_id=intent['projectId'];dispatch_id=intent['dispatchId']
        if result is None and failure_code == TlsCertificateVerificationFailed.code:
            completion=self.store.finish_http(project_id,dispatch_id,result=None,
                failure_code=failure_code,clock=self.clock_sample())
            self.consume_revalidation(project_id)
            return {'state':'RECONCILIATION_REQUIRED','dispatchId':dispatch_id,'replayed':False,
                    'result':completion,'publication':self._publish(project_id,request,'UNKNOWN:'+dispatch_id)}
        observed_http_status=None
        try:
            if result is None: raise ValueError('missing completion')
            if result['response']['status']==429:observed_http_status=429
            frozen_policy = claimed['authority']['bodies']['COLLECTION']
            acquired_policy = result['response'].get('acquisitionIdentity', {})
            if (('causalPolicy' in frozen_policy) != ('causalPolicy' in acquired_policy)
                    or frozen_policy.get('causalPolicy') != acquired_policy.get('causalPolicy')):
                raise ValueError('CAPTURE_CAUSAL_POLICY_MISMATCH')
            self._verify_result(result,intent)
            retry_after=None
            headers=json.loads(self._read(result['response']['responseHeadersRef'],intent['accessDomain'],1024*1024))
            redirect_address=None
            if result['response'].get('redirectProposal'):
                restricted=json.loads(self._read(result['response']['redirectProposal']['restrictedRef'],intent['accessDomain'],1024*1024))
                redirect_address=restricted.get('exactUrl',restricted.get('url')) if isinstance(restricted,dict) else restricted
            if observed_http_status==429:
                retry_after=retry_after_policy(headers,now=datetime.now(timezone.utc),
                    fallback_seconds=request['effectiveLimits']['retryPausesSeconds'][0])
        except Exception:
            unverified_retry=({'delayMilliseconds':0,'requiresReconciliation':True,
                'reason':'UNVERIFIED_429_RETRY_AFTER','parsedAt':datetime.now(timezone.utc).isoformat()}
                if observed_http_status==429 else None)
            completion=self.store.finish_http(project_id,dispatch_id,result=None,failure_code=failure_code or 'HTTP_OUTCOME_UNKNOWN',
                observed_http_status=observed_http_status,retry_after=unverified_retry,
                clock=self.clock_sample() if observed_http_status==429 else None)
            self.consume_revalidation(project_id)
            return {'state':'RECONCILIATION_REQUIRED','dispatchId':dispatch_id,'replayed':False,'result':completion,
                    'publication':self._publish(project_id,request,'UNKNOWN:'+dispatch_id)}
        completion=self.store.finish_http(project_id,dispatch_id,result=result,retry_after=retry_after,clock=self.clock_sample(),
            response_headers=headers,redirect_address=redirect_address)
        if completion['admitted']:self.consume_revalidation(project_id)
        publication=self._publish(project_id,request,'RESULT:'+dispatch_id) if completion['admitted'] else None
        return {'state':'CAPTURE_RETAINED' if completion['admitted'] else 'HISTORICAL_RESULT',
                'dispatchId':dispatch_id,'replayed':False,'result':completion,'publication':publication}

    def run_next_http(self, project_id, *, worker_identity, dispatch_id):
        """Synchronous facade retained for isolated transport tests and callers."""
        scans = getattr(self, '_http_scans', None)
        if scans is None:
            scans = self._http_scans = {}
        prepared=self.prepare_http(project_id,worker_identity=worker_identity,dispatch_id=dispatch_id,
                                   after_work_id=scans.get(project_id), _legacy_origin_throttle=True)
        if prepared['state']=='SCAN_YIELDED':
            scans[project_id]=prepared['scanCursor']
            if len(scans)>128:
                scans.pop(next(iter(scans)))
        else:
            scans.pop(project_id,None)
        if prepared['state']!='DISPATCHED':return prepared
        claimed=prepared['prepared']
        intent=claimed['intent'];request=claimed['request'];authority=claimed['authority']
        if 'supervisorRunId' in intent:
            c.fail('SUPERVISOR_RUN_REQUIRED', 'A supervised dispatch requires durable child binding.', 409)
        context=CaptureContext(project_id,request['requestId'],request['requestVersion'],request['fingerprint'],
            intent['workId'],intent['assignmentGeneration'],intent['accessDomain'],request['collectionPolicyRef'],
            intent['access'],source_role_ref=intent['sourceRole'],language=intent.get('language'),region=intent['region'])
        material_context=self.acquisition_context(claimed)['materialContext']
        permit=DispatchPermit(claimed['exactUrl'],c.digest(intent['access']),intent['reservationId'],
            intent['attemptId'],intent['reservation']['byteAllowance'],
            intent.get('attemptDeadlineMonotonicMilliseconds',time.monotonic()*1000+intent['reservation']['activeMilliseconds'])/1000,
            method=method_for(intent['work']['materialClass']),item_site=(material_context or {}).get('itemSite'))
        result=None
        try:
            result=collect_http_hop(permit,context=context,store=self.blobs,transport=self.transport,
                composition_ref=self.composition.to_payload() | {'storageRootId':self.storage_root_id},
                headers=intent['effectiveRequestHeaders'],
                decoded_byte_limit=intent['reservation']['byteAllowance'],
                intended_material_class=intent['work']['materialClass'],
                material_context=material_context,
                **({'causal_policy': authority['bodies']['COLLECTION']['causalPolicy']}
                    if 'causalPolicy' in authority['bodies']['COLLECTION'] else {}))
        except TlsCertificateVerificationFailed as error:
            return self.finish_prepared_http(claimed,None,failure_code=error.code)
        except Exception:
            pass
        return self.finish_prepared_http(claimed,result)
