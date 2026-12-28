"""Two-level M01 duplicate discovery; never changes selection or Part #.

Call once per project/manufacturer. Source IDs must be stable sheet-scoped row
identities supplied by the caller; row numbers are preserved display coordinates.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Iterable

from .cells import CellIssue, CellSnapshot, read_part, text_issues

RULES_VERSION = "m01-comparison-1"
MAX_ROWS = 2000
MAX_COLUMNS = 100


@dataclass(frozen=True, slots=True)
class ComparisonKey:
    original: str
    value: str | None
    reasons: tuple[str, ...]
    issues: tuple[CellIssue, ...]
    rule_version: str = RULES_VERSION

    def to_payload(self) -> dict[str, Any]:
        return {"original": self.original, "value": self.value,
                "reasons": list(self.reasons), "ruleVersion": self.rule_version,
                "issues": [issue.to_payload() for issue in self.issues]}


def compare_part(text: str, *, rules_version: str = RULES_VERSION) -> ComparisonKey:
    """NFC → U+0020/NBSP spaces → ASCII uppercase → U+2010/U+2011.

    Reasons record every applied stage. No NFKC, casefold, fuzzy comparison,
    punctuation stripping or control removal occurs. Invalid texts have no key.
    The version token binds decisions; it does not select a different algorithm.
    """
    if not isinstance(text, str):
        raise TypeError("Part # must be text")
    if not rules_version:
        raise ValueError("rules_version must not be empty")
    issues = text_issues(text)
    if not text or not text.strip(" \u00a0"):
        issues += (CellIssue("missing_part", "Part # is empty or only spaces", ""),)
    if issues:
        return ComparisonKey(text, None, (), issues, rules_version)
    reasons = []
    result = unicodedata.normalize("NFC", text)
    if result != text:
        reasons.append("unicode_nfc")
    trimmed = result.strip(" \u00a0")
    if trimmed != result:
        reasons.append("edge_spaces")
    spaced = re.sub("[ \u00a0]+", " ", trimmed)
    if spaced != trimmed:
        reasons.append("space_kind_or_count")
    upper = spaced.translate(str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ"))
    if upper != spaced:
        reasons.append("ascii_case")
    result = upper.translate({0x2010: "-", 0x2011: "-"})
    if result != upper:
        reasons.append("hyphen_kind")
    return ComparisonKey(text, result, tuple(reasons), (), rules_version)


@dataclass(frozen=True, slots=True)
class IntakeRow:
    """A physical row; duplicate Parts never replace its source identity.

    ``fingerprint_cells`` is an optional explicit content projection for a
    caller that has removed only verified own service markers. It must retain
    all physical positions/human content. It is never used for value reading or
    differences. Omitting it fingerprints the complete original captured cells.
    """
    source_id: str
    row_number: int
    cells: tuple[CellSnapshot, ...]
    part_column_index: int
    fingerprint_cells: tuple[CellSnapshot, ...] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "cells", tuple(self.cells))
        if self.fingerprint_cells is not None:
            object.__setattr__(self, "fingerprint_cells", tuple(self.fingerprint_cells))
        if not isinstance(self.source_id, str) or not self.source_id:
            raise ValueError("source_id must be nonempty and sheet-scoped")
        if type(self.row_number) is not int or self.row_number < 1:
            raise ValueError("row_number must be positive")
        if type(self.part_column_index) is not int or not 1 <= self.part_column_index <= MAX_COLUMNS:
            raise ValueError("part_column_index outside supported columns")
        if len(self.cells) > MAX_COLUMNS:
            raise ValueError("M01 supports at most 100 physical columns")
        positions = [cell.column_index for cell in self.cells]
        if len(set(positions)) != len(positions) or any(index > MAX_COLUMNS for index in positions):
            raise ValueError("Repeated or unsupported physical column positions")
        if any(cell.row_number != self.row_number for cell in self.cells):
            raise ValueError("Cell coordinate does not belong to row")
        if self.fingerprint_cells is not None:
            if sorted(cell.column_index for cell in self.fingerprint_cells) != sorted(positions):
                raise ValueError("Fingerprint projection must preserve physical columns")
            if any(cell.row_number != self.row_number for cell in self.fingerprint_cells):
                raise ValueError("Fingerprint coordinate does not belong to row")

    def cell_at(self, column_index: int) -> CellSnapshot | None:
        return next((cell for cell in self.cells if cell.column_index == column_index), None)


@dataclass(frozen=True, slots=True)
class DuplicateMember:
    source_id: str
    row_number: int
    part_text: str
    comparison_reasons: tuple[str, ...]

    def to_payload(self) -> dict[str, Any]:
        return {"sourceId": self.source_id, "rowNumber": self.row_number,
                "partText": self.part_text, "comparisonReasons": list(self.comparison_reasons)}


@dataclass(frozen=True, slots=True)
class ExactSubgroup:
    part_text: str
    row_ids: tuple[str, ...]

    def to_payload(self) -> dict[str, Any]:
        return {"partText": self.part_text, "rowIds": list(self.row_ids)}


@dataclass(frozen=True, slots=True)
class ColumnDifference:
    column_index: int
    values: tuple[tuple[str, CellSnapshot | None], ...]

    def to_payload(self) -> dict[str, Any]:
        return {"columnIndex": self.column_index,
                "values": [{"sourceId": identity, "cell": cell.to_payload() if cell else None}
                           for identity, cell in self.values]}


@dataclass(frozen=True, slots=True)
class DuplicateGroup:
    kind: str
    comparison_key: str
    rule_version: str
    rows: tuple[DuplicateMember, ...]
    exact_subgroups: tuple[ExactSubgroup, ...]
    differences: tuple[ColumnDifference, ...]
    fingerprint: str

    @property
    def row_ids(self) -> tuple[str, ...]:
        return tuple(row.source_id for row in self.rows)

    def to_payload(self) -> dict[str, Any]:
        return {"kind": self.kind, "comparisonKey": self.comparison_key,
                "ruleVersion": self.rule_version, "rowIds": list(self.row_ids),
                "rows": [row.to_payload() for row in self.rows],
                "exactSubgroups": [group.to_payload() for group in self.exact_subgroups],
                "differences": [item.to_payload() for item in self.differences],
                "fingerprint": self.fingerprint}


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def _content(cell: CellSnapshot | None) -> Any:
    return cell.to_payload()["cell"] if cell else None


def find_duplicate_groups(rows: Iterable[IntakeRow], *,
                          rules_version: str = RULES_VERSION) -> tuple[DuplicateGroup, ...]:
    """Discover exact and possible groups without exclusion/approval decisions.

    Invalid/missing Parts never group, including identical control-invalid text.
    Fingerprints bind row identities, positions, raw compared content, group
    membership, Part mapping, and rules, independent of caller iteration order.
    They contain no snapshot version, so unchanged rereads can reuse a decision.
    This does not itself store or apply decisions or validate read coherence.
    """
    if not rules_version:
        raise ValueError("rules_version must not be empty")
    materialized = []
    identities = set()
    row_numbers = set()
    for row in rows:
        if len(materialized) >= MAX_ROWS:
            raise ValueError("M01 supports at most 2000 product rows; input was not truncated")
        if row.source_id in identities or row.row_number in row_numbers:
            raise ValueError("Rows must have distinct source IDs and physical row numbers")
        identities.add(row.source_id)
        row_numbers.add(row.row_number)
        materialized.append(row)
    buckets: dict[str, list[tuple[IntakeRow, ComparisonKey]]] = {}
    for row in materialized:
        part_cell = row.cell_at(row.part_column_index)
        if part_cell is None:
            continue
        assessment = read_part(part_cell)
        if not assessment.readable:
            continue
        key = compare_part(assessment.value, rules_version=rules_version)
        if key.value is not None:
            buckets.setdefault(key.value, []).append((row, key))
    groups = []
    for key_value, entries in sorted(buckets.items()):
        if len(entries) < 2:
            continue
        entries.sort(key=lambda entry: (entry[0].row_number, entry[0].source_id))
        exact: dict[str, list[str]] = {}
        for row, key in entries:
            exact.setdefault(key.original, []).append(row.source_id)
        differences = []
        all_columns = sorted({cell.column_index for row, _ in entries for cell in row.cells})
        for column in all_columns:
            values = tuple((row.source_id, row.cell_at(column)) for row, _ in entries)
            if len({_canonical(_content(cell)) for _, cell in values}) > 1:
                differences.append(ColumnDifference(column, values))
        binding = {"rules": rules_version, "comparisonKey": key_value,
                   "rows": [{"sourceId": row.source_id, "rowNumber": row.row_number,
                             "partColumnIndex": row.part_column_index,
                             "partText": key.original,
                             "cells": [{"columnIndex": cell.column_index, "cell": _content(cell)}
                                       for cell in sorted(row.fingerprint_cells if row.fingerprint_cells is not None
                                                          else row.cells, key=lambda cell: cell.column_index)]}
                            for row, key in entries]}
        groups.append(DuplicateGroup(
            "exact" if len(exact) == 1 else "possible", key_value, rules_version,
            tuple(DuplicateMember(row.source_id, row.row_number, key.original, key.reasons)
                  for row, key in entries),
            tuple(ExactSubgroup(text, tuple(ids)) for text, ids in sorted(exact.items()) if len(ids) > 1),
            tuple(differences), hashlib.sha256(_canonical(binding).encode("utf-8")).hexdigest()))
    return tuple(groups)
