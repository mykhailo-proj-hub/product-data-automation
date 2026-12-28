"""No positive assertion about the source. These FINAL cells are read-only."""
import re

from product_mvp.fields.automatic import conflict_fields, vetoes
from product_mvp.inputs.cell_scope import row_scope
from product_mvp.operator import empty_source
from product_mvp.operator.source_binding import digest

METHOD = 'VALUE_NOT_CONFIRMED'
VERSION = 'VALUE_NOT_CONFIRMED_V1'
MEDIA = {'Images', 'Datasheets'}
AXES = empty_source.DIMENSIONS
FIELDS = AXES | MEDIA | {'Unit of Measure'}


def verified_job(authority, row):
    """Match the private job to its public projection and independent inventory."""
    from product_mvp.collection.media_alias import CORRESPONDENCE, VERSION as ALIAS_VERSION, inventory_summary
    from product_mvp.operator.unconfirmed_inventory import incomplete_fields
    try:
        route = row['emptySourceRoute']
        jobs = route['jobs']
        capture, = [j for j in jobs if j['stage'] == 'SOURCE_CAPTURE']
        extraction, = [j for j in jobs if j['stage'] == 'EXTRACTION']
        job = authority['sourceCaptureJob']
        output = job['output']
        data = output['candidateCorrespondence']
        if (job['status'] != 'SUCCEEDED' or job['rowId'] != row['rowId']
                or {**job, 'output': {k:v for k,v in output.items() if k != 'candidateCorrespondence'}} != capture
                or output['capturedCount'] != len(row['assets'])
                or output['candidateCount'] != extraction['output']['assetCandidateCount']
                or not output['bridgeMediaBindingSha256']
                or output['bridgeMediaBindingSha256'] != data['bridgeMediaBindingSha256']
                or digest({k:v for k,v in data.items() if k != 'sha256'}) != data['sha256']):
            return None
        pins = {field: data['sha256'] for field in incomplete_fields(output, row)}
        if not pins:
            return None
        denied = 'SOURCE_ACCESS_DENIED' in output['reasonCodes']
        if data['format'] == 'BRIDGE_MEDIA_CANDIDATES_V1' and not denied:
            checked = empty_source._media_accounting(row, authority, jobs)
            return pins if checked and checked['sha256'] == data['sha256'] else None
        if (data['format'] != CORRESPONDENCE or data['rowId'] != authority['m01RowId']
                or data['mediaAliasPolicyVersion'] != ALIAS_VERSION or output['mediaAliasPolicyVersion'] != ALIAS_VERSION
                or data['counts'] != inventory_summary(data['entries'])
                or any(type(v) is not int or output.get(k) != v for k, v in data['counts'].items())):
            return None
        checked = authority.get('mediaAliasAuthority') or {}
        if checked.get('inventoryVerified') is True and not denied:
            if (checked['payloadSha256'] == digest(data) and checked['counts'] == data['counts']
                    and checked['sourceRefSha256'] == digest(data['sourceRef'])
                    and authority['mediaBindingSha256'] == data['bridgeMediaBindingSha256']):
                return pins
        elif authority.get('partialInventorySha256') == digest(data):
            return pins
    except (KeyError, IndexError, AttributeError, TypeError, ValueError):
        return None


def reason_text(name):
    return {'Unit of Measure': 'Одиницю продажу не підтверджено.',
            'Images': 'Перелік додаткових фото неповний.',
            'Specification': 'Вагу винесено окремо. Оцінку габаритів у специфікацію не додаємо.',
            'Datasheets': 'Перелік документів неповний.'}.get(name, 'Не підтверджено всі три габарити виробу.')


def _blank(report, row, field):
    columns = [c for c in report.get('inputColumns', []) if c.get('fieldName') == field]
    if len(columns) != 1:
        return None
    column = columns[0]
    index = column.get('columnIndex')
    cells = row.get('inputVariantCells', [])
    if (column.get('selection') != 'yes' or column.get('canPropose') is not True or column.get('immutable')
            or type(index) is not int or not 1 <= index <= len(cells)):
        return None
    cell = cells[index - 1]
    if cell != {'columnIndex': index, 'rawHeader': column.get('rawHeader', field),
                'valueType': 'blank', 'value': None}:
        return None
    scope = row_scope(row)
    if scope is not None:
        goals = [g for g in scope['goals'] if g['field'] == field]
        if (len(goals) != 1 or goals[0]['columnIndex'] != index or goals[0]['operation'] != 'FILL_EMPTY'
                or scope['sourceRow'] != row['sourceRow'] or scope['partText'] != row['partNumber']):
            return None
    return cell


def _reason(report, row, field, route):
    if field not in MEDIA:
        # Reuse the sale-form and physical resolvers and their vetoes, not the
        # V3 conclusion that the inventory has been exhausted.
        return empty_source._field_reason(report, row, field)
    from product_mvp.operator.page_files import unexplained
    if unexplained(report, row['rowId'], field):
        return None  # The page shows such files and the item got none: a person answers (ADR 0069).
    inventory = route.get('mediaInventory') or {}
    if (inventory.get(field) is not False or row.get('fallback')
            or not re.fullmatch('[0-9a-f]{64}', str(row.get('unconfirmedInventoryPins', {}).get(field) or ''))):
        return None
    for asset in row.get('assets', []):
        mime = asset.get('mimeType') or ''
        if field == 'Datasheets' and not mime.startswith('image/'):
            return None
        if field == 'Images' and mime != 'application/pdf' and (
                not mime.startswith('image/') or asset.get('role') != 'PRIMARY_IMAGE'):
            return None
    return 'INCOMPLETE_MEDIA_INVENTORY'


