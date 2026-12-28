"""Immutable COLLECTION storage for a verified, project-local sitemap index."""
import json
from urllib.parse import urlsplit

from product_mvp.adapter_contract import normalize_part_number

from ..contracts import bounded_json, digest, fail, sha256
from ..http_transport import TransportError, validate_url
from .catalog_index_shape import KEY, MANIFEST, SPEC, _invalid, validate_catalog_value, validate_manifest
from .visible_label import METHOD

CHUNK = 'M02_SITEMAP_CATALOG_CHUNK_V1'
CHUNK_ENTRIES = 64
CHUNK_LIMIT = 128000


def _changed():
    fail('SEARCH_PASSPORT_REGISTRY_CHANGED', 'Sitemap catalog profile failed its project, revision or SHA pin.', 409)


def _config_id(ordinal):
    return f'sitemap-catalog-index-part-{ordinal}'


def seal_index(project_id, revision, passport, index, proof_sha, *, install_evidence=None):
    """Partition already verified derived data; never accepts raw HTML."""
    records = {key: {'proof': value} for key, value in index['entries'].items()}
    for key, proofs in index.get('ambiguousProofs', {}).items():
        if key in records or len(proofs) < 2:
            _invalid()
        records[key] = {'ambiguous': proofs}
    for key, candidate in index.get('linkedCandidates', {}).items():
        if key in records:
            _invalid()
        records[key] = {'linkedCandidate': candidate}
    chunks, group = [], {}
    group_bytes = 0

    def append_group():
        ordinal = len(chunks)
        body = {'format': CHUNK, 'projectId': project_id, 'revision': revision,
                'ordinal': ordinal, 'records': group}
        chunks.append((_config_id(ordinal), bounded_json(body, maximum=CHUNK_LIMIT)))

    for key, record in sorted(records.items()):
        item_bytes = len(json.dumps({key: record}, ensure_ascii=False, allow_nan=False).encode())
        if group and (len(group) == CHUNK_ENTRIES or group_bytes + item_bytes > 120000):
            append_group()
            group, group_bytes = {}, 0
        group[key] = record
        group_bytes += item_bytes
    if group:
        append_group()
    manifest = {'format': MANIFEST, 'projectId': project_id, 'revision': revision,
                'passport': passport, 'coverage': index['state'], 'absencePower': 'NONE',
                'proofSha256': proof_sha, 'partSha256': [digest(body) for _, body in chunks],
                'installEvidence': install_evidence}
    validate_manifest(manifest)
    return manifest, chunks


