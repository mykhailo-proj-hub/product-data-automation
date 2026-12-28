"""Read-only replay of local, exact owner instructions (letters 920/921)."""
from datetime import date as calendar_date
import json
from pathlib import Path
import re

from .source_binding import digest
from .unconfirmed import _blank


FIELDS = {'DELEGATED_VALUE': 'Weight', 'LEAVE_CELL_EMPTY': 'Images', 'LEAVE_ROW_EMPTY': None}
META = ('action', 'letter', 'date', 'words', 'letterSha256', 'decisionId', 'question', 'value')


def require(ok, reason='OWNER_DECISION_INVALID'):
    if not ok:
        raise ValueError(reason)


def _sources(base, row):
    rid = row['rowId']
    result = {}
    for key, fields in base.get('sourceConflicts', {}).get(rid, {}).items():
        target = base['reviewTargets'].get(key)
        require(target and target['rowId'] == rid)
        if 'Weight' in fields or ('Description' in fields and re.search(
                r'\b(?:weigh(?:s|t)?|mass|pounds?|lbs?|kg)\b', target.get('fact', {}).get('excerpt', ''), re.I)):
            require(target['kind'] == 'SOURCE_FACT' and target['sourceSha256'] == row['sourceSha256'])
            result[key] = digest([fields, target['revisionSha256'], target['evidenceRef'],
                                  target.get('value'), base['currentDecisions'].get(key)])
    require(result, 'OWNER_EVIDENCE_REQUIRED')
    return result


def _gallery(base, row, final):
    rid = row['rowId']
    require(final and final['projectId'] == base['projectId'] and final['reviewRevision']
            and re.fullmatch(re.escape(base['runId']) + '-release-[0-9a-f]{64}', final['runId']))
    primary = [(k, e['decisionId']) for k, e in final['currentDecisions'].items()
               if e['action'] == 'APPROVE' and e.get('decisionId')
               and final['reviewTargets'][k].get('rowId') == rid and final['reviewTargets'][k]['label'] == 'Image']
    pending = {k: digest(t['value']) for k, t in base['reviewTargets'].items()
               if t.get('rowId') == rid and t['kind'] == 'ASSET' and t['value'].get('role') == 'GALLERY_IMAGE'}
    require(len(primary) == 1 and pending and not pending.keys() & base['currentDecisions'].keys())
    return dict(finalId=final['runId'], finalRevision=final['reviewRevision'], primaryKey=primary[0][0],
                primaryDecisionId=primary[0][1], sources=pending)


def prepare(base, row, *, action, letter, date, words, letterSha256, decisionId, question, value, final=None):
    require(action in FIELDS and all(isinstance(x, str) and x.strip() and len(x) <= 2000
            for x in (letter, date, words, letterSha256, decisionId, question)))
    require(re.fullmatch('[0-9]{8}-[0-9]{6}-[a-f0-9]{6}', letter)
            and re.fullmatch('[a-f0-9]{64}', letterSha256) and calendar_date.fromisoformat(date).isoformat() == date)
    field = FIELDS[action]
    rid = row['rowId']
    require([r for r in base['rows'] if r['rowId'] == rid] == [row])
    require(all(isinstance(x, str) and x.strip() and '*' not in x for x in
                (base['projectId'], base['runId'], base['reviewRevision'], rid, row['partNumber'])))
    pins = dict(projectId=base['projectId'], runId=base['runId'], reviewRevision=base['reviewRevision'],
                snapshotId=base['inputSnapshotId'], rowId=rid, partNumber=row['partNumber'], field=field,
                sourceRow=row['sourceRow'], sourceSha256=row.get('sourceSha256'),
                scopeSha256=digest([row.get('m01CellScope'), row.get('inputVariantCells')]))
    if field:
        cell = _blank(base, row, field)
        require(cell and row['identityStatus'] == 'EXACT' and not row.get('rowLeaveEmpty', {}).get('valid')
                and not row.get('rowNotFound', {}).get('valid'), 'OWNER_CELL_UNAVAILABLE')
        pins.update(columnIndex=cell['columnIndex'], header=cell['rawHeader'])
    if field == 'Weight':
        require(isinstance(value, dict) and set(value) == {'amount', 'unit'} and value['unit'] == 'lb'
                and isinstance(value['amount'], str) and re.fullmatch(r'[0-9]{1,16}(?:\.[0-9]{1,10})?', value['amount'])
                and value['amount'].strip('0.'))
        pins.update(sources=_sources(base, row))
    else:
        require(value is None)
        if field == 'Images':
            pins.update(_gallery(base, row, final))
        else:
            state = row['rowLeaveEmpty']
            require(state['canLeaveEmpty'] is True and row.get('inputVariantCells'))
            pins.update({key: state[key] for key in ('leaveEmptyRevision', 'basisDigest', 'cascadeDigest')})
    return dict(version=1, actorKind='HUMAN', role='OWNER', decisionId=decisionId, action=action, value=value,
                letter=letter, date=date, words=words, question=question, letterSha256=letterSha256, binding=pins)


def recheck(base, row, item, final=None):
    try:
        expected = prepare(base, row, final=final, **{k: item[k] for k in META})
        require(digest(expected) == digest(item), 'OWNER_DECISION_STALE')
    except (KeyError, TypeError, AttributeError, IndexError) as exc:
        raise ValueError('OWNER_DECISION_INVALID') from exc
    return expected


def directory(root, project):
    path = Path(root) / 'owner-decisions-v1' / digest(project)
    require(path.resolve() == Path(root).resolve() / 'owner-decisions-v1' / digest(project))
    return path


def records(folder):
    if not folder.exists():
        return
    for path in folder.iterdir():
        if path.suffix != '.json':
            continue
        require(not path.is_symlink() and path.is_file() and path.stat().st_size <= 65536)
        raw = path.read_bytes()
        item = json.loads(raw)
        require(path.stem == digest(item) and raw == canonical(item), 'OWNER_DECISION_CORRUPT')
        yield item


def canonical(item):
    return json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


def resolve(root, base, row, field, final=None):
    try:
        relevant = []
        for item in records(directory(root, base['projectId'])):
            pins = item['binding']
            require(pins['projectId'] == base['projectId'])
            if pins['runId'] == base['runId'] and pins['rowId'] == row['rowId']:
                if field is None or pins['field'] in (None, field):
                    relevant.append(item)
        selected = [item for item in relevant if item['binding']['field'] == field]
        if not selected:
            return None
        require(len(relevant) == 1, 'OWNER_DECISION_AMBIGUOUS')
        return recheck(base, row, selected[0], final)
    except (KeyError, OSError, TypeError, RuntimeError) as exc:
        raise ValueError('OWNER_DECISION_UNREADABLE') from exc


def omission(root, base, final, row, blank, digest):
    if root is None or not blank or blank != _blank(base, row, 'Images'):
        return None
    try:
        item = resolve(root, base, row, 'Images', final)
    except ValueError:
        return None
    if not item:
        return None
    pins = item['binding']
    reason = 'OWNER_GALLERY_OMISSION'
    if item['decisionId'].isdecimal():
        reason += '_' + item['decisionId']
    return dict(method='VALUE_NOT_CONFIRMED', actorKind='SYSTEM', reason=reason,
                decisionRef=item['letter'], ownerWords=item['words'], version=pins['finalId'],
                reviewCount=len(pins['sources']), **{k: pins[k] for k in
                ('rowId', 'partNumber', 'sourceRow', 'field', 'columnIndex')})