def records(report, row, policies, choices):
    """Only a complete, verified product-page route can carry incomplete material."""
    rid = row['rowId']
    route = row.get('emptySourceRoute')
    bridge = row.get('bridge') or {}
    if (not route or not report.get('inputSnapshotId') or report.get('automaticContextCurrent') is not True
            or report.get('currentAuthority') is False or report.get('currentActionsAvailable') is False
            or report.get('integrityReason') or row.get('integrityReason') or row.get('errorCode')
            or row.get('status') == 'HOLD' or row.get('rowRunStatus') != 'SUCCEEDED'
            or row.get('identityStatus') != 'EXACT' or bridge.get('identityStatus') != 'EXACT'
            or bridge.get('outcome') != 'FOUND' or bridge.get('status') != 'REVIEW'
            or row.get('rowNotFound', {}).get('valid') or row.get('rowLeaveEmpty', {}).get('valid')
            or route.get('policyVersion') != empty_source.VERSION or route.get('bridgeSha256') != digest(bridge)
            or route.get('sourceSha256') != row.get('sourceSha256')
            or not all(re.fullmatch('[0-9a-f]{64}', str(route.get(k) or ''))
                       for k in ('authoritySha256', 'sourceSha256', 'routeEvidenceSha256'))):
        return []
    blocked, stopped = vetoes(report, row)
    if stopped:
        return []
    blocked.update(conflict_fields(report, row))
    blocked.update(c['field'] for c in choices if c.get('rowId') == rid)
    blocked.update(row.get('optionalOmissions', {}))
    blocked.update(c['field'] for c in row.get('emptySourceFields', []))
    identities = []
    for key, target in report.get('reviewTargets', {}).items():
        if target.get('rowId') != rid:
            continue
        event = report.get('currentDecisions', {}).get(key)
        if target['kind'] == 'IDENTITY':
            identities.append(bool(target.get('canApprove') and target.get('value') == row['partNumber']
                and event and event.get('action') == 'APPROVE'
                and event.get('revisionSha256') == target.get('revisionSha256', report['reviewRevision'])))
        if event or target['kind'] in {'CORRECTION', 'SOURCE_FACT', 'SOURCE_FACT_SPAN', 'PDF_CELL', 'FIELD'}:
            blocked.add(target.get('label'))
    if identities != [True]:
        return []
    blocked.update(f.get('name') for f in row.get('fields', []) if f.get('value') not in (None, '')
                   or f.get('claimStatus') == 'CONFLICT' or f.get('status') == 'HOLD')
    result = {}
    for field in sorted(FIELDS - blocked):
        policy = policies.get(field, {})
        scoped = route.get('fields', {}).get(field, {})
        auto = row.get('automaticFields', {}).get(field, {})
        if (policy.get('requirement') != 'CONDITIONAL' or policy.get('automation') not in {'A', 'S', 'S+A', 'A/S'}
                or policy.get('immutableInput') or not re.fullmatch('[0-9a-f]{64}', str(scoped.get('routeEvidenceSha256') or ''))
                or type(scoped.get('eligible')) is not bool or field not in MEDIA and scoped['eligible']
                or auto.get('status') in {'HOLD', 'ACCEPTED'} or auto.get('value') not in (None, '')):
            continue
        cell = _blank(report, row, field)
        if not cell:
            continue
        reason = _reason(report, row, field, route)
        if not reason or (field not in MEDIA and (auto.get('status') != 'REVIEW' or auto.get('reason') != reason)):
            continue
        result[field] = {'method': METHOD, 'policyVersion': VERSION, 'actorKind': 'SYSTEM', 'reason': reason,
            'rowId': rid, 'field': field, 'columnIndex': cell['columnIndex'],
            'inputSha256': digest([report['projectId'], report['inputSnapshotId'], row['sourceRow'],
                                   row['partNumber'], row.get('m01CellScope'), cell]),
            'policySha256': empty_source.policy_sha256(policies, field, row),
            'routeEvidenceSha256': digest([route['authoritySha256'], route['routeEvidenceSha256'], scoped,
                                            (route['mediaInventory'], row['unconfirmedInventoryPins'][field])
                                            if field in MEDIA else None])}
    if AXES <= result.keys():
        group = digest([result[name] for name in sorted(AXES)])
        for name in AXES:
            result[name]['dimensionGroupSha256'] = group
    else:
        for name in AXES:
            result.pop(name, None)
    return list(result.values())


def project(report, proposal, policies):
    selected = [*proposal['choices'], *proposal.get('inheritedMediaChoices', [])]
    by_row = {}
    for choice in selected:
        by_row.setdefault(choice['rowId'], []).append(choice)
    return {(row['rowId'], item['field']): item for row in report['rows']
            for item in records(report, row, policies, by_row.get(row['rowId'], []))}


def replay(report, proposal, policies):
    if 'unconfirmedValues' not in proposal:
        return {}  # Immutable older versions keep their original coverage.
    expected = project(report, proposal, policies)
    if not expected or digest(list(expected.values())) != proposal['unconfirmedValues']:
        return None
    return expected
