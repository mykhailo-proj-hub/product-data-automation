"""Pure cabinet cell classification shared by command policy and read models."""
import json

from .page_files import unexplained

FIELDS = ('Name', 'Description', 'Manuf Link', 'Unit of Measure', 'Weight', 'Length',
          'Width', 'Height', 'Image', 'Images', 'Datasheets', 'Specification')


def columns(report):
    ordered = [c['fieldName'] for c in sorted(report.get('inputColumns', []), key=lambda c: c.get('columnIndex', 0))
               if c.get('fieldName') in FIELDS]
    return list(dict.fromkeys(ordered)) if ordered else list(FIELDS)


def text(value):
    if value is None: return ''
    if isinstance(value, str): return value
    return json.dumps(value, ensure_ascii=False)


def targets_for(report, row, field, *, include_excluded_photos=False):
    result = []
    excluded = set() if include_excluded_photos else set(report.get('photoSelection', {}).get('excludedTargetKeys', []))
    for key, target in report.get('reviewTargets', {}).items():
        if target.get('rowId') != row['rowId'] or key in excluded: continue
        if target.get('kind') == 'ASSET':
            asset = target.get('value') or {}
            mime = str(asset.get('mimeType', ''))
            media_field = ('Images' if asset.get('role') == 'GALLERY_IMAGE' else 'Image') if mime.startswith('image/') else 'Datasheets' if mime == 'application/pdf' else None
            if media_field == field: result.append((key, target))
        elif (target.get('label') == field and target.get('kind') in
              {'FIELD', 'FINAL_FIELD', 'SOURCE_FACT', 'CORRECTION', 'VARIANT_FIELD', 'ACCESSORIES'}
              and (target.get('kind') != 'CORRECTION' or target.get('parentCurrent'))):
            result.append((key, target))
    return result


def project_cell(report, row, field, *, targets=None):
    facts = [f for f in row.get('fields', []) if f.get('name') == field]
    if targets is None:
        targets = targets_for(report, row, field)
    auto = row.get('automaticFields', {}).get(field, {})
    policy = report.get('automaticFieldPolicies', {}).get(field, {})
    decisions = report.get('currentDecisions', {})
    accepted = next((t for k, t in targets if decisions.get(k, {}).get('action') == 'APPROVE' and t.get('canApprove')), None)
    if field in {'Image', 'Images', 'Datasheets'} and targets and not all(
            decisions.get(k, {}).get('action') == 'APPROVE' and t.get('canApprove') for k, t in targets):
        accepted = None
    omitted = field in row.get('optionalOmissions', {})
    automatic = auto.get('status') == 'ACCEPTED' or any(t.get('automaticAccepted') for _, t in targets)
    conflict = any(f.get('claimStatus') == 'CONFLICT' for f in facts)
    if omitted: state, value = 'empty', ''
    elif automatic: state, value = 'auto', auto.get('value', facts[0].get('value') if facts else '')
    elif accepted is not None: state, value = 'done', accepted.get('value')
    elif conflict: state, value = 'conflict', ' / '.join(dict.fromkeys(text(f.get('value')) for f in facts))
    elif policy.get('automation') == 'M': state, value = 'empty', facts[0].get('value') if facts else ''
    elif facts or targets: state, value = 'decide', facts[0].get('value') if facts else targets[0][1].get('value')
    else: state, value = 'empty', ''
    revision = (accepted or (targets[0][1] if targets else {})).get('revisionSha256', report['reviewRevision'])
    cell = {'field': field, 'display': text(value), 'state': state, 'revision': revision}
    empty = next((item for item in row.get('emptySourceFields', []) if item['field'] == field), None)
    if empty:
        cell.update(display='Не підтверджено джерелом', state='empty', emptySourceReason=empty['reasonCode'], emptySourceNotices=empty.get('notices', []))
    if field in {'Image', 'Images', 'Datasheets'} and state == 'empty' and not empty and not targets and not omitted:
        kind = 'DOCUMENT' if field == 'Datasheets' else 'IMAGE'
        hosts = sorted({m['host'] for m in report.get('mediaCollectionCompleteness', {}).get('rows', {}).get(row['rowId'], {})
                        .get('offHostMedia', []) if m['kind'] == kind})
        if hosts:
            cell['display'] = ('Можливі документи' if kind == 'DOCUMENT' else 'Можливі фото') + ' на іншому сайті, система їх не збирала: ' + ', '.join(hosts)
        elif unexplained(report, row['rowId'], field):
            cell['display'] = 'На сторінці є ' + ('документи' if kind == 'DOCUMENT' else 'фото') + ', яких товар не отримав'
    if field in {'Image', 'Images', 'Datasheets'} and targets:
        cell['count'] = len(targets)
        cell['display'] = ' / '.join(text(t.get('value', {}).get('filename')) for _, t in targets if isinstance(t.get('value'), dict))
    elif field in {'Images', 'Datasheets'} and isinstance(value, list): cell['count'] = len(value)
    if (auto.get('reason') == 'SOURCE_CONFLICT' or any(
            f.get('status') == 'HOLD' and f.get('reviewReason') == 'SOURCE_CONFLICT' for f in facts)):
        cell.update(state='conflict', display='')
    return cell

