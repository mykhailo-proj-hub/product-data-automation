"""Shared P1 interface for the explicit readiness=none shadow display."""
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

DTO_VERSION = 'p1-project-table-v1'
CELL_DTO_VERSION = 'p1-cell-row-v1'
ASSET_DTO_VERSION = 'p1-run-asset-v1'
RESULT_DTO_VERSION = 'p1-result-screen-v1'


@dataclass(frozen=True, slots=True)
class ProjectionScope:
    project_id: str
    requested_runtime_id: str | None

    # Omitted runtime identity is distinct from an explicit runtime selector.


@dataclass(frozen=True, slots=True)
class TableSelector:
    page: int
    filter: str
    query: str


@dataclass(frozen=True, slots=True)
class CellSelector:
    row_id: str
    field: str


@dataclass(frozen=True, slots=True)
class AssetSelector:
    target_key: str


@dataclass(frozen=True, slots=True)
class ResultSelector:
    part: str  # 'parts', 'target' or 'table': three answers of one stored build
    table: TableSelector | None = None


@dataclass(frozen=True, slots=True)
class ChangeVector:
    project_count: int
    project_max_id: int
    global_count: int
    global_max_id: int


@dataclass(frozen=True, slots=True)
class CapturedTableToken:
    scope: ProjectionScope
    projection_key: bytes
    token_sha256: bytes
    input_identity: bytes
    changes: ChangeVector
    expiry: datetime | None
    snapshot: str
    connection: object
    verified_for_publish: bool = False
    # This transient archive lease is checked live and never persisted on a DTO.
    scrub_valid_until: datetime | None = None
    # None preserves the original shadow fixture/storage contract. Split captures
    # always supply the independently persisted publication proof fingerprint.
    publication_sha256: bytes | None = None


@dataclass(frozen=True, slots=True)
class ProjectedTable:
    projection_key: bytes
    token_sha256: bytes
    input_identity: bytes
    dto_version: str
    payload: bytes
    payload_sha256: bytes
    expiry: datetime | None

    publication_sha256: bytes | None = None

    # All ordered display rows with blocker, global counts, columns, result
    # and selection. No query, filter, page or asOf enters the stored payload.


class UnprovableTableProjection(RuntimeError):
    """The caller uses the existing guarded read for this request."""


class CaptureToken(Protocol):
    def __call__(
        self, connection: object, scope: ProjectionScope, *, now: datetime,
        verify_files: bool = False,
    ) -> CapturedTableToken: ...


class ProjectionRepository(Protocol):
    def read(
        self, connection: object, token: CapturedTableToken, *, now: datetime
    ) -> ProjectedTable | None: ...

    def publish(
        self, connection: object, projection: ProjectedTable, rechecked: CapturedTableToken, *, now: datetime
    ) -> bool: ...


class BuildStockTable(Protocol):
    def __call__(self, connection: object, scope: ProjectionScope) -> dict[str, Any]: ...
