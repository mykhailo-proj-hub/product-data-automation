"""Revision-bound photo selection, independent of approval and queue deferral."""
import re
from copy import deepcopy

from product_mvp.operator.source_review import digest

VERSION = 'PHOTO_SELECTION_V1'
OMISSION_METHOD = 'OPTIONAL_IMAGES_NO_SELECTION_V1'
PHOTO_ACTIONS = {'EXCLUDE', 'RESTORE'}
SHA = re.compile(r'^[0-9a-f]{64}$')


def image_target(report, target):
    return (report.get('reportKind') != 'FINAL_REVIEW' and target.get('kind') == 'ASSET'
            and isinstance(target.get('value'), dict)
            and isinstance(target['value'].get('mimeType'), str)
            and target['value']['mimeType'].startswith('image/'))


def alias_identity(asset):
    # Corrupt/unknown captures never establish byte equality.
    if (asset.get('validationStatus') == 'VALID' and SHA.fullmatch(str(asset.get('sha256', '')))
            and isinstance(asset.get('mimeType'), str) and asset['mimeType'].startswith('image/')):
        return (asset['sha256'], asset['mimeType'])
    return None


def project(report, events):
    """Rebuild trusted read state from ledger events without editing raw assets."""
    targets = report.get('reviewTargets', {})
    history = [deepcopy(e) for e in events if e.get('action') in PHOTO_ACTIONS]
    latest = {e['targetKey']: e for e in history}
    current = {k: e for k, e in latest.items() if k in targets
               and image_target(report, targets[k])
               and e['revisionSha256'] == targets[k].get('revisionSha256', report['reviewRevision'])}
    explicit = {k: e for k, e in current.items() if e['action'] == 'EXCLUDE'}
    queue_latest = {e['targetKey']: e for e in events}
    excluded = set()
    for key, target in targets.items():
        target.pop('photoSelection', None)
        target.pop('canExcludePhoto', None)
        if not image_target(report, target):
            continue
        identity = alias_identity(target['value'])
        parents = [k for k in explicit if k == key or identity is not None
                   and targets[k].get('rowId') == target.get('rowId')
                   and alias_identity(targets[k]['value']) == identity]
        if parents:
            excluded.add(key)
        event = queue_latest.get(key)
        target['canExcludePhoto'] = True
        target['photoSelection'] = {'state': 'EXCLUDED' if parents else 'INCLUDED',
            'expectedRevision': target.get('revisionSha256', report['reviewRevision']),
            'queueEventId': event['queueEventId'] if event else None,
            'canRestore': key in explicit, 'explicitlyExcluded': key in explicit,
            'action': current.get(key, {}).get('action'),
            'excludedByTargetKeys': sorted(parents),
            'reason': explicit[parents[0]].get('reason') if parents else None}
    state = {'version': VERSION, 'history': history, 'currentActions': [current[k] for k in sorted(current)],
             'explicitExcludedTargetKeys': sorted(explicit), 'excludedTargetKeys': sorted(excluded)}
    if history:
        state['sha256'] = digest({'version': VERSION, 'actions': state['currentActions']})
    report['photoSelection'] = state
    return state


def excluded(report, target_key):
    return target_key in report.get('photoSelection', {}).get('excludedTargetKeys', [])



def restored_for_manual_selection(report, target_key):
    """Restoration makes all aliases available without automatically selecting bytes."""
    targets = report.get('reviewTargets', {})
    target = targets.get(target_key, {})
    identity = alias_identity(target.get('value', {}))
    return any(event.get('action') == 'RESTORE' and (event['targetKey'] == target_key
               or identity is not None and targets.get(event['targetKey'], {}).get('rowId') == target.get('rowId')
               and alias_identity(targets.get(event['targetKey'], {}).get('value', {})) == identity)
               for event in report.get('photoSelection', {}).get('currentActions', []))


