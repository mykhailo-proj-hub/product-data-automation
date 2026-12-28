from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol


def normalize_part_number(value: str) -> str:
    """Normalize only Unicode representation, edge whitespace, and letter case.

    Internal spaces, punctuation (including hyphens), and leading zeroes are
    intentionally preserved because they can distinguish one sellable item from
    another.
    """

    # NFC treats canonically equivalent Unicode text as the same without the
    # compatibility folding that could collapse visually similar but distinct
    # SKU characters (for example full-width digits).
    return unicodedata.normalize("NFC", value).strip().casefold()


def part_numbers_match(left: str, right: str) -> bool:
    return normalize_part_number(left) == normalize_part_number(right)


class DiscoveryStatus(StrEnum):
    EXACT = "EXACT"
    AMBIGUOUS = "AMBIGUOUS"
    NO_SOURCE = "NO_SOURCE"


class ExtractionStatus(StrEnum):
    EXACT = "EXACT"
    REVIEW = "REVIEW"
    AMBIGUOUS = "AMBIGUOUS"
    NO_SOURCE = "NO_SOURCE"


class AssetKind(StrEnum):
    IMAGE = "IMAGE"
    DOCUMENT = "DOCUMENT"


class ClaimStatus(StrEnum):
    """Evidence status allowed by the workspace atomic-claim contract."""

    SUPPORTED_CURRENT = "SUPPORTED_CURRENT"
    SUPPORTED_ARCHIVED_OFFICIAL = "SUPPORTED_ARCHIVED_OFFICIAL"
    LEGACY_UNVERIFIED = "LEGACY_UNVERIFIED"
    CONFLICT = "CONFLICT"
    MISSING = "MISSING"


class ClaimScope(StrEnum):
    EXACT_VARIANT = "EXACT_VARIANT"
    FAMILY_SERIES = "FAMILY_SERIES"


@dataclass(frozen=True, slots=True)
class SourceDocument:
    requested_url: str
    final_url: str
    status_code: int
    content_type: str
    body: bytes
    fetched_at: str
    sha256: str
    method: str = "http_get"

    @classmethod
    def from_bytes(
        cls,
        *,
        requested_url: str,
        final_url: str,
        status_code: int,
        content_type: str,
        body: bytes,
        fetched_at: str,
        method: str = "http_get",
    ) -> SourceDocument:
        return cls(
            requested_url=requested_url,
            final_url=final_url,
            status_code=status_code,
            content_type=content_type,
            body=body,
            fetched_at=fetched_at,
            sha256=hashlib.sha256(body).hexdigest(),
            method=method,
        )


@dataclass(frozen=True, slots=True)
class Provenance:
    url: str
    excerpt: str
    method: str
    captured_at: str
    source_sha256: str


@dataclass(frozen=True, slots=True)
class ProductCandidate:
    requested_part_number: str
    observed_part_number: str
    url: str
    title: str
    rank: int
    provenance: Provenance

    @property
    def exact(self) -> bool:
        return part_numbers_match(self.requested_part_number, self.observed_part_number)


@dataclass(frozen=True, slots=True)
class DiscoveryResult:
    status: DiscoveryStatus
    requested_part_number: str
    candidates: tuple[ProductCandidate, ...]
    reason: str


@dataclass(frozen=True, slots=True)
class FieldEvidence:
    field: str
    value: Any
    source_label: str
    provenance: Provenance
    claim_status: ClaimStatus
    claim_scope: ClaimScope
    review_required: bool = False
    review_reason: str | None = None


@dataclass(frozen=True, slots=True)
class AssetCandidate:
    kind: AssetKind
    url: str
    filename: str
    provenance: Provenance
    review_required: bool = False
    review_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    status: ExtractionStatus
    requested_part_number: str
    product_url: str | None
    identity: ProductCandidate | None
    evidence: tuple[FieldEvidence, ...]
    assets: tuple[AssetCandidate, ...]
    reason: str
    # Raw bytes remain local and are intentionally omitted from operator/API
    # serializers. Runtime persistence uses them to bind evidence to the exact
    # frozen source snapshot that was parsed.
    source_document: SourceDocument | None = None


class RenderedPageFetcher(Protocol):
    """Optional browser boundary; implementations live outside site adapters."""

    def fetch(self, url: str) -> SourceDocument:
        """Return a fully rendered document without bypassing access controls."""


class SiteAdapter(Protocol):
    def discover(self, part_number: str) -> DiscoveryResult:
        ...

    def extract(self, candidate: ProductCandidate) -> ExtractionResult:
        ...
