"""Explicit package creation and current-state delivery using the existing gates."""
from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path

from product_mvp.evidence.pdf_read_scope import pdf_read_scope
from product_mvp.export import local


RUN_ID = re.compile(r'[A-Za-z0-9_-]+-runtime-[1-9][0-9]*(?:-release-[0-9a-f]{64})?')
TOKEN = re.compile(r'[0-9a-f]{64}')


class PackageMissing(local.ExportBlocked):
    pass


@dataclass(frozen=True)
class VerifiedPackage:
    run_id: str
    token: str
    body: bytes
    photos: bool = False

    @property
    def filename(self) -> str:
        return f'products-{self.token}.zip'

    def metadata(self) -> dict:
        url = f'/v1/operator/runs/{self.run_id}/export-packages/{self.token}'
        return {'runId': self.run_id, 'status': 'PACKAGE_CURRENT', 'planToken': self.token,
                'filename': self.filename, 'sha256': hashlib.sha256(self.body).hexdigest(),
                'byteSize': len(self.body),
                'downloadUrl': url + '/download', **({'photosUrl': url + '/photos'} if self.photos else {})}


def _has_photo_folder(plan) -> bool:
    return any('deliveredAs' in asset for asset in plan.get('files', ()))


def photo_archive_name(title, project_id: str) -> str:
    """The customer's name for the archive: «project (Images).zip»."""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', '_', title or '').strip(' .')[:150].strip(' .')
    return (name or project_id) + ' (Images).zip'


def photo_archive(package: bytes) -> bytes:
    """All photos of a verified package, main and additional together, without folders."""
    result = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(package)) as source, zipfile.ZipFile(result, 'w') as target:
        for name in source.namelist():
            folder, _, photo = name.partition('/')
            # A kept customer cell may still name a photo by the older rule, in the folder Image.
            if folder not in {'Image', 'Images'} or not photo:
                continue
            body = source.read(name)
            if photo in target.namelist():
                if target.read(photo) != body:
                    raise local.ExportBlocked('FILENAME_COLLISION')
                continue
            info = zipfile.ZipInfo(photo, date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            target.writestr(info, body)
    return result.getvalue()


def _current(settings, run_id: str, token: str):
    if len(run_id) > 240 or not RUN_ID.fullmatch(run_id) or not TOKEN.fullmatch(token):
        raise local.ExportBlocked('INVALID_PACKAGE_IDENTIFIER')
    plan = local.load_state(settings, run_id)
    # Release plans keep the runtime runId and bind their separate final review.
    bound_run = plan.get('finalReview', {}).get('runId', plan.get('runId'))
    if bound_run != run_id:
        raise local.ExportBlocked('PACKAGE_RUN_MISMATCH')
    if plan.get('status') != 'ELIGIBLE' or plan.get('issues') or plan.get('readyForExport') is not True:
        raise local.ExportBlocked('UNRESOLVED_EXPORT_GATES')
    if plan.get('planToken') != token:
        raise local.ExportBlocked('PLAN_TOKEN_CHANGED')
    local.require_delivery_authority(settings)
    return plan


def _target(storage_root, token: str) -> Path:
    root = Path(storage_root).resolve()
    target = root / 'exports' / 'controlled' / (token + '.zip')
    for path in (target.parent.parent, target.parent, target):
        if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
            raise local.ExportBlocked('EXPORT_PATH_ESCAPE')
    if not target.resolve().is_relative_to(root):
        raise local.ExportBlocked('EXPORT_PATH_ESCAPE')
    return target


def _verified(settings, run_id: str, token: str, plan) -> VerifiedPackage:
    target = _target(settings.storage_root, token)
    try:
        # Buffer a bounded, single opened file. Verification and HTTP delivery
        # use identical bytes even if a path is replaced after this read.
        fd = os.open(target, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0))
    except FileNotFoundError:
        raise PackageMissing('EXPORT_PACKAGE_NOT_FOUND') from None
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise local.ExportBlocked('PACKAGE_CONTENTS_CHANGED')
        limit = local.MAX_PACKAGE + 50 * 1024 * 1024
        if os.fstat(stream.fileno()).st_size > limit:
            raise local.ExportBlocked('PACKAGE_SIZE_LIMIT')
        body = stream.read(limit + 1)
    if len(body) > limit:
        raise local.ExportBlocked('PACKAGE_SIZE_LIMIT')
    local.verify_package(plan, settings.storage_root, io.BytesIO(body),
                         manifest_path=target.with_suffix('.manifest.json'))
    _current(settings, run_id, token)
    return VerifiedPackage(run_id, token, body, _has_photo_folder(plan))


@local._package_create_readbacks()
@pdf_read_scope()
def create_package(settings, run_id: str, token: str) -> VerifiedPackage:
    from product_mvp.operator.postgres import PostgresOperatorStore
    from product_mvp.operator.revision_store import verify_command_revisions_full
    plan = _current(settings, run_id, token)
    store = PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)
    # Dedicated command barrier snapshot. Source/currentness reads keep their
    # existing independent snapshots, including every late publication check.
    with store.connect() as connection:
        connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        verify_command_revisions_full(connection, run_id, project_id=run_id.rsplit('-runtime-',1)[0])
        _target(settings.storage_root, token)
        def recheck():
            _current(settings, run_id, token)
            return _current(settings, run_id, token)

        body = local.publish(plan, settings.storage_root, token, recheck, return_body=True)
        return VerifiedPackage(run_id, token, body, _has_photo_folder(plan))


@pdf_read_scope()
def download_package(settings, run_id: str, token: str) -> VerifiedPackage:
    with local.retained_export_checks():
        plan = _current(settings, run_id, token)
        return _verified(settings, run_id, token, plan)


def download_photos(settings, run_id: str, token: str) -> tuple[str, bytes]:
    """The photo archive of the current package, for the customer."""
    from product_mvp.operator.postgres import PostgresOperatorStore
    package = download_package(settings, run_id, token)
    if not package.photos:
        raise PackageMissing('EXPORT_PHOTOS_NOT_FOUND')
    project_id = run_id.rsplit('-runtime-', 1)[0]
    store = PostgresOperatorStore(settings.storage_root, settings.database_url.get_secret_value(), settings=settings)
    with store.connect() as connection:
        project = connection.execute('SELECT name FROM projects WHERE id=%s', (project_id,)).fetchone()
    return photo_archive_name(project[0] if project else None, project_id), photo_archive(package.body)
