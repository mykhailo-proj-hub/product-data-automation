"""Immutable run-bound collection handoff. No HTTP in read-model verification."""
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json

from psycopg.types.json import Jsonb

from product_mvp.fields.accessories.collection import CollectionScope, VERSION as COLLECTION_VERSION, valid_pdf_budget
from product_mvp.fields.box_qty import digest
from product_mvp.fields.accessories.collection_binding import _field_key, _row_binding, current_collection_gate

VERSION = 'ACCESSORIES_RUNTIME_V1'


def _policy_material(policy):
    # ProjectContext omits optional empty ownership/market settings in signed
    # legacy payloads. Pydantic's display model restores these defaults.
    if not isinstance(policy, dict):
        return policy
    result = dict(policy)
    if result.get('manufacturerOwnership') == []:
        result.pop('manufacturerOwnership')
    if result.get('accessoriesMarket') is None:
        result.pop('accessoriesMarket', None)
    return result


def authorized_scope(*, run_id, row_id, context_sha256, part_number, columns, cells, context_fields):
    """Position and approved policy are authoritative, not column presence alone."""
    columns = [c for c in columns if c.get('fieldName') == 'Accessories']
    rules = [f for f in context_fields if f.get('name') == 'Accessories']
    if len(columns) != 1 or len(rules) != 1 or rules[0].get('automation') != 'S':
        return None
    column = columns[0]
    if (column.get('selection') != 'yes' or column.get('immutable') is not False
            or column.get('canPropose') is not True or column.get('automation') != 'S'):
        return None
    matches = [c for c in cells if c.get('columnIndex') == column['columnIndex']]
    if len(matches) != 1 or matches[0].get('value') not in ('', None) or matches[0].get('valueType') not in (None, 'blank'):
        return None
    return CollectionScope(run_id, row_id, context_sha256, part_number, True, 'FILL_BLANK',
                           matches[0].get('value'), 'EXACT')


def load_authorization(connection, row_run_id):
    record = connection.execute('''
        SELECT run.id, run.project_id, run.input_snapshot_id, context.context_sha256,
               context.context_payload, row.part_number, row.input_snapshot
        FROM adapter_row_runs rr JOIN adapter_runs run ON run.id=rr.adapter_run_id
        JOIN project_context_versions context ON context.id=run.project_context_version_id
        JOIN product_rows row ON row.id=rr.product_row_id
        WHERE rr.id=%s AND rr.status='RUNNING' AND run.status='RUNNING'
    ''', (row_run_id,)).fetchone()
    if record is None:
        raise ValueError('COLLECTION_REQUIRES_RUNNING_ROW')
    columns = connection.execute('''SELECT column_index, canonical_field, selection_mode,
        automation_mode, can_propose, immutable FROM project_fields
        WHERE input_snapshot_id=%s ORDER BY column_index''', (record[2],)).fetchall()
    columns = [dict(zip(('columnIndex', 'fieldName', 'selection', 'automation', 'canPropose', 'immutable'), c)) for c in columns]
    scope = authorized_scope(run_id=f'{record[1]}-runtime-{record[0]}', row_id=f'runtime-row-{row_run_id}',
        context_sha256=record[3], part_number=record[5], columns=columns,
        cells=record[6].get('cells', []), context_fields=record[4].get('fields', []))
    return scope, record[4]['sourcePolicy'], int(record[2])


def seal_collection(result, *, scope, source_policy, input_snapshot_id, primary):
    fields = result['row']['fields']
    manifest = result['manifest']
    binding = manifest.get('binding', {})
    if (not valid_pdf_budget(manifest, fields)
            or binding.get('scope') != asdict(scope) or binding.get('sourcePolicy') != source_policy
            or binding.get('seedUrl') != primary.final_url or binding.get('seedSha256') != primary.sha256
            or manifest.get('evidenceFingerprint') != digest(fields)
            or manifest.get('bindingSha256') != digest(binding)
            or manifest.get('manifestSha256') != digest({k: v for k, v in manifest.items() if k != 'manifestSha256'})):
        raise ValueError('COLLECTION_RESULT_BINDING_INVALID')
    return deepcopy({'version': VERSION, 'scope': asdict(scope), 'inputSnapshotId': input_snapshot_id,
        'sourcePolicy': source_policy, 'seedUrl': primary.final_url, 'seedSha256': primary.sha256,
        'manifest': manifest, 'fields': fields})


def persist_collection(connection, *, row_run_id, job_id, payload):
    # Caller holds/rechecks row lease. The trigger independently checks run/job scope.
    previous = connection.execute('SELECT payload, payload_sha256 FROM runtime_accessories_collections WHERE adapter_row_run_id=%s',
                                  (row_run_id,)).fetchone()
    if previous:
        if previous[0] != payload or previous[1] != digest(payload):
            raise ValueError('IMMUTABLE_COLLECTION_CHANGED_REQUIRES_NEW_RUN')
        return False
    connection.execute('''INSERT INTO runtime_accessories_collections
        (adapter_row_run_id, created_by_job_run_id, payload, payload_sha256)
        VALUES (%s,%s,%s,%s)''', (row_run_id, job_id, Jsonb(payload), digest(payload)))
    return True


