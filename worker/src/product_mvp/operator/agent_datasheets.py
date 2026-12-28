"""Resolve a current Datasheets choice and replay exact-page attachments offline."""
import json

from product_mvp.operator.source_review import binding, digest, source_options


def _page_urls(base, row):
    return {target['sourceUrl'] for key, target in base['reviewTargets'].items()
            if target.get('kind') == 'SOURCE_APPLICABILITY' and target.get('rowId') == row['rowId']
            and target.get('partNumber') == row['partNumber'] and target.get('canApprove') is True
            and target.get('sourceSha256') == row.get('sourceSha256') and target.get('sourceUrl')
            and target.get('revisionSha256')
            and (decision := base['currentDecisions'].get(key, {})).get('action') == 'APPROVE'
            and decision.get('revisionSha256') == target.get('revisionSha256')}


# Guard marker 1046, owner 21.12: «Агент схвалює».
def eligible(report, target, field, base):
    proof = field['finalProof']
    if (not base or report.get('sourceCurrent') is not True or base.get('currentAuthority') is False
            or target.get('canApprove') is not True or field.get('finalEligible') is not True
            or report.get('projectId') != base.get('projectId') or field.get('value') != target.get('value')
            or not (report.get('proposalSourceBinding') == report.get('sourceBinding')
                    == proof.get('sourceBinding') == binding(base))):
        return False
    rid = target['rowId']
    rows = [row for row in base['rows'] if row['rowId'] == rid]
    choices = [choice for choice in report.get('proposal', {}).get('choices', ())
               if choice.get('rowId') == rid and choice.get('field') == 'Datasheets']
    if len(rows) != 1 or len(choices) != 1 or rows[0].get('identityStatus') != 'EXACT':
        return False
    row, choice = rows[0], choices[0]
    _, assets, approved, current = source_options(base, row)
    if not current or len(_page_urls(base, row)) != 1 or not any(base['reviewTargets'][k]['kind'] == 'IDENTITY'
                             and base['reviewTargets'][k]['value'] == row['partNumber'] for k in approved):
        return False
    pdfs = {key: asset for key, asset in assets.items()
            if base['reviewTargets'][key]['kind'] == 'ASSET' and asset.get('mimeType') == 'application/pdf'}
    if proof['method'] == 'FINAL_EMPTY':
        from product_mvp.operator.page_files import unexplained
        reason = choice.get('reason')
        return (not unexplained(base, rid, 'Datasheets') and choice.get('kind') == 'EMPTY' and field['value'] == '' and not pdfs
                and isinstance(reason, str) and bool(reason.strip())
                and proof.get('exception') == {'kind': 'CONDITIONAL_EMPTY', 'reason': reason})
    if proof['method'] != 'FINAL_MEDIA' or choice.get('kind') != 'MEDIA':
        return False
    refs, roles = choice.get('refs'), choice.get('roles')
    if (not isinstance(refs, list) or not refs or not all(isinstance(ref, str) and ref in pdfs for ref in refs)
            or len(set(refs)) != len(refs) or not isinstance(roles, list) or len(roles) != len(refs)
            or any(role not in ('SpecificationSheet', 'ManualsTutorials') for role in roles)):
        return False
    sources = [pdfs[ref] for ref in refs]
    if (len({asset['sha256'] for asset in sources}) != len(sources)
            or any(asset.get('validationStatus') != 'VALID' for asset in sources)):
        return False
    prep = choice.get('mediaPreparation')
    names = [asset['filename'] for asset in sources]
    if prep != proof.get('mediaPreparation'):
        return False
    if prep is not None:
        from product_mvp.fields.value_format import MEDIA_NAMES, MEDIA_NAMES_V2
        from product_mvp.operator.media_choices import VERSION
        output = prep.get('outputNames', ())
        inputs = prep.get('allSourceRefs')
        input_refs = prep.get('inputRefs')
        if (not isinstance(input_refs, list)
                or not all(isinstance(ref, str) and ref in pdfs for ref in input_refs)
                or inputs != list(dict.fromkeys(input_refs))
                or not set(refs) <= set(inputs)):
            return False
        sources = [pdfs[ref] for ref in inputs]
        involved = [pdfs[ref] for ref in input_refs]
        primary = [c for c in report['proposal']['choices'] if c.get('rowId') == rid
                   and c.get('field') == 'Image' and c.get('kind') == 'MEDIA' and len(c.get('refs', ())) == 1]
        if primary:
            if len(primary) != 1 or primary[0]['refs'][0] not in assets:
                return False
            involved.append(assets[primary[0]['refs'][0]])
        if (prep.get('version') != VERSION or prep.get('namingPolicyVersion') not in (MEDIA_NAMES_V2, MEDIA_NAMES)
                or prep.get('sourceBinding') != proof['sourceBinding']
                or prep.get('outputRefs') != refs or prep.get('outputRoles') != roles
                or prep.get('sourcesSha256') != digest(involved)
                or len(output) != len(refs) or any(
                    item.get('sourceRef') != ref or item.get('sha256') != asset['sha256']
                    or item.get('sourceFilename') != asset['filename'] or not item.get('basename')
                    for ref, asset, item in zip(refs, (pdfs[ref] for ref in refs), output))):
            return False
        names = [item['basename'] for item in output]
    if proof.get('sources') != sources:
        return False
    expected = {}
    for role, name in zip(roles, names):
        expected.setdefault(role, []).append(name)
    return len(set(names)) == len(names) and field['value'] == json.dumps(expected, ensure_ascii=False)


