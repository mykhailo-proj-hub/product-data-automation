"""Installation-owned executable identity, inspected before SQL transactions.

Create one receipt when a fresh worker starts, before loading its execution
pipeline. Keep the installed source tree immutable for that worker's lifetime.
Recheck the receipt before dispatch; changes require a fresh worker and explicit
profile activation. Neither a task payload nor a constructor dict is evidence
of the running composition. No source contents or package installation paths
are included in the public receipt.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from importlib.metadata import distributions as installed_distributions
import os
from pathlib import Path
import platform
import re
import ssl
import sys

from .contracts import digest, fail

MAX_FILES = 4096
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_CODE_BYTES = 128 * 1024 * 1024
MAX_ENTRIES = 32768
MAX_DIRECTORIES = 4096
MAX_DEPTH = 32


def _linked(path):
    return path.is_symlink() or getattr(path, 'is_junction', lambda: False)()


def _source_paths(root):
    pending, seen_entries, seen_directories = [(root, 0)], 0, 1
    while pending:
        parent, depth = pending.pop()
        # Enumerate incrementally: an oversized directory must not first be
        # materialized by os.walk/listdir. Failure cannot omit a subtree.
        with os.scandir(parent) as children:
            for child in children:
                seen_entries += 1
                if seen_entries > MAX_ENTRIES:
                    fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Installed tree has too many entries.', 503)
                path = parent / child.name
                if child.is_symlink() or _linked(path):
                    fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Linked installed source entry.', 503)
                if child.is_dir(follow_symlinks=False):
                    if child.name == '__pycache__':
                        continue
                    seen_directories += 1
                    if seen_directories > MAX_DIRECTORIES or depth + 1 > MAX_DEPTH:
                        fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Installed tree exceeds its directory/depth bound.', 503)
                    pending.append((path, depth + 1))
                elif child.name.endswith('.py'):
                    if not child.is_file(follow_symlinks=False):
                        fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Source is not an ordinary file.', 503)
                    yield path


def _code(root):
    try:
        return _read_code(root)
    except OSError:
        fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Installed source inventory could not be read completely.', 503)


def _read_code(root):
    if _linked(root) or not root.is_dir():
        fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Installed source root must be an ordinary directory.', 503)
    entries, total = [], 0
    for path in _source_paths(root):
        if _linked(path) or not path.is_file():
            fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Linked or nonregular source file.', 503)
        before = path.stat()
        if before.st_size > MAX_FILE_BYTES or len(entries) >= MAX_FILES:
            fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Installed source inventory exceeds its bound.', 503)
        with path.open('rb') as stream:
            body = stream.read(MAX_FILE_BYTES + 1)
            opened = os.fstat(stream.fileno())
        after = path.stat()
        signature = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns)
        if signature(before) != signature(opened) or signature(opened) != signature(after) or len(body) != before.st_size:
            fail('EXECUTOR_COMPOSITION_CHANGED', 'Source changed while its identity was inspected.', 409)
        total += len(body)
        if total > MAX_CODE_BYTES:
            fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Installed source inventory exceeds its byte bound.', 503)
        entries.append((path.relative_to(root).as_posix(), hashlib.sha256(body).hexdigest()))
    if not entries:
        fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Installed Python source is missing.', 503)
    return tuple(sorted(entries))


def _dependencies():
    versions = {}
    for distribution in installed_distributions():
        name, version = distribution.metadata.get('Name', ''), distribution.version
        if (not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,255}', name)
                or not isinstance(version, str) or not 1 <= len(version) <= 256
                or any(ord(char) < 32 for char in version)):
            fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Invalid installed distribution metadata.', 503)
        key = re.sub(r'[-_.]+', '-', name).lower()
        if key in versions or len(versions) >= 2048:
            fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Ambiguous or oversized installed dependency inventory.', 503)
        versions[key] = version
    return {'format': 'M02_INSTALLED_DEPENDENCIES_V1', 'distributions': sorted(versions.items()),
            'python': sys.version, 'implementation': platform.python_implementation(),
            'platform': sys.platform, 'machine': platform.machine(), 'openssl': ssl.OPENSSL_VERSION}


@dataclass(frozen=True)
class InstalledComposition:
    source_root: Path
    code_sha256: str
    dependencies_sha256: str
    source_count: int

    def to_payload(self):
        return {'format': 'M02_INSTALLED_COMPOSITION_V1', 'codeSha256': self.code_sha256,
                'dependenciesSha256': self.dependencies_sha256, 'sourceCount': self.source_count}


def inspect_composition(*, source_root=None):
    """Internal startup inspection; source_root is for isolated installation tests."""
    root = Path(source_root) if source_root is not None else Path(__file__).parent.parent
    entries = _code(root)
    return InstalledComposition(root.absolute(), digest({'format': 'M02_INSTALLED_CODE_V1', 'files': entries}),
                                digest(_dependencies()), len(entries))


def require_composition(executor_profile, receipt):
    """Compare activated profile to an internally captured startup receipt."""
    if (not isinstance(receipt, InstalledComposition)
            or executor_profile.get('codeSha256') != receipt.code_sha256
            or executor_profile.get('dependenciesSha256') != receipt.dependencies_sha256):
        fail('EXECUTOR_COMPOSITION_MISMATCH', 'Activated executor does not match the installed worker.', 409)


def recheck_composition(receipt):
    """Run outside SQL locks. A changed installation must start a new worker."""
    if not isinstance(receipt, InstalledComposition):
        fail('EXECUTOR_COMPOSITION_UNAVAILABLE', 'Trusted startup composition receipt required.', 503)
    current = inspect_composition(source_root=receipt.source_root)
    if current != receipt:
        fail('EXECUTOR_COMPOSITION_CHANGED', 'Installed code or dependencies changed; restart and reactivate explicitly.', 409)
    return receipt
