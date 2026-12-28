"""Read retained media for AL30's owner-authorized final review, without BASE approval."""
import json
from typing import NamedTuple
from urllib.parse import urljoin

from product_mvp.inputs.al30_scope import PROJECT, RUN, in_al30_scope, is_729_handoff
from product_mvp.operator.source_binding import binding, digest


KIND = 'AL30_RETAINED_MEDIA'
METHOD = 'FINAL_' + KIND
LETTER = '20261206-135851-17c430'
REASONS = {'Images': 'NO_QUALIFYING_RETAINED_GALLERY', 'Datasheets': 'NO_QUALIFYING_RETAINED_DOCUMENT'}
ROLES = ('SpecificationSheet', 'ManualsTutorials')
_VISUAL_PART_LABELS = {
    ('2003', 'ef7861dd81b44649eb422bdf0316d56768108b4d9e6d235e7688db0e0c0c9e21'):
        '2003 — Fluid Inventory Control System',
    ('DEF-1000', '3c0e679f71da8952483b25b30725218a3a78c121a994632967f1bfbb50431ce6'):
        'DEF-1000 — Economical DEF Pump',
}


class _DocumentLinkPin(NamedTuple):
    page_url: str
    page_sha256: str
    href: str
    pdf_sha256: str
    review_letter: str


_DOCUMENT_LINK_PINS = {
    ('runtime-row-41', 'TIM-2000-10'): _DocumentLinkPin(
        'https://www.americanlube.com/item/tim-2000-10/',
        'ae7b1af1cd628aa2321ee273da39723bb9062e3dbaa3efefd01a107f95cf0406',
        '/catalog/documents/TIM-2002,BigALECIVmanual.pdf',
        '620985a5ac832276ac68220665af118092fb5b50fff912efb0f3aacbefd9f538',
        '20261206-160543-7d0acf',
    ),
    ('runtime-row-48', 'DEF-49'): _DocumentLinkPin(
        'https://www.americanlube.com/item/def-49/',
        'e97acadf0c0b8f9700c362d16e8eebdba14bed4a67299d45784524d8768d4a42',
        '/catalog/documents/DEF-49.pdf',
        'faebdc2d7d504f8fd9507e60901427a3f99a8c4ccab1a1431c1355bf7c0d51eb',
        '20261206-173610-cc8f2e',
    ),
    ('runtime-row-60', 'TG-60'): _DocumentLinkPin(
        'https://www.americanlube.com/item/tg-60/',
        '92e067355ebd04f6fd32cfcf5fc414c1cc1434f214ee569ec9119606083fb910',
        '/catalog/documents/StringGaugeTieOffProcedure.pdf',
        '2b35043b9458f2110fd01ff5562ec1cbed5a65a189f2f8106041b539afbbd1c2',
        '20261206-173610-cc8f2e',
    ),
}


def _reviewed_document_link(row, asset, root, pin):
    """Replay the reviewed Documents link from the exact retained item page."""
    if (pin is None or row.get('sourceSha256') != pin.page_sha256
            or asset.get('sha256') != pin.pdf_sha256
            or asset.get('sourceUrl') != urljoin(pin.page_url, pin.href)):
        return None
    sources = [fact for fact in row.get('fields', ()) if fact.get('name') == 'Manuf Link'
               and fact.get('value') == pin.page_url
               and fact.get('sourceUrl') == pin.page_url and fact.get('sourceSha256') == pin.page_sha256]
    if len(sources) != 1:
        return None
    from product_mvp.evidence.archive import ArchiveIntegrityError
    from product_mvp.evidence.retained import resolve_retained_document

    try:
        page = resolve_retained_document(root, sources[0])
    except ArchiveIntegrityError:
        return None
    anchor = f'<a href="{pin.href}"'.encode()
    if (page.sha256 != pin.page_sha256 or page.final_url != pin.page_url
            or page.body.count(anchor) != 1):
        return None
    return {'kind': 'REVIEWED_MANUFACTURER_DOCUMENT_LINK', 'partNumber': row['partNumber'],
            'pageSha256': page.sha256, 'pageUrl': page.final_url, 'href': pin.href,
            'documentRole': 'ManualsTutorials', 'reviewLetter': pin.review_letter}