def load_run_collections(connection, adapter_run_id):
    """Short DB read; archival I/O and reparse happen after transaction end."""
    return connection.execute('''SELECT capture.adapter_row_run_id, row.part_number, capture.payload, capture.payload_sha256
        FROM runtime_accessories_collections capture
        JOIN adapter_row_runs rr ON rr.id=capture.adapter_row_run_id
        JOIN product_rows row ON row.id=rr.product_row_id
        WHERE rr.adapter_run_id=%s ORDER BY rr.id''', (adapter_run_id,)).fetchall()


def hydrate_run_cache(records, *, scope, source_policy, input_snapshot_id, storage_root, cache, now=None):
    from product_mvp.evidence.archive import SourceArchive, ArchiveIntegrityError
    from product_mvp.fields.accessories.resolver import verify_captures
    from product_mvp.fields.accessories.collection import CollectionPolicy
    from product_mvp.fields.accessories.search import verify_discovery
    if cache.run_id != scope.run_id:
        raise ValueError('DURABLE_CACHE_RUN_MISMATCH')
    archive = SourceArchive(storage_root / 'raw/merrill-runtime')
    clock = now or datetime.now(timezone.utc)
    for row_id, part, payload, payload_sha in records:
        event = {'rowId': f'runtime-row-{row_id}', 'captureSha256': payload_sha, 'status': 'CACHE_CAPTURE_REJECTED', 'seeded': 0}
        try:
            binding = payload['scope']
            if (payload_sha != digest(payload) or payload.get('version') != VERSION
                    or binding['run_id'] != scope.run_id or binding['row_id'] != event['rowId']
                    or binding['part_number'] != part or binding['context_sha256'] != scope.context_sha256
                    or payload['inputSnapshotId'] != input_snapshot_id or payload['sourcePolicy'] != source_policy):
                raise ValueError('DURABLE_CACHE_SCOPE_CHANGED')
            if not valid_pdf_budget(payload['manifest'], payload['fields']):
                raise ValueError('DURABLE_CACHE_BUDGET_INVALID')
            checked = verify_captures({'partNumber': part, 'fields': payload['fields']}, source_policy, storage_root)
            if not checked or not all(c['verified'] for c in checked) or not verify_discovery(payload, storage_root):
                raise ValueError('DURABLE_CACHE_CAPTURE_UNVERIFIED')
            from product_mvp.fields.accessories.render_handoff import archive_refs
            refs = archive_refs(payload['fields'], payload['manifest'])
            # Browser DOM is not an HTTP cache response. Only verified raw bytes
            # may seed another row; its browser applicability must be rechecked.
            documents = [SourceArchive(storage_root / root).read(ref, max_bytes=CollectionPolicy().pdf_bytes)
                         for root, ref in refs if root in {'raw/merrill-runtime', 'media/merrill-runtime'}]
            event['seeded'] = sum(cache.seed(doc, source_policy=source_policy, now=clock,
                freshness_seconds=CollectionPolicy().freshness_seconds) for doc in documents)
            event['status'] = 'CURRENT_BYTES_SEEDED' if event['seeded'] else 'NO_CURRENT_BYTES'
        except (OSError, ValueError, KeyError, TypeError, ArchiveIntegrityError) as exc:
            event['reason'] = type(exc).__name__
        cache.durable_trace.append(event)


