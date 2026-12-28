"""Local operator-confirmed editorial rules; never evidence or source approval.

The bounded append-only JSON history is atomically replaced under an OS lock.
Missing P025 state alone uses the exact legacy profile. Invalid state never does.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tempfile
import time
import unicodedata

from product_mvp.fields.text.branding_guard import FIXED_GUARDS, TECHNICAL_NAMES, normalized_name, technical_alias
from product_mvp.operator.store import OperatorConflictError, OperatorStoreError
from product_mvp.operator.source_binding import policy_binding

VERSION = 'PROJECT_TEXT_BRAND_RULES_V1'
EXCEPTIONS = ('Brand Name', 'Brand', 'Manuf Link', 'Keywords')
LEGACY_ALIASES = ('Merrill Manufacturing', 'Any Temp', 'Merrill')
MAX_BYTES = 1_048_576
MAX_HISTORY = 256
SAFE_ID = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')
HASH = re.compile(r'[0-9a-f]{64}\Z')


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                            separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _name(value):
    if (not isinstance(value, str) or not 2 <= len(value.strip()) <= 100
            or any(unicodedata.category(c).startswith('C') for c in value)
            or any(c in value for c in '<>®™℠')
            or not 2 <= len(normalized_name(value)) <= 100):
        raise OperatorStoreError('Invalid branding name')
    return unicodedata.normalize('NFKC', value.strip())


def validate_names(aliases, additional_guards):
    if (not isinstance(aliases, list) or not isinstance(additional_guards, list)
            or len(aliases) > 100 or len(additional_guards) > 100):
        raise OperatorStoreError('Branding names exceed bounded list scope')
    aliases = [_name(v) for v in aliases]
    guards = [_name(v) for v in additional_guards]
    for values in (aliases, guards):
        if len({normalized_name(v) for v in values}) != len(values):
            raise OperatorStoreError('Duplicate normalized branding name')
    all_guards = list(FIXED_GUARDS) + guards
    if any(technical_alias(a) for a in aliases):
        raise OperatorStoreError('Technical material names cannot be removable branding aliases')
    if any(normalized_name(a) in normalized_name(g) or normalized_name(g) in normalized_name(a)
           for a in aliases for g in all_guards):
        raise OperatorStoreError('Removable alias overlaps an immutable or additional guard')
    return aliases, guards


def default_snapshot(project_id, context_sha256=None):
    legacy = project_id == 'P025'
    return {'projectId': project_id, 'revision': 0,
            'contextSha256': context_sha256, 'contextCurrent': True,
            'provenance': 'LEGACY_P025' if legacy else 'UNCONFIGURED',
            'aliases': list(LEGACY_ALIASES) if legacy else [],
            'guardedNames': list(FIXED_GUARDS), 'policySha256': None}


class TextBrandRulesStore:
    def __init__(self, storage_root):
        self.root = Path(storage_root).absolute()
        self.directory = self.root / 'operator' / 'text-brand-rules'

    def _path(self, project_id, suffix='.json'):
        if not isinstance(project_id, str) or not SAFE_ID.fullmatch(project_id):
            raise OperatorStoreError('Invalid project identifier')
        path = self.directory / (project_id + suffix)
        # Inspect every lexical ancestor, including the configured storage root.
        if any(p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction())
               for p in (path, *path.parents)):
            raise OperatorStoreError('Unsafe branding storage path')
        if not path.resolve().is_relative_to(self.root.resolve()):
            raise OperatorStoreError('Unsafe branding storage path')
        return path

    def _read(self, project_id):
        path = self._path(project_id)
        if not path.exists():
            return None
        try:
            if not path.is_file() or path.stat().st_size > MAX_BYTES:
                raise ValueError('size')
            data = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=_unique_object)
            if (set(data) != {'version', 'projectId', 'revisions'} or data['version'] != VERSION
                    or data['projectId'] != project_id or not isinstance(data['revisions'], list)
                    or not 1 <= len(data['revisions']) <= MAX_HISTORY):
                raise ValueError('schema')
            previous = None
            keys = set()
            for index, item in enumerate(data['revisions'], 1):
                if (set(item) != {'revision', 'contextSha256', 'aliases', 'additionalGuardedNames',
                                  'reviewer', 'reason', 'createdAt', 'idempotencyKey', 'requestSha256',
                                  'previousRecordSha256', 'recordSha256', 'policySha256'}
                        or type(item['revision']) is not int or item['revision'] != index
                        or not HASH.fullmatch(item['contextSha256'])
                        or item['previousRecordSha256'] != previous
                        or item['idempotencyKey'] in keys):
                    raise ValueError('history')
                aliases, guards = validate_names(item['aliases'], item['additionalGuardedNames'])
                if aliases != item['aliases'] or guards != item['additionalGuardedNames']:
                    raise ValueError('names')
                _audit(item['reviewer'], item['reason'], item['idempotencyKey'])
                datetime.fromisoformat(item['createdAt'])
                if not HASH.fullmatch(item['requestSha256']):
                    raise ValueError('request')
                if item['policySha256'] != _policy_digest(project_id, item):
                    raise ValueError('policy')
                if item['recordSha256'] != digest({k: v for k, v in item.items() if k != 'recordSha256'}):
                    raise ValueError('record')
                previous = item['recordSha256']
                keys.add(item['idempotencyKey'])
            return data
        except (OSError, ValueError, TypeError, KeyError, OperatorStoreError) as exc:
            raise OperatorStoreError('Branding state is corrupt or unavailable; no fallback') from exc

    def load(self, project_id, context_sha256=None):
        data = self._read(project_id)
        if data is None:
            return default_snapshot(project_id, context_sha256)
        item = data['revisions'][-1]
        return {'projectId': project_id, 'revision': item['revision'],
                'contextSha256': item['contextSha256'],
                'contextCurrent': bool(context_sha256 and item['contextSha256'] == context_sha256),
                'policySha256': item['policySha256'], 'provenance': 'OPERATOR_CONFIRMED',
                'aliases': deepcopy(item['aliases']),
                'guardedNames': list(FIXED_GUARDS) + deepcopy(item['additionalGuardedNames'])}

    def history(self, project_id):
        data = self._read(project_id)
        return [{k: i[k] for k in ('revision', 'reviewer', 'reason', 'createdAt')}
                for i in data['revisions']] if data else []

    @contextmanager
    def _lock(self, project_id):
        path = self._path(project_id, '.lock')
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self._path(project_id, '.lock')
        flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags, 0o600)
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b'0')
            deadline = time.monotonic() + 5
            while True:
                try:
                    if os.name == 'nt':
                        import msvcrt
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise OperatorConflictError('Branding policy is locked; retry the same request')
                    time.sleep(.025)
            try:
                yield
            finally:
                if os.name == 'nt':
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def save(self, project_id, *, expected_revision, expected_context_sha256,
             current_context_sha256, idempotency_key, reviewer, reason,
             aliases, additional_guarded_names):
        _audit(reviewer, reason, idempotency_key)
        aliases, guards = validate_names(aliases, additional_guarded_names)
        if type(expected_revision) is not int or expected_revision < 0:
            raise OperatorStoreError('Invalid expected revision')
        if not isinstance(expected_context_sha256, str) or not HASH.fullmatch(expected_context_sha256):
            raise OperatorStoreError('Invalid context hash')
        request = {'expected_revision': expected_revision, 'expected_context_sha256': expected_context_sha256,
                   'idempotency_key': idempotency_key, 'reviewer': reviewer, 'reason': reason,
                   'aliases': aliases, 'additional_guarded_names': guards}
        request_hash = digest(request)
        with self._lock(project_id):
            data = self._read(project_id) or {'version': VERSION, 'projectId': project_id, 'revisions': []}
            # Exact retry returns its historical result, never a new activation.
            for record in data['revisions']:
                if record['idempotencyKey'] == idempotency_key:
                    if record['requestSha256'] != request_hash:
                        raise OperatorConflictError('Idempotency key already used for different branding content')
                    return _saved(project_id, record, True)
            current = data['revisions'][-1] if data['revisions'] else None
            if current_context_sha256 != expected_context_sha256:
                raise OperatorConflictError('Approved project context changed; reload branding rules')
            if expected_revision != (current['revision'] if current else 0):
                raise OperatorConflictError('Branding revision changed; reload before confirming')
            if len(data['revisions']) >= MAX_HISTORY:
                raise OperatorStoreError('Branding revision history limit reached; no history discarded')
            record = {'revision': expected_revision + 1, 'contextSha256': expected_context_sha256,
                      'aliases': aliases, 'additionalGuardedNames': guards, 'reviewer': reviewer,
                      'reason': reason, 'createdAt': datetime.now(timezone.utc).isoformat(),
                      'idempotencyKey': idempotency_key, 'requestSha256': request_hash,
                      'previousRecordSha256': current['recordSha256'] if current else None}
            record['policySha256'] = _policy_digest(project_id, record)
            record['recordSha256'] = digest(record)
            data['revisions'].append(record)
            raw = json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
            if len(raw) > MAX_BYTES:
                raise OperatorStoreError('Branding state size limit reached')
            path = self._path(project_id)
            fd, temporary = tempfile.mkstemp(prefix=project_id + '-', suffix='.tmp', dir=self.directory)
            try:
                with os.fdopen(fd, 'wb') as output:
                    output.write(raw)
                    output.flush()
                    os.fsync(output.fileno())
                self._path(project_id)  # Recheck immediately before atomic replace.
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            return _saved(project_id, record, False)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


def _audit(reviewer, reason, key):
    if (not isinstance(reviewer, str) or not reviewer.strip() or len(reviewer) > 120
            or not isinstance(reason, str) or not reason.strip() or len(reason) > 2000
            or not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', key)):
        raise OperatorStoreError('Reviewer, reason and idempotency key are required')


def _policy_digest(project_id, item):
    return digest({'version': VERSION, 'projectId': project_id, 'revision': item['revision'],
                   'contextSha256': item['contextSha256'], 'aliases': item['aliases'],
                   'guardedNames': list(FIXED_GUARDS) + item['additionalGuardedNames'],
                   'exceptions': list(EXCEPTIONS)})


def _saved(project_id, record, replayed):
    return {'projectId': project_id, 'revision': record['revision'],
            'policySha256': record['policySha256'], 'replayed': replayed}


def authorization_current(report, authorization):
    """Old drafts cannot become current under a new/reverted custom profile."""
    snapshot = report.get('textBrandRules')
    prepared = authorization.get('textPreparation') or {}
    if not prepared:
        # No-snapshot historical pure fixtures are outside trusted runtime.
        # Every real server-owned snapshot requires versioned metadata.
        return snapshot is None
    current = policy_binding(report)
    if prepared.get('policySha256') != current['policySha256']:
        return False
    if snapshot and snapshot.get('provenance') == 'OPERATOR_CONFIRMED':
        return (snapshot.get('contextCurrent') is True
                and all(prepared.get(key) == current.get(key) for key in ('revision', 'contextSha256', 'provenance')))
    return not snapshot or snapshot.get('provenance') == 'LEGACY_P025'


def discover_candidates(manufacturer, reports, *, max_runs=40, max_rows=2000):
    """Bounded source-only proposals. No labels, training, network or activation."""
    candidates = {}
    coverage = {'runs': 0, 'rows': 0, 'truncated': False, 'notes': ['Local raw fields only; proposals are not active rules or factual evidence.']}
    def add(name, kind, example=None):
        try:
            name = _name(name)
        except OperatorStoreError:
            return
        key = normalized_name(name)
        if key not in candidates and len(candidates) >= 100:
            coverage['truncated'] = True
            return
        entry = candidates.setdefault(key, {'name': name, 'kind': kind,
            'removable': not technical_alias(name) and not any(key in normalized_name(g) or normalized_name(g) in key for g in FIXED_GUARDS),
            'examples': []})
        if example and len(entry['examples']) < 3 and example not in entry['examples']:
            entry['examples'].append(example)
    add(manufacturer, 'APPROVED_CONTEXT_MANUFACTURER')
    for index, report in enumerate(reports):
        if index >= max_runs or coverage['rows'] >= max_rows:
            coverage['truncated'] = True
            break
        coverage['runs'] += 1
        for row in report.get('rows', []):
            if coverage['rows'] >= max_rows:
                coverage['truncated'] = True
                break
            coverage['rows'] += 1
            if len(row.get('fields', [])) > 300:
                coverage['truncated'] = True
            for field in row.get('fields', [])[:300]:
                if field.get('name') not in {'Name', 'Description', 'Specification', 'Brand Name'}:
                    continue
                values, value_truncated = _strings(field.get('value'))
                coverage['truncated'] |= value_truncated
                for raw in values:
                    if len(raw) > 10000:
                        coverage['truncated'] = True
                    raw = raw[:10000]
                    example = {'text': raw[:240], 'runId': report.get('runId'), 'rowId': row.get('rowId'),
                               'field': field.get('name'), 'sourceSha256': field.get('sourceSha256') or row.get('sourceSha256')}
                    if field.get('name') == 'Brand Name':
                        add(raw, 'RAW_BRAND_NAME', example)
                    for match in re.finditer(r'([\w-]+(?:\s+[\w-]+){0,2})\s*[®™℠]', raw):
                        start = max(0, match.start() - 70)
                        matched_example = {**example, 'text': raw[start:start + 240]}
                        add(match[1], 'MARKED_TRADE_NAME', matched_example)
    return sorted(candidates.values(), key=lambda c: c['name'].casefold()), coverage


def _strings(value, depth=0):
    if depth > 4:
        return [], True
    if isinstance(value, str):
        return [value], False
    if isinstance(value, (dict, list)):
        result = []
        truncated = len(value) > 100
        items = list(value.values())[:100] if isinstance(value, dict) else value[:100]
        for index, item in enumerate(items):
            strings, nested_truncated = _strings(item, depth + 1)
            truncated |= nested_truncated or len(strings) > 100 - len(result)
            result.extend(strings[:100 - len(result)])
            if len(result) == 100:
                truncated |= index < len(items) - 1
                break
        return result, truncated
    return [], False
