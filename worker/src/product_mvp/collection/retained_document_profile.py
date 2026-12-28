"""Immutable document-only profile pins; never activates an HTTP configuration."""
from copy import deepcopy

from psycopg.types.json import Jsonb

from product_mvp.db import DatabaseRestoreGuardUnavailable, read_installation_guard

from . import admin, contracts as c
from .profiles import COLLECTION_ACQUISITION, FRESHNESS, validate_profiles

FORMAT = 'M02_RETAINED_DOCUMENT_PROFILE_RECEIPT_V1'
KINDS = ('RESOURCE', 'EXECUTOR')


def _validated(bodies):
    checked = validate_profiles({'COLLECTION': deepcopy(COLLECTION_ACQUISITION),
        'FRESHNESS': deepcopy(FRESHNESS), **bodies})
    if (checked['RESOURCE']['format'] != 'M02_RESOURCE_PROFILE_V2'
            or checked['EXECUTOR']['format'] != 'M02_HTTP_DOCUMENT_EXECUTOR_PROFILE_V2'):
        c.fail('RETAINED_DOCUMENT_PROFILE_REQUIRED', 'Explicit installed document RESOURCE V2 and EXECUTOR V2 are required.', 409)
    return {kind: checked[kind] for kind in KINDS}


def _reference(kind, body):
    sha = c.digest(body)
    return {'kind': kind, 'id': 'retained-document-v1:' + sha, 'version': 1,
            'sha256': sha, 'serialization': c.SERIALIZATION}


def _load_bodies(connection, project, refs):
    bodies = {}
    for kind in KINDS:
        ref = refs.get(kind)
        if (not isinstance(ref, dict) or set(ref) != {'kind', 'id', 'version', 'sha256', 'serialization'}
                or ref['kind'] != kind or ref['serialization'] != c.SERIALIZATION
                or not isinstance(ref['id'], str) or not 1 <= len(ref['id']) <= 128
                or not c.strict_integer(ref['version'], 1) or not c.sha256(ref['sha256'])):
            c.fail('RETAINED_DOCUMENT_PROFILE_INVALID', 'An exact document profile reference is required.', 409)
        row = connection.execute('''SELECT body,body_sha256 FROM m02_configuration_versions
            WHERE project_id=%s AND kind=%s AND config_id=%s AND version=%s''',
            (project, kind, ref['id'], ref['version'])).fetchone()
        if not row or c.digest(row[0]) != row[1] or row[1] != ref['sha256']:
            c.fail('RETAINED_DOCUMENT_PROFILE_INVALID', 'Pinned document configuration failed verification.', 409)
        bodies[kind] = row[0]
    return _validated(bodies)


def _checked_receipt(body, sha, project, refs=None):
    if (not isinstance(body, dict) or c.digest(body) != sha or body.get('format') != FORMAT
            or body.get('projectId') != project or body.get('action') != 'PROCESS'
            or set(body.get('refs', {})) != set(KINDS)
            or refs is not None and body['refs'] != refs):
        c.fail('RETAINED_DOCUMENT_PROFILE_INVALID', 'Document installation receipt failed verification.', 409)
    return body


def _current_receipts(connection, project, rows, refs=None):
    # Keep this authority read in the caller's transaction. The shared lock
    # fences restore while the approved pair is used, without admin privileges.
    try:
        with connection.transaction():
            guard = read_installation_guard(connection, lock=True)
    except DatabaseRestoreGuardUnavailable:
        c.fail('RESTORE_AUTHORITY_UNAVAILABLE', 'Shared restore authority is unavailable.', 503)
    if guard['status'] != 'READY':
        c.fail('RESTORE_NOT_READY', 'Shared restore reconciliation must finish before document profile use.', 409)
    receipts = [_checked_receipt(body, sha, project, refs) for body, sha in rows]
    current = [body for body in receipts if body.get('restoreGeneration') == guard['restoreGeneration']]
    if receipts and not current:
        c.fail('RETAINED_DOCUMENT_PROFILE_INVALID', 'Document installation belongs to another restore generation.', 409)
    return current


def load_document_profiles(connection, project, resource_ref, executor_ref):
    """Read an exact pair installed together, independently of active HTTP refs."""
    c.project(project)
    refs = {'RESOURCE': resource_ref, 'EXECUTOR': executor_ref}
    bodies = _load_bodies(connection, project, refs)
    rows = connection.execute('''SELECT body,body_sha256 FROM m02_http_admin_receipts
        WHERE project_id=%s AND body->>'format'=%s AND body->'refs'=%s''',
        (project, FORMAT, Jsonb(refs))).fetchall()
    if not rows:
        c.fail('RETAINED_DOCUMENT_PROFILE_REQUIRED', 'The exact document pair has no PROCESS installation receipt.', 409)
    _current_receipts(connection, project, rows, refs)
    return {'refs': deepcopy(refs), 'bodies': bodies}


def enabled_document_profile(connection, project):
    """Select only an unambiguous installed pair; callers can pin refs explicitly."""
    c.project(project)
    rows = connection.execute('''SELECT body,body_sha256 FROM m02_http_admin_receipts
        WHERE project_id=%s AND body->>'format'=%s''', (project, FORMAT)).fetchall()
    pairs = {}
    for receipt in _current_receipts(connection, project, rows):
        pairs[c.digest(receipt['refs'])] = receipt['refs']
    if not pairs:
        c.fail('RETAINED_DOCUMENT_PROFILE_REQUIRED', 'Select one exact installed document profile pair.', 409)
    if len(pairs) > 1:
        c.fail('RETAINED_DOCUMENT_PROFILE_AMBIGUOUS', 'Multiple approved document pairs require explicit selection.', 409)
    refs = next(iter(pairs.values()))
    return {'refs': deepcopy(refs), 'bodies': _load_bodies(connection, project, refs)}


def install_document_profiles(connection, project, profiles, *, command_id):
    """Append reviewed V2 RESOURCE/EXECUTOR and a PROCESS receipt, without activation.

    The caller owns the transaction. Existing HTTP refs, configuration revision,
    grants, clocks and immutable configuration bodies are never modified.
    """
    checked = validate_profiles(profiles)
    bodies = _validated({kind: checked[kind] for kind in KINDS})
    refs = {kind: _reference(kind, bodies[kind]) for kind in KINDS}
    _, guard = admin._lock(connection, project)
    payload = {'action': 'PROCESS', 'refs': refs}
    command_id, command_hash, previous = admin._command(connection, project, command_id, FORMAT, payload)
    if previous:
        _checked_receipt(previous, c.digest(previous), project, refs)
        if previous.get('restoreGeneration') != guard['restoreGeneration']:
            c.fail('RETAINED_DOCUMENT_PROFILE_INVALID', 'Document installation belongs to another restore generation.', 409)
        load_document_profiles(connection, project, refs['RESOURCE'], refs['EXECUTOR'])
        return previous
    for kind in KINDS:
        ref = refs[kind]
        connection.execute('''INSERT INTO m02_configuration_versions
            (project_id,kind,config_id,version,body,body_sha256) VALUES(%s,%s,%s,1,%s,%s)
            ON CONFLICT(project_id,kind,config_id,version) DO NOTHING''',
            (project, kind, ref['id'], Jsonb(bodies[kind]), ref['sha256']))
    _load_bodies(connection, project, refs)
    now = connection.execute('SELECT transaction_timestamp()').fetchone()[0].isoformat()
    return admin._receipt(connection, project, command_id, command_hash,
        {'format': FORMAT, 'commandId': command_id, 'projectId': project, **payload,
         'restoreGeneration': guard['restoreGeneration'], 'installedAt': now})
