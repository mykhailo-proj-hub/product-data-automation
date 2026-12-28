"""Worker-side bounded read-only recovery; never called by review/final/export.

Source links are discovery hints, not SKU proofs. Every response is archived,
parsed for this exact row, and verified again before the canonical resolver runs.
This module does not grant S approval or declare unsupported PDF/dynamic complete.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
from threading import Lock, Semaphore
from urllib.parse import urldefrag, urljoin

from product_mvp.fields.accessories.resolver import VERSION as CAPTURE_VERSION, extract_evidence, resolve, verify_captures
from product_mvp.fields.accessories.html import _DOM, _sound
from product_mvp.fields.box_qty import _allowed_url, digest
from product_mvp.integrations.http import SafeHttpClient, SafeHttpError
from product_mvp.evidence.archive import SourceArchive
from product_mvp.fields.accessories.search import search_tasks, result_links, recovery_resolutions, read_only_discovery_url
from product_mvp.fields.accessories.pagination import next_hint

VERSION = 'ACCESSORIES_COLLECTION_V8'
HTML = ('text/html', 'application/xhtml+xml')
DOCUMENTS = HTML + ('application/pdf',)


class CollectionLimit(SafeHttpError):
    pass


@dataclass(frozen=True)
class CollectionPolicy:
    rounds: int = 3
    attempts: int = 40
    depth: int = 2
    html_bytes: int = 8 * 1024 * 1024
    pdf_bytes: int = 32 * 1024 * 1024
    pdf_documents: int = 4
    total_bytes: int = 96 * 1024 * 1024
    freshness_seconds: int = 24 * 60 * 60

    def __post_init__(self):
        for name, maximum in [('rounds', 10), ('attempts', 100), ('depth', 4),
                              ('html_bytes', 8 * 1024 * 1024), ('pdf_bytes', 32 * 1024 * 1024),
                              ('total_bytes', 96 * 1024 * 1024), ('pdf_documents', 4),
                              ('freshness_seconds', 7 * 24 * 60 * 60)]:
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError(f'Invalid collection limit: {name}')


@dataclass(frozen=True)
class CollectionScope:
    run_id: str
    row_id: str
    context_sha256: str
    part_number: str
    selected: bool
    action: str
    input_value: object
    identity_status: str


def valid_pdf_budget(manifest, fields):
    """Recheck the bounded row ledger at persistence and offline release gates."""
    try:
        policy = CollectionPolicy(**manifest['policy'])
        entries = manifest['pdfAdmissions']
        if (manifest['version'] != VERSION or manifest['binding']['policy'] != asdict(policy)
                or not isinstance(entries, list) or len(entries) > policy.pdf_documents):
            return False
        captured = set()
        for entry in entries:
            if (entry['origin'] not in {'HTTP', 'CACHE', 'PRIMARY'}
                    or entry['status'] not in {'CAPTURED', 'BODY_FAILED'}
                    or not all(_allowed_url(entry[k], manifest['binding']['sourcePolicy'])
                               for k in ('requestedUrl', 'sourceUrl'))):
                return False
            if entry['status'] == 'CAPTURED':
                if not re.fullmatch(r'[0-9a-f]{64}', entry['sourceSha256']):
                    return False
                captured.add((entry['sourceUrl'], entry['sourceSha256']))
        for field in fields:
            capture = field.get('sourceCapture') or {}
            if capture.get('artifactKind') == 'PDF' or capture.get('mimeType') == 'application/pdf':
                if (field['sourceUrl'], field['sourceSha256']) not in captured:
                    return False
        return True
    except (ValueError, TypeError, KeyError):
        return False


class RunSourceCache:
    """Shared within one worker run; no approvals or parsed row decisions cached.

