"""Exact retained execution closure; no cost or current-result authority.

The backend is installation code. Observations are captured outside SQL locks;
callers cannot supply an observation, a boot ID or an ``isolated`` flag to the
parent reconciliation entry point.
"""
from uuid import NAMESPACE_URL, uuid5

from . import contracts as c

IDENTITY_FIELDS = ('pid', 'startTicks', 'processGroupId', 'sessionId', 'pidNamespace', 'networkNamespace')


def receipt_id(body):
    return str(uuid5(NAMESPACE_URL, 'M02_SUPERVISOR:' + c.digest(body)))


def require_child_identity(identity):
    if (not isinstance(identity, dict)
            or any(not c.strict_integer(identity.get(key), 1) for key in IDENTITY_FIELDS[:4])
            or identity['pid'] != identity['processGroupId'] or identity['pid'] != identity['sessionId']
            or any(not isinstance(identity.get(key), str) or not identity[key] for key in IDENTITY_FIELDS[4:])):
        c.fail('PHYSICAL_STOP_IDENTITY_REQUIRED', 'Retained PID/start/group/session and execution namespaces required.', 409)


def require_snapshot(intent, reservation, run, bound, isolation):
    """Validate immutable source identities independently of current assignment."""
    if any(reservation.get(key) != intent.get(key) for key in
           ('projectId', 'reservationId', 'requestId', 'requestVersion', 'attemptId')):
        c.fail('PHYSICAL_STOP_IDENTITY_MISMATCH', 'Reservation and dispatch identities differ.', 409)
    if not run:
        c.fail('PHYSICAL_STOP_IDENTITY_REQUIRED', 'Retained supervisor run required.', 409)
    expected = {key: intent[key] for key in ('projectId', 'dispatchId', 'attemptId', 'assignmentGeneration')}
    if (run.get('format') != 'M02_SUPERVISOR_RUN_V1'
            or any(run.get(key) != value for key, value in expected.items())
            or run.get('workerIdentity') != intent['workerIdentity'] or run.get('hostBootId') != intent['hostBootId']):
        c.fail('PHYSICAL_STOP_IDENTITY_MISMATCH', 'Supervisor run differs from the original dispatch.', 409)
    for value, kind in ((bound, 'CHILD_BOUND'), (isolation, 'ISOLATED')):
        if (not value or value.get('format') != 'M02_SUPERVISOR_RECEIPT_V1' or value.get('kind') != kind
                or any(value.get(key) != item for key, item in expected.items())):
            c.fail('PHYSICAL_STOP_IDENTITY_REQUIRED', 'Exact retained child and isolation receipts required.', 409)
    child = bound['evidence']; require_child_identity(child)
    proof = isolation['evidence']
    if (proof.get('isolated') is not True or proof.get('identity') != child
            or proof.get('proof') not in ('LINUX_PROCESS_GROUP_EMPTY', 'CHANGED_HOST_BOOT')):
        c.fail('PHYSICAL_STOP_PROOF_REQUIRED', 'Isolation receipt must bind the proved child identity.', 409)
    return child


def require_observation(run, child, observation, installation_id):
    if (not isinstance(observation, dict) or observation.get('format') != 'M02_PHYSICAL_STOP_OBSERVATION_V1'
            or observation.get('isolated') is not True or observation.get('identity') != child
            or not installation_id or observation.get('installationId') != installation_id
            or run.get('composition', {}).get('storageRootId') != installation_id):
        reason=observation.get('reasonCode') if isinstance(observation,dict) else None
        if reason not in {'EXECUTOR_HOST_IDENTITY_UNAVAILABLE','EXECUTOR_HOST_IDENTITY_MISMATCH',
                          'EXECUTION_NAMESPACE_CHANGED','EXECUTION_GROUP_NOT_EMPTY','EXECUTION_IDENTITY_UNPROVEN'}:
            reason='PHYSICAL_STOP_UNPROVEN'
        c.fail(reason, 'Trusted observation does not close this executor installation and child.', 409)
    if observation.get('hostBootId') == run['hostBootId']:
        if observation.get('proof') != 'LINUX_PROCESS_GROUP_EMPTY':
            c.fail('PHYSICAL_STOP_UNPROVEN', 'Same-boot closure requires a proved empty exact process group.', 409)
        if run.get('hostIdentity') and observation.get('hostIdentity') != run['hostIdentity']:
            c.fail('EXECUTOR_HOST_IDENTITY_MISMATCH', 'Executor host identity changed.', 409)
    elif (observation.get('proof') != 'CHANGED_HOST_BOOT' or not observation.get('hostBootId')
          or not run.get('hostIdentity') or observation.get('hostIdentity') != run['hostIdentity']):
        c.fail('EXECUTOR_HOST_IDENTITY_UNAVAILABLE', 'Reboot proof requires the retained and observed same executor host.', 409)


def stop_body(intent, run, bound, isolation, observation):
    return {'format': 'M02_RESOURCE_PHYSICAL_STOP_V1',
        **{key: intent[key] for key in ('projectId', 'reservationId', 'requestId', 'requestVersion', 'attemptId',
                                       'dispatchId', 'workerIdentity', 'assignmentGeneration', 'hostBootId')},
        'dispatchSha256': c.digest(intent), 'runId': run['runId'], 'runSha256': c.digest(run),
        'hostIdentity': run.get('hostIdentity'), 'installationId': run['composition']['storageRootId'],
        'childReceiptId': receipt_id(bound), 'childReceiptSha256': c.digest(bound), 'childIdentity': bound['evidence'],
        'isolationReceiptId': receipt_id(isolation), 'isolationReceiptSha256': c.digest(isolation),
        'observation': observation}
