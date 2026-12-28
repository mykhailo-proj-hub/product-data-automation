"""Pure v3.6 validation for a row omission and its historical replay."""
from copy import deepcopy

from .source_binding import digest


def _text(record, key, limit=120):
    value = record.get(key)
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > limit or not value.isprintable()):
        raise ValueError(f'Invalid {key}')
    return value


def target(a, basis, cascade, revision, prior):
    """Issue pins from the classified server authority. Never infer an omission from a HOLD."""
    if 'blockingHold' in a:
        scope = {'blockingHold': deepcopy(a['blockingHold'])}
    elif a.get('unidentified'):
        scope = {'unidentified': deepcopy(a['unidentified'])}
    else:
        return None
    return {
        'projectId': a['projectId'], 'runId': f"{a['projectId']}-runtime-{a['runtimeRunId']}",
        'runtimeRunId': a['runtimeRunId'], 'rowId': a['runtimeRowId'], 'partNumber': a['partNumber'],
        'reviewRevision': a['sourceReviewRevision'], 'expectedRevision': revision,
        'expectedDecisionId': prior[-1]['decisionId'] if prior else None,
        'm04DecisionsSha256': digest(a['m04Decisions']), 'basisDigest': basis,
        'cascadeDigest': cascade, **scope,
    }


def attribution(reviews, authorized_project_id):
    if not isinstance(reviews, list) or len(reviews) != 2:
        raise ValueError('Two omission reviews required')
    for review, role in zip(reviews, ('EVALUATOR', 'CHECKER'), strict=True):
        expected = dict(actor='AI_AGENT', agent='product-approver', skillVersion='3.6',
                        role=role, action='ROW_LEAVE_EMPTY', verdict='APPROVE')
        if (not isinstance(review, dict) or set(review) != set(expected) | {'model', 'target', 'reasonUk'}
                or any(review[key] != value for key, value in expected.items())):
            raise ValueError('Invalid omission review')
        _text(review, 'reasonUk', 2000)
        _text(review, 'model', 99)
        if not isinstance(review['target'], dict):
            raise ValueError('Explicit row omission target required')
    pins = reviews[0]['target']
    if (digest(pins) != digest(reviews[1]['target'])
            or _text(pins, 'projectId') != authorized_project_id):
        raise ValueError('Omission reviews disagree or project not authorized')
    return {'actorKind': 'AI_AGENT', 'actorId': 'product-approver@3.6/' + reviews[0]['model'],
            'agentDecisionSha256': digest(reviews)}


def verified_event(event, a, prior):
    """Rebind both passes to the same historical prefix as the original event."""
    try:
        audit = attribution(event['agentDecision'], a['projectId'])
        expected = target(a, event['basisDigest'], event['cascadeDigest'], event['revisionBefore'], prior)
        return (expected is not None and event.get('reasonCode') == a['rowReason']
                and all(event.get(key) == value for key, value in audit.items())
                and digest(expected) == digest(event['agentDecision'][0]['target']))
    except (KeyError, TypeError, ValueError):
        return False
