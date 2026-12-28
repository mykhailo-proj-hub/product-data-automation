from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


from product_mvp.runtime.report_store import (
    JsonReportStore, ReportStoreError as OperatorStoreError,
    ReportConflictError as OperatorConflictError, _safe_id, _review_run_id, _utc_now, _canonical_json,
)

DECISION_ACTIONS = frozenset({"APPROVE_GATE", "CORRECT", "STOP"})


@dataclass(frozen=True, slots=True)
class OperatorDecision:
    decision_id: str
    run_id: str
    action: str
    reviewer: str
    reason: str
    idempotency_key: str
    created_at: str
    row_id: str | None = None
    field_name: str | None = None
    corrected_value: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decisionId": self.decision_id,
            "runId": self.run_id,
            "action": self.action,
            "reviewer": self.reviewer,
            "reason": self.reason,
            "idempotencyKey": self.idempotency_key,
            "createdAt": self.created_at,
            "rowId": self.row_id,
            "fieldName": self.field_name,
            "correctedValue": self.corrected_value,
        }


class JsonOperatorStore(JsonReportStore):
    """Append-only local review store for the single-operator MVP.

    Adapter run reports are immutable once written. Human actions are recorded in
    a separate JSONL audit log, so approving or correcting a result never rewrites
    the captured evidence.
    """


    def __init__(self, storage_root: Path):
        super().__init__(storage_root)
        self.decisions_dir = self.root / "decisions"

    def ensure_directories(self) -> None:
        super().ensure_directories()
        self.decisions_dir.mkdir(parents=True, exist_ok=True)

    def read_run(self, run_id: str) -> dict[str, Any]:
        report = super().read_run(run_id)
        report["decisions"] = self.list_decisions(run_id)
        return report

    def _decisions_path(self, run_id: str) -> Path:
        return self.decisions_dir / f"{_review_run_id(run_id, 'run_id')}.jsonl"


    def list_decisions(self, run_id: str) -> list[dict[str, Any]]:
        path = self._decisions_path(run_id)
        if not path.is_file():
            return []
        decisions: list[dict[str, Any]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                decisions.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise OperatorStoreError("Decision log is corrupted") from exc
        return decisions

    def append_decision(
        self,
        *,
        run_id: str,
        action: str,
        reviewer: str,
        reason: str,
        idempotency_key: str,
        row_id: str | None = None,
        field_name: str | None = None,
        corrected_value: Any = None,
    ) -> dict[str, Any]:
        _review_run_id(run_id, "run_id")
        _safe_id(idempotency_key, "idempotency_key")
        if action not in DECISION_ACTIONS:
            raise OperatorStoreError("Unsupported decision action")
        if not reviewer.strip() or len(reviewer) > 120:
            raise OperatorStoreError("Reviewer is required")
        if not reason.strip() or len(reason) > 2_000:
            raise OperatorStoreError("Decision reason is required")
        if action == "CORRECT" and (not row_id or not field_name):
            raise OperatorStoreError("CORRECT requires row_id and field_name")
        if row_id is not None:
            _safe_id(row_id, "row_id")
        if field_name is not None and not 1 <= len(field_name) <= 160:
            raise OperatorStoreError("Invalid field_name")

        self.read_run(run_id)
        self.ensure_directories()
        path = self._decisions_path(run_id)
        decision = OperatorDecision(
            decision_id=idempotency_key,
            run_id=run_id,
            action=action,
            reviewer=reviewer.strip(),
            reason=reason.strip(),
            idempotency_key=idempotency_key,
            created_at=_utc_now(),
            row_id=row_id,
            field_name=field_name,
            corrected_value=corrected_value,
        ).to_dict()

        with self._lock:
            for existing in self.list_decisions(run_id):
                if existing.get("idempotencyKey") != idempotency_key:
                    continue
                comparable_existing = {
                    key: value
                    for key, value in existing.items()
                    if key not in {"createdAt"}
                }
                comparable_new = {
                    key: value
                    for key, value in decision.items()
                    if key not in {"createdAt"}
                }
                if _canonical_json(comparable_existing) != _canonical_json(
                    comparable_new
                ):
                    raise OperatorConflictError(
                        "Idempotency key was already used for another decision"
                    )
                return existing
            with path.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(_canonical_json(decision) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        return decision
