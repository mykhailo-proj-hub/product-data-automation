"""Acquisition of stock retained evidence by association, without HTTP accounting."""
from urllib.parse import urlsplit
from hashlib import sha256

from psycopg.types.json import Jsonb

from . import contracts as c
from .discovery_store import scope
from .exact_url import checked_source_policy
from .profiles import retained_capture_age
from .retained_capture_reuse import CLASSES, FORMAT, binding, eligible_capture, require_binding
from .sources import utc


class RetainedCaptureStore:
    def _retained_original(self, db, project, request, work, locked, ref, *, purpose='DISPATCH', resolved=None):
        if urlsplit(work['origin']).hostname not in checked_source_policy(db, project, request)['officialDomains']:
            c.fail('PRIOR_CAPTURE_NOT_REUSABLE', 'The frozen source policy does not authorize the retained origin.', 409)
        prior = self.resolve_prior_capture(db, project, request, work, ref, locked,
                                          purpose=purpose, retained=True, resolved=resolved)
        profile_ref = prior['request']['executorProfileRef']
        row = db.execute('''SELECT body,body_sha256 FROM m02_configuration_versions
            WHERE project_id=%s AND kind='EXECUTOR' AND config_id=%s AND version=%s''',
            (project, profile_ref['id'], profile_ref['version'])).fetchone()
        if (not row or c.digest(row[0]) != row[1] or row[1] != profile_ref['sha256']
                or row[0].get('storageRootId') != locked[2]['bodies']['EXECUTOR']['storageRootId']):
            c.fail('PRIOR_CAPTURE_NOT_REUSABLE', 'Original capture belongs to a different evidence store.', 409)
        return prior

    def inspect_retained_original(self, project, candidate):
        request, work = candidate['request'], candidate['work']
        if work['materialClass'] not in CLASSES or not candidate['parents'] or candidate.get('forceFullGet'):
            return None
        with self.connect() as db:
            locked = self._lock(db, project)
            maximum_age = retained_capture_age(locked[2]['bodies']['FRESHNESS'])
            if maximum_age is None:
                return None
            exact_hash = sha256(self._exact_url(db, project, request, work).encode()).hexdigest()
            row = db.execute('''SELECT capture_id,body_sha256 FROM m02_http_captures
                WHERE project_id=%s AND request_id<>%s AND body->'requestedAddress'->>'exactSha256'=%s
                ORDER BY body->>'acquiredAt' DESC,capture_id DESC LIMIT 1''',
                (project, request['requestId'], exact_hash)).fetchone()
            if not row:
                return None
            try:
                prior = self._retained_original(db, project, request, work, locked,
                                                {'captureId': str(row[0]), 'sha256': row[1]})
                if eligible_capture(prior['body'], work, request, address=exact_hash,
                                    accepted_at=locked[4], maximum_age=maximum_age):
                    return prior
            except c.CollectionError as error:
                if error.code not in {'PRIOR_CAPTURE_NOT_REUSABLE', 'M02_INTEGRITY_RECONCILIATION_REQUIRED'}:
                    raise
            return None

    def record_retained_capture(self, project, candidate, prior, robots, *, verified_body_ref):
        request, work = candidate['request'], candidate['work']
        with self.connect() as db:
            locked = self._lock(db, project)
            row, _ = self._work(db, project, request, work['workId'])
            if row[0] != work or row[1] not in {'QUEUED', 'WAITING_DEPENDENCY'} or row[3] or row[4]:
                return None
            if self._preflight_history(db, project, request, work['workId']):
                return None
            maximum_age = retained_capture_age(locked[2]['bodies']['FRESHNESS'])
            if maximum_age is None:
                return None
            ref = {'captureId': prior['captureId'], 'sha256': prior['sha256']}
            original = self._retained_original(db, project, request, work, locked, ref)
            if original != prior or not eligible_capture(original['body'], work, request,
                    address=sha256(self._exact_url(db, project, request, work).encode()).hexdigest(),
                    accepted_at=locked[4], maximum_age=maximum_age):
                return None
            if not self._retained_robots(db, project, request, work, robots, locked):
                return None
            access, = original['currentGrantRefs']
            if access != candidate['access'] or verified_body_ref != (
                    original['body'].get('decodedBlob') or original['body']['rawBlob']):
                return None
            body = binding(request, work, original, access, robots, accepted_at=locked[4], maximum_age=maximum_age)
            use_id = c.digest(body)
            db.execute('''INSERT INTO m02_material_uses
                (project_id,request_id,request_version,use_id,work_id,body,body_sha256)
                VALUES(%s,%s,%s,%s,%s,%s,%s)''',
                (*scope(project, request), use_id, work['workId'], Jsonb(body), use_id))
            db.execute("""UPDATE m02_work_items SET state='SUCCEEDED',reason='RETAINED_CAPTURE_REUSED',revision=revision+1
                WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s""",
                (*scope(project, request), work['workId']))
            self.mark_discovery_pending(db, project, request, work, original['body'])
            self._event(db, project, request, 'RETAINED_CAPTURE_REUSED', {'useId':use_id}, work_id=work['workId'])
            return use_id

    def _retained_robots(self, db, project, request, work, proofs, locked):
        expected = []
        for parent in work['parents']:
            capture = self._capture(db, project, request, parent)
            parent_row, _ = self._work(db, project, request, parent)
            if (capture is None or parent_row[0]['stage'] != 'ROBOTS'
                    or parent_row[0]['origin'] != work['origin']
                    or capture['body']['grantRef'] != self._access(db, project, request, parent_row[0], locked[4])):
                return False
            expected.append({'captureSha256': capture['sha256'],
                             'urlSha256': work['addressRef']['exactSha256'], 'allowed': True})
        return bool(expected) and expected == proofs

    def read_retained_association(self, db, project, request, work, locked, *, capture_id=None,
                                  purpose='PUBLICATION', sealed_review=False, resolved=None):
        rows = db.execute('''SELECT use_id,body,body_sha256 FROM m02_material_uses
            WHERE project_id=%s AND request_id=%s AND request_version=%s AND work_id=%s AND body->>'format'=%s''',
            (*scope(project, request), work['workId'], FORMAT)).fetchall()
        if not rows:
            return None
        if len(rows) != 1:
            c.fail('RETAINED_CAPTURE_USE_INVALID', 'Current work has ambiguous retained capture lineage.', 503)
        identity, body, checksum = rows[0]
        if c.digest(body) != checksum or identity != checksum:
            c.fail('RETAINED_CAPTURE_USE_INVALID', 'Retained capture use failed its integrity check.', 503)
        if capture_id is not None and body['originalCaptureRef']['captureId'] != capture_id:
            c.fail('RETAINED_CAPTURE_USE_INVALID', 'Retained capture use refers to different bytes.', 503)
        if sealed_review:
            if purpose != 'PRODUCER_READ' or not utc(request['createdAt']) <= utc(body['acceptedAt']) <= utc(locked[4]):
                c.fail('RETAINED_CAPTURE_USE_INVALID', 'Invalid retained-use review timestamp.', 503)
            locked = (*locked[:4], body['acceptedAt'])
        original = self._retained_original(db, project, request, work, locked, body['originalCaptureRef'],
                                           purpose=purpose, resolved=resolved)
        record = {'identity': identity, 'body': body, 'sha256': checksum, 'originalWorkId': original['workId']}
        proof = require_binding(record, original, request, work)
        if (proof['maximumAgeSeconds'] != retained_capture_age(locked[2]['bodies']['FRESHNESS'])
                or [proof['access']] != original['currentGrantRefs']
                or not self._retained_robots(db, project, request, work, proof['robots'], locked)):
            c.fail('RETAINED_CAPTURE_USE_INVALID', 'Retained capture use is outside current source authority.', 409)
        return {**original, 'workId': work['workId'], 'retainedUse': record}
