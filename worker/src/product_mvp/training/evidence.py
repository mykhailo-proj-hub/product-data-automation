from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import httpx

from product_mvp.adapter_contract import (
    DiscoveryStatus,
    ExtractionResult,
    ExtractionStatus,
)
from product_mvp.adapters.merrill import MerrillAdapter
from product_mvp.evidence.claims import atomic_claims, claim_ledger_summary
from product_mvp.inputs.context import SourceTier, load_project_context
from product_mvp.integrations.http import DomainPolicy, SafeHttpClient, SafeHttpError
from product_mvp.evidence.archive import SourceArchive


CAPTURE_VERSION = "MERRILL_SUPERVISED_EVIDENCE_V1"
INPUT_EXPORT_VERSION = "SUPERVISED_INPUT_EXPORT_V1"
INPUT_RECORD_FORMAT = "EVIDENCE_BOUND_TEACHER_EXAMPLE_V1"
PART_NUMBER_HEADER = "Part #"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class EvidenceCaptureError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code

    def public_issue(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self)}


@dataclass(frozen=True, slots=True)
class CaptureInput:
    project_id: str
    dataset_id: str
    record_id: str
    source_row: int
    split: str
    part_number: str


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


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EvidenceCaptureError(
            "INVALID_INPUT_MANIFEST", "Input-only manifest is not valid UTF-8 JSON"
        ) from exc
    if not isinstance(payload, dict):
        raise EvidenceCaptureError(
            "INVALID_INPUT_MANIFEST", "Input-only manifest must be a JSON object"
        )
    return payload


def _verify_input_export(
    path: Path,
    *,
    project_id: str,
    dataset_id: str,
    context_sha256: str,
) -> None:
    manifest_path = path.parent / "input_manifest.json"
    manifest = _read_json(manifest_path)
    if (
        manifest.get("schemaVersion") != INPUT_EXPORT_VERSION
        or manifest.get("projectId") != project_id
        or manifest.get("datasetId") != dataset_id
        or manifest.get("contextSha256") != context_sha256
        or manifest.get("labelsIncluded") is not False
    ):
        raise EvidenceCaptureError(
            "INPUT_SCOPE_MISMATCH",
            "Input-only export does not match the approved dataset and context",
        )
    file_entry = manifest.get("files", {}).get(path.name)
    if not isinstance(file_entry, dict):
        raise EvidenceCaptureError(
            "INPUT_FILE_NOT_MANIFESTED", "Input file is absent from its safe manifest"
        )
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if file_entry.get("sha256") != actual:
        raise EvidenceCaptureError(
            "INPUT_FILE_HASH_MISMATCH", "Input-only file failed SHA-256 verification"
        )


