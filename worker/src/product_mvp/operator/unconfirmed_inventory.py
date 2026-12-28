"""Prove the inventory exists. This never proves completeness or authorizes media."""
from product_mvp.collection.blobs import BlobError
from product_mvp.collection.contracts import CollectionError
from product_mvp.collection.media_alias import validate_inventory
from product_mvp.operator.source_binding import digest


def incomplete_fields(output, row):
    """A bad summary, or a gap of a different kind, is never a license to omit."""
    entries = output['candidateCorrespondence']['entries']
    refused = [e for e in entries if e['disposition'] == 'REFUSED']
    skipped = [e for e in entries if e['disposition'] == 'SKIPPED']
    if (not refused and not skipped
            or any(e.get('reasonCode') not in {'BRIDGE_MEDIA_RETAINED_CAPTURE_REQUIRED', 'SOURCE_ACCESS_DENIED'}
                   for e in refused)
            or any(e.get('reasonCode') != 'MAX_ASSETS_PER_ROW' for e in skipped)
            or output.get('reasonCodes') != list(dict.fromkeys(e['reasonCode'] for e in refused))):
        return set()
    for issue in row.get('assetIssues', []):
        evidence = issue.get('evidence') or {}
        url = next((evidence[k] for k in ('candidateUrl', 'sourceUrl', 'url')
                    if isinstance(evidence.get(k), str)), None)
        if not url or not any(e['discoveryAddressSha256'] == digest(url)
                              and e['reasonCode'] == issue.get('code') for e in refused):
            return set()
    names = {'DOCUMENT': 'Datasheets', 'IMAGE': 'Images'}
    return {names[e['kind']] for e in refused + skipped}


def _denial_matches(entry, graph, package, source):
    """Account for an unread resource only by its own zero-attempt receipt."""
    from product_mvp.collection.preflight_denial import verified_denial
    wid = entry['workId']
    if (wid not in source['workIds'] or entry.get('captureId') or entry.get('captureSha256')
            or not any(link['rowId'] == source['rowId'] and link['workId'] == wid for link in graph['bindings'])):
        return False
    work, = [w for w in graph['work'] if w['workId'] == wid]
    frozen, = [w for w in package['content']['work'] if w['workId'] == wid]
    material = 'PDF' if entry['kind'] == 'DOCUMENT' else 'IMAGE'
    if (work['body']['materialClass'] != material
            or work['body']['addressRef']['exactSha256'] != entry['workAddressSha256']
            or any(frozen[k] != work[k] for k in ('state', 'reason', 'attemptCount', 'assignmentGeneration'))):
        return False
    return verified_denial(graph['request'], {**work, 'preflightDenial': frozen['preflightDenial']}) is not None


def partial_manifest(resolver, package, graph, rid, row, output):
    """Re-use the verified page and captures when a missing download prevents V3.

    A refused or skipped entry is only a locator, never evidence of a checked
    document. Captured assets and aliases must pass the normal inventory replay.
    """
    try:
        data = output['candidateCorrespondence']
        if not incomplete_fields(output, row):
            return None
        closure = graph['materialClosure']
        selected = graph['plan']['productDiscovery'][rid]['selected']
        sources = graph['candidateSources']
        proof, = [p for p in sources if p.get('finalUrlSha256') == digest(selected['url'])
                  and closure['work'].get(p['workId'], {}).get('captureId') == p['captureId']]
        source, = [r for r in package['content']['rows'] if r['rowId'] == rid]
        if any(not _denial_matches(e, graph, package, source) for e in data['entries']
               if e.get('reasonCode') == 'SOURCE_ACCESS_DENIED'):
            return None
        material, = [m for m in package['content']['materials'] if m['captureId'] == proof['captureId']
                     and m['workId'] == proof['workId'] and m['captureId'] in source['captureIds']]
        index, source_ref, _, _ = resolver._page(package, material, proof)
        counts = validate_inventory(data, expected_sources=index.records(source['partText']),
            independent=resolver._independent(rid), assets=row.get('assets', []), row_id=rid, source_ref=source_ref)
        if counts is not None and counts == data['counts']:
            return digest(data)
    except (BlobError, CollectionError, KeyError, IndexError, AttributeError, TypeError, ValueError, OSError):
        return None
