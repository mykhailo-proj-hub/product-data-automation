from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import uuid
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import product_mvp.inputs.snapshot as input_snapshot
from product_mvp.inputs.snapshot import (
    PART_NUMBER_HEADER,
    SnapshotValidationError,
    load_snapshot_project_config,
)
from product_mvp.inputs.policy import build_registry, sha256_file
from product_mvp.inputs.context import (
    AutomationMode,
    FieldContext,
    ProjectContextDocument,
    load_project_context,
    normalized_part_number_key,
)


SCHEMA_VERSION = "SUPERVISED_LEARNING_V2"
EXAMPLE_FORMAT = "EVIDENCE_BOUND_TEACHER_EXAMPLE_V1"
CALIBRATION_VERSION = "P025_TEACHER_CALIBRATION_V1"
SPLIT_ALGORITHM = "SHA256_RANKED_GROUPED_V1"
SOURCE_ROLE = "HISTORICAL_REFERENCE_LABELS_ONLY"

FIELD_USE_APPROVED_CONSTANT = "APPROVED_PROJECT_CONSTANT"
FIELD_USE_EVIDENCE_TARGET = "EVIDENCE_BOUND_TARGET"
FIELD_USE_FORMAT_REFERENCE = "FORMAT_REFERENCE_ONLY"

FORMAT_REFERENCE_FIELDS = frozenset(
    {"Datasheets", "Image", "Images", "Manuf Link"}
)
NUMERIC_FIELDS = frozenset({"Weight", "Length", "Width", "Height"})
CATEGORICAL_SUGGESTION_FIELDS = frozenset(
    {"Brand Name", "Category", "Google Product Category", "Unit of Measure"}
)
PLACEHOLDER_IMAGE_DEFAULT = "Photo_Coming_Soon.png"
FORMULA_PREFIXES = ("=", "+", "-", "@")
HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)


