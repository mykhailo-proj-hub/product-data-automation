"""Pure, positional view of the existing export plan; never changes its gates."""
from __future__ import annotations

import re


_HASH = re.compile(r'[0-9a-f]{64}')
_RUN = re.compile(r'[A-Za-z0-9_-]+-runtime-[1-9][0-9]*')
_FILE_FIELDS = ('filename', 'kind', 'sha256', 'mimeType', 'byteSize')


def _asset_urls(plan, report):
    if (not report or report.get('runId') != plan.get('runId')
            or report.get('reviewRevision') != plan.get('reviewRevision')):
        return {}
    run_id, revision = plan.get('runId', ''), plan.get('reviewRevision', '')
    if (not isinstance(run_id, str) or len(run_id) > 240 or not _RUN.fullmatch(run_id)
            or not isinstance(revision, str) or not _HASH.fullmatch(revision)):
        return {}
    candidates = {}
    for key, target in report.get('reviewTargets', {}).items():
        if target.get('kind') != 'ASSET' or not isinstance(key, str) or not _HASH.fullmatch(key):
            continue
        rows = [r for r in report.get('rows', []) if r.get('rowId') == target.get('rowId')]
        position = target.get('position')
        if len(rows) != 1 or type(position) is not int or not 0 <= position < len(rows[0].get('assets', [])):
            continue
        asset = rows[0]['assets'][position]
        identity = (asset.get('filename'), asset.get('sha256'))
        candidates.setdefault(identity, []).append(
            f'/v1/operator/runs/{run_id}/assets/{key}?revision={revision}')
    # An ambiguous source reference is not presented as a preview of this file.
    return {identity: urls[0] for identity, urls in candidates.items() if len(urls) == 1}


def preview(plan, source_report=None):
    """Project CSV cells and media without reading files or deciding readiness.

    Values come from the exact ordered output rows, including preserved input,
    duplicate headers and unresolved blank cells. Provenance only labels cells.
    """
    headers = list(plan.get('headers') or [])
    proofs = plan.get('provenance') or []
    if not headers or not proofs:
        return {'headers': headers, 'rows': [], 'files': []}
    rows = []
    media_rows = {}
    for values, proof in zip(plan.get('rows') or [], proofs):
        positional = {}
        for cell in proof.get('cells', []):
            position = cell.get('columnIndex')
            if type(position) is int:
                positional.setdefault(position, []).append(cell)
            elif cell.get('media') and cell.get('sha256'):
                identity = (cell['media'], cell['sha256'])
                row_ids = media_rows.setdefault(identity, [])
                if proof.get('rowId') is not None and proof['rowId'] not in row_ids:
                    row_ids.append(proof['rowId'])
        cells = []
        for index, header in enumerate(headers, 1):
            matches = positional.get(index, [])
            cell_proof = matches[0] if len(matches) == 1 else {}
            cells.append({'columnIndex': index, 'header': header,
                          'field': cell_proof.get('field', header),
                          'value': values[index - 1] if index <= len(values) else '',
                          'method': cell_proof.get('provenance', {}).get('method')})
        rows.append({'rowId': proof.get('rowId'), 'sourceRow': proof.get('sourceRow'),
                     'partNumber': proof.get('partNumber'), 'cells': cells})
    urls = _asset_urls(plan, source_report)
    files = []
    for asset in plan.get('files', []):
        identity = (asset.get('filename'), asset.get('sha256'))
        item = {key: asset[key] for key in _FILE_FIELDS if key in asset}
        item['rowIds'] = list(media_rows.get(identity, []))
        if 'copySha256' in asset:
            # The picture which goes to the customer, never its untouched original under the same name.
            final = (plan.get('finalReview') or {}).get('runId')
            if isinstance(final, str) and item['rowIds'] and _HASH.fullmatch(str(asset['sha256'])):
                item['previewUrl'] = f"/v1/operator/runs/{final}/photo-copies/{item['rowIds'][0]}/{asset['sha256']}/after"
        elif identity in urls:
            item['previewUrl'] = urls[identity]
        files.append(item)
    return {'headers': headers, 'rows': rows, 'files': files}