def reject_excluded_choices(report, choices):
    from product_mvp.operator.store import OperatorStoreError
    for choice in choices:
        if choice.get('kind') != 'MEDIA' or choice.get('field') not in {'Image', 'Images'}:
            continue
        prep = choice.get('mediaPreparation') or {}
        refs = [*choice.get('refs', []), *prep.get('inputRefs', []), *prep.get('allSourceRefs', [])]
        if any(excluded(report, ref) for ref in refs):
            raise OperatorStoreError('Excluded photo cannot be selected for the final version')



def collection_completeness(rows, jobs, *, media_authority=None):
    """Reconcile the complete extraction inventory against the bounded capture job."""
    result = {'version': 'MEDIA_COLLECTION_COMPLETENESS_V1', 'rows': {}}
    for row in rows:
        records = [j for j in jobs if j.get('rowId') == row['rowId']]
        extraction = [j for j in records if j.get('stage') == 'EXTRACTION']
        capture = [j for j in records if j.get('stage') == 'SOURCE_CAPTURE']
        verified = False
        if len(extraction) == len(capture) == 1:
            ex, cap = extraction[0], capture[0]
            a, b = ex.get('output'), cap.get('output')
            if isinstance(a, dict) and isinstance(b, dict):
                counts = [a.get('assetCandidateCount'), b.get('candidateCount'), b.get('capturedCount'),
                          b.get('invalidCount'), b.get('skippedCount')]
                verified = (ex.get('status') == cap.get('status') == 'SUCCEEDED'
                    and all(type(n) is int and n >= 0 for n in counts)
                    and counts[0] == counts[1] == counts[2] == len(row.get('assets', []))
                    and counts[3] == counts[4] == 0)
        aliases, inventory = [], []
        if len(extraction)==len(capture)==1 and isinstance(capture[0].get('output'),dict) and 'mediaAliasPolicyVersion' in capture[0]['output']:
            from product_mvp.collection.media_alias import VERSION as MEDIA_VERSION
            proof = (media_authority or {}).get(row['rowId']) or {}
            counts = proof.get('counts',{})
            verified = (proof.get('verified') is True and capture[0]['output']['mediaAliasPolicyVersion']==MEDIA_VERSION
                and extraction[0]['status']==capture[0]['status']=='SUCCEEDED'
                and extraction[0].get('output',{}).get('assetCandidateCount')==counts.get('candidateCount')
                and counts.get('capturedCount')==len(row.get('assets',[]))
                and counts.get('invalidCount')==counts.get('skippedCount')==0
                and all(capture[0]['output'].get(k)==v for k,v in counts.items()))
            if proof.get('inventoryVerified') is True:
                aliases=proof.get('aliases',[])
                inventory=proof.get('inventory',[])
        # Files left on another site: the list is not complete, so nothing may conclude there are none.
        off_host = [m for c in capture for m in ((c.get('output') or {}).get('offHostMedia') or [])]
        # ADR 0069: photos the page shows and the item did not get. An old run has no such report, its record stays the same.
        page_files = next((c['output']['pageFiles'] for c in capture if (c.get('output') or {}).get('pageFiles')), None)
        unexplained = page_files is not None and bool({'Image', 'Images'} & set(page_files['unexplained']))
        result['rows'][row['rowId']] = {'verified': bool(verified and not unexplained and not any(m['kind'] == 'IMAGE' for m in off_host)),
            **({'pageFiles': deepcopy(page_files)} if page_files else {}), **({'offHostMedia': deepcopy(off_host)} if off_host else {}), **({'aliases':deepcopy(aliases)} if aliases else {}), **({'inventory':deepcopy(inventory)} if inventory else {}), 'jobs': deepcopy(records),
            'assetsSha256': digest(row.get('assets'))}
    result['sha256'] = digest(result)
    return result


def images_omission(report, row, policies, *, choices=(), root=None, input_cells=None, input_columns=None):
    """Safe blank gallery proof; no source/final approval is granted."""
    try:
        return _images_omission(report, row, policies, choices, root, input_cells, input_columns)
    except (TypeError, ValueError, KeyError, AttributeError, OSError):
        return None


