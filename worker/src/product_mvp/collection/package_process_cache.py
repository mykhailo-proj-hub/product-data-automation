"""Verified immutable bodies from package revisions, scoped to a local database epoch."""
from collections import OrderedDict
from sys import getsizeof
from threading import Lock

from . import contracts as c


MAX_ENTRIES = 2
MAX_JSON_BYTES = 32 * 1024**2
MAX_RESIDENT_BYTES = 192 * 1024**2


def _resident_bytes(value):
    size = getsizeof(value)
    if isinstance(value, dict):
        return size + sum(_resident_bytes(key) + _resident_bytes(item) for key, item in value.items())
    if isinstance(value, list):
        return size + sum(_resident_bytes(item) for item in value)
    return size


class VerifiedPackages:
    """Share only private bodies; callers must copy before exposing them."""

    def __init__(self):
        self._lock = Lock()
        self._epoch = None
        self._entries = OrderedDict()

    def load(self, connection, generation, binding):
        # The caller obtained all five columns from its current SQL snapshot.
        info = connection.info
        epoch = (info.host, info.port, info.dbname, generation)
        with self._lock:
            if self._epoch != epoch:
                self._epoch = epoch
                self._entries.clear()
            entry = self._entries.get(binding)
            if entry is not None:
                self._entries.move_to_end(binding)
                return entry[:2]

        row = connection.execute('''SELECT body,octet_length(body::text) FROM m02_package_revisions
            WHERE project_id=%s AND package_id=%s AND revision=%s AND fingerprint=%s AND content_sha256=%s''',
            binding).fetchone()
        if not row:
            raise ValueError('Exact package revision is unavailable')
        body, encoded = row
        project, package_id, revision, fingerprint, content_sha = binding
        if (not isinstance(body, dict) or body.get('projectId') != project
                or body.get('packageId') != str(package_id) or body.get('revision') != revision
                or body.get('fingerprint') != fingerprint or body.get('contentSha256') != content_sha):
            raise ValueError('Package body disagrees with SQL identity')
        digests = (c.digest({key: value for key, value in body.items() if key != 'fingerprint'}),
                   c.digest(body['content']))
        if digests != (fingerprint, content_sha):
            raise ValueError('Package body failed digest verification')
        if encoded > MAX_JSON_BYTES:
            return body, digests
        resident = _resident_bytes(body)
        if resident > MAX_RESIDENT_BYTES:
            return body, digests
        with self._lock:
            if self._epoch == epoch:
                self._entries[binding] = body, digests, encoded, resident
                self._entries.move_to_end(binding)
                while (len(self._entries) > MAX_ENTRIES
                       or sum(entry[2] for entry in self._entries.values()) > MAX_JSON_BYTES
                       or sum(entry[3] for entry in self._entries.values()) > MAX_RESIDENT_BYTES):
                    self._entries.popitem(last=False)
        return body, digests


VERIFIED_PACKAGES = VerifiedPackages()
