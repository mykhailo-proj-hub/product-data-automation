"""Shared P1 input-proof primitives with no token/scrub dependency."""
from __future__ import annotations

import json
from pathlib import Path
import stat
from typing import Any

from .table_projection_contract import ChangeVector, UnprovableTableProjection

REQUIRED_PINS = frozenset({'code', 'definitions', 'settings', 'policy', 'installation'})

REQUIRED_COMPLETENESS = frozenset({'namespace', 'files', 'time', 'read_set'})

NAMESPACE_FIELDS = frozenset({
    'installation_id', 'restore_generation', 'project_id', 'request_id', 'request_version',
    'requested_runtime_id', 'selected_runtime_id', 'adapter_identity', 'snapshot_id',
    'task_identity', 'stage_policy_identity',
})

def canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False).encode('utf-8')

def _refuse(reason: str) -> None:
    raise UnprovableTableProjection(reason)

def _safe_path(path: Path) -> Path:
    path = Path(path).absolute()
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            _refuse('P1 file path contains a link or reparse point')
    return path

CHANGE_QUERY = """
SELECT count(*) FILTER (WHERE project_id=%s),
       COALESCE(max(id) FILTER (WHERE project_id=%s),0),
       count(*) FILTER (WHERE project_id IS NULL),
       COALESCE(max(id) FILTER (WHERE project_id IS NULL),0)
FROM p1_shadow.read_change_log WHERE project_id=%s OR project_id IS NULL
"""

def capture_changes(connection: object, project_id: str) -> ChangeVector:
    return ChangeVector(*map(int, connection.execute(
        CHANGE_QUERY, (project_id, project_id, project_id)).fetchone()))
