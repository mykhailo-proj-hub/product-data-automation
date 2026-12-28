"""Server-derived carry checks, including targets outside the active queue."""
from collections import defaultdict
from hashlib import sha256

from product_mvp.evidence.archive import ArchiveIntegrityError
from product_mvp.evidence.media import asset_body
from product_mvp.evidence.retained import resolve_retained_document
from .approval_evidence import identity_source
from .packet_checks import (VERSION, asset_checks, base_checks, norm, on_manufacturer_domain,
                            page_view, token_in)


def retained_packets(connection, root, report, *, rows=None):
    from .carry_forward import _LEVEL

    by_row = defaultdict(list)
    for key, target in report['reviewTargets'].items():
        if target['kind'] in _LEVEL:
            by_row[target['rowId']].append((key, target))
    result = []
    for row in report['rows']:
        rid, part = row['rowId'], row['partNumber']
        if rows is not None and rid not in rows or row.get('identityStatus') != 'EXACT':
            continue
        try:
            ref = identity_source(connection, report, row)
            document = resolve_retained_document(root, ref)
            if (document.sha256 != row.get('sourceSha256') or document.status_code != 200
                    or document.content_type.split(';', 1)[0].lower() not in {'text/html', 'application/xhtml+xml'}
                    or not on_manufacturer_domain(document.final_url, report['sourcePolicy'])):
                continue
            view = page_view(document.body)
        except (OSError, KeyError, TypeError, ValueError, ArchiveIntegrityError):
            continue
        page = {'finalUrl': document.final_url, 'sha256': document.sha256}
        common = {'pageFinalUrl': document.final_url, 'pageHttpStatus': document.status_code,
                  'pageShaMatchesManifest': True, 'pageShaMatchesRowSource': True,
                  'partInMainText': token_in(part, view['main']), 'partInTitle': token_in(part, view['title']),
                  'partInUrlPath': token_in(part, document.final_url)}
        targets = by_row[rid]
        names = [(key, norm(target['value'])) for key, target in targets
                 if target['kind'] == 'SOURCE_FACT' and target['label'] == 'Name'
                 and isinstance(target['value'], str)]
        approved_names = [name for key, name in names
                          if report['currentDecisions'].get(key, {}).get('action') == 'APPROVE']
        for key, target in targets:
            value, kind = target['value'], target['kind']
            if kind == 'ASSET':
                try:
                    data = asset_body(root, {**value, 'kind': 'image' if value['mimeType'].startswith('image/') else 'document'})
                except (OSError, KeyError, TypeError, ValueError, RuntimeError, ArchiveIntegrityError):
                    continue
                specific = asset_checks(value, part, view, sha256(data).hexdigest(), data)
            else:
                specific = base_checks(target, part, page, view, report['sourcePolicy'],
                                       name_candidates=approved_names or [name for _, name in names])
            result.append({'targetKey': key, 'rowId': rid, 'partNumber': part,
                           'kind': kind, 'label': target['label'], 'value': value,
                           'checksVersion': VERSION, 'checks': common | specific})
    return result
