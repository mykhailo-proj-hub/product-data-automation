"""Shared registry selection and schema-conflict contracts."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ColumnSelection:
    selected: str
    column_name: str
    aliases: tuple[str, ...]
    group: str
    project_count: int
    header_occurrences: int
    non_empty_cells: int
    recommended: str


class SchemaConflict(ValueError):
    """Raised when a physical template header cannot be mapped safely by position."""


# Keep historical type identities for existing pickles and qualified diagnostics.
ColumnSelection.__module__ = "product_mvp.inputs.policy"
SchemaConflict.__module__ = "product_mvp.inputs.policy"
