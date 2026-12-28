"""Shared runtime types and application errors, independent of HTTP."""
from __future__ import annotations
from dataclasses import dataclass
from pydantic import BaseModel, ConfigDict, Field

class RuntimePersistenceError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class RuntimeRowScope:
    adapter_run_id: int
    adapter_row_run_id: int
    product_row_id: int
    project_id: str
    project_context_version_id: int
    part_number: str
    part_number_sha256: str
    row_status: str


class RuntimeExecutionError(RuntimeError):
    pass


class RuntimeServiceError(RuntimeError):
    def __init__(self, status_code: int, detail: object):
        self.status_code = status_code
        self.detail = detail
        super().__init__(str(detail))


class RuntimeStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    projectId: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    runLabel: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    maxRows: int = Field(default=1, ge=1, le=30)
