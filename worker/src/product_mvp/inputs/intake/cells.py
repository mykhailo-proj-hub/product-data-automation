"""Loss-aware Google CellData snapshots and deterministic M01 value reading.

This module never evaluates a formula, reads Google, or approves product facts.
Snapshot versions/coherent reads and bounded retries belong to the caller.
"""
from __future__ import annotations

import json
import math
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from collections.abc import Mapping
from typing import Any


def _freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _column_letter(index: int) -> str:
    result = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


@dataclass(frozen=True, slots=True)
class CellSnapshot:
    """Immutable deep copy of a CellData object, with 1-based coordinates.

    ``raw_cell`` retains absent keys versus explicit null/empty values, including
    both number formats, typed errors, formulas and unknown Google metadata.
    ``to_payload`` returns a detached JSON-safe copy. Version/sheet bindings are
    intentionally supplied by the enclosing snapshot rather than invented here.
    """

    row_number: int
    column_index: int
    raw_cell: Mapping[str, Any]

    def __post_init__(self) -> None:
        if type(self.row_number) is not int or self.row_number < 1:
            raise ValueError("row_number must be a positive integer")
        if type(self.column_index) is not int or self.column_index < 1:
            raise ValueError("column_index must be a positive integer")
        if not isinstance(self.raw_cell, Mapping):
            raise TypeError("CellData must be a mapping")
        # The JSON round trip rejects non-JSON and non-finite values and severs
        # all caller references before recursively freezing nested containers.
        copied = json.loads(json.dumps(_thaw(self.raw_cell), allow_nan=False))
        object.__setattr__(self, "raw_cell", _freeze(copied))

    @classmethod
    def from_google(cls, payload: Mapping[str, Any], row_number: int,
                    column_index: int) -> CellSnapshot:
        return cls(row_number, column_index, payload)

    @classmethod
    def detached(cls, row_number: int, column_index: int, cell: dict[str, Any]) -> CellSnapshot:
        """Wrap a cell taken from a freshly parsed JSON copy that nobody else holds.

        Skips the defensive JSON round trip (the caller's copy already severed
        references and JSON cannot carry non-finite values); freezing still
        copies every container, so the result is as immutable as the default.
        """
        if type(row_number) is not int or row_number < 1 or type(column_index) is not int or column_index < 1:
            raise ValueError("cell coordinates must be positive integers")
        if not isinstance(cell, dict):
            raise TypeError("CellData must be a mapping")
        result = object.__new__(cls)
        object.__setattr__(result, "row_number", row_number)
        object.__setattr__(result, "column_index", column_index)
        object.__setattr__(result, "raw_cell", _freeze(cell))
        return result

    @property
    def coordinate(self) -> str:
        return f"{_column_letter(self.column_index)}{self.row_number}"

    @property
    def user_entered_value(self) -> Mapping[str, Any] | None:
        value = self.raw_cell.get("userEnteredValue")
        return value if isinstance(value, Mapping) else None

    @property
    def effective_value(self) -> Mapping[str, Any] | None:
        value = self.raw_cell.get("effectiveValue")
        return value if isinstance(value, Mapping) else None

    @property
    def formatted_value(self) -> str | None:
        value = self.raw_cell.get("formattedValue")
        return value if isinstance(value, str) else None

    def _number_format(self, key: str) -> Mapping[str, Any] | None:
        value = self.raw_cell.get(key)
        value = value.get("numberFormat") if isinstance(value, Mapping) else None
        return value if isinstance(value, Mapping) else None

    @property
    def effective_number_format(self) -> Mapping[str, Any] | None:
        return self._number_format("effectiveFormat")

    @property
    def user_number_format(self) -> Mapping[str, Any] | None:
        return self._number_format("userEnteredFormat")

    @property
    def formula(self) -> str | None:
        value = (self.user_entered_value or {}).get("formulaValue")
        return value if isinstance(value, str) else None

    @property
    def error(self) -> Mapping[str, Any] | None:
        value = (self.effective_value or {}).get("errorValue")
        return value if isinstance(value, Mapping) else None

    @property
    def has_content(self) -> bool:
        return bool(self.user_entered_value or self.effective_value
                    or self.formatted_value
                    or any(key in self.raw_cell and self.raw_cell[key] is not None
                           and not isinstance(self.raw_cell[key], Mapping)
                           for key in ("userEnteredValue", "effectiveValue")))

    @property
    def has_snapshot_content(self) -> bool:
        return self.has_content or any(isinstance(self.raw_cell.get(key), str) and self.raw_cell[key]
                                       for key in ("note", "hyperlink"))

    def to_payload(self) -> dict[str, Any]:
        return {"rowNumber": self.row_number, "columnIndex": self.column_index,
                "coordinate": self.coordinate, "cell": _thaw(self.raw_cell)}


