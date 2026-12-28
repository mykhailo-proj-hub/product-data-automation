"""Read-only, revision-bound previews of collected assets; never a file browser."""
from __future__ import annotations

import re
from typing import Any, Callable
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from product_mvp.fields.value_format import ExportBlocked
from product_mvp.evidence.media import asset_body
from product_mvp.operator.store import OperatorStoreError
from product_mvp.operator.table_projection_contract import AssetSelector, ProjectionScope

_HASH = re.compile(r"[0-9a-f]{64}\Z")
_IMAGES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


class PreviewAssetNotFound(LookupError):
    pass


def select_preview_asset(report, target_key):
    target = report.get("reviewTargets", {}).get(target_key)
    if not target or target.get("kind") != "ASSET":
        raise PreviewAssetNotFound
    rows = [row for row in report.get("rows", []) if row.get("rowId") == target.get("rowId")]
    position = target.get("position")
    if len(rows) != 1 or type(position) is not int or not 0 <= position < len(rows[0].get("assets", [])):
        raise PreviewAssetNotFound
    return rows[0]["assets"][position]


def _projected_asset(settings_provider, projection, run_id, target_key):
    project_id, separator, _ = run_id.rpartition('-runtime-')
    if projection is None or not separator:
        return None
    try:
        if getattr(settings_provider(), 'p1_table_projection_enabled', False) is not True:
            return None
        scope = ProjectionScope(project_id, run_id)
        capture = projection.capture_for(scope)
        if capture is not None:
            with projection.connect() as connection:
                connection.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                return projection.read(connection, capture, scope, AssetSelector(target_key), as_of=None)
    except Exception:
        return None
    return None


def create_operator_media_router(settings_provider: Callable, store_provider: Callable[[], Any],
                                 *, table_projection=None, security) -> APIRouter:
    router = APIRouter(dependencies=[Depends(security.require_read)])

    @router.get("/v1/operator/runs/{run_id}/assets/{target_key}", include_in_schema=False)
    def preview(run_id: str, target_key: str, revision: str = Query(pattern=r"^[0-9a-f]{64}$")):
        if not _HASH.fullmatch(target_key):
            raise HTTPException(404, "Asset not found")
        hit = _projected_asset(settings_provider, table_projection, run_id, target_key)
        if hit is None:
            try:
                report = store_provider().read_run(run_id)
            except OperatorStoreError:
                raise HTTPException(404, "Run not found") from None
            except Exception:
                raise HTTPException(503, "Review database unavailable") from None
            current_revision = report.get("reviewRevision")
        else:
            current_revision, asset = hit
        if current_revision != revision:
            raise HTTPException(409, "Evidence changed; reload the review")
        if hit is None:
            try:
                asset = select_preview_asset(report, target_key)
            except PreviewAssetNotFound:
                raise HTTPException(404, "Asset not found") from None
        mime = str(asset.get("mimeType", "")).split(";", 1)[0].strip().lower()
        if mime not in _IMAGES | {"application/pdf"}:
            raise HTTPException(415, "This file type cannot be previewed")
        try:
            body = asset_body(settings_provider().storage_root, {
                **asset, "mimeType": mime, "kind": "image" if mime in _IMAGES else "document",
            })
        except (ExportBlocked, OSError, KeyError, TypeError, ValueError):
            raise HTTPException(409, "Archived file unavailable or changed; preview blocked") from None
        filename = str(asset.get("filename") or "document.pdf")
        disposition = "inline" if mime in _IMAGES else "attachment"
        return Response(body, media_type=mime, headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}",
        })

    @router.get("/v1/operator/runs/{run_id}/photo-copies/{row_id}/{sha}/{side}", include_in_schema=False)
    def retouched(run_id: str, row_id: str, sha: str, side: str):
        """Before and after, both as the customer would get them, for one photo of one item of a saved FINAL.

        Named by the original: two originals may give the same copy. Without a copy there is only a "before".
        """
        if not _HASH.fullmatch(sha) or side not in ("before", "after"):
            raise HTTPException(404, "Photo not found")
        from product_mvp.operator.final_values import read_proposal
        from product_mvp.operator.photo_work import shown_photo
        try:
            found = shown_photo(read_proposal(settings_provider().storage_root, run_id), row_id, sha)
        except (OperatorStoreError, OSError, ValueError):
            raise HTTPException(404, "Run not found") from None
        if found is None or side == "after" and found[1] is None:
            raise HTTPException(404, "Photo not found")
        original, copy_sha = found
        from product_mvp.evidence.images import ImageProcessingError, prepare_image
        from product_mvp.evidence.photo_copy import MIME, copy_body
        root = settings_provider().storage_root
        try:
            body, name, mime = ((copy_body(root, copy_sha), copy_sha, MIME) if side == "after" else
                                (asset_body(root, {**original, "kind": "image"}), sha, original["mimeType"]))
            ready, _ = prepare_image(body, filename=name + ".jpg", expected_sha256=name, applicability_approved=True,
                                     source_mime=mime)
        except (ExportBlocked, ImageProcessingError, OSError, KeyError, TypeError, ValueError):
            raise HTTPException(409, "Archived file unavailable or changed; preview blocked") from None
        return Response(ready, media_type="image/jpeg", headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'"})

    return router