class SupervisedTrainingError(RuntimeError):
    """Raised when historical reference labels are unsafe or ambiguous."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code

    def public_issue(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self)}


@dataclass(frozen=True, slots=True)
class SupervisedPolicy:
    training_percent: int
    seed: str
    excluded_fields: tuple[str, ...]
    placeholder_image: str
    historical_fallback_domains: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LearningField:
    name: str
    use: str
    requirement: str
    automation: str
    evidence_required: bool
    value_format: str

    def manifest_payload(self) -> dict[str, object]:
        return {
            "name": self.name,
            "use": self.use,
            "requirement": self.requirement,
            "automation": self.automation,
            "evidenceRequired": self.evidence_required,
            "valueFormat": self.value_format,
        }


@dataclass(frozen=True, slots=True)
class TeacherExample:
    project_id: str
    record_id: str
    split: str
    source_row: int
    part_number: str
    evidence_targets: dict[str, str]
    format_references: dict[str, str]
    missing_labels: tuple[str, ...]
    masked_labels: dict[str, str]
    reference_annotations: dict[str, str]

    def payload(self) -> dict[str, object]:
        return {
            "format": EXAMPLE_FORMAT,
            "projectId": self.project_id,
            "recordId": self.record_id,
            "split": self.split,
            "sourceRow": self.source_row,
            "input": {PART_NUMBER_HEADER: self.part_number},
            "labels": {
                "evidenceBoundTargets": self.evidence_targets,
                "formatReferences": self.format_references,
            },
            "missingLabels": list(self.missing_labels),
            "maskedLabels": self.masked_labels,
            "referenceAnnotations": self.reference_annotations,
        }

    def blind_payload(self) -> dict[str, object]:
        return self.input_only_payload()

    def input_only_payload(self) -> dict[str, object]:
        return {
            "format": EXAMPLE_FORMAT,
            "projectId": self.project_id,
            "recordId": self.record_id,
            "split": self.split,
            "sourceRow": self.source_row,
            "input": {PART_NUMBER_HEADER: self.part_number},
            "labelsIncluded": False,
        }


@dataclass(frozen=True, slots=True)
class SupervisedPlan:
    project_id: str
    manufacturer: str
    source_path: Path
    source_sha256: str
    context_sha256: str
    registry_version: str
    rules_sha256: str
    column_selection_sha256: str
    policy: SupervisedPolicy
    fields: tuple[LearningField, ...]
    train: tuple[TeacherExample, ...]
    validation: tuple[TeacherExample, ...]
    blind: tuple[TeacherExample, ...]
    calibration: dict[str, Any]
    quality_report: dict[str, Any]
    dataset_id: str

    @property
    def target_field_count(self) -> int:
        return len(self.fields)


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _sha256_json(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _load_raw_config(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SupervisedTrainingError(
            "INVALID_PROJECT_CONFIG", "Project config is not valid UTF-8 JSON"
        ) from exc
    if not isinstance(raw, dict):
        raise SupervisedTrainingError(
            "INVALID_PROJECT_CONFIG", "Project config root must be a JSON object"
        )
    return raw


def _load_supervised_policy(raw: dict[str, Any]) -> SupervisedPolicy:
    payload = raw.get("supervisedLearning")
    if not isinstance(payload, dict) or payload.get("enabled") is not True:
        raise SupervisedTrainingError(
            "SUPERVISED_LEARNING_NOT_APPROVED",
            "Project config must explicitly enable offline supervised learning",
        )
    if payload.get("schemaVersion") != SCHEMA_VERSION:
        raise SupervisedTrainingError(
            "UNSUPPORTED_LEARNING_SCHEMA",
            f"supervisedLearning.schemaVersion must be {SCHEMA_VERSION}",
        )
    if payload.get("sourceRole") != SOURCE_ROLE:
        raise SupervisedTrainingError(
            "UNSAFE_SOURCE_ROLE",
            "Completed cells may be used only as historical reference labels and candidate claims",
        )
    if payload.get("blindRowsFromSnapshot") is not True:
        raise SupervisedTrainingError(
            "BLIND_SET_NOT_LOCKED",
            "Blind rows must come from the immutable snapshot selection",
        )
    if payload.get("runtimeMountAllowed") is not False:
        raise SupervisedTrainingError(
            "RUNTIME_MOUNT_NOT_FORBIDDEN",
            "Historical labels must remain unavailable to the runtime worker",
        )
    if payload.get("openAiFineTuningEnabled") is not False:
        raise SupervisedTrainingError(
            "REMOTE_FINE_TUNING_NOT_APPROVED",
            "This stage cannot send historical labels to a remote fine-tuning API",
        )

    split = payload.get("split")
    if not isinstance(split, dict) or split.get("algorithm") != SPLIT_ALGORITHM:
        raise SupervisedTrainingError(
            "UNSUPPORTED_SPLIT",
            f"supervisedLearning.split.algorithm must be {SPLIT_ALGORITHM}",
        )
    try:
        training_percent = int(split.get("trainingPercent"))
    except (TypeError, ValueError) as exc:
        raise SupervisedTrainingError(
            "INVALID_TRAINING_PERCENT", "trainingPercent must be an integer"
        ) from exc
    if not 50 <= training_percent <= 90:
        raise SupervisedTrainingError(
            "INVALID_TRAINING_PERCENT",
            "trainingPercent must be between 50 and 90",
        )
    seed = split.get("seed")
    if not isinstance(seed, str) or not seed.strip():
        raise SupervisedTrainingError("INVALID_SPLIT_SEED", "split.seed is required")

    excluded = payload.get("excludedFields")
    if not isinstance(excluded, list) or any(
        not isinstance(field, str) or not field for field in excluded
    ):
        raise SupervisedTrainingError(
            "INVALID_EXCLUDED_FIELDS", "excludedFields must be a non-empty string array"
        )
    excluded_fields = tuple(excluded)
    if PART_NUMBER_HEADER not in excluded_fields or "Attributes" not in excluded_fields:
        raise SupervisedTrainingError(
            "MANDATORY_EXCLUSION_MISSING",
            "Part # and manual Attributes must be excluded from supervised targets",
        )

    placeholder = payload.get("placeholderImage", PLACEHOLDER_IMAGE_DEFAULT)
    if not isinstance(placeholder, str) or not placeholder.strip():
        raise SupervisedTrainingError(
            "INVALID_PLACEHOLDER_IMAGE", "placeholderImage must be non-empty"
        )

    raw_fallbacks = payload.get("historicalFallbackSources", [])
    if not isinstance(raw_fallbacks, list):
        raise SupervisedTrainingError(
            "INVALID_HISTORICAL_FALLBACKS",
            "historicalFallbackSources must be an array",
        )
    fallback_domains: list[str] = []
    for item in raw_fallbacks:
        if not isinstance(item, dict):
            raise SupervisedTrainingError(
                "INVALID_HISTORICAL_FALLBACKS",
                "Every historical fallback must be an object",
            )
        domain = item.get("domain")
        if (
            not isinstance(domain, str)
            or not domain.strip()
            or "://" in domain
            or "/" in domain
            or HOSTNAME_RE.fullmatch(domain.strip().casefold().rstrip(".")) is None
        ):
            raise SupervisedTrainingError(
                "INVALID_HISTORICAL_FALLBACK_DOMAIN",
                "Historical fallback domain must be an exact hostname",
            )
        if item.get("kind") != "MANUFACTURER_CATALOG_PDF":
            raise SupervisedTrainingError(
                "INVALID_HISTORICAL_FALLBACK_KIND",
                "P025 fallback must be a manufacturer catalog PDF",
            )
        if (
            item.get("requiresOfficialProductAbsence") is not True
            or item.get("requiresHumanReview") is not True
        ):
            raise SupervisedTrainingError(
                "UNSAFE_HISTORICAL_FALLBACK",
                "Historical fallback requires official-page failure and human review",
            )
        fallback_domains.append(domain.strip().casefold().rstrip("."))
    if len(fallback_domains) != len(set(fallback_domains)):
        raise SupervisedTrainingError(
            "DUPLICATE_HISTORICAL_FALLBACK",
            "Historical fallback domains must be unique",
        )
    return SupervisedPolicy(
        training_percent=training_percent,
        seed=seed.strip(),
        excluded_fields=excluded_fields,
        placeholder_image=placeholder.strip(),
        historical_fallback_domains=tuple(fallback_domains),
    )


def _resolve_source(source_path: Path, allowed_root: Path) -> Path:
    try:
        resolved_root = allowed_root.resolve(strict=True)
    except OSError as exc:
        raise SupervisedTrainingError(
            "HISTORICAL_ROOT_NOT_FOUND", "Historical source root is unavailable"
        ) from exc

    candidate = source_path
    if not candidate.is_file():
        candidate = resolved_root / source_path.name
    try:
        resolved_source = candidate.resolve(strict=True)
    except OSError as exc:
        raise SupervisedTrainingError(
            "SOURCE_NOT_FOUND", "Configured historical CSV is unavailable"
        ) from exc
    if not resolved_source.is_relative_to(resolved_root):
        raise SupervisedTrainingError(
            "SOURCE_OUTSIDE_ALLOWED_ROOT",
            "Configured historical CSV is outside the approved root",
        )
    if not resolved_source.is_file() or resolved_source.suffix.casefold() != ".csv":
        raise SupervisedTrainingError(
            "INVALID_SOURCE_FILE", "Historical teacher source must be a CSV file"
        )
    return resolved_source


def _registry_policy_map(registry: dict[str, Any]) -> dict[str, dict[str, Any]]:
    policies = registry.get("policies")
    if not isinstance(policies, list):
        raise SupervisedTrainingError(
            "INVALID_POLICY_REGISTRY", "Canonical registry has no policy list"
        )
    result: dict[str, dict[str, Any]] = {}
    for item in policies:
        if not isinstance(item, dict):
            continue
        name = item.get("columnName")
        if isinstance(name, str) and name:
            result[name] = item
    return result


def _learning_fields(
    context: ProjectContextDocument,
    policy: SupervisedPolicy,
    registry: dict[str, Any],
) -> tuple[LearningField, ...]:
    canonical = _registry_policy_map(registry)
    fields: list[LearningField] = []
    for field in context.payload.fields:
        if field.name in policy.excluded_fields:
            continue
        registry_field = canonical.get(field.name)
        if registry_field is None or registry_field.get("selected") != "yes":
            raise SupervisedTrainingError(
                "FIELD_NOT_CANONICALLY_SELECTED",
                f"Project field {field.name!r} is not selected=yes in canonical policy",
            )
        if field.immutable_input or field.automation is AutomationMode.M:
            raise SupervisedTrainingError(
                "UNSAFE_TARGET_FIELD",
                f"Immutable/manual field {field.name!r} cannot be a target",
            )
        if not bool(registry_field.get("can_propose")):
            raise SupervisedTrainingError(
                "FIELD_CANNOT_BE_PROPOSED",
                f"Canonical policy forbids proposals for {field.name!r}",
            )

        use = FIELD_USE_EVIDENCE_TARGET
        if field.name == "Brand":
            use = FIELD_USE_APPROVED_CONSTANT
        elif field.name in FORMAT_REFERENCE_FIELDS:
            use = FIELD_USE_FORMAT_REFERENCE
        fields.append(
            LearningField(
                name=field.name,
                use=use,
                requirement=field.requirement.value,
                automation=field.automation.value,
                evidence_required=field.evidence_required,
                value_format=field.value_format,
            )
        )
    if not fields:
        raise SupervisedTrainingError("NO_TARGET_FIELDS", "No safe target fields remain")
    return tuple(fields)


def _record_id(
    project_id: str, context_sha256: str, source_row: int, part_number: str
) -> str:
    return hashlib.sha256(
        (
            f"{project_id}\0{context_sha256}\0{source_row}\0"
            f"{normalized_part_number_key(part_number)}"
        ).encode("utf-8")
    ).hexdigest()


def _split_key(seed: str, part_number: str) -> str:
    return hashlib.sha256(
        f"{seed}\0{normalized_part_number_key(part_number)}".encode("utf-8")
    ).hexdigest()


def _is_formula_like(value: str) -> bool:
    return value.lstrip().startswith(FORMULA_PREFIXES)


def _allowed_source_host(url: str, context: ProjectContextDocument) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").casefold().rstrip(".")
    except ValueError:
        return False
    if parsed.scheme.casefold() not in {"http", "https"} or not host:
        return False
    for tier in context.payload.source_policy.tiers:
        if not tier.enabled:
            continue
        for domain in tier.domains:
            if host == domain or (tier.include_subdomains and host.endswith(f".{domain}")):
                return True
    return False


def _url_host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").casefold().rstrip(".")
    except ValueError:
        return ""


def _contains_placeholder(value: str, placeholder: str) -> bool:
    expected = Path(placeholder).name.casefold()
    candidates = [part.strip() for part in value.split(",") if part.strip()]
    return any(Path(candidate).name.casefold() == expected for candidate in candidates)


def _decimal(value: str) -> Decimal | None:
    try:
        parsed = Decimal(value)
    except (InvalidOperation, ValueError):
        return None
    if not parsed.is_finite():
        return None
    return parsed


def _mask_reason(
    field: LearningField,
    value: str,
    *,
    context: ProjectContextDocument,
    placeholder_image: str,
    historical_fallback_domains: tuple[str, ...],
) -> str | None:
    if field.name == "Manuf Link" and not _allowed_source_host(value, context):
        if _url_host(value) not in historical_fallback_domains:
            return "UNAPPROVED_SOURCE_DOMAIN"
    if field.name in {"Image", "Images"} and _contains_placeholder(
        value, placeholder_image
    ):
        return "CUSTOMER_PLACEHOLDER_NOT_A_PRODUCT_ASSET"
    if field.name == "Datasheets":
        try:
            payload = json.loads(value)
        except json.JSONDecodeError:
            return "INVALID_DATASHEETS_JSON"
        if not isinstance(payload, dict):
            return "INVALID_DATASHEETS_JSON"
    if field.name in NUMERIC_FIELDS:
        parsed = _decimal(value)
        if parsed is None or parsed <= 0:
            return "INVALID_POSITIVE_NUMBER"
    if field.name == "Box Qty":
        parsed = _decimal(value)
        if parsed is None or parsed < 1 or parsed != parsed.to_integral_value():
            return "INVALID_BOX_QUANTITY"
    return None


def _build_example(
    *,
    project_id: str,
    context: ProjectContextDocument,
    fields: tuple[LearningField, ...],
    row_map: dict[str, str],
    source_row: int,
    split: str,
    placeholder_image: str,
    historical_fallback_domains: tuple[str, ...],
) -> TeacherExample:
    part_number = row_map[PART_NUMBER_HEADER]
    evidence_targets: dict[str, str] = {}
    format_references: dict[str, str] = {}
    missing: list[str] = []
    masked: dict[str, str] = {}
    annotations: dict[str, str] = {}
    for field in fields:
        if field.use == FIELD_USE_APPROVED_CONSTANT:
            continue
        value = row_map[field.name]
        if not value.strip():
            missing.append(field.name)
            continue
        reason = _mask_reason(
            field,
            value,
            context=context,
            placeholder_image=placeholder_image,
            historical_fallback_domains=historical_fallback_domains,
        )
        if reason:
            masked[field.name] = reason
            continue
        if field.use == FIELD_USE_FORMAT_REFERENCE:
            format_references[field.name] = value
            if (
                field.name == "Manuf Link"
                and _url_host(value) in historical_fallback_domains
            ):
                annotations[field.name] = (
                    "MANUFACTURER_CATALOG_FALLBACK_REQUIRES_OFFICIAL_ABSENCE_AND_REVIEW"
                )
        else:
            evidence_targets[field.name] = value
    return TeacherExample(
        project_id=project_id,
        record_id=_record_id(
            project_id,
            context.approval.context_sha256,
            source_row,
            part_number,
        ),
        split=split,
        source_row=source_row,
        part_number=part_number,
        evidence_targets=evidence_targets,
        format_references=format_references,
        missing_labels=tuple(sorted(missing)),
        masked_labels=dict(sorted(masked.items())),
        reference_annotations=dict(sorted(annotations.items())),
    )


def _format_kind(value: str) -> str:
    if _decimal(value) is not None:
        return "numeric"
    if value.startswith("http://") or value.startswith("https://"):
        return "url"
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, (dict, list)):
        return "json"
    if re.search(r"<\s*/?\s*[a-zA-Z][^>]*>", value):
        return "html"
    if Path(value).suffix and "\n" not in value and len(value) < 512:
        return "filename_or_short_text"
    return "plain_text"


def _numeric_summary(values: Iterable[str]) -> dict[str, str] | None:
    parsed = sorted(value for item in values if (value := _decimal(item)) is not None)
    if not parsed:
        return None
    middle = len(parsed) // 2
    median = (
        parsed[middle]
        if len(parsed) % 2
        else (parsed[middle - 1] + parsed[middle]) / Decimal(2)
    )
    return {
        "minimum": format(parsed[0], "f"),
        "median": format(median, "f"),
        "maximum": format(parsed[-1], "f"),
        "use": "ANOMALY_DETECTION_ONLY",
    }


def _profile_values(
    examples: tuple[TeacherExample, ...], field: LearningField
) -> list[str]:
    values: list[str] = []
    for example in examples:
        if field.use == FIELD_USE_FORMAT_REFERENCE:
            value = example.format_references.get(field.name)
        elif field.use == FIELD_USE_APPROVED_CONSTANT:
            value = None
        else:
            value = example.evidence_targets.get(field.name)
        if value is not None:
            values.append(value)
    return values


def _build_calibration(
    *,
    context: ProjectContextDocument,
    fields: tuple[LearningField, ...],
    train: tuple[TeacherExample, ...],
    registry: dict[str, Any],
    historical_fallback_domains: tuple[str, ...],
) -> dict[str, Any]:
    if context.payload.identity.brand_policy != "MAPPED":
        raise SupervisedTrainingError(
            "BRAND_POLICY_UNSUPPORTED_FOR_CALIBRATION",
            "Supervised calibration requires an explicit mapped Brand policy",
        )
    training_payload = [example.payload() for example in train]
    field_profiles: dict[str, Any] = {}
    vocabularies: dict[str, list[dict[str, object]]] = {}
    for field in fields:
        values = _profile_values(train, field)
        formats = Counter(_format_kind(value) for value in values)
        profile: dict[str, Any] = {
            "use": field.use,
            "support": len(values),
            "coveragePercent": round(100 * len(values) / len(train), 2),
            "uniqueCount": len(set(values)),
            "formatCounts": dict(sorted(formats.items())),
        }
        numeric = _numeric_summary(values)
        if field.name in NUMERIC_FIELDS or field.name == "Box Qty":
            profile["numericRange"] = numeric
        if field.name in FORMAT_REFERENCE_FIELDS:
            extensions = Counter(
                Path(part.strip()).suffix.casefold() or "<none>"
                for value in values
                for part in value.split(",")
                if part.strip() and not value.startswith(("http://", "https://"))
            )
            if extensions:
                profile["extensionCounts"] = dict(sorted(extensions.items()))
        field_profiles[field.name] = profile

        if field.name in CATEGORICAL_SUGGESTION_FIELDS:
            counts = Counter(values)
            vocabularies[field.name] = [
                {"value": value, "support": count, "use": "SUGGESTION_REQUIRES_REVIEW"}
                for value, count in sorted(
                    counts.items(), key=lambda item: (-item[1], item[0])
                )
            ]

    brand_code = context.payload.identity.brand_mapping[
        context.payload.identity.manufacturer
    ]
    enabled_domains = sorted(
        {
            domain
            for tier in context.payload.source_policy.tiers
            if tier.enabled
            for domain in tier.domains
        }
    )
    return {
        "schemaVersion": CALIBRATION_VERSION,
        "projectId": context.payload.project_id,
        "contextSha256": context.approval.context_sha256,
        "registryVersion": str(registry["version"]),
        "trainingDataSha256": _sha256_json(training_payload),
        "trainingExampleCount": len(train),
        "approvedConstants": {
            "Brand": {
                "value": brand_code,
                "source": "APPROVED_PROJECT_CONTEXT",
                "requiresExactManufacturerIdentity": True,
            }
        },
        "suggestionVocabularies": vocabularies,
        "fieldProfiles": field_profiles,
        "allowedCurrentSourceDomains": enabled_domains,
        "historicalFallbackSourceDomains": list(historical_fallback_domains),
        "guardrails": {
            "partNumberToFactInferenceAllowed": False,
            "currentEvidenceRequiredForFactualOutput": True,
            "formatReferencesAreFacts": False,
            "numericRangesMayFillMissingValues": False,
            "categoriesRequireReview": True,
            "blankConditionalCellMeansNotApplicable": False,
            "blindLabelsUsed": False,
            "validationLabelsUsed": False,
            "historicalFallbackRequiresOfficialProductAbsence": True,
            "historicalFallbackRequiresHumanReview": True,
        },
    }


def _dimension_violations(examples: Iterable[TeacherExample]) -> int:
    violations = 0
    for example in examples:
        values = [example.evidence_targets.get(name) for name in ("Length", "Width", "Height")]
        if any(value is None for value in values):
            continue
        parsed = [_decimal(value or "") for value in values]
        if any(value is None for value in parsed):
            violations += 1
            continue
        length, width, height = parsed
        if not (length >= width >= height):
            violations += 1
    return violations


def _build_quality_report(
    *,
    source_row_count: int,
    fields: tuple[LearningField, ...],
    train: tuple[TeacherExample, ...],
    validation: tuple[TeacherExample, ...],
    blind: tuple[TeacherExample, ...],
) -> dict[str, Any]:
    nonblind = train + validation
    coverage: dict[str, Any] = {}
    for field in fields:
        if field.use == FIELD_USE_APPROVED_CONSTANT:
            coverage[field.name] = {
                "use": field.use,
                "supervisedLabelCount": 0,
                "source": "APPROVED_PROJECT_CONTEXT",
            }
            continue
        values = _profile_values(nonblind, field)
        missing = sum(field.name in item.missing_labels for item in nonblind)
        masked = Counter(
            item.masked_labels[field.name]
            for item in nonblind
            if field.name in item.masked_labels
        )
        coverage[field.name] = {
            "use": field.use,
            "supervisedLabelCount": len(values),
            "missingLabelCount": missing,
            "maskedLabelCount": sum(masked.values()),
            "maskedReasons": dict(sorted(masked.items())),
            "reviewOnlyReferenceCount": sum(
                field.name in item.reference_annotations for item in nonblind
            ),
        }
    return {
        "schemaVersion": "SUPERVISED_DATA_QUALITY_V1",
        "sourceDataRowCount": source_row_count,
        "splitCounts": {
            "train": len(train),
            "validation": len(validation),
            "blind": len(blind),
        },
        "fieldCoverage": coverage,
        "checks": {
            "partNumbersUnique": True,
            "blindLabelsSerialized": False,
            "blindLabelsUsedForCalibration": False,
            "validationLabelsUsedForCalibration": False,
            "dimensionOrderViolationCountNonBlind": _dimension_violations(nonblind),
            "originalSourceModified": False,
        },
    }


def build_supervised_plan(
    project_config_path: Path,
    *,
    allowed_source_root: Path,
    registry: dict[str, Any],
) -> SupervisedPlan:
    raw = _load_raw_config(project_config_path)
    policy = _load_supervised_policy(raw)
    snapshot = load_snapshot_project_config(project_config_path)
    context = load_project_context(project_config_path)
    if snapshot.project_id != context.payload.project_id:
        raise SupervisedTrainingError(
            "PROJECT_ID_MISMATCH", "Snapshot and Project Context project IDs differ"
        )

    source_path = _resolve_source(snapshot.source_path, allowed_source_root)
    source_sha256 = sha256_file(source_path)
    if source_sha256 != snapshot.expected_source_sha256:
        raise SupervisedTrainingError(
            "SOURCE_HASH_MISMATCH",
            "Historical CSV does not match the approved source hash",
        )
    headers, records = input_snapshot._read_csv_records(
        source_path, header_row=snapshot.header_row
    )
    if sha256_file(source_path) != source_sha256:
        raise SupervisedTrainingError(
            "SOURCE_CHANGED_DURING_READ", "Historical CSV changed during validation"
        )
    part_positions = [index for index, header in enumerate(headers) if header == PART_NUMBER_HEADER]
    if len(part_positions) != 1:
        raise SupervisedTrainingError(
            "PART_NUMBER_COLUMN_NOT_EXACT",
            "Teacher CSV must contain exactly one case-sensitive Part # header",
        )
    part_index = part_positions[0]
    input_snapshot._validate_part_numbers(records, part_index=part_index)

    fields = _learning_fields(context, policy, registry)
    header_index = {header: index for index, header in enumerate(headers)}
    missing_headers = [field.name for field in fields if field.name not in header_index]
    if missing_headers:
        raise SupervisedTrainingError(
            "TARGET_HEADER_MISSING",
            f"Teacher CSV is missing configured target headers: {missing_headers}",
        )

    blind_rows = set(snapshot.selected_source_rows)
    actual_rows = {row_number for row_number, _ in records}
    if len(blind_rows) != snapshot.pilot_row_limit or not blind_rows.issubset(actual_rows):
        raise SupervisedTrainingError(
            "INVALID_BLIND_SET", "Configured blind rows are incomplete or unavailable"
        )

    row_maps: dict[int, dict[str, str]] = {
        row_number: dict(zip(headers, values, strict=True))
        for row_number, values in records
    }
    normalized_parts: dict[str, int] = {}
    for source_row, row_map in row_maps.items():
        part_number = row_map[PART_NUMBER_HEADER]
        if not part_number.strip() or _is_formula_like(part_number):
            raise SupervisedTrainingError(
                "UNSAFE_PART_NUMBER", "Teacher CSV contains an unsafe Part # value"
            )
        key = normalized_part_number_key(part_number)
        previous = normalized_parts.setdefault(key, source_row)
        if previous != source_row:
            raise SupervisedTrainingError(
                "DUPLICATE_PART_NUMBER",
                "Teacher CSV contains duplicate normalized Part # values",
            )

    nonblind_rows = [row for row in sorted(row_maps) if row not in blind_rows]
    if len(nonblind_rows) < 2:
        raise SupervisedTrainingError(
            "INSUFFICIENT_NONBLIND_ROWS",
            "At least two non-blind products are required for train/validation",
        )
    ranked_rows = sorted(
        nonblind_rows,
        key=lambda row: (
            _split_key(policy.seed, row_maps[row][PART_NUMBER_HEADER]),
            normalized_part_number_key(row_maps[row][PART_NUMBER_HEADER]),
        ),
    )
    train_count = max(
        1,
        min(
            len(ranked_rows) - 1,
            math.floor(len(ranked_rows) * policy.training_percent / 100),
        ),
    )
    train_rows = set(ranked_rows[:train_count])

    train: list[TeacherExample] = []
    validation: list[TeacherExample] = []
    blind: list[TeacherExample] = []
    for source_row in sorted(row_maps):
        row_map = row_maps[source_row]
        if source_row in blind_rows:
            part_number = row_map[PART_NUMBER_HEADER]
            blind.append(
                TeacherExample(
                    project_id=snapshot.project_id,
                    record_id=_record_id(
                        snapshot.project_id,
                        context.approval.context_sha256,
                        source_row,
                        part_number,
                    ),
                    split="blind",
                    source_row=source_row,
                    part_number=part_number,
                    evidence_targets={},
                    format_references={},
                    missing_labels=(),
                    masked_labels={},
                    reference_annotations={},
                )
            )
            continue
        split = "train" if source_row in train_rows else "validation"
        example = _build_example(
            project_id=snapshot.project_id,
            context=context,
            fields=fields,
            row_map=row_map,
            source_row=source_row,
            split=split,
            placeholder_image=policy.placeholder_image,
            historical_fallback_domains=policy.historical_fallback_domains,
        )
        (train if split == "train" else validation).append(example)

    train_tuple = tuple(train)
    validation_tuple = tuple(validation)
    blind_tuple = tuple(blind)
    calibration = _build_calibration(
        context=context,
        fields=fields,
        train=train_tuple,
        registry=registry,
        historical_fallback_domains=policy.historical_fallback_domains,
    )
    quality_report = _build_quality_report(
        source_row_count=len(records),
        fields=fields,
        train=train_tuple,
        validation=validation_tuple,
        blind=blind_tuple,
    )
    registry_sources = registry.get("sources", {})
    rules_sha256 = str(registry_sources.get("rules", {}).get("sha256", ""))
    selection_sha256 = str(
        registry_sources.get("columnSelection", {}).get("sha256", "")
    )
    dataset_id = _sha256_json(
        {
            "schemaVersion": SCHEMA_VERSION,
            "projectId": snapshot.project_id,
            "sourceSha256": source_sha256,
            "contextSha256": context.approval.context_sha256,
            "registryVersion": registry["version"],
            "fieldPolicies": [field.manifest_payload() for field in fields],
            "split": {
                "algorithm": SPLIT_ALGORITHM,
                "seed": policy.seed,
                "trainingPercent": policy.training_percent,
                "blindSourceRows": sorted(blind_rows),
                "historicalFallbackDomains": list(
                    policy.historical_fallback_domains
                ),
            },
        }
    )
    if sha256_file(source_path) != source_sha256:
        raise SupervisedTrainingError(
            "SOURCE_CHANGED_DURING_BUILD", "Historical CSV changed during dataset build"
        )
    return SupervisedPlan(
        project_id=snapshot.project_id,
        manufacturer=snapshot.manufacturer,
        source_path=source_path,
        source_sha256=source_sha256,
        context_sha256=context.approval.context_sha256,
        registry_version=str(registry["version"]),
        rules_sha256=rules_sha256,
        column_selection_sha256=selection_sha256,
        policy=policy,
        fields=fields,
        train=train_tuple,
        validation=validation_tuple,
        blind=blind_tuple,
        calibration=calibration,
        quality_report=quality_report,
        dataset_id=dataset_id,
    )


def _json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _jsonl_bytes(values: Iterable[dict[str, object]]) -> bytes:
    return (
        "".join(
            json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            + "\n"
            for value in values
        )
    ).encode("utf-8")


def _training_report(plan: SupervisedPlan) -> str:
    masked_total = sum(
        len(example.masked_labels) for example in plan.train + plan.validation
    )
    fallback_total = sum(
        len(example.reference_annotations)
        for example in plan.train + plan.validation
    )
    return f"""# P025 supervised teacher build

