"""Immutable per-runtime bridge provenance. Callers own the DB transaction.

M01 identity/position comes from an admitted trusted CollectionRow, never a SKU
lookup, package ordinal or newest package. No helper here commits or acquires.
"""
from copy import deepcopy
import re

from psycopg.types.json import Jsonb

from product_mvp.collection.packages import contract_json
from product_mvp.runtime.contracts import RuntimePersistenceError


class BridgeBindingError(RuntimePersistenceError):
    pass


class BridgePartMismatch(BridgeBindingError):
    pass


_KEYS = ('projectId', 'runtimeRunId', 'productRowId', 'm01SnapshotId', 'm01RowId',
    'sourceRow', 'part', 'packageRef', 'preparedTaskRef', 'inputBindingsRef', 'packageRowId')



def _positive(value):
    return type(value) is int and 0 < value < 2**63


def validate_binding(binding):
    if not isinstance(binding, dict) or set(binding) - set(_KEYS) - {'createdAt'} or not set(_KEYS) <= set(binding):
        raise BridgeBindingError('BRIDGE_BINDING_IDENTITY_REQUIRED')
    if (not isinstance(binding['projectId'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', binding['projectId'])
            or any(not _positive(binding[k]) for k in ('runtimeRunId', 'productRowId', 'sourceRow'))
            or binding['sourceRow'] > 2**31-1
            or not isinstance(binding['m01SnapshotId'], str) or not re.fullmatch(r'[0-9a-f]{64}', binding['m01SnapshotId'])
            or any(not isinstance(binding[k], str) or not binding[k].strip() for k in ('m01RowId', 'part', 'packageRowId'))
            or any(type(binding[k]) is not dict or not binding[k] for k in ('packageRef', 'preparedTaskRef', 'inputBindingsRef'))):
        raise BridgeBindingError('BRIDGE_BINDING_IDENTITY_INVALID')
    ref = binding['packageRef']
    if (not isinstance(ref.get('packageId'), str) or not ref['packageId'].strip()
            or not _positive(ref.get('revision')) or not re.fullmatch(r'[0-9a-f]{64}', str(ref.get('fingerprint', '')))
            or binding['preparedTaskRef'].get('snapshotId') != binding['m01SnapshotId']
            or not re.fullmatch(r'[0-9a-f]{64}', str(binding['inputBindingsRef'].get('sha256', '')))):
        raise BridgeBindingError('BRIDGE_BINDING_REFERENCE_INVALID')
    value = {k: binding[k] for k in _KEYS}
    contract_json(value)
    return deepcopy(value)


def load_binding(connection, project_id, product_row_id, *, runtime_run_id):
    """Find exactly the final version's run+product row, never a latest record."""
    if (not isinstance(project_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', project_id)
            or not _positive(runtime_run_id) or not _positive(product_row_id)):
        raise BridgeBindingError('BRIDGE_BINDING_LOOKUP_INVALID')
    row = connection.execute('''SELECT project_id,runtime_run_id,product_row_id,m01_snapshot_id,m01_row_id,
        source_row,part,package_ref,prepared_task_ref,input_bindings_ref,package_row_id,created_at
        FROM bridge_row_bindings WHERE project_id=%s AND runtime_run_id=%s AND product_row_id=%s''',
        (project_id, runtime_run_id, product_row_id)).fetchone()
    if row is None:
        return None
    value = validate_binding(dict(zip(_KEYS, row[:11], strict=True)))
    return value | {'createdAt': row[11].isoformat()}


def record_binding(connection, binding):
    """Append or idempotently replay. A changed binding needs a new runtime run.

    Must share the caller's transaction with persist_exact_extraction. A failed
    insert/conflict is propagated so that the whole bridge transaction rolls back.
    """
    value = validate_binding(binding)
    args = tuple(Jsonb(value[k]) if k in ('packageRef', 'preparedTaskRef', 'inputBindingsRef') else value[k] for k in _KEYS)
    connection.execute('''INSERT INTO bridge_row_bindings(project_id,runtime_run_id,product_row_id,
        m01_snapshot_id,m01_row_id,source_row,part,package_ref,prepared_task_ref,input_bindings_ref,package_row_id)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(project_id,runtime_run_id,product_row_id) DO NOTHING''', args)
    stored = load_binding(connection, value['projectId'], value['productRowId'], runtime_run_id=value['runtimeRunId'])
    if stored is None or validate_binding(stored) != value:
        raise BridgeBindingError('BRIDGE_BINDING_IMMUTABLE_CONFLICT')
    return stored
