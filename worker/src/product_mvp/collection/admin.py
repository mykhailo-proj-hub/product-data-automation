"""Installation-only immutable policy activation and scoped authority commands.

All APIs use the caller's transaction; none opens a connection, performs
network I/O, commits, or grants an SQL privilege. CLI is deliberately a thin
owner-authenticated local administration entry point.
"""
from __future__ import annotations

import argparse
from pathlib import Path
from uuid import UUID
from psycopg.types.json import Jsonb
from .contracts import SERIALIZATION, digest, fail, project, strict_integer
from .producer import M01ProducerReader
from .profiles import decode_profiles, validate_profiles
from .authority import DEFAULTS
from .sources import validate_grant, validate_source_decision


def require_administrator(connection):
    permitted = connection.execute('''SELECT r.rolsuper OR r.oid=c.relowner
        FROM pg_roles r CROSS JOIN pg_class c
        WHERE r.rolname=current_user AND c.oid='m02_authority_heads'::regclass''').fetchone()
    if not permitted or not permitted[0]:
        fail('ADMINISTRATOR_REQUIRED', 'Installation-owner database role required.', 403)


def _lock(connection, project_id):
    project(project_id); require_administrator(connection)
    guard, _ = M01ProducerReader().lock(connection, project_id)
    if guard['status'] != 'READY':
        fail('RESTORE_NOT_READY', 'Shared restore reconciliation must finish before authority mutations.', 409)
    authority = connection.execute('''SELECT configuration_revision,grant_revision FROM m02_authority_heads
        WHERE project_id=%s FOR UPDATE''', (project_id,)).fetchone()
    if not authority:
        fail('CONFIGURATION_UNAVAILABLE', 'Project authority has not been initialized.', 503)
    connection.execute('SELECT revision FROM m02_collection_heads WHERE project_id=%s FOR UPDATE', (project_id,)).fetchone()
    return authority, guard


def _command(connection, project_id, command_id, kind, payload):
    try:
        command_id = str(UUID(command_id))
    except (ValueError, TypeError, AttributeError):
        fail('INVALID_COMMAND', 'Administration commandId must be a UUID.')
    command_hash = digest({'kind': kind, 'projectId': project_id, 'payload': payload})
    previous = connection.execute('''SELECT command_sha256,body,body_sha256 FROM m02_http_admin_receipts
        WHERE project_id=%s AND command_id=%s''', (project_id, command_id)).fetchone()
    if previous:
        if previous[0] != command_hash:
            fail('COMMAND_KEY_CONFLICT', 'Command identity already has different content.', 409)
        if digest(previous[1]) != previous[2]:
            fail('CORRUPT_RECEIPT', 'Administration receipt integrity failed.', 503)
        return command_id, command_hash, previous[1]
    return command_id, command_hash, None


def _receipt(connection, project_id, command_id, command_hash, body):
    connection.execute('''INSERT INTO m02_http_admin_receipts
        (project_id,command_id,command_sha256,body,body_sha256) VALUES(%s,%s,%s,%s,%s)''',
        (project_id, command_id, command_hash, Jsonb(body), digest(body)))
    return body


def read_receipt(connection, project_id, command_id):
    """Historical inspection remains available during restore quarantine."""
    project(project_id)
    try:
        command_id = str(UUID(command_id))
    except (ValueError, TypeError, AttributeError):
        fail('INVALID_COMMAND', 'Administration commandId must be a UUID.')
    row = connection.execute('''SELECT body,body_sha256 FROM m02_http_admin_receipts
        WHERE project_id=%s AND command_id=%s''', (project_id,command_id)).fetchone()
    if not row:
        fail('RECEIPT_NOT_FOUND', 'No administration receipt exists in this project.',404)
    if digest(row[0]) != row[1]:
        fail('CORRUPT_RECEIPT', 'Historical administration receipt failed verification.',503)
    return {'historical':True,'receipt':row[0]}


