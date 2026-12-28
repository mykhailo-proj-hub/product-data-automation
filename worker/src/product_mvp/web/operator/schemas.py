"""Validated operator HTTP request bodies."""
from __future__ import annotations
from typing import Any
from pydantic import BaseModel, Field, ConfigDict, model_validator

class FinalVersionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: dict[str, str]
    choices: list[dict[str, Any]] = Field(max_length=125000)


class PdfColumnMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fieldName: str = Field(min_length=1, max_length=100)
    columnIndex: int = Field(gt=0, strict=True)
    unit: str = Field(max_length=10)
    basis: str = Field(pattern=r"^PRODUCT$")


class OperatorDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(pattern=r"^(APPROVE|REJECT|CORRECT|STOP|FAMILY_ONLY)$")
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    target_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_decision_id: int | None = Field(default=None, gt=0)
    reviewer: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=2_000)
    idempotency_key: str = Field(
        min_length=1,
        max_length=96,
        pattern=r"^[A-Za-z0-9_-]+$",
    )
    corrected_value: Any = None
    pdf_mapping: PdfColumnMapping | None = None
    correction_proof: dict[str, Any] | None = None
    source_applicability: dict[str, Any] | None = None

    @model_validator(mode="after")
    def correction_has_target(self) -> "OperatorDecisionRequest":
        if not self.reviewer.strip() or not self.reason.strip():
            raise ValueError("Reviewer and reason must not be blank")
        if self.action == "CORRECT" and self.corrected_value is None:
            raise ValueError("CORRECT requires a value")
        return self


class GroupReviewItem(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target_key: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_revision: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_decision_id: int | None = Field(default=None, gt=0)
    pdf_mapping: PdfColumnMapping | None = None


class SourceApplicability(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target_key: str = Field(pattern=r'^[0-9a-f]{64}$')
    expected_decision_id: int | None = Field(default=None, gt=0)
    exact_item_confirmed: bool = Field(strict=True)
    locator: str = Field(min_length=8, max_length=2000)
    explanation: str = Field(min_length=8, max_length=2000)


class ReviewGroupRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: str = Field(pattern=r'^[0-9a-f]{64}$')
    row_id: str = Field(min_length=1, max_length=96, pattern=r'^[A-Za-z0-9_-]+$')
    mode: str = Field(pattern=r'^(SOURCE_FACTS|FINAL_FIELDS)$')
    reviewer: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=2000)
    idempotency_key: str = Field(min_length=1, max_length=64, pattern=r'^[A-Za-z0-9_-]+$')
    source_sha256: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')
    applicability: SourceApplicability | None = None
    items: list[GroupReviewItem] = Field(max_length=5000)


class ReviewQueueRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: str = Field(pattern=r'^[0-9a-f]{64}$')
    target_key: str = Field(pattern=r'^[0-9a-f]{64}$')
    action: str = Field(pattern=r'^(DEFER|RESUME|EXCLUDE|RESTORE)$')
    expected_queue_event_id: int | None = Field(default=None, gt=0)
    reviewer: str = Field(min_length=1, max_length=120)
    reason: str = Field(min_length=1, max_length=2000)
    idempotency_key: str = Field(min_length=1, max_length=96, pattern=r'^[A-Za-z0-9_-]+$')
