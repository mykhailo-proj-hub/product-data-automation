"""Operator-provisioned, read-only scope. No caller can create a delegation.

The worker and D5 share the existing trusted storage root. Only an explicit
delegation needs a file. Ordinary estimates need no owner value or exception.
"""
import json
from pathlib import Path

from .source_binding import digest


def scope(base, row):
    return digest([base['projectId'], base['runId'], base['reviewRevision'], base['inputSnapshotId'],
                   row['rowId'], row['sourceRow'], row['partNumber'], row['sourceSha256'], row['m01CellScope']])


def read_order(storage_root, base, row):
    key = digest([base['projectId'], base['runId'], row['rowId']])
    path = Path(storage_root) / 'approved-measurements' / (key + '.json')
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError('MEASUREMENT_ORDER_UNREADABLE') from exc
    if (not path.resolve().is_relative_to(Path(storage_root).resolve()) or len(raw) > 16384):
        raise ValueError('MEASUREMENT_ORDER_INVALID')
    evidence = json.loads(raw)
    if (not isinstance(evidence, dict) or set(evidence) != {'scope', 'authorization'}
            or evidence['scope'] != scope(base, row) or not isinstance(evidence['authorization'], dict)):
        raise ValueError('MEASUREMENT_ORDER_SCOPE_CHANGED')
    return evidence['authorization']


def verify_order(storage_root, base, row, order):
    approved = read_order(storage_root, base, row)
    # The staging payload has its own two votes and source binding. This file
    # independently controls only the exceptions, never the AI estimate.
    requested = (None if order is None else {k: order[k] for k in
                 ('weight', 'excludePhysicalSpecification', 'massConflictRefs')})
    if approved != requested:
        raise ValueError('MEASUREMENT_ORDER_NOT_AUTHORIZED')
