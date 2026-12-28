"""Store the specifications of one item as a second official source (ADR 0060).

Reads only retained bytes of the published package. The facts keep their own
address and SHA-256 and always wait for a decision. Nothing here is ready.
"""
from dataclasses import replace
from hashlib import sha256
from urllib.parse import urlsplit

from psycopg.types.json import Jsonb

from product_mvp.adapter_contract import (ClaimScope, ClaimStatus, FieldEvidence, Provenance,
    SourceDocument, part_numbers_match)
from product_mvp.collection.contracts import digest
from product_mvp.collection.extraction_bridge import _address, _official, _read
from product_mvp.collection.item_data import MATERIAL, MAX_BYTES, METHOD, fact_method, parse_item
from product_mvp.collection.packages import capture_projection, decode_artifact, validate_capture, validate_extraction
from product_mvp.collection.selected_item import METHOD as SELECTED_ITEM
from product_mvp.evidence.claims import atomic_claims, persist_atomic_claims

REVIEW = 'ITEM_DATA_REQUIRES_REVIEW'


class ItemDataError(ValueError):
    """This answer is not usable for the row. Damaged storage is another error and still stops the run."""


def _document(material, *, package, snapshot, blob_store, domains, primary_capture, part):
    captures = [c for c in snapshot['captures'] if c['captureId'] == material['captureId']]
    if len(captures) != 1:
        raise ItemDataError('BRIDGE_ITEM_DATA_CAPTURE_REQUIRED')
    capture, = captures
    domain = 'm02:' + package['projectId'] + ':' + digest(capture['body']['grantRef'])
    response = decode_artifact(_read(blob_store, material['responseRef'], domain, 1024 * 1024))
    if (response != capture['body'] or capture_projection(response) != material.get('capture')
            or response['responseId'] != material['captureId'] or response['workId'] != material['workId']
            or response.get('intendedMaterialClass') != MATERIAL):
        raise ItemDataError('BRIDGE_ITEM_DATA_BINDING_INVALID')
    validate_capture(response, snapshot['request'])
    # The request must come from the page that proved this exact item.
    parent = {'captureId': primary_capture['captureId'], 'sha256': digest(primary_capture['response'])}
    works = [w for w in snapshot['work'] if w['workId'] == material['workId']]
    if len(works) != 1 or works[0]['body'].get('sourceRef', {}).get('parentRef') != parent:
        raise ItemDataError('BRIDGE_ITEM_DATA_PARENT_REQUIRED')
    url = _address(blob_store, response['finalAddress'], domain)
    if not _official(url, domains):
        raise ItemDataError('BRIDGE_ITEM_DATA_OFFICIAL_HOST_REQUIRED')
    body = _read(blob_store, response.get('decodedBlob') or response['rawBlob'], domain, MAX_BYTES)
    extraction = validate_extraction(decode_artifact(_read(blob_store, response['extractionRef'], domain, 8 * MAX_BYTES)), response)
    try:
        parsed = parse_item(body, url=url, site=extraction['site'])
    except ValueError as error:
        raise ItemDataError('BRIDGE_ITEM_DATA_BYTES_DIFFER') from error
    if (any(parsed[key] != extraction[key] for key in parsed) or sha256(body).hexdigest() != parsed['bodySha256']
            or not part_numbers_match(parsed['itemNumber'], part)):
        raise ItemDataError('BRIDGE_ITEM_DATA_BYTES_DIFFER')
    document = SourceDocument.from_bytes(requested_url=url, final_url=url, status_code=response['status'],
        content_type=response['declaredType'], body=body, fetched_at=response['acquiredAt'], method=METHOD)
    return document, parsed


def item_data_evidence(document, parsed):
    return tuple(FieldEvidence('Specification', {'parameter': item['parameter'], 'value': item['value']},
        item['parameter'], Provenance(document.final_url, item['excerpt'], fact_method(item['pointer'], parsed['namedBy'][0]),
            document.fetched_at, document.sha256),
        ClaimStatus.MISSING, ClaimScope.EXACT_VARIANT, True, REVIEW) for item in parsed['specifications'])


def persist_item_data(connection, *, scope, candidate_id, source_job_run_id, extraction_job_run_id,
        extraction, package, row_id, primary_capture, snapshot, blob_store, official_domains, archive, rule_version):
    """Return the number of stored facts. No answer, or an unread one, stores nothing."""
    if extraction.identity is None or extraction.identity.provenance.method != SELECTED_ITEM:
        return 0
    row, = (r for r in package['content']['rows'] if r['rowId'] == row_id)
    materials = [m for m in package['content']['materials'] if m['captureId'] in row['captureIds']
                 and m.get('materialClass') == MATERIAL and m.get('extraction')]
    if not materials:
        return 0
    if len(materials) != 1:
        raise ItemDataError('BRIDGE_ITEM_DATA_AMBIGUOUS')
    document, parsed = _document(materials[0], package=package, snapshot=snapshot, blob_store=blob_store,
        domains=official_domains, primary_capture=primary_capture, part=scope.part_number)
    claims = atomic_claims(replace(extraction, evidence=item_data_evidence(document, parsed), source_document=document))
    if not claims:
        return 0
    archived = archive.archive(document)
    # The same bytes may already belong to this row from an earlier run, as for pages and files.
    known = connection.execute('SELECT id,candidate_id,source_url FROM source_snapshots WHERE product_row_id=%s AND content_sha256=%s',
        (scope.product_row_id, document.sha256)).fetchone()
    if known and (known[1] != candidate_id or known[2] != document.final_url):
        raise ItemDataError('BRIDGE_ITEM_DATA_SNAPSHOT_CONFLICT')
    snapshot_id, = known[:1] if known else connection.execute('''INSERT INTO source_snapshots
        (product_row_id,candidate_id,source_url,source_type,retrieved_at,http_status,content_sha256,mime_type,
         local_locator,is_frozen,metadata,created_by_job_run_id,source_domain,source_tier)
        VALUES(%s,%s,%s,'JSON',%s,%s,%s,%s,%s,true,%s,%s,%s,'OFFICIAL') RETURNING id''',
        (scope.product_row_id, candidate_id, document.final_url, document.fetched_at, document.status_code,
         document.sha256, document.content_type, archived.blob_path,
         Jsonb({'archiveManifest': archived.manifest_path, 'requestedUrl': document.requested_url,
                'captureMethod': METHOD, 'itemNumber': parsed['itemNumber'], 'namedBy': parsed['namedBy']}),
         source_job_run_id, urlsplit(document.final_url).hostname)).fetchone()
    persist_atomic_claims(connection, product_row_id=scope.product_row_id, source_snapshot_id=snapshot_id,
        source_type='JSON', rule_version=rule_version, claims=claims, created_by_job_run_id=extraction_job_run_id)
    return len(claims)
