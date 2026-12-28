"""J102 positional authorization only; no product facts, grouping or final values.

The policy is used only through a hash-validated ProjectContextDocument. Existing
contexts omit it and retain their original hashes and PRESERVE behavior.
"""
from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from product_mvp.inputs.headers import normalize_header


VERSION = "VARIANTS_J102_V1"


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def schema_sha256(headers: list[str]) -> str:
    if any(not isinstance(header, str) for header in headers):
        raise ValueError("Headers must be text")
    return _digest(headers)


def column_identity(snapshot_id: str, column_index: int, raw_header: str) -> str:
    if not isinstance(snapshot_id, str) or not snapshot_id.strip():
        raise ValueError("A snapshot identity is required")
    if type(column_index) is not int or column_index < 1 or not isinstance(raw_header, str):
        raise ValueError("A column requires its exact text header and positive position")
    return _digest({"snapshotId": snapshot_id, "columnIndex": column_index,
                    "rawHeader": raw_header})


class PositionalModel(BaseModel):
    # Never trim original headers: approval and identity bind the original bytes.
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class AttributeColumnMapping(PositionalModel):
    column_index: int = Field(alias="columnIndex", strict=True, ge=1)
    raw_header: str = Field(alias="rawHeader", strict=True, min_length=1)
    semantic_key: str = Field(alias="semanticKey", pattern=r"^[a-z][a-z0-9_]*$")
    unit: str = Field(strict=True, min_length=1)
    value_format: Literal["TEXT", "NUMBER"] = Field(alias="valueFormat")

    @model_validator(mode="after")
    def validate_attribute(self) -> "AttributeColumnMapping":
        if not normalize_header(self.raw_header).startswith("attr:"):
            raise ValueError("Only existing Attr: columns may be mapped, not Attributes")
        if not self.unit.strip() or self.unit != self.unit.strip():
            raise ValueError("An explicit unit (or unitless) is required")
        return self


class VariantPolicy(PositionalModel):
    version: Literal["VARIANTS_J102_V1"]
    mode: Literal["PRESERVE", "FILL_BLANK"]
    scope_source: str = Field(alias="scopeSource", min_length=1)
    snapshot_id: str = Field(alias="snapshotId", min_length=1)
    schema_sha256: str = Field(alias="schemaSha256", pattern=r"^[0-9a-f]{64}$")
    variants_column_index: int = Field(alias="variantsColumnIndex", strict=True, ge=1)
    variants_raw_header: str = Field(alias="variantsRawHeader", strict=True, min_length=1)
    attributes: tuple[AttributeColumnMapping, ...] = Field(min_length=1)
    max_axes: Literal[3] = Field(default=3, alias="maxAxes")

    @model_validator(mode="after")
    def validate_scope(self) -> "VariantPolicy":
        if normalize_header(self.variants_raw_header) != "variants":
            raise ValueError("Variants target must be an existing Variants column")
        if any(not text.strip() or text != text.strip()
               for text in (self.scope_source, self.snapshot_id)):
            raise ValueError("Scope and snapshot identifiers must be nonblank and exact")
        positions = [self.variants_column_index, *(a.column_index for a in self.attributes)]
        if len(positions) != len(set(positions)):
            raise ValueError("Variant policy column positions must be unique")
        return self

    def validate_headers(self, headers: list[str], snapshot_id: str | None) -> None:
        if snapshot_id != self.snapshot_id or schema_sha256(headers) != self.schema_sha256:
            raise ValueError("Variant policy snapshot/schema mismatch")
        targets = [(self.variants_column_index, self.variants_raw_header)]
        targets.extend((a.column_index, a.raw_header) for a in self.attributes)
        for index, raw_header in targets:
            if index > len(headers) or headers[index - 1] != raw_header:
                raise ValueError("Mapped Variants/Attr column is absent or changed")


def pending_field_contract(mapping: dict | None, mode: str) -> dict:
    """Positional authorization; actual values still require the whole-group proof."""
    return {"automation": "A" if mode == 'FILL_BLANK' else "PRESERVE", "targetAutomation": "A",
            "writePolicy": mode, "requirement": "CONDITIONAL",
            "evidenceRequired": True, "generator": "VARIANT_GROUP" if mode == 'FILL_BLANK' else "NONE",
            "missingValueAction": "REVIEW" if mode == "FILL_BLANK" else "PRESERVE",
            "ruleOrigin": VERSION, "variantPolicyVersion": VERSION,
            "runtimeEnabled": mode == 'FILL_BLANK', "groupProofRequired": True,
            "format": mapping["valueFormat"] if mapping else "COMMA_SEPARATED_OTHER_PART_NUMBERS",
            "createAbsentColumn": False, "autonomousFinalWriteback": False}