def _candidate_assets(base, row, field, root, siblings):
    from product_mvp.adapter_contract import SourceDocument
    from product_mvp.evidence.media import asset_body
    from product_mvp.evidence.pdf import find_part_number_in_pdf
    from product_mvp.fields.value_format import ExportBlocked
    from product_mvp.operator.photo_selection import excluded

    primary = {ref for choice in siblings if choice.get('rowId') == row['rowId']
               and choice.get('field') == 'Image' and choice.get('kind') == 'MEDIA'
               for ref in choice.get('refs', ())}
    primary_shas = {target.get('value', {}).get('sha256') for ref, target in base.get('reviewTargets', {}).items()
                    if ref in primary and target.get('rowId') == row['rowId'] and target.get('kind') == 'ASSET'}
    candidates = {}
    seen_shas = set()
    for index, asset in enumerate(row.get('assets', ())):
        ref = digest([row['rowId'], 'ASSET', index])
        if (excluded(base, ref) or asset.get('validationStatus') != 'VALID'
                or base.get('currentDecisions', {}).get(ref, {}).get('action') in {'REJECT', 'STOP', 'CORRECT', 'FAMILY_ONLY'}
                or asset.get('sha256') in seen_shas):
            continue
        url = asset.get('sourceUrl')
        if not isinstance(url, str) or not url.startswith('https://'):
            continue
        if field == 'Images':
            if (asset.get('role') != 'GALLERY_IMAGE' or asset.get('claimScope') != 'EXACT_VARIANT'
                    or asset.get('partNumber') != row['partNumber'] or asset.get('sha256') in primary_shas
                    or not str(asset.get('mimeType')).startswith('image/')):
                continue
            asset_body(root, {**asset, 'kind': 'image'})
            evidence = {'kind': 'EXACT_VARIANT_IMAGE', 'partNumber': row['partNumber']}
        else:
            if asset.get('mimeType') != 'application/pdf':
                continue
            pin = _DOCUMENT_LINK_PINS.get((row['rowId'], row['partNumber']))
            try:
                body = asset_body(root, {**asset, 'kind': 'pdf'})
            except (ExportBlocked, OSError) as error:
                if pin is not None and asset.get('sha256') == pin.pdf_sha256:
                    raise ValueError('AL30_RETAINED_MEDIA_EVIDENCE_REQUIRED') from error
                raise
            source = SourceDocument(url, url, 200, 'application/pdf', body, '', asset['sha256'], 'retained')
            match = find_part_number_in_pdf(source, row['partNumber'])
            if match.status == 'INVALID_PDF':
                raise ValueError('AL30_RETAINED_DOCUMENT_UNREADABLE')
            visual_label = _VISUAL_PART_LABELS.get((row['partNumber'], asset['sha256']))
            if match.status == 'EXACT_TEXT_FOUND':
                evidence = {'kind': 'EXACT_PART_TEXT_IN_PDF', 'partNumber': row['partNumber'],
                            'pages': list(match.pages), 'excerpts': list(match.excerpts)}
            elif visual_label:
                evidence = {'kind': 'REVIEWED_PART_LABEL_IN_PDF', 'partNumber': row['partNumber'],
                            'pages': [1], 'excerpts': [visual_label]}
            else:
                evidence = _reviewed_document_link(row, asset, root, pin)
                if evidence is None:
                    continue
        candidates[ref] = (asset, evidence)
        seen_shas.add(asset['sha256'])
    return candidates


