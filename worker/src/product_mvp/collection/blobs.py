"""Bounded immutable bytes; database references, grants and pins live above this layer.

The storage root is installation-owned. Hashes and access-domain partitions are
names, not authorization. Callers must authorize every read/link through the
current durable grant and fence. There is deliberately no public path/GC API.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from typing import Callable, Iterable, Iterator, BinaryIO


class BlobError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _limit(value: int) -> int:
    if type(value) is not int or not 0 < value <= 20 * 1024**3:
        raise BlobError('INVALID_BYTE_LIMIT')
    return value


def _domain(value: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 256 or any(ord(c) < 32 for c in value):
        raise BlobError('INVALID_ACCESS_DOMAIN')
    return hashlib.sha256(value.encode('utf8')).hexdigest()


def _sha(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) is not None


@dataclass(frozen=True)
class BlobRef:
    sha256: str
    size_bytes: int
    access_domain_hash: str

    @property
    def storage_key(self) -> str:
        return f'objects/{self.access_domain_hash}/{self.sha256[:2]}/{self.sha256}.bin'

    def to_payload(self) -> dict:
        return {'format': 'M02_BLOB_REF_V1', 'sha256': self.sha256,
                'sizeBytes': self.size_bytes, 'accessDomainHash': self.access_domain_hash,
                'storageKey': self.storage_key}


@dataclass(frozen=True)
class StoredStream:
    blob: BlobRef
    complete: bool
    reason: str | None
    observed_bytes: int


class BlobStore:
    CHUNK_LIMIT = 256 * 1024

    def __init__(self, root: Path):
        self.root = Path(root).absolute()
        if '..' in self.root.parts:
            raise BlobError('UNSAFE_STORAGE_ROOT')
        self._check_components(self.root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._check_components(self.root)

    @staticmethod
    def _check_components(path: Path) -> None:
        for part in (*reversed(path.parents), path):
            if part.is_symlink() or getattr(part, 'is_junction', lambda: False)():
                raise BlobError('UNSAFE_STORAGE_PATH')
            if part.exists() and not part.is_dir():
                raise BlobError('UNSAFE_STORAGE_PATH')

    def _directory(self, relative: str) -> Path:
        path = self.root / relative
        self._check_components(path)
        current = self.root
        for component in Path(relative).parts:
            current = current / component
            try:
                current.mkdir(mode=0o700)
                self._sync_directory(current.parent)
            except FileExistsError:
                pass
        self._check_components(path)
        return path

    def _path(self, ref: BlobRef, access_domain: str, byte_limit: int) -> Path:
        _limit(byte_limit)
        if (not isinstance(ref, BlobRef) or not _sha(ref.sha256) or not _sha(ref.access_domain_hash)
                or type(ref.size_bytes) is not int or not 0 <= ref.size_bytes <= byte_limit
                or ref.access_domain_hash != _domain(access_domain)):
            raise BlobError('INVALID_BLOB_REFERENCE')
        result = self.root / ref.storage_key
        self._check_components(result.parent)
        return result

    @staticmethod
    def _sync_directory(path: Path) -> None:
        # Windows has no portable directory fsync in this interface. POSIX
        # deployments require it; failure remains a failed installation.
        if os.name == 'nt':
            return
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @contextmanager
    def open_verified(self, ref: BlobRef, *, access_domain: str, byte_limit: int,
                      deadline_monotonic: float | None = None) -> Iterator[BinaryIO]:
        """Verify the exact open descriptor before exposing a rewindable stream."""
        if deadline_monotonic is not None:
            now = time.monotonic()
            if (type(deadline_monotonic) not in (int, float) or not math.isfinite(deadline_monotonic)
                    or deadline_monotonic > now + 60):
                raise BlobError('INVALID_STORAGE_DEADLINE')
        def check_deadline():
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                raise BlobError('STORAGE_DEADLINE_EXCEEDED')
        check_deadline()
        path = self._path(ref, access_domain, byte_limit)
        try:
            if path.is_symlink():
                raise BlobError('BLOB_INTEGRITY_FAILED')
            fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0))
            with os.fdopen(fd, 'rb') as stream:
                metadata = os.fstat(stream.fileno())
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_size != ref.size_bytes:
                    raise BlobError('BLOB_INTEGRITY_FAILED')
                actual, count = hashlib.sha256(), 0
                while True:
                    check_deadline()
                    chunk = stream.read(self.CHUNK_LIMIT)
                    check_deadline()
                    if not chunk:
                        break
                    count += len(chunk)
                    if count > ref.size_bytes:
                        raise BlobError('BLOB_INTEGRITY_FAILED')
                    actual.update(chunk)
                if count != ref.size_bytes or actual.hexdigest() != ref.sha256:
                    raise BlobError('BLOB_INTEGRITY_FAILED')
                stream.seek(0)
                check_deadline()
                yield stream
                check_deadline()
        except BlobError:
            raise
        except OSError:
            raise BlobError('BLOB_UNAVAILABLE') from None

    def install(self, chunks: Iterable[bytes], *, access_domain: str, byte_limit: int,
                completion: Callable[[], bool], expected_sha256: str | None = None,
                retain_partial: bool = False, deadline_monotonic: float | None = None) -> StoredStream:
        """Install bounded bytes with explicit transport completion evidence.

        Incomplete streams are retained only when requested and always labelled.
        observed_bytes describes the supplied stream, not all network spending;
        the transport and durable ledger independently account for the latter.
        """
        _limit(byte_limit)
        domain = _domain(access_domain)
        if not callable(completion) or type(retain_partial) is not bool:
            raise BlobError('INVALID_STREAM_CONTRACT')
        if expected_sha256 is not None and not _sha(expected_sha256):
            raise BlobError('INVALID_EXPECTED_DIGEST')
        now = time.monotonic()
        deadline = now + 60 if deadline_monotonic is None else deadline_monotonic
        if (type(deadline) not in (int, float) or not math.isfinite(deadline)
                or deadline <= now or deadline > now + 60):
            raise BlobError('INVALID_STORAGE_DEADLINE')
        staging = self._directory('staging')
        descriptor, name = tempfile.mkstemp(prefix='attempt-', suffix='.part', dir=staging)
        temporary = Path(name)
        total = observed = 0
        hasher = hashlib.sha256()
        reason = None
        try:
            with os.fdopen(descriptor, 'wb') as stream:
                iterator = iter(chunks)
                while True:
                    if time.monotonic() >= deadline:
                        reason = 'STORAGE_DEADLINE_EXCEEDED'
                        break
                    try:
                        chunk = next(iterator)
                    except StopIteration:
                        break
                    except Exception:
                        reason = 'STREAM_INTERRUPTED'
                        break
                    if type(chunk) is not bytes or len(chunk) > self.CHUNK_LIMIT:
                        raise BlobError('INVALID_STREAM_CHUNK')
                    observed += len(chunk)
                    accepted = chunk[:max(0, byte_limit - total)]
                    stream.write(accepted)
                    hasher.update(accepted)
                    total += len(accepted)
                    if len(accepted) != len(chunk):
                        reason = 'BODY_LIMIT_EXCEEDED'
                        break
                if reason is None:
                    try:
                        complete = completion() is True
                    except Exception:
                        complete = False
                    if not complete:
                        reason = 'SOURCE_INCOMPLETE'
                if reason and not retain_partial:
                    raise BlobError(reason)
                digest = hasher.hexdigest()
                if expected_sha256 is not None and (reason or digest != expected_sha256):
                    raise BlobError('EXPECTED_DIGEST_MISMATCH')
                stream.flush()
                os.fsync(stream.fileno())
            ref = BlobRef(digest, total, domain)
            parent = self._directory(f'objects/{domain}/{digest[:2]}')
            target = parent / (digest + '.bin')
            try:
                os.link(temporary, target)  # Atomic no-replace publication.
            except FileExistsError:
                pass  # Verify an existing file; never repair it implicitly.
            self._sync_directory(parent)
            with self.open_verified(ref, access_domain=access_domain, byte_limit=byte_limit):
                pass
            return StoredStream(ref, reason is None, reason, observed)
        except BlobError:
            raise
        except OSError:
            raise BlobError('BLOB_INSTALL_FAILED') from None
        finally:
            temporary.unlink(missing_ok=True)
