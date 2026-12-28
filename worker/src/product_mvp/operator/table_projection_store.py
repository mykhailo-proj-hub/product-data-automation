"""Detached display projections. No stored value grants command authority."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from contextlib import nullcontext
from dataclasses import replace

from product_mvp.fields.value_format import SHA
from product_mvp.operator.table_projection_contract import (
    ASSET_DTO_VERSION, CELL_DTO_VERSION, DTO_VERSION, RESULT_DTO_VERSION, ProjectedTable, UnprovableTableProjection,
)

READINESS_RESULT = {'canCreate': False, 'reason': 'READINESS_NOT_REQUESTED'}


def display_bytes(value):
    """Preserve stock insertion order, value kinds and Unicode exactly."""
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _require(condition):
    if not condition:
        raise UnprovableTableProjection('TABLE_PROJECTION_UNPROVABLE')


def _aware(value):
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


def _live(expiry, now):
    return _aware(now) and (expiry is None or (_aware(expiry) and now < expiry))


def _bytes(value):
    return bytes(value) if isinstance(value, (bytes, bytearray, memoryview)) else value


def _validate_payload(value, *, exported=False):
    _require(isinstance(value, dict))
    keys = ['projectId', 'projectName', 'columns', 'decisionsLeft', 'decisionsTotal', 'rows', 'result']
    _require(list(value) in (keys, keys + ['selection']))
    _require(isinstance(value['projectId'], str) and bool(value['projectId'])
        and isinstance(value['projectName'], str))
    _require(isinstance(value['columns'], list) and all(isinstance(c, str) for c in value['columns'])
        and len(set(value['columns'])) == len(value['columns']))
    _require(all(type(value[k]) is int and value[k] >= 0 for k in ('decisionsLeft', 'decisionsTotal'))
        and value['decisionsLeft'] <= value['decisionsTotal'])
    if exported:
        _require(isinstance(value['result'], dict) and type(value['result'].get('canCreate')) is bool
            and isinstance(value['result'].get('reason'), (str, type(None))))
    else:
        _require(isinstance(value['result'], dict) and value['result'].get('canCreate') is False
            and value['result'].get('reason') in {'READINESS_NOT_REQUESTED', 'ROW_REVIEW_REQUIRED', 'COLLECTION_RUNNING'})
    _require('selection' not in value or isinstance(value['selection'], dict))
    _require(isinstance(value['rows'], list))
    ids = set()
    for row in value['rows']:
        _require(isinstance(row, dict) and isinstance(row.get('rowId'), (str, int))
            and not isinstance(row.get('rowId'), bool) and row['rowId'] not in ids
            and isinstance(row.get('part'), str) and type(row.get('sourceRow')) is int
            and row.get('rowState') in {'ready', 'needsDecision', 'collecting', 'notFound', 'leftEmpty', 'excludedCopy'}
            and isinstance(row.get('cells'), list)
            and type(row.get('canMarkNotFound')) is bool and type(row.get('canLeaveEmpty')) is bool
            and 'runtimeRunId' in row)
        ids.add(row['rowId'])
        if row['rowState'] in {'notFound', 'leftEmpty', 'excludedCopy'}:
            _require(row['cells'] == [])
        else:
            _require([c.get('field') for c in row['cells'] if isinstance(c, dict)] == value['columns'])
        for cell in row['cells']:
            _require(isinstance(cell, dict) and isinstance(cell.get('display'), str)
                and cell.get('state') in {'auto', 'done', 'decide', 'conflict', 'empty'}
                and 'revision' in cell)
        if 'blocker' in row:
            _require(row['blocker'] in {'EVIDENCE_CONFLICT', 'ROW_BLOCKED'})
    cells = [c for row in value['rows'] for c in row['cells']]
    row_decisions = sum(row['rowState'] == 'needsDecision'
        and not any(c['state'] in {'decide', 'conflict'} for c in row['cells']) for row in value['rows'])
    _require(value['decisionsLeft'] == row_decisions + sum(c['state'] in {'decide', 'conflict'} for c in cells)
        and value['decisionsTotal'] == row_decisions + sum(c['state'] in {'decide', 'conflict', 'done'} for c in cells))
    expected_reason = ('ROW_REVIEW_REQUIRED' if row_decisions else 'COLLECTION_RUNNING'
        if any(row['rowState'] == 'collecting' for row in value['rows']) else 'READINESS_NOT_REQUESTED')
    _require(exported or value['result'] == {'canCreate': False, 'reason': expected_reason})
    by_id = {r['rowId']: r for r in value['rows']}
    pages = {r['rowId']: i // 50 + 1 for i, r in enumerate(value['rows'])}
    for row in value['rows']:
        if row['rowState'] == 'excludedCopy':
            original = by_id.get(row.get('copyOfRowId'))
            _require(original is not None and original['rowState'] != 'excludedCopy'
                and row['canMarkNotFound'] is False and row['canLeaveEmpty'] is False
                and row.get('copyOfSourceRow') == original['sourceRow']
                and row.get('copyOfPage') == pages[original['rowId']]
                and isinstance(row.get('copyProof'), dict) and bool(row['copyProof']))
    return value


def cell_token(token, row_id):
    key = hashlib.sha256(display_bytes([CELL_DTO_VERSION, token.projection_key.hex(), row_id])).digest()
    return replace(token, projection_key=key)


def asset_token(token):
    key = hashlib.sha256(display_bytes([ASSET_DTO_VERSION, token.projection_key.hex()])).digest()
    return replace(token, projection_key=key)


_ASSET_FIELDS = ('sha256', 'byteSize', 'mimeType', 'filename')


def _asset_record_valid(record):
    return (isinstance(record, dict) and list(record) == list(_ASSET_FIELDS)
        and all(isinstance(record[key], str) for key in ('sha256', 'mimeType', 'filename'))
        and type(record['byteSize']) is int)


def _validate_asset_index(value, scope):
    _require(isinstance(value, dict) and list(value) == ['projectId', 'runtimeRunId', 'reviewRevision', 'assets']
        and value['projectId'] == scope.project_id and value['runtimeRunId'] == scope.requested_runtime_id
        and isinstance(value['reviewRevision'], str) and SHA.fullmatch(value['reviewRevision'])
        and isinstance(value['assets'], dict)
        and all(SHA.fullmatch(key) and _asset_record_valid(record) for key, record in value['assets'].items()))
    return value


def make_asset_index(report, token):
    from product_mvp.web.operator.media import PreviewAssetNotFound, select_preview_asset

    scope = token.scope
    _require(report['runId'] == scope.requested_runtime_id)
    records = {}
    for target_key in report['reviewTargets']:
        try:
            asset = select_preview_asset(report, target_key)
        except PreviewAssetNotFound:
            continue
        if isinstance(asset, dict) and all(field in asset for field in _ASSET_FIELDS):
            record = {field: asset[field] for field in _ASSET_FIELDS}
            if _asset_record_valid(record):
                records[target_key] = record
    value = {'projectId': report['projectId'], 'runtimeRunId': report['runId'],
             'reviewRevision': report['reviewRevision'], 'assets': records}
    payload = display_bytes(_validate_asset_index(value, scope))
    _require(len(payload) <= 2 * 1024 * 1024)
    return ProjectedTable(asset_token(token).projection_key, token.token_sha256, token.input_identity,
        ASSET_DTO_VERSION, payload, hashlib.sha256(payload).digest(), token.expiry,
        publication_sha256=token.publication_sha256)


def result_token(token):
    key = hashlib.sha256(display_bytes([RESULT_DTO_VERSION, token.projection_key.hex()])).digest()
    return replace(token, projection_key=key)


def _validate_result(value, scope):
    _require(isinstance(value, dict)
        and list(value) == ['projectId', 'runtimeRunId', 'parts', 'target', 'table']
        and value['projectId'] == scope.project_id and value['runtimeRunId'] == scope.requested_runtime_id
        and all(isinstance(value[key], dict) for key in ('parts', 'target', 'table')))
    parts, target = value['parts'], value['target']
    _require('asOf' not in parts and parts.get('projectId') == scope.project_id
        and parts.get('partCount') == 1 and len(parts['parts']) == 1
        and parts['parts'][0]['selection']['runtimeRunId'] == scope.requested_runtime_id)
    _require(list(target) == ['preparation', 'refusal', 'final']
        and target['preparation']['runtimeRunId'] == scope.requested_runtime_id
        and (target['refusal'] is None) == isinstance(target['final'], dict)
        and (target['preparation']['finalVersionRef'] is not None or target['refusal'] == 'FINAL_VERSION_REQUIRED'))
    _validate_payload(value['table'], exported=True)
    _require(value['table']['projectId'] == scope.project_id)
    return value


def make_result(value, token):
    payload = display_bytes(_validate_result(value, token.scope))
    _require(len(payload) <= 2 * 1024 * 1024)
    return ProjectedTable(result_token(token).projection_key, token.token_sha256, token.input_identity,
        RESULT_DTO_VERSION, payload, hashlib.sha256(payload).digest(), token.expiry,
        publication_sha256=token.publication_sha256)


def _validate_cell_pack(value, scope, row_id):
    from product_mvp.operator.row_state import FIELDS

    _require(isinstance(value, dict) and list(value) == ['projectId', 'runtimeRunId', 'rowId', 'cells']
        and value['projectId'] == scope.project_id and value['runtimeRunId'] == scope.requested_runtime_id
        and value['rowId'] == row_id and isinstance(value['cells'], dict) and bool(value['cells'])
        and value['cells'].keys() <= set(FIELDS))
    for field, detail in value['cells'].items():
        _require(isinstance(detail, dict) and isinstance(detail.get('cell'), dict)
            and detail['cell'].get('rowId') == row_id and detail['cell'].get('field') == field
            and 'revision' in detail['cell'] and isinstance(detail['cell']['revision'], (str, type(None)))
            and all(isinstance(detail.get(key), list) for key in ('candidates', 'actions', 'details'))
            and ('selection' not in detail or isinstance(detail['selection'], dict)))
    return value


def decode_projection(projection, *, scope=None, row_id=None, asset_index=False, result=False):
    version = (RESULT_DTO_VERSION if result else ASSET_DTO_VERSION if asset_index
               else DTO_VERSION if row_id is None else CELL_DTO_VERSION)
    _require(projection.dto_version == version and isinstance(projection.payload, bytes)
        and (version == DTO_VERSION or len(projection.payload) <= 2 * 1024 * 1024)
        and isinstance(projection.payload_sha256, bytes) and len(projection.payload_sha256) == 32
        and hashlib.sha256(projection.payload).digest() == projection.payload_sha256)
    try:
        value = json.loads(projection.payload.decode('utf-8'))
        _require(display_bytes(value) == projection.payload)
        if result:
            return _validate_result(value, scope)
        if asset_index:
            return _validate_asset_index(value, scope)
        return _validate_payload(value) if row_id is None else _validate_cell_pack(value, scope, row_id)
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError) as error:
        raise UnprovableTableProjection('TABLE_PROJECTION_DTO_INVALID') from error


def make_projection(report, token):
    from product_mvp.web.operator.read_models import table_projection
    value = _validate_payload(table_projection(report, result=dict(READINESS_RESULT)))
    _require(value['projectId'] == token.scope.project_id)
    payload = display_bytes(value)
    return ProjectedTable(token.projection_key, token.token_sha256, token.input_identity,
        DTO_VERSION, payload, hashlib.sha256(payload).digest(), token.expiry,
        publication_sha256=token.publication_sha256)


def make_cell_packs(report, token):
    from product_mvp.operator.row_state import columns
    from product_mvp.web.operator.read_models import cell_payload, project_row

    # The stock CELL view has no TABLE-only discharge of stale leave-empty rows.
    report = {key: value for key, value in report.items() if key != '_leftEmptyStaleResolvedRowIds'}
    packs = {}
    for row in report['rows']:
        if project_row(report, row)['rowState'] in {'notFound', 'leftEmpty', 'excludedCopy'}:
            continue
        row_id = row['rowId']
        cells = {field: cell_payload(report, row_id, field) for field in columns(report)}
        value = {'projectId': report['projectId'], 'runtimeRunId': token.scope.requested_runtime_id,
                 'rowId': row_id, 'cells': cells}
        payload = display_bytes(_validate_cell_pack(value, token.scope, row_id))
        _require(len(payload) <= 2 * 1024 * 1024)
        packs[row_id] = ProjectedTable(cell_token(token, row_id).projection_key, token.token_sha256,
            token.input_identity, CELL_DTO_VERSION, payload, hashlib.sha256(payload).digest(),
            token.expiry, publication_sha256=token.publication_sha256)
    return packs


def validate_token_connection(connection, token, *, now):
    """A token is useful only on the exact RR snapshot which captured it."""
    _require(token.connection is connection and _live(token.expiry, now)
        and _live(token.scrub_valid_until, now)
        and isinstance(token.scope.project_id, str) and bool(token.scope.project_id)
        and isinstance(token.projection_key, bytes) and len(token.projection_key) == 32
        and isinstance(token.token_sha256, bytes) and len(token.token_sha256) == 32
        and isinstance(token.input_identity, bytes) and bool(token.input_identity)
        and isinstance(token.snapshot, str) and bool(token.snapshot)
        and (token.publication_sha256 is None or (isinstance(token.publication_sha256, bytes)
             and len(token.publication_sha256) == 32 and
             (token.verified_for_publish is True or _aware(token.scrub_valid_until)))))
    vector = token.changes
    _require(all(type(v) is int and v >= 0 for v in (
        vector.project_count, vector.project_max_id, vector.global_count, vector.global_max_id)))
    state = connection.execute("SELECT current_setting('transaction_isolation'), "
        "pg_current_snapshot()::text, clock_timestamp()").fetchone()
    _require(state is not None and state[0] == 'repeatable read' and state[1] == token.snapshot
        and _live(token.expiry, state[2]) and _live(token.scrub_valid_until, state[2]))


def matches_token(projection, token):
    return (projection.projection_key == token.projection_key
        and projection.token_sha256 == token.token_sha256
        and projection.input_identity == token.input_identity and projection.expiry == token.expiry
        and projection.publication_sha256 == token.publication_sha256)


class PostgresProjectionRepository:
    """Use only caller-owned transactions; callers isolate optional SQL failures."""
    def read(self, connection, token, *, now, row_id=None, asset_index=False, result=False):
        try:
            validate_token_connection(connection, token, now=now)
            split = token.publication_sha256 is not None
            publication_column = ',publication_sha256' if split else ''
            leased = split and token.scrub_valid_until is not None
            lease_predicate = ' AND %s::timestamptz>clock_timestamp()' if leased else ''
            read_values = (token.projection_key, token.scrub_valid_until) if leased else (token.projection_key,)
            row = connection.execute(f"""SELECT project_id,input_identity,token_sha256,
                project_count,project_max_id,global_count,global_max_id,dto_version,
                expires_at,payload,payload_sha256{publication_column} FROM p1_shadow.table_projection
                WHERE projection_key=%s AND (expires_at IS NULL OR expires_at>clock_timestamp()){lease_predicate}""",
                read_values).fetchone()
            if row is None:
                return None
            vector = token.changes
            if (row[0] != token.scope.project_id or tuple(row[3:7]) != (
                    vector.project_count, vector.project_max_id, vector.global_count, vector.global_max_id)):
                return None
            projection = ProjectedTable(token.projection_key, _bytes(row[2]), _bytes(row[1]), row[7],
                _bytes(row[9]), _bytes(row[10]), row[8],
                publication_sha256=_bytes(row[11]) if publication_column else None)
            if not matches_token(projection, token):
                return None
            value = decode_projection(projection, scope=token.scope, row_id=row_id, asset_index=asset_index,
                                      result=result)
            if value['projectId'] != token.scope.project_id:
                return None
            if split:
                # Decode/hash time may consume the last of the transient lease.
                validate_token_connection(connection, token, now=now)
            return projection
        except (UnprovableTableProjection, ValueError, TypeError, KeyError, OverflowError):
            return None

    def publish(self, connection, projection, rechecked, *, now, row_id=None, asset_index=False, result=False):
        try:
            validate_token_connection(connection, rechecked, now=now)
            _require(rechecked.verified_for_publish is True and matches_token(projection, rechecked))
            value = decode_projection(projection, scope=rechecked.scope, row_id=row_id, asset_index=asset_index,
                                      result=result)
            _require(value['projectId'] == rechecked.scope.project_id)
            if rechecked.publication_sha256 is not None:
                validate_token_connection(connection, rechecked, now=now)
        except (UnprovableTableProjection, ValueError, TypeError, KeyError, OverflowError):
            return False
        vector = rechecked.changes
        split = rechecked.publication_sha256 is not None
        leased = split and rechecked.scrub_valid_until is not None
        publication_column = ',publication_sha256' if split else ''
        publication_value = ',%s' if split else ''
        publication_update = ',publication_sha256=EXCLUDED.publication_sha256' if split else ''
        # The conflict predicate executes after the row-lock wait; clock_timestamp
        # is deliberately live rather than the statement/transaction timestamp.
        insertion_predicate = '%s::timestamptz IS NULL OR %s::timestamptz>clock_timestamp()'
        conflict_predicate = ''
        if split:
            # Durable command-clock expiry guards every split write, even when
            # fresh full byte proof makes a positive scrub lease unnecessary.
            conflict_predicate = 'WHERE (%s::timestamptz IS NULL OR %s::timestamptz>clock_timestamp())'
            if leased:
                insertion_predicate = '(' + insertion_predicate + ') AND %s::timestamptz>clock_timestamp()'
                conflict_predicate += ' AND %s::timestamptz>clock_timestamp()'
        values = (projection.projection_key, rechecked.scope.project_id,
            projection.input_identity, projection.token_sha256, vector.project_count,
            vector.project_max_id, vector.global_count, vector.global_max_id, projection.dto_version,
            projection.expiry, projection.payload, projection.payload_sha256)
        if split:
            values += (projection.publication_sha256,)
        values += (projection.expiry, projection.expiry)
        if leased:
            values += (rechecked.scrub_valid_until,)
        if split:
            values += (projection.expiry, projection.expiry)
        if leased:
            values += (rechecked.scrub_valid_until,)
        try:
            # A final lease refusal must roll back any split write already issued.
            with (connection.transaction() if split else nullcontext()):
                row = connection.execute(f"""INSERT INTO p1_shadow.table_projection AS stored
                    (projection_key,project_id,input_identity,token_sha256,project_count,project_max_id,
                     global_count,global_max_id,dto_version,expires_at,payload,payload_sha256{publication_column})
                    SELECT %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s{publication_value}
                    WHERE {insertion_predicate}
                    ON CONFLICT (projection_key) DO UPDATE SET
                        project_id=EXCLUDED.project_id,input_identity=EXCLUDED.input_identity,
                        token_sha256=EXCLUDED.token_sha256,project_count=EXCLUDED.project_count,
                        project_max_id=EXCLUDED.project_max_id,global_count=EXCLUDED.global_count,
                        global_max_id=EXCLUDED.global_max_id,dto_version=EXCLUDED.dto_version,
                        expires_at=EXCLUDED.expires_at,payload=EXCLUDED.payload,
                        payload_sha256=EXCLUDED.payload_sha256{publication_update},built_at=clock_timestamp()
                    {conflict_predicate}
                    RETURNING projection_key""", values).fetchone()
                if row is not None and split:
                    validate_token_connection(connection, rechecked, now=now)
                return row is not None
        except (UnprovableTableProjection, ValueError, TypeError, KeyError, OverflowError):
            return False


class ShadowTableProjection:
    """Observe a same-snapshot comparison; never return projected output."""
    def __init__(self, capture, repository, observer=None, *, clock=None):
        self.capture = capture
        self.repository = repository
        self.observer = observer
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def observe(self, connection, scope, report, selector, *, as_of):
        from product_mvp.web.operator.read_models import render_table_projection
        event = {'status': 'miss', 'projectId': scope.project_id}
        try:
            # Also safe for direct callers outside the optional route seam.
            with connection.transaction():
                token = self.capture(connection, scope, now=self.clock())
                validate_token_connection(connection, token, now=self.clock())
                _require(token.scope == scope)
                stock = make_projection(report, token)
                cached = self.repository.read(connection, token, now=self.clock())
                if cached is not None:
                    _require(matches_token(cached, token))
                    expected = render_table_projection(decode_projection(stock), page=selector.page,
                        filter=selector.filter, q=selector.query, as_of=as_of)
                    observed = render_table_projection(decode_projection(cached), page=selector.page,
                        filter=selector.filter, q=selector.query, as_of=as_of)
                    status = 'match' if display_bytes(expected) == display_bytes(observed) else 'mismatch'
                    if token.publication_sha256 is not None:
                        # Check after rendering AND serialization, before caller acceptance.
                        validate_token_connection(connection, token, now=self.clock())
                    event['status'] = status
        except Exception:
            event['status'] = 'unavailable'
        if self.observer is not None:
            try:
                self.observer(event)
            except Exception:
                pass
