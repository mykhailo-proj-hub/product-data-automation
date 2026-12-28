from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator
from product_mvp.fields.variants.policy import VariantPolicy
from product_mvp.fields.accessories.ownership import OwnershipBinding
from product_mvp.fields.accessories.market import AccessoriesMarket


SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)


class ContextValidationError(ValueError):
    """Raised when a project context is unsafe or its approval does not verify."""


class FieldRequirement(StrEnum):
    REQUIRED = "REQUIRED"
    CONDITIONAL = "CONDITIONAL"
    MANUAL_OPTIONAL = "MANUAL_OPTIONAL"


class SourceTier(StrEnum):
    OFFICIAL = "OFFICIAL"
    AUTHORIZED_DEALER = "AUTHORIZED_DEALER"
    VERIFIED_FALLBACK = "VERIFIED_FALLBACK"


class AutomationMode(StrEnum):
    A = "A"
    S = "S"
    M = "M"
    A_S = "A/S"
    S_A = "S+A"


class BoxQtyScope(StrEnum):
    PRESERVE = "PRESERVE"
    FILL = "FILL"


class StrictContextModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        populate_by_name=True,
        str_strip_whitespace=True,
    )


class BoxQtyPolicy(StrictContextModel):
    mode: BoxQtyScope
    scope_source: str = Field(alias="scopeSource", min_length=1)


class PartNumberMatching(StrictContextModel):
    unicode_normalization: str = Field(alias="unicodeNormalization")
    trim_outer_whitespace: bool = Field(alias="trimOuterWhitespace")
    case_insensitive: bool = Field(alias="caseInsensitive")
    preserve_hyphens: bool = Field(alias="preserveHyphens")
    preserve_internal_whitespace: bool = Field(alias="preserveInternalWhitespace")
    preserve_leading_zeroes: bool = Field(alias="preserveLeadingZeroes")
    ambiguous_action: str = Field(alias="ambiguousAction")

    @model_validator(mode="after")
    def validate_matching_policy(self) -> "PartNumberMatching":
        if self.unicode_normalization != "NFC":
            raise ValueError("Part # matching must use NFC Unicode normalization")
        if not self.trim_outer_whitespace or not self.case_insensitive:
            raise ValueError("Part # matching must trim outer whitespace and ignore case")
        if not (
            self.preserve_hyphens
            and self.preserve_internal_whitespace
            and self.preserve_leading_zeroes
        ):
            raise ValueError("Part # matching must preserve hyphens, inner spaces, and zeroes")
        if self.ambiguous_action != "REVIEW":
            raise ValueError("Ambiguous Part # matching must stop for review")
        return self


class BrandIdentity(StrictContextModel):
    manufacturer: str = Field(min_length=1)
    brand_mapping: dict[str, str] = Field(alias="brandMapping")
    part_number_matching: PartNumberMatching = Field(alias="partNumberMatching")
    brand_policy: Literal["MAPPED", "EMPTY_BY_OWNER_DECISION"] = Field(default="MAPPED", alias="brandPolicy")
    decision_ref: str | None = Field(default=None, alias="decisionRef", min_length=1, strict=True)

    @model_serializer(mode="wrap")
    def serialize_brand_policy(self, handler):
        """Preserve approved legacy bytes in every nested model serialization."""
        result = handler(self)
        if self.brand_policy == "MAPPED":
            result.pop("brandPolicy", None)
            result.pop("brand_policy", None)
        if self.decision_ref is None:
            result.pop("decisionRef", None)
            result.pop("decision_ref", None)
        return result

    @field_validator("brand_mapping")
    @classmethod
    def validate_brand_mapping(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not key.strip() or not code.strip() for key, code in value.items()):
            raise ValueError("Brand mapping names and codes must be non-empty")
        return value

    @model_validator(mode="after")
    def validate_manufacturer_mapping(self) -> "BrandIdentity":
        if self.brand_policy == "EMPTY_BY_OWNER_DECISION":
            if self.brand_mapping or not self.decision_ref:
                raise ValueError("Owner-empty Brand policy requires an empty mapping and decisionRef")
        else:
            if self.manufacturer not in self.brand_mapping:
                raise ValueError("Manufacturer must have an explicit internal Brand mapping")
            if self.decision_ref is not None:
                raise ValueError("Mapped Brand policy cannot include an owner-empty decisionRef")
        return self