Single-flight per URL; a global two-request cap is deliberately no looser than
two requests per host, including cross-host redirects. Failure is not success.
"""
    def __init__(self, run_id):
        self.run_id = run_id
        self._lock = Lock()
        self._url_locks = {}
        self._documents = {}
        self._ambiguous = set()
        self.durable_trace = []
        self._slots = Semaphore(2)

    def seed(self, document, *, source_policy, now, freshness_seconds):
        """Verified durable bytes only. Competing revisions require a fresh GET."""
        if (sha256(document.body).hexdigest() != document.sha256
                or not fresh(document, now, freshness_seconds)
                or document.status_code != 200 or document.content_type not in DOCUMENTS
                or not _allowed_url(document.requested_url, source_policy)
                or not _allowed_url(document.final_url, source_policy)):
            return False
        with self._lock:
            for url in {document.requested_url, document.final_url}:
                key = (digest(source_policy), url)
                previous = self._documents.get(key)
                if previous is not None and previous.sha256 != document.sha256:
                    self._ambiguous.add(key)
                    self._documents.pop(key, None)
                elif key not in self._ambiguous:
                    self._documents.setdefault(key, document)
        return True

    def acquire(self, key, *, fetch, now, freshness_seconds):
        with self._lock:
            lock = self._url_locks.setdefault(key, Lock())
        with lock:
            document = self._documents.get(key)
            if document is not None and fresh(document, now, freshness_seconds):
                if sha256(document.body).hexdigest() != document.sha256:
                    raise ValueError('CACHED_SOURCE_INTEGRITY_FAILED')
                return document, True
            with self._slots:
                document = fetch()
            self._documents[key] = document
            return document, False


def fresh(document, now, seconds):
    try:
        captured = datetime.fromisoformat(document.fetched_at.replace('Z', '+00:00'))
        age = (now - captured).total_seconds()
        return captured.tzinfo is not None and 0 <= age <= seconds
    except (TypeError, ValueError):
        return False


def discovery_links(document, capture):
    """Visible links bound to parsed candidate entries or explicit support labels.