def load_index(connection, project_id, revision, manifest, *, parts=None):
    validate_manifest(manifest)
    if manifest['projectId'] != project_id or manifest['revision'] != revision:
        _changed()
    summary = {'entries': {}, 'ambiguous': [], 'coverage': manifest['coverage'], 'absencePower': 'NONE'}
    seen = set()
    visible_parts = []
    linked_parts = []
    origin = manifest['passport']['origin']
    spec = manifest['installEvidence'] or {}
    prefix = spec.get('productPathPrefix')
    for ordinal, expected in enumerate(manifest['partSha256']):
        config_id = _config_id(ordinal)
        row = connection.execute("""SELECT body,body_sha256 FROM m02_configuration_versions
            WHERE project_id=%s AND kind='COLLECTION' AND config_id=%s AND version=%s FOR SHARE""",
            (project_id, config_id, revision)).fetchone()
        if not row or row[1] != expected or digest(row[0]) != expected:
            _changed()
        body = row[0]
        if (body.get('format') != CHUNK or body.get('projectId') != project_id
                or body.get('revision') != revision or body.get('ordinal') != ordinal
                or not isinstance(body.get('records'), dict) or len(body['records']) > CHUNK_ENTRIES):
            _changed()
        for key, record in body['records'].items():
            if key in seen:
                _changed()
            seen.add(key)
            if not isinstance(record, dict):
                _changed()
            if set(record) == {'ambiguous'} and isinstance(record['ambiguous'], list) and len(record['ambiguous']) > 1:
                summary['ambiguous'].append(key)
            elif set(record) in ({'proof'}, {'linkedCandidate'}):
                proof = next(iter(record.values()))
                if not isinstance(proof, dict):
                    _changed()
                url = proof.get('url')
                try:
                    if not url or 'https://' + urlsplit(url).netloc != origin or validate_url(url).exact_url != url:
                        _changed()
                except (TypeError, ValueError, TransportError):
                    _changed()
                summary['entries'][key] = url
                if 'linkedCandidate' in record:
                    link = proof.get('linkProof')
                    if (set(proof) != {'sku', 'url', 'linkProof', 'sitemapLocator'}
                            or not isinstance(proof['sku'], str) or normalize_part_number(proof['sku']) != key
                            or not prefix or urlsplit(url).path.startswith(prefix)
                            or not isinstance(link, dict) or not sha256(link.get('sourceSha256'))
                            or not isinstance(link.get('sourceUrl'), str)
                            or not link['sourceUrl'].startswith(origin + prefix)
                            or not link.get('sourceCaptureRef') or not isinstance(link.get('locator'), dict)
                            or not isinstance(proof['sitemapLocator'], dict)):
                        _changed()
                    linked_parts.append(key)
                if 'identityProof' in proof:
                    visible = proof['identityProof']
                    if (not isinstance(visible, dict) or visible.get('method') != METHOD
                            or not prefix or not urlsplit(url).path.startswith(prefix)
                            or visible.get('url') != url or visible.get('sku') != proof.get('sku')
                            or not isinstance(visible.get('sku'), str) or normalize_part_number(visible['sku']) != key
                            or not sha256(visible.get('bodySha256')) or visible.get('bodySha256') != proof.get('sourceSha256')):
                        _changed()
                    visible_parts.append(key)
            else:
                _changed()
    if parts is not None:
        selected = {normalize_part_number(part) for part in parts}
        summary['entries'] = {key: url for key, url in summary['entries'].items() if key in selected}
        summary['ambiguous'] = [key for key in summary['ambiguous'] if key in selected]
    visible_parts = sorted(key for key in visible_parts if key in summary['entries'])
    if visible_parts:
        summary['visibleLabelParts'] = visible_parts
    if linked := sorted(key for key in linked_parts if key in summary['entries']):
        summary['linkedCandidateParts'] = linked
    passport = {**manifest['passport'], 'format': 'M02_DOMAIN_PASSPORT_V1', 'state': 'PROPOSED',
                'urlForm': None, 'sitemap': {}, 'searchForms': [], 'catalogIndex': summary,
                'catalogIndexManifestSha256': digest(manifest)}
    hashed = digest(passport)
    return {'passport': passport, 'passportSha256': hashed,
            'installedRef': {'id': 'installation-sitemap-catalog-index-v1', 'version': revision, 'sha256': hashed}}

