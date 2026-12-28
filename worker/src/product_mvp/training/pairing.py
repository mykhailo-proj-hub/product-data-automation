from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import uuid
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable

from product_mvp.training.evidence import CAPTURE_VERSION
from product_mvp.training.training import SCHEMA_VERSION


PAIRING_VERSION = "SUPERVISED_EVIDENCE_PAIRING_V1"
PAIR_FORMAT = "EVIDENCE_TO_TEACHER_PAIR_V1"
PART_NUMBER_HEADER = "Part #"
ALLOWED_STATUSES = frozenset({"SUPPORTED", "REVIEW", "MISSING", "MASKED"})
NUMERIC_FIELDS = frozenset({"Weight", "Length", "Width", "Height", "Box Qty"})
DERIVED_REVIEW_FIELDS = frozenset(
    {"Category", "Google Product Category", "Keywords"}
)
ASSET_FIELDS = {
    "Image": "IMAGE",
    "Images": "IMAGE",
    "Datasheets": "DOCUMENT",
}


class PairingError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code

    def public_issue(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self)}


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_json(value: object) -> str:
    return _sha256_bytes(_canonical_json(value).encode("utf-8"))


def _read_json(path: Path, *, code: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PairingError(code, f"Invalid UTF-8 JSON: {path.name}") from exc
    if not isinstance(payload, dict):
        raise PairingError(code, f"JSON object required: {path.name}")
    return payload


def _verified_dataset_manifest(dataset_dir: Path) -> dict[str, Any]:
    manifest = _read_json(
        dataset_dir / "manifest.json", code="INVALID_DATASET_MANIFEST"
    )
    if manifest.get("schemaVersion") != SCHEMA_VERSION:
        raise PairingError(
            "DATASET_SCHEMA_MISMATCH", "Unsupported supervised dataset schema"
        )
    if manifest.get("safety", {}).get("blindLabelsSerialized") is not False:
        raise PairingError("BLIND_SAFETY_FAILED", "Blind labels must not be serialized")
    entry = manifest.get("files", {}).get("train.jsonl")
    train_path = dataset_dir / "train.jsonl"
    if not isinstance(entry, dict) or not train_path.is_file():
        raise PairingError("TRAIN_GOLD_NOT_MANIFESTED", "Manifested train.jsonl required")
    if _sha256_bytes(train_path.read_bytes()) != entry.get("sha256"):
        raise PairingError("TRAIN_GOLD_HASH_MISMATCH", "train.jsonl hash mismatch")
    return manifest


def _verified_capture(
    path: Path, *, project_id: str, dataset_id: str, context_sha256: str
) -> dict[str, Any]:
    capture = _read_json(path, code="INVALID_CAPTURE_REPORT")
    safety = capture.get("safety", {})
    if (
        capture.get("schemaVersion") != CAPTURE_VERSION
        or capture.get("projectId") != project_id
        or capture.get("datasetId") != dataset_id
        or capture.get("contextSha256") != context_sha256
        or safety.get("goldLabelsRead") is not False
        or safety.get("blindRowsAllowed") is not False
        or safety.get("openAiUsed") is not False
        or safety.get("googleWritebackUsed") is not False
    ):
        raise PairingError(
            "CAPTURE_SCOPE_MISMATCH",
            "Capture is not a safe input-only artifact for this dataset",
        )
    expected_capture_id = capture.get("captureId")
    unhashed = dict(capture)
    unhashed.pop("captureId", None)
    if expected_capture_id != _sha256_json(unhashed):
        raise PairingError("CAPTURE_HASH_MISMATCH", "Capture ID verification failed")
    rows = capture.get("rows")
    if not isinstance(rows, list) or not rows:
        raise PairingError("NO_CAPTURE_ROWS", "Capture has no rows")
    for row in rows:
        if not isinstance(row, dict) or row.get("split") != "train":
            raise PairingError(
                "NON_TRAIN_CAPTURE_REJECTED", "Pairing accepts train captures only"
            )
        if row.get("goldLabelsRead") is not False:
            raise PairingError("LABEL_LEAK_DETECTED", "Collector read gold labels")
    return capture


def _load_train_gold(path: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise PairingError("INVALID_TRAIN_GOLD", "train.jsonl is unreadable") from exc
    for line_number, line in enumerate(lines, start=1):
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise PairingError(
                "INVALID_TRAIN_GOLD", f"Invalid train JSONL line {line_number}"
            ) from exc
        if not isinstance(payload, dict) or payload.get("split") != "train":
            raise PairingError(
                "NON_TRAIN_GOLD_REJECTED", "Gold file must contain train rows only"
            )
        record_id = payload.get("recordId")
        if not isinstance(record_id, str) or record_id in result:
            raise PairingError("INVALID_TRAIN_GOLD", "Duplicate or invalid recordId")
        result[record_id] = payload
    return result


def _plain_text(value: object) -> str:
    text = html.unescape(str(value))
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("®", "").replace("™", "")
    return " ".join(text.split()).strip().casefold()


def _decimal_text(value: object) -> str | None:
    text = str(value).strip().replace(",", "")
    match = re.fullmatch(r"[-+]?\d+(?:\.\d+)?", text)
    if match is None:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    normalized = format(number.normalize(), "f")
    return "0" if normalized in {"-0", ""} else normalized


def _evidence_for(extraction: dict[str, Any], field: str) -> list[dict[str, Any]]:
    evidence = extraction.get("evidence", [])
    if not isinstance(evidence, list):
        return []
    return [
        item
        for item in evidence
        if isinstance(item, dict) and item.get("field") == field
    ]


def _assets_for(extraction: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    assets = extraction.get("assets", [])
    if not isinstance(assets, list):
        return []
    return [
        item for item in assets if isinstance(item, dict) and item.get("kind") == kind
    ]


def _comparison(
    field: str,
    *,
    use: str,
    teacher_value: Any,
    extraction: dict[str, Any] | None,
    explicitly_missing: bool,
    explicitly_masked: bool,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "field": field,
        "status": "MISSING",
        "matchKind": "NO_CURRENT_EVIDENCE",
        "teacherValue": teacher_value,
        "currentEvidence": [],
        "trainingReady": False,
    }
    if explicitly_masked or use == "APPROVED_PROJECT_CONSTANT":
        base.update(
            status="MASKED",
            matchKind=(
                "PROJECT_CONSTANT_NOT_LEARNED"
                if use == "APPROVED_PROJECT_CONSTANT"
                else "MASKED_BY_DATASET"
            ),
        )
        return base
    if explicitly_missing:
        base.update(status="MISSING", matchKind="HISTORICAL_VALUE_MISSING")
        return base
    if extraction is None:
        return base

    if field == "Manuf Link":
        current_url = extraction.get("productUrl")
        if isinstance(current_url, str) and current_url:
            base.update(
                status="REVIEW",
                matchKind="CURRENT_EXACT_URL_REPLACES_HISTORICAL_FORMAT_REFERENCE",
                currentEvidence=[
                    {
                        "field": field,
                        "value": current_url,
                        "provenance": (
                            extraction.get("identity", {}).get("provenance")
                            if isinstance(extraction.get("identity"), dict)
                            else None
                        ),
                    }
                ],
            )
        return base

    if field in ASSET_FIELDS:
        assets = _assets_for(extraction, ASSET_FIELDS[field])
        if assets:
            base.update(
                status="REVIEW",
                matchKind="ASSET_LINK_REQUIRES_DOWNLOAD_AND_FILE_VALIDATION",
                currentEvidence=assets,
            )
        return base

    evidence = _evidence_for(extraction, field)
    base["currentEvidence"] = evidence
    if not evidence:
        if field in DERIVED_REVIEW_FIELDS:
            supporting = []
            for supporting_field in ("Name", "Description", "Specification"):
                supporting.extend(_evidence_for(extraction, supporting_field))
            if supporting:
                base.update(
                    status="REVIEW",
                    matchKind="DERIVED_SUGGESTION_REQUIRES_APPROVAL",
                    currentEvidence=supporting,
                )
        return base

    eligible_evidence = [
        item
        for item in evidence
        if item.get("review_required") is not True
        and item.get("claim_status") == "SUPPORTED_CURRENT"
        and item.get("claim_scope") == "EXACT_VARIANT"
    ]
    candidate_values = [item.get("value") for item in eligible_evidence]
    if not candidate_values:
        base.update(
            status="REVIEW",
            matchKind="NO_APPROVED_EXACT_VARIANT_EVIDENCE",
        )
        return base
    if field in NUMERIC_FIELDS:
        expected = _decimal_text(teacher_value)
        matched = any(_decimal_text(value) == expected for value in candidate_values)
        base.update(
            status="SUPPORTED" if matched else "REVIEW",
            matchKind="NUMERIC_EXACT" if matched else "NUMERIC_CONFLICT",
            trainingReady=matched,
        )
        return base

    expected_text = _plain_text(teacher_value)
    matched = any(_plain_text(value) == expected_text for value in candidate_values)
    if field == "Brand Name" and expected_text == "merrill":
        matched = any(
            _plain_text(value) in {"merrill", "merrill manufacturing"}
            for value in candidate_values
        )
        if matched:
            base.update(
                status="SUPPORTED",
                matchKind="APPROVED_BRAND_CANONICALIZATION",
                trainingReady=True,
            )
            return base
    base.update(
        status="SUPPORTED" if matched else "REVIEW",
        matchKind="TEXT_EXACT_NORMALIZED" if matched else "TEXT_DIFFERENCE_REVIEW",
        trainingReady=matched,
    )
    return base


def build_pairs(
    *,
    manifest: dict[str, Any],
    capture: dict[str, Any],
    gold_by_record: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    field_specs = manifest.get("fields")
    if not isinstance(field_specs, list) or not field_specs:
        raise PairingError("NO_TARGET_FIELDS", "Dataset has no target field registry")
    pairs: list[dict[str, Any]] = []
    seen_records: set[str] = set()
    for captured in capture["rows"]:
        record_id = captured.get("recordId")
        if not isinstance(record_id, str) or record_id in seen_records:
            raise PairingError("INVALID_CAPTURE_ROW", "Duplicate or invalid capture record")
        seen_records.add(record_id)
        gold = gold_by_record.get(record_id)
        if gold is None:
            raise PairingError("GOLD_JOIN_FAILED", "Capture record is absent from train gold")
        captured_input = captured.get("input")
        gold_input = gold.get("input")
        if (
            not isinstance(captured_input, dict)
            or not isinstance(gold_input, dict)
            or captured_input.get(PART_NUMBER_HEADER) != gold_input.get(PART_NUMBER_HEADER)
            or captured.get("sourceRow") != gold.get("sourceRow")
        ):
            raise PairingError(
                "IDENTITY_JOIN_FAILED",
                "recordId joined but exact Part # or sourceRow differs",
            )
        labels = gold.get("labels", {})
        evidence_targets = labels.get("evidenceBoundTargets", {})
        format_references = labels.get("formatReferences", {})
        masked = gold.get("maskedLabels", {})
        missing = gold.get("missingLabels", [])
        if not all(
            isinstance(value, expected)
            for value, expected in (
                (evidence_targets, dict),
                (format_references, dict),
                (masked, dict),
                (missing, list),
            )
        ):
            raise PairingError("INVALID_TRAIN_GOLD", "Malformed teacher label sections")
        extraction = captured.get("extraction")
        if not isinstance(extraction, dict):
            extraction = None
        comparisons: list[dict[str, Any]] = []
        for spec in field_specs:
            if not isinstance(spec, dict) or not isinstance(spec.get("name"), str):
                raise PairingError("INVALID_FIELD_REGISTRY", "Malformed field registry")
            field = spec["name"]
            teacher_value = evidence_targets.get(field, format_references.get(field))
            comparisons.append(
                _comparison(
                    field,
                    use=str(spec.get("use", "")),
                    teacher_value=teacher_value,
                    extraction=extraction,
                    explicitly_missing=field in missing,
                    explicitly_masked=field in masked,
                )
            )
        if any(item["status"] not in ALLOWED_STATUSES for item in comparisons):
            raise PairingError("INVALID_PAIR_STATUS", "Unexpected target status")
        pair = {
            "format": PAIR_FORMAT,
            "projectId": manifest["projectId"],
            "datasetId": manifest["datasetId"],
            "captureId": capture["captureId"],
            "recordId": record_id,
            "sourceRow": captured["sourceRow"],
            "split": "train",
            "input": captured_input,
            "captureStatus": captured.get("captureStatus"),
            "frozenEvidenceSha256": (
                extraction.get("frozenEvidenceSha256") if extraction else None
            ),
            "targets": comparisons,
        }
        pair["pairSha256"] = _sha256_json(pair)
        pairs.append(pair)
    return pairs


def _jsonl(items: Iterable[dict[str, Any]]) -> bytes:
    return (
        "".join(_canonical_json(item) + "\n" for item in items)
    ).encode("utf-8")


def _write_once(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if not path.is_file() or path.read_bytes() != content:
            raise PairingError("PAIRING_COLLISION", f"Existing file differs: {path.name}")
        return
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
                raise PairingError("PAIRING_COLLISION", f"Concurrent file differs: {path.name}")
    finally:
        temporary.unlink(missing_ok=True)


def publish_pairs(
    *,
    manifest: dict[str, Any],
    capture: dict[str, Any],
    pairs: list[dict[str, Any]],
    output_root: Path,
) -> tuple[Path, dict[str, Any]]:
    training_ready: list[dict[str, Any]] = []
    review_queue: list[dict[str, Any]] = []
    statuses: Counter[str] = Counter()
    for pair in pairs:
        ready_targets = [item for item in pair["targets"] if item["trainingReady"]]
        review_targets = [item for item in pair["targets"] if item["status"] == "REVIEW"]
        statuses.update(item["status"] for item in pair["targets"])
        training_ready.append(
            {
                "format": "TRAINING_READY_FIELDS_V1",
                "projectId": pair["projectId"],
                "datasetId": pair["datasetId"],
                "captureId": pair["captureId"],
                "recordId": pair["recordId"],
                "sourceRow": pair["sourceRow"],
                "input": pair["input"],
                "supportedTargets": ready_targets,
                "readyFieldCount": len(ready_targets),
            }
        )
        if review_targets or pair["captureStatus"] != "CAPTURED":
            review_queue.append(
                {
                    "format": "PAIRING_REVIEW_QUEUE_V1",
                    "projectId": pair["projectId"],
                    "datasetId": pair["datasetId"],
                    "captureId": pair["captureId"],
                    "recordId": pair["recordId"],
                    "sourceRow": pair["sourceRow"],
                    "input": pair["input"],
                    "captureStatus": pair["captureStatus"],
                    "reviewTargets": review_targets,
                }
            )

    contents = {
        "pairs.jsonl": _jsonl(pairs),
        "training_ready.jsonl": _jsonl(training_ready),
        "review_queue.jsonl": _jsonl(review_queue),
    }
    pairing_material = {
        "schemaVersion": PAIRING_VERSION,
        "projectId": manifest["projectId"],
        "datasetId": manifest["datasetId"],
        "contextSha256": manifest["approvedContextSha256"],
        "captureId": capture["captureId"],
        "pairHashes": [pair["pairSha256"] for pair in pairs],
    }
    pairing_id = _sha256_json(pairing_material)
    destination = (
        output_root.resolve()
        / str(manifest["projectId"])
        / str(manifest["datasetId"])
        / pairing_id
    )
    existing_manifest_path = destination / "manifest.json"
    if existing_manifest_path.is_file():
        existing = _read_json(existing_manifest_path, code="INVALID_PAIRING_MANIFEST")
        if existing.get("pairingId") != pairing_id:
            raise PairingError("PAIRING_COLLISION", "Existing pairing ID differs")
        existing_files = existing.get("files", {})
        if not isinstance(existing_files, dict):
            raise PairingError("PAIRING_COLLISION", "Existing file registry is invalid")
        for name, content in contents.items():
            entry = existing_files.get(name)
            if (
                not isinstance(entry, dict)
                or entry.get("sha256") != _sha256_bytes(content)
                or not (destination / name).is_file()
                or _sha256_bytes((destination / name).read_bytes()) != entry.get("sha256")
            ):
                raise PairingError("PAIRING_COLLISION", f"Existing {name} differs")
        return destination, existing
    pairing_manifest: dict[str, Any] = {
        **pairing_material,
        "pairingId": pairing_id,
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "networkUsed": False,
        "openAiUsed": False,
        "googleWritebackUsed": False,
        "blindRowsRead": False,
        "metrics": {
            "rowCount": len(pairs),
            "joinedCount": len(pairs),
            "trainingReadyRowCount": sum(
                item["readyFieldCount"] > 0 for item in training_ready
            ),
            "reviewQueueRowCount": len(review_queue),
            "targetStatuses": dict(sorted(statuses.items())),
        },
        "files": {},
    }
    for name, content in contents.items():
        pairing_manifest["files"][name] = {
            "sha256": _sha256_bytes(content),
            "byteSize": len(content),
        }
    manifest_content = (
        json.dumps(pairing_manifest, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    for name, content in contents.items():
        _write_once(destination / name, content)
    _write_once(destination / "manifest.json", manifest_content)
    return destination, pairing_manifest


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description=(
            "Pair frozen current evidence with train-only historical gold. "
            "This command has no network or AI dependency."
        )
    )
    command.add_argument("--dataset-dir", type=Path, required=True)
    command.add_argument("--capture-report", type=Path, required=True)
    command.add_argument(
        "--output-root",
        type=Path,
        default=Path(os.getenv("SUPERVISED_PAIR_ROOT", "/app/benchmarks/supervised_pairs")),
    )
    return command


def main() -> None:
    args = parser().parse_args()
    try:
        dataset_dir = args.dataset_dir.resolve()
        manifest = _verified_dataset_manifest(dataset_dir)
        capture = _verified_capture(
            args.capture_report.resolve(),
            project_id=str(manifest.get("projectId")),
            dataset_id=str(manifest.get("datasetId")),
            context_sha256=str(manifest.get("approvedContextSha256")),
        )
        gold = _load_train_gold(dataset_dir / "train.jsonl")
        pairs = build_pairs(manifest=manifest, capture=capture, gold_by_record=gold)
        output, paired_manifest = publish_pairs(
            manifest=manifest,
            capture=capture,
            pairs=pairs,
            output_root=args.output_root,
        )
    except (PairingError, OSError, ValueError) as exc:
        issue = (
            exc.public_issue()
            if isinstance(exc, PairingError)
            else {"code": type(exc).__name__, "message": str(exc)}
        )
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "issue": issue,
                    "networkUsed": False,
                    "openAiUsed": False,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        raise SystemExit(2) from None
    print(
        json.dumps(
            {
                "status": "paired",
                "projectId": manifest["projectId"],
                "datasetId": manifest["datasetId"],
                "captureId": capture["captureId"],
                "pairingId": paired_manifest["pairingId"],
                "metrics": paired_manifest["metrics"],
                "output": str(output),
                "networkUsed": False,
                "openAiUsed": False,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