## Result

The historical Merrill project was converted into an isolated, evidence-bound teacher dataset.

- Train: {len(plan.train)} products
- Validation: {len(plan.validation)} products
- Blind: {len(plan.blind)} products (inputs only; no gold labels serialized)
- Safe project fields: {len(plan.fields)}
- Quarantined unsafe labels: {masked_total}
- Review-only historical fallback references: {fallback_total}

## Learning contract

- Completed cells are labels for offline calibration/evaluation, never runtime evidence.
- `Part #` is immutable input; `Attributes` remains manual and is excluded.
- `Brand` comes only from the approved Project Context constant.
- URLs, media and PDF names are format references, not current product facts.
- The approved historical Netsuite catalog is a fallback only after the product page is absent and requires human review.
- Technical facts may be emitted only after current official evidence is captured.
- Conditional blanks are missing labels, not proof that an attribute does not exist.
- Numeric ranges and category vocabularies are anomaly/suggestion aids only.

## Isolation

The runtime worker has no mount to this directory or to the historical CSV. No OpenAI API, network request, Google writeback or remote fine-tuning was used.
"""


def _artifact_files(plan: SupervisedPlan) -> dict[str, bytes]:
    train_bytes = _jsonl_bytes(example.payload() for example in plan.train)
    validation_bytes = _jsonl_bytes(example.payload() for example in plan.validation)
    train_inputs_bytes = _jsonl_bytes(
        example.input_only_payload() for example in plan.train
    )
    validation_inputs_bytes = _jsonl_bytes(
        example.input_only_payload() for example in plan.validation
    )
    blind_bytes = _jsonl_bytes(example.blind_payload() for example in plan.blind)
    calibration_bytes = _json_bytes(plan.calibration)
    quality_bytes = _json_bytes(plan.quality_report)
    quarantine_records = [
        {
            "projectId": example.project_id,
            "recordId": example.record_id,
            "sourceRow": example.source_row,
            "split": example.split,
            "field": field,
            "reason": reason,
            "valueIncluded": False,
        }
        for example in plan.train + plan.validation
        for field, reason in sorted(example.masked_labels.items())
    ]
    quarantine_bytes = _jsonl_bytes(quarantine_records)
    report_bytes = _training_report(plan).encode("utf-8")
    files = {
        "train.jsonl": train_bytes,
        "validation.jsonl": validation_bytes,
        "train_inputs.jsonl": train_inputs_bytes,
        "validation_inputs.jsonl": validation_inputs_bytes,
        "blind_inputs.jsonl": blind_bytes,
        "calibration.json": calibration_bytes,
        "quality_report.json": quality_bytes,
        "quarantine.jsonl": quarantine_bytes,
        "training_report.md": report_bytes,
    }
    manifest = {
        "schemaVersion": SCHEMA_VERSION,
        "datasetId": plan.dataset_id,
        "projectId": plan.project_id,
        "manufacturer": plan.manufacturer,
        "source": {
            "fileName": plan.source_path.name,
            "sha256": plan.source_sha256,
            "modified": False,
        },
        "approvedContextSha256": plan.context_sha256,
        "canonicalPolicy": {
            "registryVersion": plan.registry_version,
            "rulesSha256": plan.rules_sha256,
            "columnSelectionSha256": plan.column_selection_sha256,
        },
        "split": {
            "algorithm": SPLIT_ALGORITHM,
            "seed": plan.policy.seed,
            "trainingPercent": plan.policy.training_percent,
            "counts": {
                "train": len(plan.train),
                "validation": len(plan.validation),
                "blind": len(plan.blind),
            },
            "blindSourceRows": [example.source_row for example in plan.blind],
            "historicalFallbackDomains": list(
                plan.policy.historical_fallback_domains
            ),
        },
        "fields": [field.manifest_payload() for field in plan.fields],
        "safety": {
            "completedCellsUsedAsRuntimeInput": False,
            "blindLabelsSerialized": False,
            "blindLabelsUsedForCalibration": False,
            "validationLabelsUsedForCalibration": False,
            "partNumberToFactInferenceAllowed": False,
            "remoteFineTuningUsed": False,
            "networkUsed": False,
            "originalSourceModified": False,
        },
        "files": {
            name: {
                "sha256": hashlib.sha256(content).hexdigest(),
                "byteSize": len(content),
            }
            for name, content in sorted(files.items())
        },
    }
    files["manifest.json"] = _json_bytes(manifest)
    return files


def _publish_input_exports(
    plan: SupervisedPlan,
    benchmark_root: Path,
    artifact_files: dict[str, bytes],
) -> Path:
    destination = (
        benchmark_root.resolve()
        / "supervised_inputs"
        / plan.project_id
        / plan.dataset_id
    )
    destination.mkdir(parents=True, exist_ok=True)
    names = ("train_inputs.jsonl", "validation_inputs.jsonl", "blind_inputs.jsonl")
    files = {name: artifact_files[name] for name in names}
    files["input_manifest.json"] = _json_bytes(
        {
            "schemaVersion": "SUPERVISED_INPUT_EXPORT_V1",
            "datasetId": plan.dataset_id,
            "projectId": plan.project_id,
            "contextSha256": plan.context_sha256,
            "labelsIncluded": False,
            "files": {
                name: {
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "byteSize": len(content),
                }
                for name, content in sorted(files.items())
            },
        }
    )
    for name, content in files.items():
        path = destination / name
        if path.exists():
            if not path.is_file() or path.read_bytes() != content:
                raise SupervisedTrainingError(
                    "INPUT_EXPORT_COLLISION",
                    "Existing input-only export differs from the teacher dataset",
                )
            continue
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                if not path.is_file() or path.read_bytes() != content:
                    raise SupervisedTrainingError(
                        "INPUT_EXPORT_COLLISION",
                        "Concurrent input-only export differs",
                    )
        finally:
            temporary.unlink(missing_ok=True)
    return destination


def publish_supervised_artifacts(plan: SupervisedPlan, benchmark_root: Path) -> Path:
    resolved_root = benchmark_root.resolve()
    parent = resolved_root / "supervised" / plan.project_id
    destination = parent / plan.dataset_id
    files = _artifact_files(plan)
    parent.mkdir(parents=True, exist_ok=True)

    if destination.exists():
        if not destination.is_dir():
            raise SupervisedTrainingError(
                "ARTIFACT_COLLISION", "Existing supervised artifact is not a directory"
            )
        for name, expected in files.items():
            path = destination / name
            if not path.is_file() or path.read_bytes() != expected:
                raise SupervisedTrainingError(
                    "ARTIFACT_COLLISION",
                    "Existing content-addressed supervised artifact differs",
                )
        _publish_input_exports(plan, resolved_root, files)
        return destination

    temporary = parent / f".{plan.dataset_id}.{uuid.uuid4().hex}.tmp"
    temporary.mkdir()
    try:
        for name, content in files.items():
            path = temporary / name
            with path.open("xb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        try:
            temporary.replace(destination)
        except OSError:
            if not destination.exists():
                raise
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)

    if not destination.is_dir():
        raise SupervisedTrainingError(
            "ARTIFACT_PUBLISH_FAILED", "Supervised artifact could not be published"
        )
    for name, expected in files.items():
        path = destination / name
        if not path.is_file() or path.read_bytes() != expected:
            raise SupervisedTrainingError(
                "ARTIFACT_VERIFICATION_FAILED",
                "Published supervised artifact failed byte verification",
            )
    if sha256_file(plan.source_path) != plan.source_sha256:
        raise SupervisedTrainingError(
            "SOURCE_CHANGED_AFTER_PUBLISH", "Historical CSV changed during publication"
        )
    _publish_input_exports(plan, resolved_root, files)
    return destination


def _safe_summary(plan: SupervisedPlan, output: Path | None = None) -> dict[str, object]:
    result: dict[str, object] = {
        "status": "built" if output else "validated",
        "projectId": plan.project_id,
        "datasetId": plan.dataset_id,
        "sourceSha256": plan.source_sha256,
        "contextSha256": plan.context_sha256,
        "registryVersion": plan.registry_version,
        "targetFieldCount": plan.target_field_count,
        "splitCounts": {
            "train": len(plan.train),
            "validation": len(plan.validation),
            "blind": len(plan.blind),
        },
        "blindLabelsSerialized": False,
        "completedCellsUsedAsRuntimeInput": False,
        "remoteFineTuningUsed": False,
        "sourceModified": False,
    }
    if output is not None:
        result["output"] = str(output)
    return result


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description=(
            "Build a deterministic, leak-safe supervised teacher dataset from an "
            "approved historical product CSV."
        )
    )
    command.add_argument("--project-config", type=Path, required=True)
    command.add_argument(
        "--rules-xlsx",
        type=Path,
        default=Path(
            os.getenv(
                "RULES_XLSX_PATH",
                "/app/reference/rules/Правила_заповнення_товарних_полів.xlsx",
            )
        ),
    )
    command.add_argument(
        "--column-selection",
        type=Path,
        default=Path(
            os.getenv(
                "COLUMN_SELECTION_CSV_PATH", "/app/reference/product_column_selection.csv"
            )
        ),
    )
    command.add_argument(
        "--historical-root",
        type=Path,
        default=Path(
            os.getenv("HISTORICAL_SHEETS_ROOT", "/app/reference/google_sheets_csv")
        ),
    )
    command.add_argument(
        "--benchmark-root",
        type=Path,
        default=Path(os.getenv("BENCHMARK_ROOT", "/app/benchmarks")),
    )
    command.add_argument(
        "--check-only",
        action="store_true",
        help="Validate and print counts without writing teacher artifacts.",
    )
    return command


def main() -> None:
    args = parser().parse_args()
    try:
        registry = build_registry(
            args.rules_xlsx, args.column_selection, strict=True
        )
        plan = build_supervised_plan(
            args.project_config,
            allowed_source_root=args.historical_root,
            registry=registry,
        )
        if args.check_only:
            print(json.dumps(_safe_summary(plan), ensure_ascii=False, indent=2))
            return
        output = publish_supervised_artifacts(plan, args.benchmark_root)
    except (SupervisedTrainingError, SnapshotValidationError) as exc:
        issue = (
            exc.public_issue()
            if hasattr(exc, "public_issue")
            else {"code": type(exc).__name__, "message": str(exc)}
        )
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "issue": issue,
                    "blindLabelsSerialized": False,
                    "sourceModified": False,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        raise SystemExit(2) from None
    except (OSError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": type(exc).__name__,
                    "message": str(exc),
                    "blindLabelsSerialized": False,
                    "sourceModified": False,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        raise SystemExit(1) from None
    print(json.dumps(_safe_summary(plan, output), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
