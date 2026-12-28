from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath

import fitz

from product_mvp.adapter_contract import AssetKind
from product_mvp.evidence.pdf_read_scope import open_pdf, pdf_sha256


class AssetValidationStatus(StrEnum):
    VALID = "VALID"
    REVIEW = "REVIEW"


@dataclass(frozen=True, slots=True)
class ValidatedAsset:
    kind: AssetKind
    status: AssetValidationStatus
    sha256: str
    byte_size: int
    detected_mime_type: str | None
    detected_extension: str | None
    page_count: int | None = None
    width: int | None = None
    height: int | None = None
    review_reason: str | None = None


_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
}

_MIN_PRODUCT_IMAGE_PIXELS = 40_000


def _normalized_content_type(value: str) -> str:
    return value.split(";", 1)[0].strip().casefold()


def _image_signature(body: bytes) -> tuple[str, int | None, int | None] | None:
    if body.startswith(b"\x89PNG\r\n\x1a\n") and len(body) >= 24:
        width, height = struct.unpack(">II", body[16:24])
        return "image/png", width, height
    if body.startswith((b"GIF87a", b"GIF89a")) and len(body) >= 10:
        width, height = struct.unpack("<HH", body[6:10])
        return "image/gif", width, height
    if body.startswith(b"RIFF") and body[8:12] == b"WEBP":
        if len(body) >= 30 and body[12:16] == b"VP8X":
            width = int.from_bytes(body[24:27], "little") + 1
            height = int.from_bytes(body[27:30], "little") + 1
            return "image/webp", width, height
        return "image/webp", None, None
    if body.startswith(b"\xff\xd8"):
        index = 2
        while index + 9 <= len(body):
            if body[index] != 0xFF:
                index += 1
                continue
            marker = body[index + 1]
            index += 2
            if marker in {0xD8, 0xD9}:
                continue
            if index + 2 > len(body):
                break
            segment_length = int.from_bytes(body[index : index + 2], "big")
            if segment_length < 2 or index + segment_length > len(body):
                break
            if marker in {
                0xC0,
                0xC1,
                0xC2,
                0xC3,
                0xC5,
                0xC6,
                0xC7,
                0xC9,
                0xCA,
                0xCB,
                0xCD,
                0xCE,
                0xCF,
            }:
                height = int.from_bytes(body[index + 3 : index + 5], "big")
                width = int.from_bytes(body[index + 5 : index + 7], "big")
                return "image/jpeg", width, height
            index += segment_length
        return "image/jpeg", None, None
    return None


def validate_asset_bytes(
    *,
    kind: AssetKind,
    filename: str,
    body: bytes,
    content_type: str,
) -> ValidatedAsset:
    """Validate downloaded bytes; a URL or filename is never sufficient evidence."""

    digest = pdf_sha256(body) if kind is AssetKind.DOCUMENT else hashlib.sha256(body).hexdigest()
    byte_size = len(body)
    if not body:
        return ValidatedAsset(
            kind=kind,
            status=AssetValidationStatus.REVIEW,
            sha256=digest,
            byte_size=0,
            detected_mime_type=None,
            detected_extension=None,
            review_reason="EMPTY_ASSET",
        )

    expected_content_type = _normalized_content_type(content_type)
    suffix = PurePosixPath(filename.casefold()).suffix
    detected_type: str | None = None
    width: int | None = None
    height: int | None = None
    page_count: int | None = None

    if kind is AssetKind.IMAGE:
        detected = _image_signature(body)
        if detected is not None:
            detected_type, width, height = detected
        if detected_type is None:
            reason = "INVALID_IMAGE_BYTES"
        elif width is not None and height is not None and (width < 1 or height < 1):
            reason = "INVALID_IMAGE_DIMENSIONS"
        else:
            reason = None
    else:
        if not body.startswith(b"%PDF-"):
            reason = "INVALID_PDF_BYTES"
        else:
            try:
                with open_pdf(body) as document:
                    page_count = document.page_count
                    if document.needs_pass:
                        reason = "ENCRYPTED_PDF"
                    elif page_count < 1:
                        reason = "EMPTY_PDF"
                    else:
                        detected_type = "application/pdf"
                        reason = None
            except (fitz.FileDataError, RuntimeError, ValueError):
                reason = "INVALID_PDF_BYTES"

    detected_extension = _EXTENSIONS.get(detected_type)
    if reason is None and expected_content_type != detected_type:
        reason = "CONTENT_TYPE_MISMATCH"
    if reason is None:
        accepted_suffixes = {detected_extension}
        if detected_type == "image/jpeg":
            accepted_suffixes.add(".jpeg")
        if suffix not in accepted_suffixes:
            reason = "FILE_EXTENSION_MISMATCH"
    if (
        reason is None
        and kind is AssetKind.IMAGE
        and width is not None
        and height is not None
        and width * height < _MIN_PRODUCT_IMAGE_PIXELS
    ):
        reason = "LOW_RESOLUTION_IMAGE"

    return ValidatedAsset(
        kind=kind,
        status=(
            AssetValidationStatus.VALID
            if reason is None
            else AssetValidationStatus.REVIEW
        ),
        sha256=digest,
        byte_size=byte_size,
        detected_mime_type=detected_type,
        detected_extension=detected_extension,
        page_count=page_count,
        width=width,
        height=height,
        review_reason=reason,
    )
