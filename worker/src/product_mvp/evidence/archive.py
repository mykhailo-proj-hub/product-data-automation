from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from product_mvp.adapter_contract import SourceDocument


class ArchiveIntegrityError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ArchivedSource:
    source_sha256: str
    capture_sha256: str
    blob_path: str
    manifest_path: str


class SourceArchive:
    """Content-addressed, write-once storage for raw source responses."""

    def __init__(self, root: Path) -> None:
        self._configured_root = root.absolute()
        self.root = root.resolve()

    def archive(self, document: SourceDocument) -> ArchivedSource:
        actual_hash = hashlib.sha256(document.body).hexdigest()
        if actual_hash != document.sha256:
            raise ArchiveIntegrityError("Source document SHA-256 does not match its body")

        blob_relative = Path("blobs") / actual_hash[:2] / f"{actual_hash}.bin"
        blob_path = self._inside_root(blob_relative)
        self._write_once(blob_path, document.body)

        manifest = {
            "requested_url": document.requested_url,
            "final_url": document.final_url,
            "status_code": document.status_code,
            "content_type": document.content_type,
            "fetched_at": document.fetched_at,
            "source_sha256": document.sha256,
            "size_bytes": len(document.body),
            "method": document.method,
            "blob_path": blob_relative.as_posix(),
        }
        manifest_bytes = (
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        ).encode("utf-8")
        capture_hash = hashlib.sha256(manifest_bytes).hexdigest()
        manifest_relative = Path("captures") / capture_hash[:2] / f"{capture_hash}.json"
        manifest_path = self._inside_root(manifest_relative)
        self._write_once(manifest_path, manifest_bytes)

        archived = ArchivedSource(
            source_sha256=actual_hash,
            capture_sha256=capture_hash,
            blob_path=blob_relative.as_posix(),
            manifest_path=manifest_relative.as_posix(),
        )
        return archived

    def read(self, manifest_ref: str, *, max_bytes: int) -> SourceDocument:
        """Load only a named content-addressed capture, not arbitrary local paths."""
        if type(max_bytes) is not int or max_bytes < 1:
            raise ArchiveIntegrityError('A positive byte cap is required')
        if any(p.is_symlink() for p in (self._configured_root, *self._configured_root.parents)):
            raise ArchiveIntegrityError('Archive root contains a symbolic link')
        if not isinstance(manifest_ref, str) or not re.fullmatch(r'captures/[0-9a-f]{2}/[0-9a-f]{64}\.json', manifest_ref):
            raise ArchiveIntegrityError('Invalid capture manifest reference')
        path = self._inside_root(Path(manifest_ref), reading=True)
        manifest_stat = path.lstat()
        if stat.S_ISLNK(manifest_stat.st_mode) or manifest_stat.st_size > 65536:
            raise ArchiveIntegrityError('Unsafe capture manifest')
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != path.stem:
            raise ArchiveIntegrityError('Capture manifest digest mismatch')
        try:
            manifest = json.loads(raw)
        except ValueError as exc:
            raise ArchiveIntegrityError('Invalid capture manifest JSON') from exc
        if not isinstance(manifest, dict):
            raise ArchiveIntegrityError('Capture manifest must be an object')
        sha = manifest.get('source_sha256', '')
        if not isinstance(sha, str) or not re.fullmatch(r'[0-9a-f]{64}', sha):
            raise ArchiveIntegrityError('Invalid source SHA')
        expected = f'blobs/{sha[:2]}/{sha}.bin'
        if manifest.get('blob_path') != expected:
            raise ArchiveIntegrityError('Capture blob reference mismatch')
        blob = self._inside_root(Path(expected), reading=True)
        blob_stat = blob.lstat()
        if stat.S_ISLNK(blob_stat.st_mode) or blob_stat.st_size > max_bytes:
            raise ArchiveIntegrityError('Unsafe capture blob')
        body = blob.read_bytes()
        if len(body) != manifest.get('size_bytes') or hashlib.sha256(body).hexdigest() != sha:
            raise ArchiveIntegrityError('Capture blob digest mismatch')
        return SourceDocument(requested_url=manifest['requested_url'], final_url=manifest['final_url'],
            status_code=manifest['status_code'], content_type=manifest['content_type'], body=body,
            fetched_at=manifest['fetched_at'], sha256=sha, method=manifest['method'])

    @staticmethod
    def _existing_link(path, *, reading):
        return (path.is_symlink() and path.exists()) if reading else (path.exists() and path.is_symlink())

    def _inside_root(self, relative: Path, *, reading=False) -> Path:
        if relative.is_absolute() or any(part in {"", ".."} for part in relative.parts):
            raise ArchiveIntegrityError("Archive path escaped its configured root")
        candidate = self.root / relative
        ancestor = candidate.parent
        while ancestor != self.root:
            if self._existing_link(ancestor, reading=reading):
                raise ArchiveIntegrityError("Archive path contains a symbolic link")
            ancestor = ancestor.parent
        if self._existing_link(self.root, reading=reading):
            raise ArchiveIntegrityError("Archive root cannot be a symbolic link")
        return candidate

    @staticmethod
    def _write_once(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{path.name}.",
                suffix=".tmp",
                dir=path.parent,
            )
            temporary = Path(temporary_name)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                # A hard-link publish is atomic and cannot overwrite a capture
                # produced by a concurrent worker.
                os.link(temporary, path)
            except FileExistsError:
                if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
                    raise ArchiveIntegrityError(
                        f"Content-addressed archive collision at {path}"
                    )
        except ArchiveIntegrityError:
            raise
        except OSError as exc:
            if (
                path.exists()
                and not path.is_symlink()
                and path.is_file()
                and path.read_bytes() == data
            ):
                return
            raise ArchiveIntegrityError(f"Archive publish failed at {path}") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

        if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
            if path.exists():
                raise ArchiveIntegrityError(
                    f"Content-addressed archive collision at {path}"
                )
            raise ArchiveIntegrityError(f"Archive publish did not create {path}")
