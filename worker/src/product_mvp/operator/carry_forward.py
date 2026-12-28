"""Compare verified BASE evidence for task 1037. No review writes or authority."""

from collections import Counter
import re

from .source_binding import digest


_SHA = re.compile(r'[0-9a-f]{64}\Z')
_LEVEL = {'IDENTITY': 0, 'SOURCE_APPLICABILITY': 1, 'FIELD': 2, 'SOURCE_FACT': 2, 'ASSET': 2}


def _row_pin(row, project):
    bridge = row.get('bridge') or {}
    task = bridge.get('preparedTaskRef') or {}
    scope = row.get('m01CellScope') or {}
    if (bridge.get('outcome') != 'FOUND' or bridge.get('identityStatus') != 'EXACT'
            or task.get('projectId') != project or scope.get('rowId') != bridge.get('rowId')
            or scope.get('sourceRow') != row.get('sourceRow')
            or scope.get('partText') != row.get('partNumber')
            or scope.get('preparedTaskRef') != {k: task[k] for k in
                ('manifestSha256', 'snapshotHash', 'snapshotId', 'taskId') if k in task}):
        return None
    pins = (bridge.get('rowId'), task.get('snapshotId'), task.get('snapshotHash'), scope.get('inputCellsSha256'))
    if not all(isinstance(pin, str) and pin for pin in pins):
        return None
    return (*pins, scope.get('ownedScopeSha256'), row.get('sourceRow'), row.get('partNumber'),
            scope.get('source'), scope.get('goals'))


def _fact_pin(row, target):
    if target['kind'] == 'SOURCE_FACT':
        fact = target.get('fact') or {}
    elif target['kind'] == 'FIELD':
        fields = row.get('fields', ())
        pos = target.get('position')
        if type(pos) is not int or not 0 <= pos < len(fields):
            return None
        fact = fields[pos]
    else:
        return {}
    if fact.get('name') != target['label'] or fact.get('value') != target['value']:
        return None
    if fact.get('claimStatus') == 'CONFLICT' or fact.get('status') == 'HOLD' or 'HOLD:' in str(fact.get('method', '')):
        return None
    # These identifiers are regenerated for a verified copy of the same
    # retained source. Page SHA, literal URL and evidence qualifiers stay.
    stable = {k: v for k, v in fact.items() if k not in {'ref', 'sourceCapture'}}
    capture = fact.get('sourceCapture')
    if isinstance(capture, dict):
        stable['sourceCapture'] = {k: v for k, v in capture.items()
                                   if k not in {'sourceId', 'archiveManifest'}}
    return stable


def _index(report, packets, manufacturer):
    targets = report.get('reviewTargets', {})
    rows = {r['rowId']: r for r in report.get('rows', ())}
    conflicts = report.get('sourceConflicts') or {}
    stops = {targets.get(k, {}).get('rowId') for k, d in report.get('currentDecisions', {}).items()
             if targets.get(k, {}).get('kind') in {'RUN', 'ROW'} and d.get('action') in {'STOP', 'REJECT'}}
    by_key = Counter(p.get('targetKey') for p in packets)
    row_ids = Counter(r['rowId'] for r in report.get('rows', ()))
    input_rows = Counter((r.get('bridge') or {}).get('rowId') for r in rows.values())
    indexed = {}
    for packet in packets:
        key = packet['targetKey']
        target = targets.get(key)
        row = rows.get(packet.get('rowId'), {})
        part = row.get('partNumber')
        if (by_key[key] != 1 or not target or target.get('rowId') != row.get('rowId')
                or not part or part != packet.get('partNumber')
                or row_ids[row['rowId']] != 1 or input_rows[(row.get('bridge') or {}).get('rowId')] != 1
                or any(packet.get(k) != target.get(k) for k in ('kind', 'label', 'value'))
                or target['kind'] not in _LEVEL or row.get('status') == 'HOLD'
                or row.get('identityStatus') != 'EXACT' or row.get('rowRunStatus') != 'SUCCEEDED'
                or row['rowId'] in conflicts or row['rowId'] in stops or None in stops
                or (target.get('canApprove') is not True and (
                    target['kind'] != 'SOURCE_FACT' or target.get('canApproveInGroup') is not True
                    or target.get('approvalBlockReason') != 'SOURCE_APPROVAL_REQUIRED'))):
            continue
        pin = _row_pin(row, report['projectId'])
        checks = packet.get('checks') or {}
        sha = row.get('sourceSha256')
        page = checks.get('pageFinalUrl')
        fact = _fact_pin(row, target)
        if (not pin or not isinstance(sha, str) or not _SHA.fullmatch(sha)
                or not isinstance(page, str) or not page.startswith('https://')
                or fact is None or checks.get('pageHttpStatus') != 200
                or checks.get('pageShaMatchesManifest') is not True
                or checks.get('pageShaMatchesRowSource') is not True
                or any(t.get('sourceSha256', sha) != sha or t.get('sourceUrl', page) != page
                       for t in (target, fact))):
            continue
        if target['kind'] == 'ASSET':
            asset = target['value']
            if (not isinstance(asset, dict) or not _SHA.fullmatch(str(asset.get('sha256')))
                    or not str(asset.get('sourceUrl', '')).startswith('https://')
                    or checks.get('blobShaVerified') is not True
                    or asset.get('validationStatus') != 'VALID'
                    or target.get('photoSelection', {}).get('state', 'INCLUDED') != 'INCLUDED'):
                continue
        stable_checks = checks.copy()
        if target['kind'] == 'SOURCE_FACT':
            stable_checks.pop('sameFieldAlternatives', None)
        proof = digest([report['projectId'], manufacturer, pin, target['kind'], target['label'],
                        target['value'], page, sha, fact, packet.get('checksVersion'), stable_checks])
        indexed[key] = (proof, target, row['rowId'])
    return indexed


