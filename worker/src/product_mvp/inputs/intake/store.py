"""Append-only M01 source snapshots, independently of product readiness.

Acquisition is read-only externally. The request lock serializes retries while
the receipt and immutable source commit together; no request can be rebound to
another URL/header/sheet. No active input or product decision is changed here.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
from product_mvp.db import read_installation_guard, DatabaseRestoreGuardUnavailable


class IntakeStoreError(RuntimeError):
    pass


class IntakeConflictError(IntakeStoreError):
    pass


class IntakeNotFoundError(IntakeStoreError):
    pass


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def snapshot_content_hash(snapshot: dict[str, Any]) -> str:
    # Re-reading the same source at another time must not rewrite the first
    # immutable observation or manufacture a new source identity.
    content = {key: value for key, value in snapshot.items() if key != 'capturedAt'}
    if isinstance(content.get('coherence'), dict):
        content['coherence'] = {key: value for key, value in content['coherence'].items() if key != 'attempts'}
    return digest(content)


def intake_view(snapshot: dict[str, Any], *, offset: int = 0, limit: int = 50) -> dict[str, Any]:
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Invalid intake page')
    rows = snapshot.get('rows', [])
    issues = snapshot.get('issues', [])
    duplicates = snapshot.get('duplicates', [])
    return {key: value for key, value in snapshot.items() if key not in ('rows', 'issues', 'duplicates')} | {
        'rows': rows[offset:offset + limit],
        'issues': issues[:100], 'issueCount': len(issues),
        'duplicates': duplicates[:50], 'duplicateCount': len(duplicates),
        'pagination': {'offset': offset, 'limit': limit, 'totalRows': len(rows),
                       'hasMore': offset + limit < len(rows)},
        'handoffReady': False, 'productReady': False,
    }


class PostgresIntakeStore:
    def __init__(self, database_url: str, *, connection_factory: Callable | None = None):
        self.connect = connection_factory or (lambda: psycopg.connect(database_url, connect_timeout=5))

    @staticmethod
    def _project(project_id: str) -> None:
        if not isinstance(project_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', project_id):
            raise ValueError('Invalid project identifier')

    def acquire(self, project_id: str, request_id: str, request: dict[str, Any],
                capture: Callable[[], dict[str, Any]]) -> tuple[dict[str, Any], bool]:
        self._project(project_id)
        request_id = str(UUID(request_id))
        request_hash = digest(request)
        with self.connect() as connection:
            connection.execute("SET LOCAL lock_timeout = '5s'")
            connection.execute("SET LOCAL statement_timeout = '30s'")
            try:
                guard = read_installation_guard(connection, lock=True)
            except DatabaseRestoreGuardUnavailable:
                raise IntakeStoreError('Не вдалося перевірити стан відновлення системи. Нове читання зупинено.') from None
            connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 17))',
                               (f'{project_id}:{request_id}',))
            existing = connection.execute('''SELECT r.request_sha256,s.content_sha256,s.payload
                FROM m01_intake_requests r JOIN m01_intake_snapshots s
                  ON s.project_id=r.project_id AND s.snapshot_id=r.snapshot_id
                WHERE r.project_id=%s AND r.request_id=%s''', (project_id, request_id)).fetchone()
            if existing:
                if existing[0] != request_hash:
                    raise IntakeConflictError('Цей запит уже стосується іншої таблиці або області. Почніть нове читання.')
                if snapshot_content_hash(existing[2]) != existing[1]:
                    raise IntakeStoreError('Збережений знімок не пройшов перевірку цілісності.')
                return existing[2], True
            if guard['status'] != 'READY':
                raise IntakeStoreError('Триває звірка після відновлення резервної копії. Новий знімок ще не можна зберегти.')
            snapshot = capture()
            snapshot_id = snapshot.get('snapshotId')
            if (not isinstance(snapshot_id, str) or not re.fullmatch(r'[0-9a-f]{64}', snapshot_id)
                    or snapshot.get('handoffReady') is not False or snapshot.get('productReady') is not False
                    or snapshot.get('coherence', {}).get('verified') is not True):
                raise IntakeStoreError('Непридатний контракт початкового знімка.')
            content_hash = snapshot_content_hash(snapshot)
            connection.execute('''INSERT INTO m01_intake_snapshots
                (project_id,snapshot_id,content_sha256,payload,captured_at) VALUES(%s,%s,%s,%s,%s)
                ON CONFLICT (project_id,snapshot_id) DO NOTHING''',
                (project_id, snapshot_id, content_hash, Jsonb(snapshot), snapshot['capturedAt']))
            stored = connection.execute('''SELECT content_sha256,payload FROM m01_intake_snapshots
                WHERE project_id=%s AND snapshot_id=%s''', (project_id, snapshot_id)).fetchone()
            if stored is None or stored[0] != content_hash or snapshot_content_hash(stored[1]) != content_hash:
                raise IntakeConflictError('Ідентичність знімка не відповідає його вмісту; знімок не застосовано.')
            connection.execute('''INSERT INTO m01_intake_requests
                (project_id,request_id,request_sha256,request_payload,snapshot_id,actor_scope)
                VALUES(%s,%s,%s,%s,%s,'LOCAL_OPERATOR')''',
                (project_id, request_id, request_hash, Jsonb(request), snapshot_id))
            return stored[1], False

    def read(self, project_id: str, snapshot_id: str) -> dict[str, Any]:
        self._project(project_id)
        if not re.fullmatch(r'[0-9a-f]{64}', snapshot_id):
            raise ValueError('Invalid snapshot identifier')
        with self.connect() as connection:
            stored = connection.execute('''SELECT content_sha256,payload FROM m01_intake_snapshots
                WHERE project_id=%s AND snapshot_id=%s''', (project_id, snapshot_id)).fetchone()
            if stored is None:
                raise IntakeNotFoundError('Знімок не знайдено в цьому проєкті.')
            if snapshot_content_hash(stored[1]) != stored[0]:
                raise IntakeStoreError('Збережений знімок не пройшов перевірку цілісності.')
            return stored[1]