@dataclass(frozen=True, slots=True)
class CellIssue:
    code: str
    message: str
    coordinate: str
    retryable: bool = False
    position: int | None = None
    symbol: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message,
                "coordinate": self.coordinate, "retryable": self.retryable,
                "position": self.position, "symbol": self.symbol}


@dataclass(frozen=True, slots=True)
class CellAssessment:
    value: str | int | float | bool | None
    occupied: bool
    issues: tuple[CellIssue, ...] = ()
    warnings: tuple[CellIssue, ...] = ()

    @property
    def readable(self) -> bool:
        return self.value is not None and not self.issues and not self.warnings

    @property
    def can_fill(self) -> bool:
        return not self.occupied

    def to_payload(self) -> dict[str, Any]:
        return {"value": self.value, "occupied": self.occupied,
                "canFill": self.can_fill, "readable": self.readable,
                "issues": [issue.to_payload() for issue in self.issues],
                "warnings": [issue.to_payload() for issue in self.warnings]}


def text_issues(text: str, coordinate: str = "") -> tuple[CellIssue, ...]:
    """Report controls/formatting directions/newlines; never erase them.

    Positions are 1-based Unicode code-point positions, with explicit U+ labels.
    """
    return tuple(CellIssue("unreadable_character",
                           f"Character U+{ord(char):04X} at position {index}",
                           coordinate, position=index, symbol=f"U+{ord(char):04X}")
                 for index, char in enumerate(text, 1)
                 if unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"})


def _extended(value: Mapping[str, Any] | None) -> tuple[str, Any]:
    if value is None or not value:
        return "missing", None
    if len(value) != 1:
        return "unknown", None
    key, item = next(iter(value.items()))
    if key in {"stringValue", "formulaValue"} and isinstance(item, str):
        return key, item
    if key == "numberValue" and (type(item) is int or type(item) is float and math.isfinite(item)):
        return key, item
    if key == "boolValue" and type(item) is bool:
        return key, item
    if key == "errorValue" and isinstance(item, Mapping):
        return key, item
    return "unknown", None


def _numeric_part(cell: CellSnapshot, value: int | float) -> tuple[str | None, str | None]:
    formats = [fmt for fmt in (cell.effective_number_format, cell.user_number_format)
               if fmt is not None]
    if any(fmt.get("type") in {"DATE", "TIME", "DATE_TIME"} for fmt in formats):
        return None, "date_part"
    display = cell.formatted_value
    if any(fmt.get("type") == "SCIENTIFIC" for fmt in formats) or (
            display is not None and re.search(r"[eE][+-]?\d+", display)):
        return None, "scientific_part"
    number = Decimal(str(value))
    # Google numeric cells carry about 15 significant decimal digits. Longer
    # identifiers may already have lost precision before this read.
    if len(number.copy_abs().normalize().as_tuple().digits) > 15 or abs(number) >= 10**15:
        return None, "precision_risk"
    if display is None:
        if any(re.fullmatch(r"0{2,}", str(fmt.get("pattern", ""))) for fmt in formats):
            return None, "missing_formatted_part"
        return str(int(number)) if number == number.to_integral_value() else format(number, "f"), None
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", display):
        return None, "numeric_display_ambiguous"
    try:
        if Decimal(display) != number:
            return None, "rounded_part"
    except InvalidOperation:
        return None, "numeric_display_ambiguous"
    digits = display.lstrip("-").split(".")[0]
    if len(digits) > 1 and digits.startswith("0"):
        # Only explicit, verifiable zero-padding is accepted; no guessed format.
        if number != number.to_integral_value() or not any(
                re.fullmatch(r"0{2,}", str(fmt.get("pattern", "")))
                and display == ("-" if number < 0 else "")
                + str(abs(int(number))).zfill(len(fmt["pattern"])) for fmt in formats):
            return None, "unproven_leading_zeros"
    return display, None


def classify_cell(cell: CellSnapshot, *, required: bool = False,
                  part: bool = False) -> CellAssessment:
    """Read one captured cell, classifying problems by dependency impact.

    ``required`` means needed to prepare a task. ``part`` implies required and
    returns exact text only. Optional unavailable/error cells yield warnings.
    Retryable LOADING is a signal for a caller's bounded *coherent* reread.
    """
    required = required or part

    def problem(code: str, message: str, *, retryable: bool = False,
                details: tuple[CellIssue, ...] = ()) -> CellAssessment:
        issues = details or (CellIssue(code, message, cell.coordinate, retryable),)
        return CellAssessment(None, cell.has_content,
                              issues if required else (), () if required else issues)

    entered_kind, entered = _extended(cell.user_entered_value)
    effective_kind, effective = _extended(cell.effective_value)
    if any(key in cell.raw_cell and cell.raw_cell[key] is not None
           and not isinstance(cell.raw_cell[key], Mapping)
           for key in ("userEnteredValue", "effectiveValue")):
        return problem("unknown_type", "Unsupported cell value representation")
    if entered_kind == "unknown" or effective_kind == "unknown":
        return problem("unknown_type", "Unsupported cell value type")
    if effective_kind == "errorValue":
        return problem("cell_error", str(effective.get("message", effective.get("type", "Google cell error"))),
                       retryable=effective.get("type") == "LOADING")
    if entered_kind == "formulaValue":
        kind, value = effective_kind, effective
    elif effective_kind != "missing":
        kind, value = effective_kind, effective
        if entered_kind not in {"missing", effective_kind} or (
                entered_kind == effective_kind and entered != effective):
            return problem("inconsistent_value", "Entered and effective values differ")
    else:
        kind, value = entered_kind, entered
    if kind == "missing":
        if cell.has_content:
            return problem("unavailable_result", "No captured usable cell result")
        if required:
            return problem("missing_value", "Required value is missing")
        return CellAssessment(None, False)
    if kind == "formulaValue" or kind == "errorValue":
        return problem("unavailable_result", "No captured usable cell result")
    if part:
        if kind == "numberValue":
            value, risk = _numeric_part(cell, value)
            if risk:
                return problem(risk, "Exact Part # cannot be read without guessing")
        elif kind != "stringValue":
            return problem("invalid_part_type", "Part # requires an unambiguous text or numeric result")
        if not value or not value.strip(" \u00a0"):
            return problem("missing_part", "Part # is empty or contains only U+0020/U+00A0 spaces")
        controls = text_issues(value, cell.coordinate)
        if controls:
            return problem("unreadable_character", "Part # contains unreadable characters", details=controls)
    elif value == "" and (required or cell.formula is not None):
        return problem("empty_result", "Captured cell result is empty")
    return CellAssessment(value, cell.has_content)


def read_part(cell: CellSnapshot) -> CellAssessment:
    """Read a Part # without trimming/normalizing text or executing formulas."""
    return classify_cell(cell, part=True)