def require_attachments(root, base, target, proof):
    """Recheck the approved page, exact document URLs and archived PDF bytes."""
    from product_mvp.adapter_contract import AssetKind
    from product_mvp.collection.extraction_bridge import _extract_profile, _official
    from product_mvp.collection.html_extract import html_extract
    from product_mvp.evidence.media import asset_body
    from product_mvp.evidence.retained import resolve_retained_document

    row = next(row for row in base['rows'] if row['rowId'] == target['rowId'])
    domains = tuple(domain for tier in base['sourcePolicy']['tiers'] if tier['enabled'] and tier['tier'] == 'OFFICIAL'
                    for domain in tier['domains'])
    sources = [fact for fact in row['fields'] if fact.get('name') == 'Manuf Link'
               and fact.get('sourceSha256') == row.get('sourceSha256')
               and fact.get('sourceUrl') == fact.get('value') and fact.get('sourceUrl') in _page_urls(base, row)
               and _official(fact['sourceUrl'], domains)]
    if len(sources) != 1:
        raise ValueError('DATASHEETS_EXACT_PAGE_REQUIRED')
    page = resolve_retained_document(root, sources[0])
    if page.content_type.split(';', 1)[0].strip().lower() not in {'text/html', 'application/xhtml+xml'}:
        raise ValueError('DATASHEETS_EXACT_PAGE_REQUIRED')
    extracted = html_extract(page.body, {'sha256': page.sha256, 'sourceUrl': page.final_url},
                             'FINAL_DATASHEETS_REPLAY')
    result = _extract_profile(page, extracted, row['partNumber'], domains)
    if not result.identity or not result.identity.exact or result.reason.startswith('HOLD:'):
        raise ValueError('DATASHEETS_EXACT_PAGE_REQUIRED')
    links = {candidate.url for candidate in result.assets if candidate.kind is AssetKind.DOCUMENT
             and not str(candidate.review_reason or '').startswith('HOLD:')}
    for asset in proof['sources']:
        if asset['sourceUrl'] not in links:
            raise ValueError('DATASHEETS_EXACT_ATTACHMENT_REQUIRED')
        asset_body(root, {**asset, 'kind': 'pdf'})


def require_asset_applicability(root, base, target):
    """Reopen the exact bytes and require the SKU or the existing exact-page proof."""
    from product_mvp.adapter_contract import SourceDocument
    from product_mvp.evidence.archive import ArchiveIntegrityError
    from product_mvp.evidence.media import asset_body
    from product_mvp.evidence.pdf import find_part_number_in_pdf
    from product_mvp.fields.value_format import ExportBlocked

    rows = [row for row in base['rows'] if row['rowId'] == target['rowId']]
    if len(rows) != 1 or rows[0].get('identityStatus') != 'EXACT':
        raise ValueError('PDF approval requires the current exact row')
    row, = rows
    asset = target['value']
    body = asset_body(root, {**asset, 'kind': 'pdf'})
    url = asset['sourceUrl']
    document = SourceDocument(url, url, 200, asset['mimeType'], body, '', asset['sha256'], 'retained_pdf')
    if find_part_number_in_pdf(document, row['partNumber']).status == 'EXACT_TEXT_FOUND':
        return
    try:
        require_attachments(root, base, target, {'sources': [asset]})
    except (ArchiveIntegrityError, ExportBlocked, KeyError, OSError, TypeError, ValueError) as exc:
        raise ValueError('Exact Part # or current exact product page link required for PDF approval') from exc