def load_capture_inputs(
    path: Path,
    *,
    project_id: str,
    dataset_id: str,
    context_sha256: str,
    expected_split: str = "train",
) -> tuple[CaptureInput, ...]:
    if not path.is_file() or path.suffix.casefold() != ".jsonl":
        raise EvidenceCaptureError(
            "INPUT_FILE_NOT_FOUND", "A manifested input-only JSONL file is required"
        )
    if path.stat().st_size > 10 * 1024 * 1024:
        raise EvidenceCaptureError("INPUT_FILE_TOO_LARGE", "Input-only file exceeds 10 MB")
    _verify_input_export(
        path,
        project_id=project_id,
        dataset_id=dataset_id,
        context_sha256=context_sha256,
    )

    rows: list[CaptureInput] = []
    seen_records: set[str] = set()
    seen_source_rows: set[int] = set()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise EvidenceCaptureError(
            "INVALID_INPUT_FILE", "Input-only file is not readable UTF-8"
        ) from exc
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            raise EvidenceCaptureError(
                "BLANK_INPUT_LINE", f"Input-only JSONL has a blank line at {line_number}"
            )
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise EvidenceCaptureError(
                "INVALID_INPUT_LINE", f"Invalid JSONL record at line {line_number}"
            ) from exc
        if not isinstance(payload, dict):
            raise EvidenceCaptureError(
                "INVALID_INPUT_LINE", f"JSONL line {line_number} must be an object"
            )
        allowed_keys = {
            "format",
            "projectId",
            "recordId",
            "split",
            "sourceRow",
            "input",
            "labelsIncluded",
        }
        if (
            set(payload) != allowed_keys
            or payload.get("format") != INPUT_RECORD_FORMAT
            or payload.get("labelsIncluded") is not False
        ):
            raise EvidenceCaptureError(
                "LABEL_LEAK_DETECTED",
                "Evidence capture accepts only the exact input-only record schema",
            )
        if payload.get("projectId") != project_id or payload.get("split") != expected_split:
            raise EvidenceCaptureError(
                "INPUT_ROW_SCOPE_MISMATCH",
                "Input-only row has the wrong project or split",
            )
        record_id = payload.get("recordId")
        source_row = payload.get("sourceRow")
        input_payload = payload.get("input")
        if (
            not isinstance(record_id, str)
            or SHA256_RE.fullmatch(record_id) is None
            or not isinstance(source_row, int)
            or source_row < 2
            or not isinstance(input_payload, dict)
            or set(input_payload) != {PART_NUMBER_HEADER}
            or not isinstance(input_payload.get(PART_NUMBER_HEADER), str)
            or not input_payload[PART_NUMBER_HEADER].strip()
        ):
            raise EvidenceCaptureError(
                "INVALID_INPUT_ROW", f"Unsafe input-only record at line {line_number}"
            )
        if record_id in seen_records or source_row in seen_source_rows:
            raise EvidenceCaptureError(
                "DUPLICATE_INPUT_ROW", "Input-only rows must be unique"
            )
        seen_records.add(record_id)
        seen_source_rows.add(source_row)
        rows.append(
            CaptureInput(
                project_id=project_id,
                dataset_id=dataset_id,
                record_id=record_id,
                source_row=source_row,
                split=expected_split,
                part_number=input_payload[PART_NUMBER_HEADER],
            )
        )
    if not rows:
        raise EvidenceCaptureError("NO_INPUT_ROWS", "Input-only file contains no rows")
    return tuple(rows)