URL path/alt is never parsed as a Part #. The local DOM locator plus parent
source SHA is retained even when a link is unusable or outside source policy.
"""
    dom = _DOM()
    dom.feed(document.body.decode('utf-8-sig', errors='strict'))
    dom.close()
    records = capture.get('records', [])
    fragments = capture.get('fragments', [])
    candidates = []
    for record in records:
        locator = record.get('locator', '')
        node = re.search(r'node=(\d+)$', locator)
        table = re.fullmatch(r'table\[(\d+)\]/row\[(\d+)\]', locator)
        if node:
            owner = next((n for n in dom.nodes if n.order == int(node.group(1))), None)
        elif table:
            fragment = next((f for f in fragments if f['locator'] == f'table[{table.group(1)}]'), None)
            table_node = next((n for n in dom.nodes if fragment and n.order == fragment['startNode']), None)
            rows = [n for n in table_node.descendants() if n.tag == 'tr'] if table_node else []
            owner = rows[int(table.group(2))-1] if len(rows) >= int(table.group(2)) else None
        else:
            owner = None
        if owner:
            candidates.append((owner, record['candidate']))
    hints = []
    support_labels = {'accessories', 'compatible accessories', 'compatibility', 'package contents',
                      'scope of delivery', 'accessory manual', 'accessories datasheet',
                      'accessories (pdf)', 'accessories catalog', 'compatibility matrix', 'compatibility matrix (pdf)'}
    for link in [n for n in dom.nodes if n.tag == 'a' and n.attrs.get('href') and _sound(n)]:
        ancestor, navigation = link, False
        while ancestor is not None:
            navigation |= ancestor.tag == 'nav' or ancestor.attrs.get('role', '').casefold() == 'navigation'
            ancestor = ancestor.parent
        if navigation:
            continue
        named = [part for owner, part in candidates if link is owner or any(n is link for n in owner.descendants())]
        if not named and link.text().strip().casefold() not in support_labels:
            continue
        hints.append({'url': urldefrag(urljoin(document.final_url, link.attrs['href']))[0],
                      'rawHref': link.attrs['href'], 'candidateParts': list(dict.fromkeys(named)),
                      'reason': 'CANDIDATE_SOURCE_LINK' if named else 'EXPLICIT_SUPPORT_LINK',
                      'sourceUrl': document.final_url, 'sourceSha256': document.sha256,
                      'locator': link.locator(), 'quote': link.text()})
    from product_mvp.fields.accessories.trumpf import VERSION as TRUMPF_VERSION
    manufacturer = capture.get('manufacturerObservations') or {}
    if manufacturer.get('version') == TRUMPF_VERSION:
        for download in manufacturer.get('downloads', []):
            hints.append({'url':urldefrag(urljoin(document.final_url,download['rawHref']))[0],
                'rawHref':download['rawHref'],'candidateParts':[],
                'reason':'MODEL_PAGE_DECLARED_PDF_DOWNLOAD', 'sourceUrl':document.final_url,
                'sourceSha256':document.sha256,'locator':download['locator'],
                'quote':download['label'],'labelLocator':download['labelLocator'],
                'wrapperLocator':download['wrapperLocator']})
    return list({(h['url'],h['locator']):h for h in hints}.values())


def _field(document, part, archive):
    if document.content_type == 'application/pdf':
        from product_mvp.fields.accessories.pdf import build_field
        return build_field(document, part, archive.root.parent.parent)
    saved = archive.archive(document)
    evidence = extract_evidence(document, part)
    return {'name': evidence.field, 'value': evidence.value, 'sourceUrl': document.final_url,
            'sourceSha256': document.sha256, 'excerpt': evidence.provenance.excerpt,
            'method': evidence.provenance.method, 'claimScope': evidence.claim_scope.value,
            'claimStatus': evidence.claim_status.value, 'reviewRequired': True,
            'sourceCapture': {'sourceUrl': document.final_url, 'httpStatus': document.status_code,
                              'mimeType': document.content_type, 'sourceTier': 'OFFICIAL',
                              'archiveManifest': saved.manifest_path}}


def proof_obligations(decision):
    """Plan from actual canonical deficits, never from a target answer/teacher."""
    obligations = []
    for item in decision.get('ledger', []):
        if item['classification'] not in {'REVIEW', 'HOLD'}:
            continue
        records = item['records']
        candidate = records[0]['candidate'] if records else None
        missing_identity = any(not r.get('identityProofs') for r in records)
        kind = ('IDENTITY' if missing_identity else 'DIRECTION' if any(r.get('direction') == 'UNKNOWN' and not r.get('directionResolutionProof') for r in records)
                else 'INCLUSION' if 'INCLU' in item['reason'] else 'MARKET' if 'MARKET' in item['reason']
                else 'EXACT_APPLICABILITY')
        obligations.append({'candidatePart': candidate, 'kind': kind, 'reason': item['reason']})
    if decision['status'] != 'RESOLVED':
        obligations.append({'candidatePart': None, 'kind': 'COLLECTION_SCOPE', 'reason': decision['reason']})
    return obligations


def collect_accessories(*, scope: CollectionScope, primary, source_policy, http: SafeHttpClient,
                        storage_root, cache: RunSourceCache, policy=CollectionPolicy(), now=None):
    """Acquire only for an authorized exact blank selected row; return frozen work.