def candidate_carries(previous, successor, previous_packets, successor_packets, *, manufacturers):
    """Return a candidate mapping only. Callers must prove the transition and revalidate at publication."""
    maker, next_maker = manufacturers
    if (not maker or maker != next_maker or not previous.get('projectId')
            or previous['projectId'] != successor.get('projectId')
            or previous.get('runId') == successor.get('runId')
            or previous.get('sourcePolicy') != successor.get('sourcePolicy')
            or previous.get('currentAuthority') is not True or successor.get('currentAuthority') is not True):
        return {}
    old = _index(previous, previous_packets, maker)
    new = _index(successor, successor_packets, maker)
    old_counts = Counter(value[0] for value in old.values())
    new_counts = Counter(value[0] for value in new.values())
    old_keys = {value[0]: key for key, value in old.items()}
    carries = {}
    identities, sources = set(), set()
    for key in sorted(new, key=lambda key: _LEVEL[new[key][1]['kind']]):
        proof, target, row = new[key]
        if old_counts[proof] != 1 or new_counts[proof] != 1 or key in successor.get('latestDecisionIds', {}):
            continue
        prior = old_keys[proof]
        prior_target = old[prior][1]
        event = previous.get('currentDecisions', {}).get(prior, {})
        action = event.get('action')
        if (action not in {'APPROVE', 'REJECT'} or event.get('current') is not True
                or event.get('state') != 'CURRENT' or event.get('runId') != previous['runId']
                or event.get('targetKey') != prior
                or event.get('decisionId') != previous.get('latestDecisionIds', {}).get(prior)
                or event.get('revisionSha256') != prior_target.get('revisionSha256', previous['reviewRevision'])
                or type(event.get('decisionId')) is not int or event['decisionId'] < 1
                or not event.get('idempotencyKey') or not str(event.get('reviewer') or '').strip()
                or event.get('actorKind', 'HUMAN') not in {'HUMAN', 'AI_AGENT'}
                or (event.get('actorKind') == 'AI_AGENT' and not event.get('actorId'))
                or not event.get('actorId', event['reviewer'].strip())):
            continue
        kind = target['kind']
        if kind != 'IDENTITY' and row not in identities:
            continue
        if kind not in {'IDENTITY', 'SOURCE_APPLICABILITY'}:
            parent = target.get('sourceTargetKey')
            if parent is not None and not (parent in carries and carries[parent]['action'] == 'APPROVE'
                    and carries[parent]['carriedFrom']['targetKey'] == prior_target.get('sourceTargetKey')):
                continue
            if row not in sources:
                continue
        if kind == 'IDENTITY' and action == 'APPROVE':
            identities.add(row)
        if kind == 'SOURCE_APPLICABILITY' and action == 'APPROVE':
            sources.add(row)
        carries[key] = {'action': action, 'kind': kind, 'rowId': row,
                        'actorKind': event.get('actorKind', 'HUMAN'),
                        'actorId': event.get('actorId', event['reviewer'].strip()),
                        'carriedFrom': {'rowId': old[prior][2], **{name: event[name] for name in
                            ('runId', 'targetKey', 'decisionId', 'revisionSha256', 'idempotencyKey')}},
                        'proofSha256': proof}
    return carries


def text_fact_carries(payload, carries):
    """Require one carried APPROVE for every original fact selector."""
    claims = payload.get('claims')
    if not payload.get('rowId') or not isinstance(claims, list) or not claims:
        return {}
    old_facts = {claim.get('factId') for claim in claims if isinstance(claim, dict)}
    if any(not isinstance(claim, dict) or not claim.get('factId') for claim in claims):
        return {}
    matches = [(item['carriedFrom']['targetKey'], key) for key, item in carries.items()
               if item['action'] == 'APPROVE' and item['kind'] in {'FIELD', 'SOURCE_FACT'}
               and item['carriedFrom']['rowId'] == payload['rowId']
               and item['carriedFrom']['targetKey'] in old_facts]
    return dict(matches) if (len(matches) == len(old_facts) and set(dict(matches)) == old_facts
                             and len({carries[key]['rowId'] for _, key in matches}) == 1) else {}