def _fallback_domains(project_config: Path) -> tuple[str, ...]:
    try:
        raw = json.loads(project_config.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EvidenceCaptureError(
            "INVALID_PROJECT_CONFIG", "Project config cannot be read"
        ) from exc
    learning = raw.get("supervisedLearning", {}) if isinstance(raw, dict) else {}
    fallbacks = learning.get("historicalFallbackSources", []) if isinstance(learning, dict) else []
    if not isinstance(fallbacks, list):
        return ()
    return tuple(
        item["domain"].casefold().rstrip(".")
        for item in fallbacks
        if isinstance(item, dict)
        and isinstance(item.get("domain"), str)
        and item.get("requiresOfficialProductAbsence") is True
        and item.get("requiresHumanReview") is True
    )


def _selected_inputs(
    rows: tuple[CaptureInput, ...],
    *,
    source_rows: Iterable[int],
    limit: int,
) -> tuple[CaptureInput, ...]:
    requested = tuple(source_rows)
    if requested:
        if len(requested) != len(set(requested)):
            raise EvidenceCaptureError(
                "DUPLICATE_SOURCE_ROW_SELECTION", "Selected source rows must be unique"
            )
        by_source = {row.source_row: row for row in rows}
        missing = [source_row for source_row in requested if source_row not in by_source]
        if missing:
            raise EvidenceCaptureError(
                "SOURCE_ROW_NOT_IN_TRAIN_INPUT",
                f"Selected source rows are absent from train inputs: {missing}",
            )
        return tuple(by_source[source_row] for source_row in requested)
    return rows[:limit]


def _serialize_extraction(extraction: ExtractionResult) -> dict[str, Any]:
    claims = atomic_claims(extraction)
    identity = asdict(extraction.identity) if extraction.identity is not None else None
    evidence = [asdict(item) for item in extraction.evidence]
    assets = [asdict(item) for item in extraction.assets]
    material = {"identity": identity, "evidence": evidence, "assets": assets}
    return {
        "extractionStatus": extraction.status.value,
        "productUrl": extraction.product_url,
        "identity": identity,
        "evidence": evidence,
        "assets": assets,
        "reason": extraction.reason,
        "claimLedger": claim_ledger_summary(claims),
        "frozenEvidenceSha256": _sha256_json(material),
    }


def capture_rows(
    adapter: MerrillAdapter,
    rows: Iterable[CaptureInput],
    *,
    fallback_domains: tuple[str, ...],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for row in rows:
        base: dict[str, Any] = {
            "recordId": row.record_id,
            "sourceRow": row.source_row,
            "split": row.split,
            "input": {PART_NUMBER_HEADER: row.part_number},
            "goldLabelsRead": False,
        }
        try:
            discovery = adapter.discover(row.part_number)
            exact = [candidate for candidate in discovery.candidates if candidate.exact]
            base.update(
                {
                    "discoveryStatus": discovery.status.value,
                    "discoveryReason": discovery.reason,
                    "candidates": [asdict(candidate) for candidate in discovery.candidates],
                }
            )
            if discovery.status is not DiscoveryStatus.EXACT or not exact:
                base.update(
                    {
                        "captureStatus": "REVIEW",
                        "fallback": {
                            "eligible": bool(fallback_domains),
                            "domains": list(fallback_domains),
                            "requiresOfficialProductAbsence": True,
                            "requiresHumanReview": True,
                            "fetched": False,
                        },
                        "extraction": None,
                    }
                )
            else:
                selected = max(exact, key=lambda item: (item.rank, item.url))
                extraction = adapter.extract(selected)
                serialized = _serialize_extraction(extraction)
                base.update(
                    {
                        "captureStatus": (
                            "CAPTURED"
                            if extraction.identity is not None
                            and extraction.status is ExtractionStatus.EXACT
                            else "REVIEW"
                        ),
                        "fallback": {
                            "eligible": False,
                            "domains": [],
                            "fetched": False,
                        },
                        "extraction": serialized,
                    }
                )
        except SafeHttpError as exc:
            base.update(
                {
                    "captureStatus": "ERROR",
                    "discoveryStatus": "ERROR",
                    "discoveryReason": type(exc).__name__,
                    "candidates": [],
                    "fallback": {
                        "eligible": False,
                        "domains": [],
                        "fetched": False,
                    },
                    "extraction": None,
                }
            )
        results.append(base)
    return results


def _write_once(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if not path.is_file() or path.read_bytes() != content:
            raise EvidenceCaptureError(
                "CAPTURE_COLLISION", "Existing evidence capture differs"
            )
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
                raise EvidenceCaptureError(
                    "CAPTURE_COLLISION", "Concurrent evidence capture differs"
                )
    finally:
        temporary.unlink(missing_ok=True)


def build_capture_report(
    *,
    project_id: str,
    dataset_id: str,
    context_sha256: str,
    input_file: Path,
    rows: list[dict[str, Any]],
    fallback_domains: tuple[str, ...],
) -> dict[str, Any]:
    created_at = datetime.now(timezone.utc).isoformat()
    report: dict[str, Any] = {
        "schemaVersion": CAPTURE_VERSION,
        "projectId": project_id,
        "datasetId": dataset_id,
        "contextSha256": context_sha256,
        "createdAt": created_at,
        "input": {
            "fileName": input_file.name,
            "sha256": hashlib.sha256(input_file.read_bytes()).hexdigest(),
            "labelsIncluded": False,
        },
        "fallbackPolicy": {
            "domains": list(fallback_domains),
            "requiresOfficialProductAbsence": True,
            "requiresHumanReview": True,
        },
        "safety": {
            "goldLabelsRead": False,
            "blindRowsAllowed": False,
            "networkMode": "READ_ONLY_PUBLIC_SOURCES",
            "openAiUsed": False,
            "googleWritebackUsed": False,
        },
        "metrics": {
            "rowCount": len(rows),
            "capturedCount": sum(item["captureStatus"] == "CAPTURED" for item in rows),
            "reviewCount": sum(item["captureStatus"] == "REVIEW" for item in rows),
            "errorCount": sum(item["captureStatus"] == "ERROR" for item in rows),
        },
        "rows": rows,
    }
    report["captureId"] = _sha256_json(report)
    return report


def publish_capture_report(report: dict[str, Any], output_root: Path) -> Path:
    capture_id = str(report["captureId"])
    destination = (
        output_root.resolve()
        / str(report["projectId"])
        / str(report["datasetId"])
        / "captures"
        / f"{capture_id}.json"
    )
    content = (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _write_once(destination, content)
    return destination


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(
        description=(
            "Capture current Merrill evidence from a manifested input-only train file. "
            "Historical reference labels are neither mounted nor read."
        )
    )
    command.add_argument("--project-id", required=True)
    command.add_argument("--dataset-id", required=True)
    command.add_argument("--project-config", type=Path, required=True)
    command.add_argument("--input-file", type=Path, required=True)
    command.add_argument(
        "--output-root",
        type=Path,
        default=Path(os.getenv("SUPERVISED_EVIDENCE_ROOT", "/app/storage/supervised_evidence")),
    )
    command.add_argument("--limit", type=int, default=3)
    command.add_argument("--source-row", type=int, action="append", default=[])
    command.add_argument(
        "--live",
        action="store_true",
        help="Required acknowledgement that public Merrill pages will be requested.",
    )
    return command


def main() -> None:
    args = parser().parse_args()
    if not args.live:
        raise SystemExit("Evidence requests are disabled unless --live is supplied")
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.project_id) is None:
        raise SystemExit("Invalid project ID")
    if SHA256_RE.fullmatch(args.dataset_id) is None:
        raise SystemExit("dataset-id must be a lowercase SHA-256")
    if not 1 <= args.limit <= 10 or len(args.source_row) > 10:
        raise SystemExit("This gate accepts between 1 and 10 rows")

    try:
        context = load_project_context(args.project_config)
        if context.payload.project_id != args.project_id:
            raise EvidenceCaptureError(
                "PROJECT_CONTEXT_MISMATCH", "Project Context does not match project ID"
            )
        if context.payload.identity.manufacturer.casefold() != "merrill":
            raise EvidenceCaptureError(
                "WRONG_MANUFACTURER", "Merrill evidence capture requires Merrill context"
            )
        official_tiers = [
            tier
            for tier in context.payload.source_policy.tiers
            if tier.tier is SourceTier.OFFICIAL and tier.enabled
        ]
        if len(official_tiers) != 1 or not official_tiers[0].domains:
            raise EvidenceCaptureError(
                "OFFICIAL_SOURCE_NOT_CONFIGURED",
                "Exactly one official source tier must be enabled",
            )
        inputs = load_capture_inputs(
            args.input_file,
            project_id=args.project_id,
            dataset_id=args.dataset_id,
            context_sha256=context.approval.context_sha256,
        )
        selected = _selected_inputs(
            inputs,
            source_rows=args.source_row,
            limit=args.limit,
        )
        fallback_domains = _fallback_domains(args.project_config)
        official = official_tiers[0]
        policy = DomainPolicy(
            allowed_hosts=frozenset(official.domains),
            allowed_redirect_hosts=frozenset(official.domains),
            allow_subdomains=official.include_subdomains,
        )
        raw_root = (
            args.output_root.resolve()
            / args.project_id
            / args.dataset_id
            / "raw"
        )
        with httpx.Client(
            follow_redirects=False,
            timeout=httpx.Timeout(30.0),
            headers={
                "User-Agent": "ProductDataMVP/0.1 (read-only supervised evidence capture)"
            },
        ) as raw_client:
            adapter = MerrillAdapter(
                http=SafeHttpClient(
                    policy=policy,
                    client=raw_client,
                    minimum_request_interval_seconds=1.0,
                ),
                base_url=f"https://{official.domains[0]}",
                archive=SourceArchive(raw_root),
            )
            rows = capture_rows(
                adapter,
                selected,
                fallback_domains=fallback_domains,
            )
        report = build_capture_report(
            project_id=args.project_id,
            dataset_id=args.dataset_id,
            context_sha256=context.approval.context_sha256,
            input_file=args.input_file,
            rows=rows,
            fallback_domains=fallback_domains,
        )
        output = publish_capture_report(report, args.output_root)
    except (EvidenceCaptureError, SafeHttpError, OSError, ValueError) as exc:
        issue = (
            exc.public_issue()
            if isinstance(exc, EvidenceCaptureError)
            else {"code": type(exc).__name__, "message": str(exc)}
        )
        print(
            json.dumps(
                {
                    "status": "blocked",
                    "issue": issue,
                    "goldLabelsRead": False,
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
                "status": "captured",
                "projectId": args.project_id,
                "datasetId": args.dataset_id,
                "captureId": report["captureId"],
                "rowCount": report["metrics"]["rowCount"],
                "capturedCount": report["metrics"]["capturedCount"],
                "reviewCount": report["metrics"]["reviewCount"],
                "errorCount": report["metrics"]["errorCount"],
                "reportPath": str(output),
                "partNumberValuesPrinted": False,
                "goldLabelsRead": False,
                "openAiUsed": False,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
