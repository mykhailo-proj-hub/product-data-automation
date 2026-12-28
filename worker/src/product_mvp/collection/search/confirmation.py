"""Ephemeral offline product proof using the existing extraction and identity gate.

No capture, receipt or acquisition is created or persisted by this adapter.
"""
import hashlib
import json
from urllib.parse import urlsplit

from ..discovery import product_page_decision
from ..html_causal_policy import VERSION as CAUSAL_VERSION
from ..html_extract import html_extract


def confirm_product(capture, part, origin):
    body = capture['body']
    source_sha = hashlib.sha256(body).hexdigest()
    if (capture.get('sourceSha256') != source_sha or capture.get('bodyComplete') is not True
            or capture.get('status') != 200 or capture.get('challenge') or capture.get('refusal')
            or capture.get('materialStatus') in ('CHALLENGE', 'ACCESS_DENIED', 'REFUSED')):
        return None
    source = {'kind': 'OFFLINE_DERIVATION', 'sha256': source_sha, 'sourceUrl': capture['url'],
              'retainedCaptureRef': capture.get('captureRef', capture['url'])}
    extracted = json.loads(json.dumps(html_extract(body, source,
        {'kind': 'OFFLINE_DERIVATION', 'purpose': 'DOMAIN_PASSPORT_CONFIRMATION'}, causal_policy=CAUSAL_VERSION)))
    extraction_sha = hashlib.sha256(json.dumps(extracted, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
    response = {'status': capture['status'], 'bodyComplete': capture['bodyComplete'],
                'rawBlob': {'kind': 'OFFLINE_DERIVATION', 'sha256': source_sha},
                'extractionRef': {'kind': 'OFFLINE_DERIVATION', 'sha256': extraction_sha},
                'gaps': capture.get('responseGaps', [])}
    decision = product_page_decision(part, capture['url'], {'kind': 'DISCOVERED_ADDRESS'},
                                     response, extracted, [urlsplit(origin).hostname], route='PASSPORT_ROUTE')
    return {'decision': decision['decision'], 'gateReason': decision['reason'],
            'sourceSha256': source_sha, **({'captureSha256': capture['captureSha256']} if capture.get('captureSha256') else {}),
            'extractionSha256': extraction_sha, 'evidenceKind': 'OFFLINE_DERIVATION'}
