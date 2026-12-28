"""Production authority reader, retaining the disabled installation default."""
from .authority import DEFAULTS
from .contracts import SERIALIZATION, digest, fail, sha256, strict_integer
from .profiles import validate_profiles
from .sources import _current, validate_grant


class ProductionAuthority:
    def read_locked(self, connection, project_id):
        row = connection.execute('''SELECT configuration_revision,grant_revision,active_refs,status
            FROM m02_authority_heads WHERE project_id=%s FOR SHARE''', (project_id,)).fetchone()
        if not row:
            fail('CONFIGURATION_UNAVAILABLE', 'Trusted collection configuration is unavailable.', 503)
        refs, bodies = row[2], {}
        if not isinstance(refs, dict) or set(refs) != set(DEFAULTS):
            fail('CORRUPT_CONFIGURATION', 'Policy references are incomplete.', 503)
        for kind in sorted(refs):
            ref = refs[kind]
            if (not isinstance(ref, dict) or set(ref) != {'kind', 'id', 'version', 'sha256', 'serialization'}
                    or ref['kind'] != kind or ref['serialization'] != SERIALIZATION
                    or not isinstance(ref['id'],str) or not 1 <= len(ref['id']) <= 128
                    or not strict_integer(ref['version'],1) or not sha256(ref['sha256'])):
                fail('CORRUPT_CONFIGURATION', 'Invalid policy reference.', 503)
            value = connection.execute('''SELECT body,body_sha256 FROM m02_configuration_versions
                WHERE project_id=%s AND kind=%s AND config_id=%s AND version=%s FOR SHARE''',
                (project_id, kind, ref['id'], ref['version'])).fetchone()
            if not value or digest(value[0]) != value[1] or value[1] != ref['sha256']:
                fail('CORRUPT_CONFIGURATION', 'Configuration integrity failed.', 503)
            bodies[kind] = value[0]
        validate_profiles(bodies)
        enabled = bodies != DEFAULTS and row[3] == 'ENABLED'
        if row[3] not in {'DISABLED', 'ENABLED'} or row[3] == 'ENABLED' and bodies == DEFAULTS:
            fail('CORRUPT_CONFIGURATION', 'Authority activation and profiles disagree.', 503)
        grant_refs = []
        for body, body_hash in _current(connection,project_id,'access'):
            validate_grant(body)
            grant_refs.append({'grantId': body['grantId'], 'version': body['version'], 'sha256': body_hash})
        return {'configurationRevision': row[0], 'grantRevision': row[1], 'refs': refs,
            'bodies': bodies, 'status': row[3], 'grantRefs': grant_refs,
            'productionDispatch': enabled, 'productionPublication': enabled}


def require_immutable_basis(resolved, request, guard, *, active=True):
    """Hard fences precede scoped operation checks, even if admissible is true.

    Callers resolve the M01 owner on the already locked connection. Returning
    operation scopes cannot repair an incompatible immutable input manifest.
    """
    task = resolved.get('task') or {}
    status = task.get('currentStatus') or resolved.get('currentStatus') or task
    manifest = task.get('manifest') or {}
    ref = request['preparedTaskRef']
    if guard.get('status') != 'READY' or ref['restoreGeneration'] != guard.get('restoreGeneration'):
        fail('RESTORE_NOT_READY', 'Shared restore authority fences dependent work.', 409)
    if not active:
        fail('REQUEST_SUPERSEDED', 'Request is no longer active.', 409)
    # Owner's explicit false is a hard fence; absent proof fails closed too.
    if (status.get('basisCurrent') is not True or status.get('membershipCurrent') is not True
            or task.get('taskId') != ref['taskId'] or task.get('manifestSha256') != ref['manifestSha256']
            or resolved.get('head', {}).get('activeTaskId') != ref['taskId']):
        fail('M01_IMMUTABLE_BASIS_CHANGED', 'A successor request with current input bindings is required.', 409)
    if manifest.get('restoreGeneration') != guard['restoreGeneration']:
        fail('RESTORE_GENERATION_CHANGED', 'Prepared manifest belongs to another installation generation.', 409)
    return status
