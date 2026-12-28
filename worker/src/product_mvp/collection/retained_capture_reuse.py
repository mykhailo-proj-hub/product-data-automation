"""Typed current-work binding to immutable bytes, without a dispatch."""
from . import contracts as c
from .acquisition import acquisition_byte_cap
from .material_status import ACQUIRED_MATERIAL_STATUSES
from .sources import utc


FORMAT = 'M02_RETAINED_CAPTURE_USE_V1'
ORIGIN = 'RETAINED_CAPTURE_REUSE'
CLASSES = {'HTML', 'IMAGE', 'PDF'}


def eligible_capture(body, work, request, *, address, accepted_at, maximum_age):
    kind = work['materialClass']
    raw = body.get('rawBlob')
    decoded = body.get('decodedBlob') or raw
    if (kind not in CLASSES or body.get('intendedMaterialClass') != kind
            or body.get('projectId') != request['projectId'] or not raw or not decoded
            or body.get('status') != 200 or body.get('bodyComplete') is not True or body.get('method') != 'GET'
            or body.get('redirectChain') or body.get('redirectProposal') or body.get('challengeDetected')
            or body.get('validationRequired') is not False or body.get('materialStatus') not in ACQUIRED_MATERIAL_STATUSES
            or any(g.get('scope') in {'HTTP_BODY', 'CONTENT_DECODING', 'MATERIAL'} for g in body.get('gaps', []))
            or (kind == 'HTML' and not body.get('extractionRef'))
            or body['requestedAddress']['exactSha256'] != address or body['finalAddress']['exactSha256'] != address
            or any(body.get('acquisitionIdentity', {}).get(k) != request.get(k) for k in ('region', 'language'))):
        return False
    cap = acquisition_byte_cap(kind, request['effectiveLimits'])
    return (all(c.strict_integer(ref.get('sizeBytes'), 1, cap) for ref in (raw, decoded))
            and 0 <= (utc(accepted_at) - utc(body['acquiredAt'])).total_seconds() <= maximum_age)


def binding(request, work, prior, access, robots, *, accepted_at, maximum_age):
    body = prior['body']
    return {'format': FORMAT, 'workId': work['workId'], 'requestFingerprint': request['fingerprint'],
            'addressRef': work['addressRef'], 'materialClass': work['materialClass'],
            'httpAddressSha256': body['requestedAddress']['exactSha256'],
            'originalCaptureRef': {'captureId': prior['captureId'], 'sha256': c.digest(body)},
            'originalResponseRef': prior['responseRef'], 'acquiredAt': body['acquiredAt'],
            'bodyRef': body.get('decodedBlob') or body['rawBlob'], 'access': access,
            'robots': robots, 'acceptedAt': accepted_at, 'maximumAgeSeconds': maximum_age}


def require_binding(record, prior, request, work):
    proof = (record or {}).get('body', {})
    try:
        valid = (proof == binding(request, work, prior, proof['access'], proof['robots'],
                         accepted_at=proof['acceptedAt'], maximum_age=proof['maximumAgeSeconds'])
                 and record['originalWorkId'] == prior['body']['workId']
                 and c.strict_integer(proof['maximumAgeSeconds'], 1, 604800)
                 and proof['access']['accessContextVersion']
                 and all(c.sha256(proof['access'][action]['sha256']) for action in ('read', 'archive'))
                 and proof['robots'] and all(robot.get('allowed') is True
                     and c.sha256(robot.get('captureSha256'))
                     and robot.get('urlSha256') == work['addressRef']['exactSha256']
                     for robot in proof['robots'])
                 and record['sha256'] == c.digest(proof)
                 and record['identity'] == record['sha256']
                 and eligible_capture(prior['body'], work, request,
                         address=proof['httpAddressSha256'], accepted_at=proof['acceptedAt'],
                         maximum_age=proof['maximumAgeSeconds']))
    except (KeyError, TypeError, c.CollectionError):
        valid = False
    if not valid:
        c.fail('RETAINED_CAPTURE_USE_INVALID', 'Reuse requires the exact stock original and current work proof.', 409)
    return proof


def projection(record):
    proof = record['body']
    return {'origin': ORIGIN, 'retainedUseRef': {'useId': record['identity'], 'sha256': record['sha256']},
            'originalCaptureRef': proof['originalCaptureRef'], 'originalWorkId': record['originalWorkId']}