class FieldContext(StrictContextModel):
    name: str = Field(min_length=1)
    requirement: FieldRequirement
    automation: AutomationMode
    value_format: str = Field(alias="valueFormat", min_length=1)
    evidence_required: bool = Field(alias="evidenceRequired")
    immutable_input: bool = Field(default=False, alias="immutableInput")

    @model_validator(mode="after")
    def validate_semantics(self) -> "FieldContext":
        if self.requirement is FieldRequirement.MANUAL_OPTIONAL:
            if self.automation is not AutomationMode.M:
                raise ValueError("MANUAL_OPTIONAL fields must use M automation")
            if self.evidence_required:
                raise ValueError("Manual optional fields cannot require generated evidence")
        elif self.automation is AutomationMode.M:
            raise ValueError("M automation is reserved for MANUAL_OPTIONAL fields")

        if self.immutable_input and self.name != "Part #":
            raise ValueError("Only Part # may be an immutable project input")
        if self.name == "Part #" and not self.immutable_input:
            raise ValueError("Part # must be marked as immutable input")
        return self


class DimensionPolicy(StrictContextModel):
    input_basis: str = Field(alias="inputBasis")
    output_unit: str = Field(alias="outputUnit")
    mapping: str
    output_order: tuple[str, str, str] = Field(alias="outputOrder")
    ambiguous_action: str = Field(alias="ambiguousAction")
    emit_unit_suffix: bool = Field(alias="emitUnitSuffix")

    @model_validator(mode="after")
    def validate_dimensions(self) -> "DimensionPolicy":
        if self.input_basis != "PRODUCT_ONLY":
            raise ValueError("Only confirmed product dimensions may be used")
        if self.output_unit != "in" or self.emit_unit_suffix:
            raise ValueError("Dimensions must be numeric inches without an in suffix")
        if self.mapping != "SORT_DESCENDING":
            raise ValueError("Dimensions must be sorted in descending order")
        if self.output_order != ("Length", "Width", "Height"):
            raise ValueError("Dimension order must be Length, Width, Height")
        if self.ambiguous_action != "REVIEW":
            raise ValueError("Ambiguous dimensions must stop for review")
        return self


class SourceTierPolicy(StrictContextModel):
    tier: SourceTier
    priority: int = Field(ge=1)
    enabled: bool
    domains: tuple[str, ...]
    include_subdomains: bool = Field(default=False, alias="includeSubdomains")
    requires_official_failure: bool = Field(
        default=False, alias="requiresOfficialFailure"
    )
    requires_human_review: bool = Field(
        default=False, alias="requiresHumanReview"
    )
    requires_official_link_or_redirect: bool = Field(
        default=False, alias="requiresOfficialLinkOrRedirect"
    )

    @field_validator("domains")
    @classmethod
    def validate_domains(cls, domains: tuple[str, ...]) -> tuple[str, ...]:
        normalized = tuple(domain.casefold().rstrip(".") for domain in domains)
        if len(normalized) != len(set(normalized)):
            raise ValueError("Source domains must be unique within a tier")
        for domain in normalized:
            if not DOMAIN_RE.fullmatch(domain):
                raise ValueError(
                    "Source domains must be exact hostnames without scheme, path, or wildcard"
                )
        return normalized

    @model_validator(mode="after")
    def validate_enabled_tier(self) -> "SourceTierPolicy":
        if self.enabled and not self.domains:
            raise ValueError("An enabled source tier must contain at least one domain")
        if self.tier is SourceTier.OFFICIAL:
            if (
                self.requires_official_failure
                or self.requires_human_review
                or self.requires_official_link_or_redirect
            ):
                raise ValueError("Official sources cannot require official failure or review")
        elif not self.requires_official_failure:
            raise ValueError("Non-official tiers require completed official-source search")
        if (
            self.tier is SourceTier.VERIFIED_FALLBACK
            and not self.requires_official_link_or_redirect
            and not self.requires_human_review
        ):
            raise ValueError(
                "Verified fallback requires a current official link/redirect "
                "or mandatory human review"
            )
        if (
            self.tier is not SourceTier.VERIFIED_FALLBACK
            and self.requires_official_link_or_redirect
        ):
            raise ValueError("Official-link fallback policy is valid only for VERIFIED_FALLBACK")
        return self


class CatalogBranch(StrictContextModel):
    branch_kind: Literal['URLSET_PATH_PREFIX'] = Field(alias='branchKind')
    product_path_prefix: str = Field(alias='productPathPrefix')