def resolve_choice(base, row, choice, root, siblings, *, allocated=None, input_cells=None, naming='media-output-name.v2'):
    """Rebuild one choice from current captured bytes or prove the frozen blank."""
    field = choice.get('field')
    if (not in_al30_scope(base, row) or field not in REASONS
            or choice.get('kind') != KIND or choice.get('rowId') != row.get('rowId')
            or row.get('rowRunStatus') != 'SUCCEEDED' or row.get('identityStatus') != 'EXACT'
            or row.get('status') in {'HOLD', 'STOPPED', 'REJECTED'}):
        raise ValueError('AL30_RETAINED_MEDIA_OUTSIDE_SCOPE')
    allowed = {'kind','rowId','field','refs'} | ({'roles'} if field == 'Datasheets' else set())
    refs, roles = choice.get('refs'), choice.get('roles', [])
    if (set(choice) - allowed or not isinstance(refs, list) or any(not isinstance(r, str) for r in refs)
            or len(set(refs)) != len(refs) or not isinstance(roles, list) or any(role not in ROLES for role in roles)
            or field == 'Datasheets' and len(roles) != len(refs)):
        raise ValueError('AL30_RETAINED_MEDIA_CHOICE_INVALID')
    columns = [col for col in base.get('inputColumns', ()) if col.get('fieldName') == field]
    if len(columns) != 1 or columns[0].get('selection') != 'yes' or columns[0].get('immutable'):
        raise ValueError('AL30_RETAINED_MEDIA_COLUMN_CHANGED')
    column = columns[0]
    cells = row.get('inputVariantCells', ()) if input_cells is None else input_cells
    actual = [cell for cell in cells if cell.get('columnIndex') == column['columnIndex']]
    if (len(actual) != 1 or actual[0].get('rawHeader') != column['rawHeader']
            or actual[0].get('valueType') != 'blank' or actual[0].get('value') not in (None, '')
            or actual[0].get('formula') is not None):
        raise ValueError('AL30_RETAINED_MEDIA_INPUT_NOT_BLANK')
    if field == 'Datasheets' and is_729_handoff(base) and any(
            base.get('currentDecisions', {}).get(ref, {}).get('action') != 'APPROVE' for ref in refs):
        raise ValueError('AL30_RETAINED_MEDIA_EVIDENCE_REQUIRED')
    candidates = _candidate_assets(base, row, field, root, siblings)
    proof = {'sourceBinding': binding(base), 'ownerAuthorization': LETTER, 'retainedMediaChoice': choice,
             'inputCellSha256': digest(actual[0])}
    if not refs:
        if candidates:
            raise ValueError('AL30_RETAINED_MEDIA_AVAILABLE')
        return '', {**proof, 'method': 'OPTIONAL_NO_DATA', 'reasonCode': REASONS[field], 'sourceVerified': False}
    if not set(refs) <= candidates.keys():
        raise ValueError('AL30_RETAINED_MEDIA_EVIDENCE_REQUIRED')
    selected = [candidates[ref] for ref in refs]
    if field == 'Datasheets' and any(
            evidence.get('documentRole', role) != role
            for (_, evidence), role in zip(selected, roles, strict=True)):
        raise ValueError('AL30_RETAINED_MEDIA_EVIDENCE_REQUIRED')
    if len({asset['sha256'] for asset, _ in selected}) != len(refs):
        raise ValueError('AL30_RETAINED_MEDIA_DUPLICATE')
    from product_mvp.fields.value_format import media_output_name, media_references

    names = []
    allocation = {} if allocated is None else allocated
    for index, (ref, (asset, _)) in enumerate(zip(refs, selected, strict=True), 1):
        name = media_output_name(row['partNumber'],asset['filename'],field,asset['sha256'],allocation,
                                 index=index if field == 'Images' else 1,mime_type=asset['mimeType'],policy=naming)
        names.append({'basename': name, 'sourceFilename': asset['filename'], 'sourceRef': ref, 'sha256': asset['sha256']})
    basenames = [entry['basename'] for entry in names]
    if field == 'Images':
        value = ','.join(basenames)
    else:
        grouped = {}
        for name, role in zip(basenames, roles, strict=True):
            grouped.setdefault(role, []).append(name)
        value = json.dumps(grouped, ensure_ascii=False)
    media_references({field: value})
    return value, {**proof, 'method': METHOD, 'sources': [asset for asset, _ in selected],
                   'applicability': [evidence for _, evidence in selected],
                   'mediaPreparation': {'namingPolicyVersion': naming, 'outputNames': names}}