def install_profiles(connection, project_id, profiles, *, expected_revision, command_id, blob_store=None):
    profiles = validate_profiles(profiles)
    authority, guard = _lock(connection, project_id)
    command_id, command_hash, previous = _command(connection, project_id, command_id, 'INSTALL_PROFILES',
        {'profiles': profiles, 'expectedRevision': expected_revision})
    if previous:
        return previous
    if not strict_integer(expected_revision, 1) or authority[0] != expected_revision:
        fail('STALE_CONFIGURATION', 'Configuration head changed.', 409)
    from .search.profile_shape import KEY
    from .search.profile_provenance import require_retained_provenance
    from .search.catalog_index_profile import KEY as CATALOG_INDEX, rebuild_index
    if KEY in profiles['COLLECTION']:
        require_retained_provenance(connection, project_id, profiles['COLLECTION'][KEY], blob_store=blob_store)
    from .catalog_profile import KEY as VERIFIED_CATALOG, require_retained_provenance as prove_catalog
    if VERIFIED_CATALOG in profiles['COLLECTION']:
        prove_catalog(connection, project_id, profiles['COLLECTION'][VERIFIED_CATALOG], blob_store=blob_store)
    revision = expected_revision + 1
    if CATALOG_INDEX in profiles['COLLECTION']:
        spec = profiles['COLLECTION'][CATALOG_INDEX]
        if KEY in profiles['COLLECTION'] and spec.get('origin', '')[8:] in profiles['COLLECTION'][KEY]['entries']:
            fail('INVALID_SITEMAP_CATALOG_INDEX', 'An installed index cannot override a search passport for the same origin.')
        manifest, chunks = rebuild_index(connection, project_id, revision, spec, blob_store)
        if profiles['RESOURCE']['originStartIntervalMilliseconds'] < manifest['passport']['effectiveIntervalMilliseconds']:
            fail('INVALID_RESOURCE_PROFILE', 'The installed origin interval must cover the catalog crawl delay.')
        profiles['COLLECTION'][CATALOG_INDEX] = manifest
        for config_id, body in chunks:
            connection.execute('''INSERT INTO m02_configuration_versions
                (project_id,kind,config_id,version,body,body_sha256) VALUES(%s,'COLLECTION',%s,%s,%s,%s)''',
                (project_id, config_id, revision, Jsonb(body), digest(body)))
        validate_profiles(profiles)
    refs = {}
    for kind, body in profiles.items():
        config_id = 'installation-http-html-v1' if profiles != DEFAULTS else 'installation-disabled-v1'
        if kind == 'COLLECTION':
            from .search.profile_shape import CONFIG_ID, KEY
            if KEY in body or CATALOG_INDEX in body or VERIFIED_CATALOG in body:
                config_id = CONFIG_ID
        body_hash = digest(body)
        connection.execute('''INSERT INTO m02_configuration_versions
            (project_id,kind,config_id,version,body,body_sha256) VALUES(%s,%s,%s,%s,%s,%s)''',
            (project_id, kind, config_id, revision, Jsonb(body), body_hash))
        refs[kind] = {'kind': kind, 'id': config_id, 'version': revision,
            'sha256': body_hash, 'serialization': SERIALIZATION}
    status = 'DISABLED' if profiles == DEFAULTS else 'ENABLED'
    changed = connection.execute('''UPDATE m02_authority_heads SET configuration_revision=%s,active_refs=%s,status=%s
        WHERE project_id=%s AND configuration_revision=%s''', (revision, Jsonb(refs), status, project_id, expected_revision))
    if changed.rowcount != 1:
        fail('STALE_CONFIGURATION', 'Configuration activation lost its expected revision.', 409)
    generation = _advance(connection, project_id, 'CONFIGURATION_ACTIVATED', {'scope': 'PROJECT', 'configurationRevision': revision})
    return _receipt(connection, project_id, command_id, command_hash,
        {'format': 'M02_PROFILE_ACTIVATION_RECEIPT_V1', 'commandId': command_id, 'projectId': project_id,
         'configurationRevision': revision, 'refs': refs, 'status': status,
         'restoreGeneration': guard['restoreGeneration'], 'producerGeneration': generation})


def _advance(connection, project_id, kind, scope):
    generation = connection.execute('''UPDATE m02_collection_heads SET revision=revision+1,
        producer_generation=producer_generation+1 WHERE project_id=%s RETURNING producer_generation''',
        (project_id,)).fetchone()[0]
    body = {'format': 'M02_AUTHORITY_EVENT_V1', 'kind': kind, 'projectId': project_id,
        'producerGeneration': generation, 'affectedScope': scope}
    connection.execute('''INSERT INTO m02_http_authority_events(project_id,generation,body,body_sha256)
        VALUES(%s,%s,%s,%s)''', (project_id, generation, Jsonb(body), digest(body)))
    return generation


