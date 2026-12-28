"""Append-only workflow deferrals. They are never review decisions or vetoes."""
from product_mvp.operator.source_review import digest


def project(report, events):
    from product_mvp.operator.photo_selection import project as project_photos, excluded
    selection = project_photos(report, events)
    latest = {e['targetKey']: e for e in events if e.get('action') in {'DEFER', 'RESUME'}}
    queue_latest = {e['targetKey']: e for e in events}
    excluded_photos = []
    for key in selection['explicitExcludedTargetKeys']:
        target = report['reviewTargets'][key]
        event = next(e for e in selection['currentActions'] if e['targetKey'] == key)
        excluded_photos.append({'targetKey': key, 'rowId': target['rowId'], 'kind': 'ASSET',
            'label': target['label'], 'state': 'EXCLUDED',
            'expectedRevision': target.get('revisionSha256', report['reviewRevision']),
            'queueEventId': queue_latest[key]['queueEventId'], 'reason': event.get('reason')})
    questions = []
    represented = {t.get('parentTargetKey') for t in report.get('reviewTargets', {}).values()
                   if t['kind'] == 'SOURCE_FACT' and (t.get('canApproveInGroup') or t.get('compositionExcluded'))}
    for key, target in report.get('reviewTargets', {}).items():
        if target['kind'] in {'RUN', 'ROW'} or key in represented or excluded(report, key):
            continue
        if target.get('automaticAccepted') or target.get('optionalOmission'):
            continue
        decision = report.get('currentDecisions', {}).get(key)
        if decision and decision['action'] == 'APPROVE' and target.get('canApprove'):
            continue
        if target['kind'] == 'CORRECTION' and not target.get('parentCurrent'):
            continue
        if not (target.get('canApprove') or target.get('canCorrect') or target.get('canApproveInGroup')):
            continue
        revision = target.get('revisionSha256', report['reviewRevision'])
        queue = latest.get(key)
        state = 'DEFERRED' if queue and queue['revisionSha256'] == revision and queue['action'] == 'DEFER' else 'ACTIVE'
        questions.append({'targetKey': key, 'rowId': target.get('rowId'), 'kind': target['kind'],
            'label': target['label'], 'state': state, 'expectedRevision': revision,
            'expectedDecisionId': report.get('latestDecisionIds', {}).get(key),
            'queueEventId': queue_latest[key]['queueEventId'] if key in queue_latest else None,
            'reason': queue.get('reason') if queue and state == 'DEFERRED' else None,
            'sourceTargetKey': target.get('sourceTargetKey'), 'evidenceRef': target.get('evidenceRef')})
    active = [q for q in questions if q['state'] == 'ACTIVE']
    return {'questions': questions, 'excludedPhotos': excluded_photos, 'excludedPhotoCount': len(excluded_photos), 'activeCount': len(active), 'deferredCount': len(questions) - len(active),
            'nextTargetKey': active[0]['targetKey'] if active else None}
