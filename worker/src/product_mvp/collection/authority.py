"""Trusted installation-owned policy registry; no operator configuration API."""
from .contracts import SERIALIZATION, digest, fail

DEFAULTS = {
    'COLLECTION': {'format': 'M02_COLLECTION_POLICY_V1', 'methods': [], 'goalMappingVersion': 1,
        'sourceDiscovery': 'UNAVAILABLE', 'productionDispatch': False},
    'RESOURCE': {'format': 'M02_DISABLED_RESOURCE_PROFILE_V1', 'maxRows': 2000,
        'networkRequests': 0, 'browserContexts': 0, 'ocrProcesses': 0, 'paidCalls': 0,
        'logicalAttempts': 3, 'requestWallSeconds': 86400, 'rowWallSeconds': 1800,
        'rowActiveSeconds': 600, 'finalizationSeconds': 60, 'redirects': 5,
        'retryPausesSeconds': [5, 20], 'productionCapable': False},
    'FRESHNESS': {'format': 'M02_FRESHNESS_POLICY_V1', 'requireCurrentProducer': True,
        'requireCurrentGrants': True, 'cacheReuse': False},
    'EXECUTOR': {'format': 'M02_EXECUTOR_PROFILE_V1', 'executor': 'DISABLED',
        'enabled': False, 'productionDispatch': False, 'productionPublication': False},
}


class CollectionAuthority:
    def read_locked(self, connection, project_id):
        row = connection.execute('''SELECT configuration_revision,grant_revision,active_refs,status
            FROM m02_authority_heads WHERE project_id=%s FOR SHARE''', (project_id,)).fetchone()
        if not row:
            fail('CONFIGURATION_UNAVAILABLE', 'Trusted collection configuration is unavailable.', 503)
        refs, bodies = row[2], {}
        if set(refs) != set(DEFAULTS):
            fail('CORRUPT_CONFIGURATION', 'Trusted policy references are incomplete.', 503)
        for kind in sorted(refs):
            ref = refs[kind]
            if not isinstance(ref, dict) or set(ref) != {'kind', 'id', 'version', 'sha256', 'serialization'} or ref['kind'] != kind:
                fail('CORRUPT_CONFIGURATION', 'Trusted policy reference has an invalid shape.', 503)
            value = connection.execute('''SELECT body,body_sha256 FROM m02_configuration_versions
                WHERE project_id=%s AND kind=%s AND config_id=%s AND version=%s FOR SHARE''',
                (project_id, kind, ref['id'], ref['version'])).fetchone()
            if not value or digest(value[0]) != value[1] or value[1] != ref['sha256']:
                fail('CORRUPT_CONFIGURATION', 'Trusted configuration object failed verification.', 503)
            if value[0] != DEFAULTS[kind]:
                fail('UNSUPPORTED_CONFIGURATION', 'This binary supports only its complete finite disabled profile.', 503)
            bodies[kind] = value[0]
        # This release has no resource ledger/package closure. Administrative
        # profile changes cannot enable a production backend in this binary.
        return {'configurationRevision': row[0], 'grantRevision': row[1],
                'refs': refs, 'bodies': bodies, 'status': row[3], 'grantRefs': [],
                'productionDispatch': False, 'productionPublication': False}


def embedded_ref(kind, path, version, body):
    return {'kind': kind, 'id': 'embedded:' + path, 'version': version,
            'sha256': digest(body), 'serialization': SERIALIZATION}