def _set_version(connection, project_id, body, expected_revision, command_id, *, source):
    body = validate_source_decision(body) if source else validate_grant(body)
    authority, guard = _lock(connection, project_id)
    kind = 'SOURCE_DECISION' if source else 'ACCESS_GRANT'
    command_id, command_hash, previous = _command(connection, project_id, command_id, kind,
        {'body': body, 'expectedRevision': expected_revision})
    if previous:
        return previous
    if not strict_integer(expected_revision) or authority[1] != expected_revision:
        fail('STALE_SOURCE_AUTHORITY', 'Source authority revision changed.', 409)
    table, identity, key = ('source', 'source_id', 'sourceId') if source else ('access', 'grant_id', 'grantId')
    head = connection.execute(f'''SELECT version FROM m02_http_{table}_heads
        WHERE project_id=%s AND {identity}=%s FOR UPDATE''', (project_id, body[key])).fetchone()
    if body['version'] != (head[0] + 1 if head else 1):
        fail('STALE_SOURCE_VERSION', 'Expected the next immutable decision version.', 409)
    connection.execute(f'''INSERT INTO m02_http_{table}_versions
        (project_id,{identity},version,body,body_sha256) VALUES(%s,%s,%s,%s,%s)''',
        (project_id, body[key], body['version'], Jsonb(body), digest(body)))
    connection.execute(f'''INSERT INTO m02_http_{table}_heads(project_id,{identity},version) VALUES(%s,%s,%s)
        ON CONFLICT(project_id,{identity}) DO UPDATE SET version=EXCLUDED.version''',
        (project_id, body[key], body['version']))
    changed = connection.execute('''UPDATE m02_authority_heads SET grant_revision=grant_revision+1
        WHERE project_id=%s AND grant_revision=%s''', (project_id, expected_revision))
    if changed.rowcount != 1:
        fail('STALE_SOURCE_AUTHORITY', 'Source authority head changed.', 409)
    generation = _advance(connection, project_id, kind + ('_REVOKED' if body['revoked'] else '_RECORDED'),
        {k: body[k] for k in ('manufacturer', 'origin', 'pathPrefix', 'resourceId')})
    return _receipt(connection, project_id, command_id, command_hash,
        {'format': 'M02_SOURCE_AUTHORITY_RECEIPT_V1', 'commandId': command_id, 'projectId': project_id,
         'kind': kind, key: body[key], 'version': body['version'], 'sha256': digest(body),
         'grantRevision': expected_revision + 1, 'restoreGeneration': guard['restoreGeneration'],
         'producerGeneration': generation})


def set_access_grant(connection, project_id, body, *, expected_revision, command_id):
    return _set_version(connection, project_id, body, expected_revision, command_id, source=False)


def set_source_decision(connection, project_id, body, *, expected_revision, command_id):
    return _set_version(connection, project_id, body, expected_revision, command_id, source=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Owner-only M02 immutable HTTP profile activation')
    parser.add_argument('--database-url', required=True)
    parser.add_argument('--project', required=True)
    parser.add_argument('--configuration', type=Path, required=True)
    parser.add_argument('--expected-revision', type=int, required=True)
    parser.add_argument('--command-id', required=True)
    arguments = parser.parse_args(argv)
    profiles = decode_profiles(arguments.configuration.read_bytes())
    import psycopg
    import json
    from .catalog_profile_shape import KEY as VERIFIED_CATALOG
    from .search.catalog_index_shape import KEY as CATALOG_INDEX
    from .search.profile_shape import KEY

    archive_errors = {
        KEY: 'INVALID_INSTALLED_SEARCH_PASSPORT',
        CATALOG_INDEX: 'INVALID_SITEMAP_CATALOG_INDEX',
        VERIFIED_CATALOG: 'INVALID_VERIFIED_CATALOG',
    }
    archive_error = next((code for key, code in archive_errors.items()
                          if key in profiles['COLLECTION']), None)
    blobs = None
    if archive_error:
        # The archive is installation configuration, never a profile/request
        # path. This command only opens an already bound storage root.
        from product_mvp.config import Settings
        from .blobs import BlobStore
        import os
        settings = Settings(_env_file=None, database_url=arguments.database_url)
        root = settings.collection_storage_root
        if not root.is_dir() or profiles['EXECUTOR']['storageRootId'] != settings.collection_storage_root_id:
            fail(archive_error, 'An existing installation-bound archive is required.')
        blobs = BlobStore(root)
        try:
            descriptor = os.open(root / 'storage-root-id', os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
            with os.fdopen(descriptor, 'rb') as stream:
                if stream.read(129) != settings.collection_storage_root_id.encode('ascii'):
                    fail(archive_error, 'An existing installation-bound archive is required.')
        except OSError:
            fail(archive_error, 'An existing installation-bound archive is required.')
    with psycopg.connect(arguments.database_url, connect_timeout=5) as connection:
        receipt = install_profiles(connection, arguments.project, profiles,
            expected_revision=arguments.expected_revision, command_id=arguments.command_id, blob_store=blobs)
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == '__main__':
    main()