def _images_omission(report, row, policies, choices, root, input_cells, input_columns):
    from product_mvp.fields.automatic import effective_fields
    from product_mvp.operator.source_review import source_options
    from product_mvp.evidence.media import asset_body
    from product_mvp.fields.value_format import ExportBlocked
    policy = effective_fields(policies).get('Images', {})
    completeness = report.get('mediaCollectionCompleteness', {}).get('rows', {}).get(row['rowId'], {})
    if (completeness.get('verified') is not True
            or completeness.get('assetsSha256') != digest(row.get('assets'))):
        return None
    if (policy.get('requirement') != 'CONDITIONAL' or policy.get('automation') not in {'A', 'S'}
            or policy.get('immutableInput') or report.get('automaticContextCurrent') is not True
            or row.get('rowRunStatus') != 'SUCCEEDED' or row.get('status') == 'HOLD'
            or row.get('identityStatus') != 'EXACT' or not SHA.fullmatch(str(row.get('sourceSha256', '')))
            or row.get('errorCode') or row.get('assetIssues', []) != []
            or any(f.get('claimStatus') == 'CONFLICT' for f in row.get('fields', []))):
        return None
    for key, target in report.get('reviewTargets', {}).items():
        action = report.get('currentDecisions', {}).get(key, {}).get('action')
        if (target.get('rowId') in (None, row['rowId']) and action in {'STOP', 'REJECT', 'CORRECT', 'FAMILY_ONLY'}
                and (target.get('kind') in {'RUN', 'ROW', 'IDENTITY', 'PDF_SOURCE'} or target.get('label') == 'Images')):
            return None
    # Unknown candidate/discovery payloads and unresolved acquisition are observations,
    # never evidence that a successful row happened to have no gallery.
    def unresolved_channels(value, path=()):
        if isinstance(value, dict):
            for key, item in value.items():
                # IDENTITY output describes the product candidate, not media.
                if (path == ('officialDiscovery',) and key == 'candidateId'
                        and value.get('identityStatus') == 'EXACT' and type(item) is int and item > 0):
                    continue
                if key.casefold() in {'images', 'photos', 'media'} and item != []:
                    return True
                if any(token in key.casefold() for token in ('candidate', 'download', 'mediaissue', 'photoissue', 'imageissue')):
                    if item != []:
                        return True
                if isinstance(item, (dict, list)) and unresolved_channels(item, (*path, key)):
                    return True
        elif isinstance(value, list):
            return any(unresolved_channels(item, path) for item in value)
        return False
    if unresolved_channels({k: v for k, v in row.items() if k not in {'assets', 'fields', 'fallback', 'fallbackResolution', 'optionalOmissions'}}):
        return None
    columns = report.get('inputColumns') if input_columns is None else input_columns
    cells = row.get('inputVariantCells') if input_cells is None else input_cells
    if not isinstance(columns, list) or not isinstance(cells, list):
        return None
    selected = [{k: c.get(k, False if k == 'immutable' else None)
                 for k in ('fieldName', 'columnIndex', 'rawHeader', 'selection', 'immutable')}
                for c in columns if c.get('fieldName') == 'Images']
    if not selected or any(c.get('selection') != 'yes' or c.get('immutable')
            or type(c.get('columnIndex')) is not int or c['columnIndex'] < 1
            or not isinstance(c.get('rawHeader'), str) for c in selected):
        return None
    if len({c['columnIndex'] for c in selected}) != len(selected):
        return None
    inputs = []
    for col in selected:
        matching = [c for c in cells if c.get('columnIndex') == col['columnIndex']]
        if (len(matching) != 1 or matching[0].get('rawHeader') != col['rawHeader']
                or matching[0].get('value') != '' or matching[0].get('valueType') not in (None, 'blank')
                or matching[0].get('formula') is not None):
            return None
        inputs += matching
    for field in row.get('fields', []):
        if field.get('name') == 'Images' and field.get('value') not in (None, ''):
            return None
    for target in report.get('reviewTargets', {}).values():
        if (target.get('rowId') == row['rowId'] and target.get('label') == 'Images'
                and target.get('kind') in {'CORRECTION', 'SOURCE_FACT', 'PDF_CELL'}
                and target.get('value') not in (None, '')):
            return None
    for field in row.get('fallbackResolution', {}).get('approvedClaims', []):
        if field.get('name') == 'Images' and field.get('value') not in (None, ''):
            return None
    for cell in row.get('fallback', {}).get('scopedTableRow', {}).get('candidateCells', []):
        if (cell.get('fieldName') == 'Images' or cell.get('header') in {'Images', *[c['rawHeader'] for c in selected]}) and cell.get('value') not in (None, ''):
            return None
    row_choices = [c for c in choices if c.get('rowId') == row['rowId']]
    primary = [c for c in row_choices if c.get('field') == 'Image']
    primary_ref, primary_asset = None, None
    if primary:
        if len(primary) != 1 or primary[0].get('kind') != 'MEDIA' or len(primary[0].get('refs', [])) != 1 or root is None:
            return None
        _, approved, _, eligible = source_options(report, row)
        primary_ref = primary[0]['refs'][0]
        primary_asset = approved.get(primary_ref)
        if not eligible or not primary_asset or not alias_identity(primary_asset):
            return None
        try:
            asset_body(root, {**primary_asset, 'kind': 'image'})
        except (ExportBlocked, ValueError, OSError, KeyError):
            return None
    assets = row.get('assets')
    if not isinstance(assets, list):
        return None
    inventory = []
    for index, asset in enumerate(assets):
        if not isinstance(asset, dict) or not isinstance(asset.get('mimeType'), str):
            return None
        if asset['mimeType'] == 'application/pdf':
            continue
        if not asset['mimeType'].startswith('image/') or not SHA.fullmatch(str(asset.get('sha256', ''))):
            return None
        refs = [k for k, t in report.get('reviewTargets', {}).items() if t.get('kind') == 'ASSET'
                and t.get('rowId') == row['rowId'] and t.get('position') == index]
        if len(refs) != 1:
            return None
        ref = refs[0]
        if excluded(report, ref):
            accounted = 'EXPLICIT_EXCLUSION'
        elif primary_asset and alias_identity(asset) == alias_identity(primary_asset):
            try:
                asset_body(root, {**asset, 'kind': 'image'})
            except (ExportBlocked, ValueError, OSError, KeyError):
                return None
            accounted = 'SELECTED_PRIMARY' if ref == primary_ref else 'VERIFIED_PRIMARY_ALIAS'
        else:
            return None
        inventory.append({'targetKey': ref, 'assetSha256': digest(asset), 'accountedBy': accounted})
    proof = {'method': OMISSION_METHOD, 'policyVersion': VERSION,
             'inputCellHashes': [digest(c) for c in inputs],
             'columnsSha256': digest(selected), 'inventory': inventory,
             'selectionSha256': report.get('photoSelection', {}).get('sha256'),
             'collectionCompletenessSha256': digest(completeness),
             'primaryChoice': deepcopy(primary[0]) if primary else None,
             'reason': 'NO_PHOTO_CANDIDATES' if not inventory else 'PRIMARY_WITHOUT_GALLERY' if primary else 'ALL_PHOTOS_EXCLUDED',
             'evidenceContextSha256': digest({'sourceSha256': row['sourceSha256'], 'context': report.get('context'),
                  'policy': {k: policy.get(k, False if k == 'immutableInput' else None)
                             for k in ('requirement', 'automation', 'immutableInput')},
                  'sourcePolicy': report.get('sourcePolicy'), 'assetIssues': row.get('assetIssues', [])})}
    return {'status': 'OMITTED', 'value': '', 'reason': proof['reason'],
            'requiresOperatorApproval': False, 'proof': proof, 'proofSha256': digest(proof)}