def _verified_index(connection, project_id, spec, blob_store):
    """Read the immutable build and independently derive its evidence."""
    from functools import partial
    from .catalog_branch_provenance import open_catalog_capture, verify_catalog_branch
    from .catalog_index import derive_catalog_index
    from .catalog_index_build_read import _request, read_catalog_index_build
    from .compact_robots import compact_passport
    from .passport import build_passport, robots_allows

    validate_catalog_value(spec)
    if spec['format'] != SPEC:
        _invalid()
    origin = spec['origin']

    capture = partial(open_catalog_capture, connection, project_id, blob_store, origin)
    branch, body, expected_urls = verify_catalog_branch(
        connection, project_id, blob_store, origin, spec['productPathPrefix'],
        spec['robots'], spec['branch'], spec['parent'], branch_kind=spec.get('branchKind'))
    build = read_catalog_index_build(connection, project_id, spec['buildRef'])
    if (build['origin'] != origin
            or build['branchEvidenceSha256'] != digest({key: spec[key] for key in ('robots', 'branch', 'parent')})
            or build['reusedCapturesSha256'] != digest(spec['reusedCaptures'])
            or build['branch'] != {
            'url': branch['url'], 'captureRef': branch['captureRef'], 'captureSha256': spec['branch']['captureSha256'],
            'productPathPrefix': spec['productPathPrefix'],
            **({'branchKind': spec['branchKind']} if 'branchKind' in spec else {})}):
        _invalid()
    prior = {ref.get('url') for ref in spec['reusedCaptures']}
    if (len(prior) != len(spec['reusedCaptures']) or not prior.isdisjoint(build['manifest'])
            or prior | set(build['manifest']) != expected_urls):
        _invalid()
    current = body
    fresh_robots = [ref for ref in build['captures'] if ref['materialStatus'] == 'ROBOTS']
    if fresh_robots:
        if len(fresh_robots) != 1:
            _invalid()
        current = build_passport(origin, [capture(fresh_robots[0], 'ROBOTS')])
        if current['state'] != 'PROPOSED' or not all(robots_allows(current, url) for url in expected_urls):
            _invalid()
    html_refs = [*spec['reusedCaptures'], *(ref for ref in build['captures'] if ref['materialStatus'] == 'HTML')]
    products = [capture(ref, 'HTML') for ref in html_refs]
    project_catalog = bool(build.get('projectCatalog'))
    domain_candidates = False
    if project_catalog and spec.get('branchKind'):
        from ..exact_url import checked_source_policy
        from .catalog_seed import _scope
        request = _request(connection, project_id, spec['buildRef'])
        policy = checked_source_policy(connection, project_id, request)
        domain_candidates = _scope(policy) == {'origin': origin, 'indexSha256': None}
    result = derive_catalog_index(origin, branch, products, isolate_pages=project_catalog,
                                  domain_candidates=domain_candidates)
    if domain_candidates:
        result['linkedCandidates'] = {
            key: entry for key, entry in result.get('linkedCandidates', {}).items()
            if robots_allows(body, entry['url']) and robots_allows(current, entry['url'])}
    verified_refs = [*fresh_robots, *html_refs]
    proof_by_url = {ref['url']: ref for ref in html_refs}
    for entry in result['entries'].values():
        entry['admittedCapture'] = proof_by_url[entry['url']]
    for url, unavailable in result.get('examinedUnavailable', {}).items():
        unavailable['admittedCapture'] = proof_by_url[url]
    for group in ('ambiguousProofs', 'canonicalConflicts'):
        for candidates in result.get(group, {}).values():
            for candidate in candidates:
                candidate['admittedCapture'] = proof_by_url[candidate['url']]
    if build['status'] != 'COMPLETE':
        result['state'] = 'INCOMPLETE'
    if project_catalog:
        from .catalog_seed import require_complete_index
        require_complete_index(result, allow_page_exclusions=True)
    compact = compact_passport(current)
    passport = {key: compact[key] for key in ('origin', 'userAgent', 'robots', 'effectiveIntervalMilliseconds')}
    passport['effectiveIntervalMilliseconds'] = max(
        5050, body['effectiveIntervalMilliseconds'], current['effectiveIntervalMilliseconds'])
    return result, passport, digest({'spec': spec, 'captures': verified_refs})


def derive_verified_catalog_index(connection, project_id, spec, blob_store):
    """Read the index evidence, including a stopped build, without activating it."""
    return _verified_index(connection, project_id, spec, blob_store)[0]


def lookup_verified_partial_catalog(connection, project_id, spec, blob_store, *, parts):
    """Read exact positives and canonical reviews without installing an incomplete build."""
    index = derive_verified_catalog_index(connection, project_id, spec, blob_store)
    if index['state'] != 'INCOMPLETE' or index['absencePower'] != 'NONE':
        fail('PARTIAL_CATALOG_REQUIRED', 'An incomplete catalog build is required.', 409)

    rows = []
    for part in parts:
        key = normalize_part_number(part) if isinstance(part, str) else None
        entry = index['entries'].get(key)
        ambiguous = key in index['ambiguous']
        if entry is not None and ambiguous:
            row = {'state': 'HOLD'}
        elif ambiguous:
            row = {'state': 'REVIEW_AMBIGUOUS'}
        elif candidates := index.get('canonicalConflicts', {}).get(key):
            row = {'state': 'REVIEW', 'reason': 'PRODUCT_CANONICAL_CONFLICT',
                   'candidates': [entry, *candidates] if entry is not None else candidates}
        elif entry is not None:
            row = {'state': 'CANDIDATE', 'entry': entry}
        else:
            row = {'state': 'NOT_EXAMINED'}
        rows.append({**row, 'absencePower': 'NONE'})
    return {'coverage': 'PARTIAL', 'absencePower': 'NONE', 'rows': rows}


def rebuild_index(connection, project_id, revision, spec, blob_store):
    """Seal only a complete, independently verified build for installation."""
    result, passport, proof_sha = _verified_index(connection, project_id, spec, blob_store)
    if result['state'] != 'COMPLETE':
        fail('SITEMAP_CATALOG_INDEX_INCOMPLETE', 'Admitted captures remain available for resuming the catalog build.', 409)
    return seal_index(project_id, revision, passport, result, proof_sha, install_evidence=spec)
