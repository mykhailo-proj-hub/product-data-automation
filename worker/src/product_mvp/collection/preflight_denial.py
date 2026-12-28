"""Typed pre-dispatch absence receipts; never acquired material or product facts."""
from . import contracts as c

FORMAT = 'M02_SOURCE_ACCESS_DENIAL_V1'
KIND = 'SOURCE_ACCESS_DENIED'


def binding(request, work):
    return {'format': FORMAT, 'projectId': request['projectId'],
        'requestId': request['requestId'], 'requestVersion': request['requestVersion'],
        'requestFingerprint': request['fingerprint'], 'workId': work['workId'],
        'workDefinitionSha256': work.get('workDefinitionSha256', c.digest(work)),
        'resourceId': work['resourceId'], 'materialClass': work['materialClass'],
        'addressRef': work['addressRef'], 'scopeRef': {'manufacturer': request['manufacturer'],
            'origin': work['origin'], 'purpose': work['purpose'],
            'dependencyRefs': work.get('dependencyRefs', [])}, 'reason': KIND}


def verified_denial(request, item):
    proof = item.get('preflightDenial')
    if proof is None:
        return None
    if not isinstance(proof, dict):
        c.fail('PACKAGE_PREFLIGHT_DENIAL_INVALID', 'Typed pre-dispatch denial required.', 503)
    body, ref = proof.get('body'), proof.get('ref')
    expected = binding(request, item['body'])
    if (not isinstance(body, dict) or not isinstance(ref, dict)
            or set(proof) != {'body', 'ref'} or set(ref) != {'kind', 'eventId', 'sha256'}
            or ref.get('kind') != 'SOURCE_ACCESS_DENIAL' or not isinstance(ref.get('eventId'), str)
            or not ref['eventId'] or c.digest(body) != ref.get('sha256')
            or set(body) != set(expected) | {'currentGrantRefs', 'checkedAt'}
            or any(body.get(key) != value for key, value in expected.items())
            or item.get('state') != 'FAILED' or item.get('reason') != KIND
            or item.get('attemptCount') != 0 or item.get('assignmentGeneration') != 0
            or not isinstance(body.get('checkedAt'), str) or not body['checkedAt']):
        c.fail('PACKAGE_PREFLIGHT_DENIAL_INVALID', 'Pre-dispatch denial lacks exact immutable work closure.', 503)
    refs = body['currentGrantRefs']
    if (not isinstance(refs, list) or any(not isinstance(r, dict)
            or set(r) != {'grantId', 'version', 'sha256'} or not isinstance(r['grantId'], str)
            or not c.strict_integer(r['version'], 1) or not c.sha256(r['sha256']) for r in refs)
            or refs != sorted(refs, key=lambda r: (r['grantId'], r['version'], r['sha256']))
            or len({r['grantId'] for r in refs}) != len(refs)):
        c.fail('PACKAGE_PREFLIGHT_DENIAL_INVALID', 'Pre-dispatch denial grant heads are invalid.', 503)
    return proof