def reuse_collection(capture, *, scope, source_policy, input_snapshot_id, primary, storage_root, now=None):
    """Restart reuse of an immutable same-run result, never of its approvals.

An expired or changed collection needs a new run. Do not mutate an existing
review revision or silently turn historical bytes into a current acquisition.
"""
    from product_mvp.fields.accessories.resolver import verify_captures
    payload = capture['payload']
    if capture['sha256'] != digest(payload) or payload.get('inputSnapshotId') != input_snapshot_id:
        raise ValueError('STORED_COLLECTION_INTEGRITY_FAILED')
    sealed = seal_collection({'row': {'fields': payload['fields']}, 'manifest': payload['manifest']},
        scope=scope, source_policy=source_policy, input_snapshot_id=input_snapshot_id, primary=primary)
    if sealed != payload:
        raise ValueError('STORED_COLLECTION_BINDING_CHANGED')
    row = {'partNumber': scope.part_number, 'fields': payload['fields']}
    checked = verify_captures(row, source_policy, storage_root)
    if not checked or not all(c['verified'] for c in checked):
        raise ValueError('STORED_COLLECTION_CAPTURE_INVALID')
    from product_mvp.fields.accessories.search import verify_discovery
    if not verify_discovery(payload, storage_root):
        raise ValueError('STORED_COLLECTION_DISCOVERY_INVALID')
    clock = now or datetime.now(timezone.utc)
    from product_mvp.fields.accessories.render_handoff import archive_refs
    refs = archive_refs(payload['fields'], payload['manifest'])
    for root, ref in refs:
        # verify_captures already bounded and validated this immutable path.
        path = storage_root / root / ref
        body = path.read_bytes()
        if sha256(body).hexdigest() != path.stem:
            raise ValueError('STORED_COLLECTION_MANIFEST_CHANGED')
        manifest = json.loads(body)
        captured_at = datetime.fromisoformat(manifest['fetched_at'].replace('Z', '+00:00'))
        if (captured_at.tzinfo is None or not 0 <= (clock-captured_at).total_seconds()
                <= payload['manifest']['policy']['freshness_seconds']):
            raise ValueError('STORED_COLLECTION_EXPIRED_REQUIRES_NEW_RUN')
    return deepcopy(payload)


def attach_collection(row, capture):
    row['accessoriesCollection'] = deepcopy(capture)
    fields = capture.get('payload', {}).get('fields', [])
    if not isinstance(fields, list):
        return  # Invalid envelope is retained for fail-closed verification.
    existing = {_field_key(f) for f in row['fields']}
    for field in fields:
        if isinstance(field, dict) and field.get('name') == 'Accessories' and _field_key(field) not in existing:
            row['fields'].append(deepcopy(field))
            existing.add(_field_key(field))


def collection_gate(report, row, storage_root=None):
    capture = row.get('accessoriesCollection')
    result = {'eligible': False, 'reason': 'COLLECTION_BINDING_INVALID',
              'captureSha256': digest(capture), 'rowSha256': digest(_row_binding(row))}
    try:
        payload = capture['payload']
        manifest = payload['manifest']
        scope = payload['scope']
        if (not valid_pdf_budget(manifest, payload['fields'])
                or capture['sha256'] != digest(payload) or payload['version'] != VERSION
                or manifest['version'] != COLLECTION_VERSION
                or manifest['manifestSha256'] != digest({k: v for k, v in manifest.items() if k != 'manifestSha256'})
                or manifest['bindingSha256'] != digest(manifest['binding'])
                or manifest['binding']['scope'] != scope
                or manifest['binding']['sourcePolicy'] != payload['sourcePolicy']
                or manifest['binding']['seedSha256'] != payload['seedSha256']
                or manifest['binding']['seedUrl'] != payload['seedUrl']
                or manifest['evidenceFingerprint'] != digest(payload['fields'])
                or scope['run_id'] != report['runId'] or scope['row_id'] != row['rowId']
                or scope['part_number'] != row['partNumber']
                or scope['context_sha256'] != report['context']['sha256']
                or payload['inputSnapshotId'] != report['inputSnapshotId']
                or _policy_material(payload['sourcePolicy']) != _policy_material(report.get('sourcePolicy'))
                or payload['seedSha256'] != row['sourceSha256']
                or scope['selected'] is not True or scope['action'] != 'FILL_BLANK'
                or scope['input_value'] not in ('', None)
                or row['inputAccessories'].get('value') != scope['input_value']
                or row['inputAccessories'].get('valueType') not in (None, 'blank')):
            return result
        current = {_field_key(f) for f in row['fields'] if f.get('name') == 'Accessories'}
        if not payload['fields'] or any(_field_key(f) not in current for f in payload['fields']):
            return result
        if not any(f.get('sourceSha256') == payload['seedSha256'] and f.get('sourceUrl') == payload['seedUrl'] for f in payload['fields']):
            return result
        if (manifest.get('discoveryCaptures') or manifest.get('recoveryResolutions')
                or any(t.get('status') == 'UNRESOLVED' or t.get('reason') == 'OFFICIAL_EXACT_SEARCH' for t in manifest.get('trace', []))):
            from product_mvp.fields.accessories.search import verify_discovery
            if storage_root is None or not verify_discovery(payload, storage_root):
                return {**result, 'reason': 'COLLECTION_DISCOVERY_UNVERIFIED'}
        if manifest['status'] != 'S_PROPOSAL_READY':
            return {**result, 'reason': 'COLLECTION_INCOMPLETE'}
        # Unused discovery hints are an explicit separate audit list. Every
        # pending item is unresolved, including new unknown future reasons.
        if manifest['pending'] != []:
            return {**result, 'reason': 'COLLECTION_PENDING_OBLIGATIONS'}
    except (KeyError, TypeError, ValueError, AttributeError):
        return result
    return {**result, 'eligible': True, 'reason': 'VERIFIED_COLLECTION_BINDING'}
