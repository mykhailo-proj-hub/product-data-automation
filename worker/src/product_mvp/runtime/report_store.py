"""Immutable runtime report storage, independent of operator decisions.

The existing operator/runs disk location remains the persisted format.
"""
from __future__ import annotations
import json
import os
import re
import threading
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,96}")
# A release extends an already legal (<=96) runtime identifier, not the general
# identifier grammar. 169 + longest current temporary-file overhead 19 = 188.
MAX_RELEASE_REFERENCE = 96 + len('-release-') + 64
RELEASE_REFERENCE = re.compile(
    r'(?=[A-Za-z0-9_-]{1,96}-release-[0-9a-f]{64}\Z)'
    r'(?![A-Za-z0-9_-]*-release-[0-9a-f]{64}-runtime-)'
    r'([A-Za-z0-9_-]+-runtime-[1-9][0-9]*)-release-([0-9a-f]{64})')
RUN_STATUSES = frozenset({"PASS", "REVIEW", "STOP", "RUNNING", "BLOCKED"})


class ReportStoreError(RuntimeError):
    """Raised when a local operator artifact is invalid or unavailable."""


class ReportConflictError(ReportStoreError):
    """Raised when an idempotency key is reused for a different decision."""


def _safe_id(value: str, label: str) -> str:
    if SAFE_ID.fullmatch(value) is None:
        raise ReportStoreError(f"Invalid {label}")
    return value


def parse_release_reference(value: str) -> tuple[str, str] | None:
    """Return exact runtime/digest identity; never normalize or truncate it."""
    if not isinstance(value, str):
        return None
    match = RELEASE_REFERENCE.fullmatch(value)
    return (match[1], match[2]) if match else None


def _release_id(value: str, label: str = 'release ID') -> str:
    if parse_release_reference(value) is None:
        raise ReportStoreError(f"Invalid {label}")
    return value


def _review_run_id(value: str, label: str) -> str:
    """Only canonical releases extend the historical 96-character run bound."""
    if not isinstance(value, str):
        raise ReportStoreError(f"Invalid {label}")
    if parse_release_reference(value) is not None:
        return value
    return _safe_id(value, label)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


class JsonReportStore:
    def __init__(self, storage_root: Path):
        self.root = storage_root.resolve() / "operator"
        self.runs_dir = self.root / "runs"
        self._lock = threading.RLock()

    def ensure_directories(self) -> None:
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def _run_path(self, run_id: str) -> Path:
        return self.runs_dir / f"{_safe_id(run_id, 'run_id')}.json"

    @staticmethod
    def _validate_report(report: dict[str, Any]) -> dict[str, Any]:
        copied = deepcopy(report)
        run_id = _safe_id(str(copied.get("runId", "")), "runId")
        _safe_id(str(copied.get("projectId", "")), "projectId")
        status = str(copied.get("status", ""))
        if status not in RUN_STATUSES:
            raise ReportStoreError(f"Invalid run status for {run_id}")
        if not isinstance(copied.get("rows"), list):
            raise ReportStoreError("Run report rows must be a list")
        copied.setdefault("gate", "IDENTITY")
        copied.setdefault("metrics", {})
        copied.setdefault("context", {})
        return copied

    def write_run_report(self, report: dict[str, Any]) -> Path:
        validated = self._validate_report(report)
        path = self._run_path(validated["runId"])
        self.ensure_directories()
        with self._lock:
            if path.exists():
                existing = json.loads(path.read_text(encoding="utf-8"))
                replay = deepcopy(validated)
                if "createdAt" not in replay and "createdAt" in existing:
                    replay["createdAt"] = existing["createdAt"]
                if _canonical_json(existing) != _canonical_json(replay):
                    raise ReportConflictError(
                        "Run report is immutable and already exists with different content"
                    )
                return path
            validated.setdefault("createdAt", _utc_now())
            payload = json.dumps(validated, ensure_ascii=False, indent=2) + "\n"
            temporary = path.with_suffix(".json.tmp")
            temporary.write_text(payload, encoding="utf-8")
            os.replace(temporary, path)
        return path

    def list_runs(self) -> list[dict[str, Any]]:
        if not self.runs_dir.is_dir():
            return []
        summaries: list[dict[str, Any]] = []
        for path in sorted(
            self.runs_dir.glob("*.json"),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        ):
            try:
                report = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            summaries.append(
                {
                    "runId": report.get("runId"),
                    "projectId": report.get("projectId"),
                    "status": report.get("status"),
                    "gate": report.get("gate"),
                    "createdAt": report.get("createdAt"),
                    "rowCount": len(report.get("rows", [])),
                    "metrics": report.get("metrics", {}),
                }
            )
        return summaries

    def read_run(self, run_id: str) -> dict[str, Any]:
        path = self._run_path(run_id)
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ReportStoreError("Run not found") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise ReportStoreError("Run report is unreadable") from exc
        return report