class SourcePolicy(StrictContextModel):
    tiers: tuple[SourceTierPolicy, ...]
    allow_unlisted_domains: bool = Field(alias="allowUnlistedDomains")
    conflict_action: str = Field(alias="conflictAction")
    manufacturer_ownership: tuple[OwnershipBinding, ...] = Field(default=(), alias="manufacturerOwnership")
    accessories_market: AccessoriesMarket | None = Field(default=None, alias='accessoriesMarket')
    catalog_branch: CatalogBranch | None = Field(default=None, alias='catalogBranch',
                                                 exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_tier_order(self) -> "SourcePolicy":
        expected = {
            SourceTier.OFFICIAL,
            SourceTier.AUTHORIZED_DEALER,
            SourceTier.VERIFIED_FALLBACK,
        }
        actual = {tier.tier for tier in self.tiers}
        if actual != expected or len(self.tiers) != len(expected):
            raise ValueError("Exactly one official, dealer, and verified fallback tier is required")
        ordered = sorted(self.tiers, key=lambda item: item.priority)
        if [item.priority for item in ordered] != [1, 2, 3]:
            raise ValueError("Source priorities must be exactly 1, 2, and 3")
        if [item.tier for item in ordered] != [
            SourceTier.OFFICIAL,
            SourceTier.VERIFIED_FALLBACK,
            SourceTier.AUTHORIZED_DEALER,
        ]:
            raise ValueError("Source priority must be official, verified fallback, dealer")
        if self.allow_unlisted_domains:
            raise ValueError("Unlisted source domains are not allowed")
        if self.conflict_action != "HOLD":
            raise ValueError("Conflicting source facts must put the row on HOLD")
        return self


class AbsentFieldPolicy(StrictContextModel):
    field: str = Field(min_length=1, strict=True)
    reason: str = Field(min_length=1, strict=True)
    decision_ref: str = Field(alias="decisionRef", min_length=1, strict=True)


class ProjectContextPayload(StrictContextModel):
    project_id: str = Field(alias="projectId", min_length=1)
    project_notes: str = Field(alias="projectNotes", min_length=1)
    identity: BrandIdentity
    fields: tuple[FieldContext, ...]
    dimensions: DimensionPolicy
    source_policy: SourcePolicy = Field(alias="sourcePolicy")
    box_qty_policy: BoxQtyPolicy | None = Field(default=None, alias="boxQtyPolicy")
    variants_policy: VariantPolicy | None = Field(default=None, alias="variantsPolicy")
    absent_field_policy: tuple[AbsentFieldPolicy, ...] | None = Field(default=None, alias="absentFieldPolicy")
    original_writeback_enabled: bool = Field(alias="originalWritebackEnabled")

    @model_serializer(mode="wrap")
    def serialize_absent_field_policy(self, handler):
        result = handler(self)
        if self.absent_field_policy is None:
            result.pop("absentFieldPolicy", None)
            result.pop("absent_field_policy", None)
        return result

    @model_validator(mode="after")
    def validate_fields(self) -> "ProjectContextPayload":
        names = [field.name for field in self.fields]
        if len(names) != len(set(names)):
            raise ValueError("Project context field names must be unique")
        if "Part #" not in names:
            raise ValueError("Project context must contain Part #")
        if set(self.dimensions.output_order) - set(names):
            raise ValueError("All dimension output fields must exist in the field policy")
        if self.identity.brand_policy == "EMPTY_BY_OWNER_DECISION":
            brand_fields = {field.name: field for field in self.fields
                            if field.name in {"Brand", "Brand Name"}}
            if set(brand_fields) != {"Brand", "Brand Name"} or any(
                field.requirement is not FieldRequirement.MANUAL_OPTIONAL
                or field.automation is not AutomationMode.M or field.evidence_required
                for field in brand_fields.values()
            ):
                raise ValueError("Owner-empty Brand and Brand Name must be MANUAL_OPTIONAL/M without evidence")
        absent = [item.field for item in self.absent_field_policy or ()]
        required = {field.name for field in self.fields if field.requirement is FieldRequirement.REQUIRED}
        if (len(absent) != len(set(absent)) or set(absent) - required
                or set(absent) & {"Part #", "Box Qty"}):
            raise ValueError("Absent field policy requires unique project fields excluding Part # and Box Qty")
        if self.original_writeback_enabled:
            raise ValueError("MVP Project Context cannot enable original-sheet writeback")
        return self


def effective_box_qty_policy(payload: ProjectContextPayload) -> dict[str, Any]:
    """An unsigned/unknown scope cannot authorize filling customer cells."""
    if payload.box_qty_policy is None:
        return {"mode": "PRESERVE", "scopeSource": None, "needsClarification": True}
    return {"mode": payload.box_qty_policy.mode.value,
            "scopeSource": payload.box_qty_policy.scope_source,
            "needsClarification": False}


class ContextApproval(StrictContextModel):
    status: str
    approved_by: str = Field(alias="approvedBy", min_length=1)
    approved_at: datetime = Field(alias="approvedAt")
    context_sha256: str = Field(alias="contextSha256")

    @field_validator("context_sha256")
    @classmethod
    def validate_hash(cls, value: str) -> str:
        if not SHA256_RE.fullmatch(value):
            raise ValueError("Approval contextSha256 must be lowercase SHA-256")
        return value

    @model_validator(mode="after")
    def validate_approval(self) -> "ContextApproval":
        if self.status != "APPROVED":
            raise ValueError("Only an APPROVED context can be used by the worker")
        if self.approved_at.tzinfo is None or self.approved_at.utcoffset() is None:
            raise ValueError("approvedAt must include a timezone")
        return self


class ProjectContextDocument(StrictContextModel):
    schema_version: str = Field(alias="schemaVersion")
    version: str = Field(min_length=1)
    payload: ProjectContextPayload
    approval: ContextApproval

    @model_validator(mode="after")
    def validate_document(self) -> "ProjectContextDocument":
        if self.schema_version != "PROJECT_CONTEXT_V1":
            raise ValueError("Unsupported Project Context schemaVersion")
        expected = context_sha256(self)
        if self.approval.context_sha256 != expected:
            raise ValueError("Project Context approval hash does not match canonical content")
        return self

    def canonical_material(self) -> dict[str, Any]:
        payload = self.payload.model_dump(by_alias=True, mode="json")
        if self.payload.box_qty_policy is None:
            payload.pop("boxQtyPolicy", None)  # Preserve hashes of approved V1 contexts.
        if self.payload.variants_policy is None:
            payload.pop("variantsPolicy", None)
        if not self.payload.source_policy.manufacturer_ownership:
            payload['sourcePolicy'].pop('manufacturerOwnership', None)
        if self.payload.source_policy.accessories_market is None:
            payload['sourcePolicy'].pop('accessoriesMarket', None)
        return {
            "schemaVersion": self.schema_version,
            "version": self.version,
            "payload": payload,
        }

    def database_record(self) -> dict[str, Any]:
        payload = self.payload.model_dump(by_alias=True, mode="json")
        if self.payload.box_qty_policy is None:
            payload.pop("boxQtyPolicy", None)
        if self.payload.variants_policy is None:
            payload.pop("variantsPolicy", None)
        if not self.payload.source_policy.manufacturer_ownership:
            payload['sourcePolicy'].pop('manufacturerOwnership', None)
        if self.payload.source_policy.accessories_market is None:
            payload['sourcePolicy'].pop('accessoriesMarket', None)
        return {
            "project_id": self.payload.project_id,
            "schema_version": self.schema_version,
            "context_version": self.version,
            "context_sha256": self.approval.context_sha256,
            "context_payload": payload,
            "approved_by": self.approval.approved_by,
            "approved_at": self.approval.approved_at,
        }


def canonical_json(value: Any) -> str:
    """Serialize context material deterministically for hashing and audit storage."""

    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def context_sha256(document: ProjectContextDocument) -> str:
    return hashlib.sha256(
        canonical_json(document.canonical_material()).encode("utf-8")
    ).hexdigest()


def normalized_part_number_key(value: str) -> str:
    """Normalize only Unicode, outer whitespace, and case for identity matching."""

    return unicodedata.normalize("NFC", value.strip()).lower()


def part_numbers_match(expected: str, observed: str) -> bool:
    return bool(expected.strip() and observed.strip()) and (
        normalized_part_number_key(expected) == normalized_part_number_key(observed)
    )


def load_project_context(path: Path) -> ProjectContextDocument:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContextValidationError("Project config cannot be read as JSON") from exc

    try:
        document = ProjectContextDocument.model_validate(raw["projectContext"])
    except KeyError as exc:
        raise ContextValidationError("Project config is missing projectContext") from exc
    except ValueError as exc:
        raise ContextValidationError(str(exc)) from exc

    if raw.get("project_id") != document.payload.project_id:
        raise ContextValidationError("Top-level project_id does not match Project Context")
    if raw.get("manufacturer") != document.payload.identity.manufacturer:
        raise ContextValidationError("Top-level manufacturer does not match Project Context")
    return document