Caller persists this complete collection atomically before publishing it. The
result is an S proposal, never READY/APPROVE and never a source-table write.
"""
    clock = (lambda: now) if now is not None else (lambda: datetime.now(timezone.utc))
    if not scope.run_id or cache.run_id != scope.run_id or not scope.row_id or not re.fullmatch(r'[0-9a-f]{64}', scope.context_sha256):
        raise ValueError('INVALID_COLLECTION_SCOPE')
    binding = {'version': VERSION, 'captureVersion': CAPTURE_VERSION, 'scope': asdict(scope), 'sourcePolicy': source_policy,
               'policy': asdict(policy), 'seedUrl': primary.final_url, 'seedSha256': primary.sha256}
    manifest = {'version': VERSION, 'binding': binding, 'bindingSha256': digest(binding), 'policy': asdict(policy),
                'trace': [], 'plans': [], 'pending': [], 'discoveryCaptures': [], 'recoveryResolutions': [], 'renderCaptures': [],
                'durableReuseTrace': list(cache.durable_trace), 'attempts': 0, 'bytes': 0, 'rounds': 0,
                'pdfAdmissions': []}
    row = {'rowId': scope.row_id, 'partNumber': scope.part_number, 'identityStatus': scope.identity_status,
           'rowRunStatus': 'SUCCEEDED', 'inputAccessories': {'value': scope.input_value}, 'fields': []}
    documents = []

    def finish(decision=None):
        manifest['evidenceFingerprint'] = digest(row['fields'])
        manifest.setdefault('idempotencyKey', digest({'binding': binding, 'initialEvidence': manifest['evidenceFingerprint']}))
        manifest['manifestSha256'] = digest(manifest)
        return {'row': row, 'documents': tuple(documents), 'manifest': manifest, 'decision': decision,
                'eligibleForSReview': manifest.get('status') == 'S_PROPOSAL_READY'}

    if scope.selected is not True or scope.action != 'FILL_BLANK' or scope.input_value not in ('', None):
        manifest['status'] = 'SKIPPED_PRESERVE_OR_NOT_SELECTED'
        return finish()
    if scope.identity_status != 'EXACT' or not scope.part_number:
        manifest['status'] = 'EXACT_IDENTITY_REQUIRED'
        return finish()
    archive = SourceArchive(storage_root / 'raw/merrill-runtime')
    visited, pending = set(), []
    failures = []
    budget_lock = Lock()
    admitted_pdfs = set()

    def reserve_pdf(requested_url, final_url, origin):
        with budget_lock:
            if len(manifest['pdfAdmissions']) >= policy.pdf_documents:
                raise CollectionLimit('PDF_DOCUMENT_BUDGET_EXHAUSTED')
            entry = {'requestedUrl': requested_url, 'sourceUrl': final_url,
                     'origin': origin, 'status': 'BODY_PENDING'}
            manifest['pdfAdmissions'].append(entry)
            return entry

    def admit_document(document, origin):
        if document.content_type != 'application/pdf':
            return
        key = (document.final_url, document.sha256)
        if key not in admitted_pdfs:
            entry = reserve_pdf(document.requested_url, document.final_url, origin)
            entry.update(status='CAPTURED', sourceSha256=document.sha256)
            admitted_pdfs.add(key)

    def attempt(url):
        with budget_lock:
            if manifest['attempts'] >= policy.attempts:
                raise CollectionLimit('REQUEST_BUDGET_EXHAUSTED')
            if not _allowed_url(url, source_policy):
                raise SafeHttpError('REDIRECT_OUTSIDE_OFFICIAL_POLICY')
            if not read_only_discovery_url(url):
                raise SafeHttpError('NON_READ_ONLY_DISCOVERY_URL')
            manifest['attempts'] += 1

    def consume(size):
        with budget_lock:
            manifest['bytes'] += size
            if manifest['bytes'] > policy.total_bytes:
                raise CollectionLimit('BYTE_BUDGET_EXHAUSTED')

    def fetch(url):
        admission = None

        def before_body(requested, final, mime):
            nonlocal admission
            if mime == 'application/pdf':
                admission = reserve_pdf(requested, final, 'HTTP')

        try:
            document = http.get(url, expected_mime_types=DOCUMENTS, before_request=attempt,
                consume_bytes=consume, before_body=before_body,
                max_response_bytes=max(policy.html_bytes, policy.pdf_bytes))
        except Exception:
            # Failed transfer consumes its reservation: no retry/refund bypass.
            if admission is not None:
                admission['status'] = 'BODY_FAILED'
            raise
        if admission is not None:
            admission.update(status='CAPTURED', sourceSha256=document.sha256)
            admitted_pdfs.add((document.final_url, document.sha256))
        return document

    def validate_document(document):
        if (not _allowed_url(document.requested_url, source_policy) or not _allowed_url(document.final_url, source_policy)
                or not read_only_discovery_url(document.requested_url) or not read_only_discovery_url(document.final_url)
                or document.status_code != 200 or document.content_type not in DOCUMENTS
                or len(document.body) > (policy.pdf_bytes if document.content_type == 'application/pdf' else policy.html_bytes)
                or not fresh(document, clock(), policy.freshness_seconds)):
            raise ValueError('SOURCE_POLICY_OR_FRESHNESS_UNVERIFIED')

    def accept(document, depth):
        validate_document(document)
        field = _field(document, scope.part_number, archive)
        if not any(f['sourceSha256'] == field['sourceSha256'] and f['sourceUrl'] == field['sourceUrl'] for f in row['fields']):
            row['fields'].append(field)
            documents.append(document)
        visited.update((document.requested_url, document.final_url))
        if document.content_type in HTML:
            pending.extend({**hint, 'depth': depth+1} for hint in discovery_links(document, field['value']))
        page_hint = next_hint(field['value'].get('pagination'), field)
        if page_hint:
            # Pagination stays within one enumeration, not another discovery
            # depth. Attempts/bytes/rounds still bound every page retrieval.
            pending.append({**page_hint, 'depth': depth})

    try:
        if not _allowed_url(primary.final_url, source_policy) or not _allowed_url(primary.requested_url, source_policy):
            raise ValueError('PRIMARY_SOURCE_NOT_AUTHORIZED')
        if fresh(primary, clock(), policy.freshness_seconds):
            validate_document(primary)
            admit_document(primary, 'PRIMARY')
            consume(len(primary.body))
        else:
            primary, reused = cache.acquire((digest(source_policy), primary.final_url), fetch=lambda: fetch(primary.final_url),
                                            now=clock(), freshness_seconds=policy.freshness_seconds)
            if reused:
                admit_document(primary, 'CACHE')
                consume(len(primary.body))
            manifest['trace'].append({'action': 'REVALIDATE_PRIMARY', 'url': primary.final_url, 'cacheHit': reused})
        accept(primary, 0)
    except (SafeHttpError, ValueError) as exc:
        manifest.update(status='INCOMPLETE', pending=[{'reason': type(exc).__name__, 'obligation': 'CURRENT_PRIMARY_SOURCE'}])
        return finish()

    progress_states = set()
    render_attempted = False
    for round_index in range(policy.rounds + 1):
        row['accessoriesVerifiedCaptures'] = verify_captures(row, source_policy, storage_root)
        decision = resolve(row, source_policy)
        obligations = proof_obligations(decision)
        manifest['recoveryResolutions'] = recovery_resolutions(decision, manifest['trace'])
        unresolved_failures = [f for f in failures if not any(r['failedTraceSha256'] == digest(f) for r in manifest['recoveryResolutions'])]
        if decision['status'] == 'RESOLVED' and not unresolved_failures and not any(h.get('unresolvedReason') for h in pending):
            manifest['status'] = 'S_PROPOSAL_READY'
            break
        fingerprint = digest(row['fields'])
        if round_index == policy.rounds:
            manifest['status'] = 'INCOMPLETE'
            break
        tasks, remaining = [], []
        scheduled = set()
        for hint in pending:
            if hint['url'] in visited or hint['url'] in scheduled:
                continue
            if hint['depth'] > policy.depth:
                remaining.append({**hint, 'unresolvedReason': 'DEPTH_LIMIT'})
            else:
                scheduled.add(hint['url'])
                relevant = [o for o in obligations if not o['candidatePart'] or not hint['candidateParts']
                            or o['candidatePart'] in hint['candidateParts']]
                tasks.append({**hint, 'obligations': relevant})
        pending = remaining
        if not tasks:
            tasks = [{**t, 'obligations': [o for o in obligations if o.get('candidatePart') == t['queryCandidate']]}
                     for t in (search_tasks(primary, obligations, source_policy) if primary.content_type in HTML else [])
                     if t['url'] not in visited]
        if not tasks:
            from product_mvp.fields.accessories.render import tab_task, capture_tab
            render_task = None if render_attempted or primary.content_type not in HTML else tab_task(primary, scope.part_number)
            if render_task is not None:
                render_attempted = True
                manifest['rounds'] += 1
                plan = {'round': round_index+1, 'evidenceFingerprint': fingerprint,
                        'tasks': [{'reason': 'RENDER_INFORMATION_TAB', **render_task}], 'obligations': obligations}
                plan['planSha256'] = digest(plan)
                manifest['plans'].append(plan)
                manifest.setdefault('idempotencyKey', digest({'binding': binding, 'initialPlan': plan['planSha256']}))
                rendered = capture_tab(primary=primary, part_number=scope.part_number, source_policy=source_policy,
                    http=http, storage_root=storage_root, before_request=attempt, consume_bytes=consume)
                manifest['renderCaptures'].append(rendered)
                record = {'reason': 'RENDER_INFORMATION_TAB', 'url': primary.final_url,
                          'sourceSha256': primary.sha256, 'round': round_index+1,
                          'renderCaptureSha256': rendered['captureSha256']}
                try:
                    from product_mvp.fields.accessories.render_handoff import build_field
                    field, proof = build_field(rendered, storage_root, source_policy)
                    row['fields'].append(field)
                    record.update(status='CAPTURED', resolution=proof)
                except (ValueError, OSError) as exc:
                    record.update(status='UNRESOLVED', error=type(exc).__name__, reasonDetail=str(exc))
                    failures.append(record)
                manifest['trace'].append(record)
                continue
            manifest['status'] = 'INCOMPLETE'
            break
        progress = digest({'evidence': fingerprint, 'visited': sorted(visited), 'tasks': tasks})
        if progress in progress_states:
            manifest['status'] = 'INCOMPLETE'
            pending.extend({**task, 'unresolvedReason': 'NO_PROGRESS'} for task in tasks)
            break
        progress_states.add(progress)
        manifest['rounds'] += 1
        plan = {'round': round_index+1, 'evidenceFingerprint': fingerprint, 'progressFingerprint': progress,
                'tasks': tasks, 'obligations': obligations}
        plan['planSha256'] = digest(plan)
        manifest['plans'].append(plan)
        manifest.setdefault('idempotencyKey', digest({'binding': binding, 'initialPlan': plan['planSha256']}))
        for hint in tasks:
            visited.add(hint['url'])
            record = {**hint, 'round': round_index+1}
            try:
                if not _allowed_url(hint['url'], source_policy):
                    raise SafeHttpError('LINK_OUTSIDE_OFFICIAL_POLICY')
                document, reused = cache.acquire((digest(source_policy), hint['url']), fetch=lambda: fetch(hint['url']),
                                                now=clock(), freshness_seconds=policy.freshness_seconds)
                if reused:
                    admit_document(document, 'CACHE')
                    consume(len(document.body))
                if hint['reason'] == 'OFFICIAL_EXACT_SEARCH':
                    validate_document(document)
                    if document.content_type not in HTML:
                        raise ValueError('SEARCH_RESPONSE_MUST_BE_HTML')
                    saved = archive.archive(document)
                    links = result_links(document, hint['queryCandidate'])
                    manifest['discoveryCaptures'].append({'task': hint, 'requestedUrl': document.requested_url,
                        'sourceUrl': document.final_url, 'sourceSha256': document.sha256,
                        'archiveManifest': saved.manifest_path, 'resultLinks': links})
                    pending.extend({**link, 'depth': hint['depth']+1} for link in links)
                    visited.update((document.requested_url, document.final_url))
                else:
                    accept(document, hint['depth'])
                record.update(status='CAPTURED', cacheHit=reused, sourceResultSha256=document.sha256,
                              finalUrl=document.final_url)
            except (SafeHttpError, ValueError) as exc:
                record.update(status='UNRESOLVED', error=type(exc).__name__, reasonDetail=str(exc))
                if getattr(exc, 'status_code', None) is not None:
                    record['httpStatus'] = exc.status_code
                failures.append(record)
            manifest['trace'].append(record)
    complete = manifest['status'] == 'S_PROPOSAL_READY'
    manifest['unusedDiscoveryHints'] = [h for h in pending if complete and not h.get('unresolvedReason')]
    manifest['pending'] = [*unresolved_failures, *(h for h in pending if not complete or h.get('unresolvedReason'))]
    if decision['status'] != 'RESOLVED':
        manifest['pending'].append({'obligation': 'CANONICAL_PROOF', 'reason': decision['reason']})
    return finish(decision)
