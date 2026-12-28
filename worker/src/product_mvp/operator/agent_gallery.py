"""Read-only gallery selectors shared by the offline tool, import and replay."""
from product_mvp.operator.photo_selection import alias_identity, restored_for_manual_selection
from product_mvp.operator.source_review import binding, digest, source_options


def _unique_image(base, row, asset):
    assets = row['assets']
    if (not alias_identity(asset) or not asset.get('sourceUrl') or not asset.get('filename')
            or asset['filename'].strip().casefold() == 'photo_coming_soon.png'
            or sum(a.get('sha256') == asset['sha256'] for a in assets) != 1):
        return None
    matches = [k for k, t in base['reviewTargets'].items()
               if t['kind'] == 'ASSET' and t.get('rowId') == row['rowId']
               and t.get('position') == assets.index(asset) and t.get('value') == asset]
    if len(matches) != 1:
        return None
    key = matches[0]
    if (base['reviewTargets'][key].get('canApprove') is not True
            or key in base.get('photoSelection', {}).get('excludedTargetKeys', ())
            or restored_for_manual_selection(base, key)
            or base['currentDecisions'].get(key, {}).get('action') not in (None, 'APPROVE')):
        return None
    return key


def gallery_parent(base, row_id):
    """Require the current exact identity and its approved page, never a PDF fallback."""
    rows = [r for r in base.get('rows', ()) if r.get('rowId') == row_id]
    if len(rows) != 1:
        return None
    row = rows[0]
    bridge = row.get('bridge') or {}
    if (row.get('identityStatus') != 'EXACT' or not row.get('sourceSha256')
            or bridge.get('format') != 'M02_BRIDGE_ROW_RESULT_V1' or bridge.get('outcome') != 'FOUND'
            or bridge.get('identityStatus') != 'EXACT' or not bridge.get('rowId')
            or bridge.get('preparedTaskRef', {}).get('projectId') != base.get('projectId')):
        return None
    targets = base['reviewTargets']
    _, assets, approved, eligible = source_options(base, row)
    if not eligible or not any(targets[k]['kind'] == 'IDENTITY'
                               and targets[k]['value'] == row['partNumber'] for k in approved):
        return None
    sources = [t for k, t in targets.items() if t['kind'] == 'SOURCE_APPLICABILITY'
               and t.get('rowId') == row_id and t.get('partNumber') == row['partNumber']
               and t.get('sourceSha256') == row['sourceSha256'] and t.get('sourceUrl')
               and t.get('canApprove') is True and t.get('revisionSha256')
               and (event := base['currentDecisions'].get(k, {})).get('action') == 'APPROVE'
               and event.get('revisionSha256') == t['revisionSha256']]
    primary = [a for a in row.get('assets', ()) if a.get('role') == 'PRIMARY_IMAGE']
    if len(sources) != 1 or len(primary) != 1:
        return None
    key = _unique_image(base, row, primary[0])
    if key:
        return row, sources[0], key, assets


def gallery_sha(base, target):
    asset = target.get('value')
    if not isinstance(asset, dict) or asset.get('role') != 'GALLERY_IMAGE':
        return None
    parent = gallery_parent(base, target['rowId'])
    if parent and asset in parent[0]['assets']:
        key = _unique_image(base, parent[0], asset)
        if key and base['reviewTargets'][key] == target:
            return asset['sha256']


def final_gallery_refs(report, target, field, base):
    """Resolve only the explicit ordered MEDIA choice against current BASE decisions."""
    proof = field['finalProof']
    rid = target['rowId']
    if (not base or report.get('sourceCurrent') is not True or field.get('finalEligible') is not True
            or report.get('projectId') != base.get('projectId') or not field.get('value')
            or not (report.get('proposalSourceBinding') == report.get('sourceBinding')
                    == proof.get('sourceBinding') == binding(base))):
        return ()
    parent = gallery_parent(base, rid)
    if not parent:
        return ()
    row, _, primary, approved = parent
    choices = [c for c in report.get('proposal', {}).get('choices', ()) if c.get('rowId') == rid]
    gallery = [c for c in choices if c.get('field') == 'Images']
    if len(gallery) != 1 or gallery[0].get('kind') != 'MEDIA':
        return ()
    refs = gallery[0].get('refs')
    if (not isinstance(refs, list) or not refs or not all(isinstance(r, str) for r in refs)
            or len(set(refs)) != len(refs)):
        return ()
    for ref in refs:
        asset = base['reviewTargets'].get(ref, {}).get('value')
        if (ref not in approved or asset.get('role') != 'GALLERY_IMAGE'
                or asset not in row['assets'] or _unique_image(base, row, asset) != ref):
            return ()
    names = [approved[r]['filename'] for r in refs]
    inputs = refs
    prep = gallery[0].get('mediaPreparation')
    if prep != proof.get('mediaPreparation'):
        return ()
    linked = [c for c in choices if c.get('field') == 'Image']
    if linked and (len(linked) != 1 or linked[0].get('kind') != 'MEDIA'
                   or linked[0].get('refs') != [primary] or primary not in approved):
        return ()
    if prep:
        from product_mvp.fields.value_format import MEDIA_NAMES, MEDIA_NAMES_V2
        from product_mvp.operator.media_choices import VERSION
        inputs = refs + ([primary] if linked else [])
        if (prep.get('version') != VERSION or prep.get('namingPolicyVersion') not in (MEDIA_NAMES_V2, MEDIA_NAMES)
                or prep.get('sourceBinding') != proof['sourceBinding'] or prep.get('inputRefs') != refs
                or prep.get('outputRefs') != refs or prep.get('allSourceRefs') != inputs
                or prep.get('sourcesSha256') != digest([approved[r] for r in inputs])):
            return ()
        outputs = prep.get('outputNames', ())
        if len(outputs) != len(refs) or any(
                item.get('sourceRef') != ref or item.get('sha256') != approved[ref]['sha256']
                or item.get('sourceFilename') != approved[ref]['filename'] or not item.get('basename')
                for ref, item in zip(refs, outputs)):
            return ()
        names = [item['basename'] for item in outputs]
    if (proof.get('sources') != [approved[r] for r in inputs]
            or len(set(names)) != len(names) or field['value'] != ','.join(names)):
        return ()
    return tuple(refs)
