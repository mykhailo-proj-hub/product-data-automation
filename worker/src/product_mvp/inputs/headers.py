"""Conservative header normalization and approved registry resolution."""
from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Mapping

from product_mvp.inputs.contracts import ColumnSelection, SchemaConflict


@dataclass(frozen=True, slots=True)
class HeaderMatch:
    canonical_field: str
    selection_mode: str
    match_kind: str


def normalize_header(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).replace("\u00a0", " ")
    return re.sub(r"\s+", " ", normalized).strip().casefold()


class HeaderResolver:
    """Conservative resolver: exact/approved mappings only; fuzzy is advisory."""

    def __init__(
        self,
        selections: Iterable[ColumnSelection],
        *,
        project_mappings: Mapping[str, str] | None = None,
    ) -> None:
        self.selections = tuple(selections)
        self._by_canonical = {item.column_name: item for item in self.selections}
        if len(self._by_canonical) != len(self.selections):
            raise SchemaConflict("Duplicate canonical field definitions in registry")

        self._canonical_exact = {
            item.column_name: item for item in self.selections
        }
        self._normalized_canonical = self._build_unique_index(
            (item.column_name, item) for item in self.selections
        )
        self._approved_alias = self._build_unique_index(
            (alias, item) for item in self.selections for alias in item.aliases
        )

        self._project_mapping: dict[str, ColumnSelection] = {}
        for raw_header, canonical in (project_mappings or {}).items():
            if canonical not in self._by_canonical:
                raise SchemaConflict(
                    f"Project mapping {raw_header!r} targets unknown field {canonical!r}"
                )
            key = normalize_header(raw_header)
            if not key:
                raise SchemaConflict("Project mapping cannot use an empty raw header")
            existing = self._project_mapping.get(key)
            target = self._by_canonical[canonical]
            if existing is not None and existing.column_name != target.column_name:
                raise SchemaConflict(
                    f"Project mapping {raw_header!r} has conflicting targets"
                )
            self._project_mapping[key] = target

        generic_attr = [
            item for item in self.selections if item.column_name == "Attr:"
        ]
        if len(generic_attr) > 1:
            raise SchemaConflict("Multiple generic Attr: policies exist")
        self._generic_attr = generic_attr[0] if generic_attr else None

    @staticmethod
    def _build_unique_index(
        pairs: Iterable[tuple[str, ColumnSelection]],
    ) -> dict[str, ColumnSelection]:
        index: dict[str, ColumnSelection] = {}
        for raw_name, selection in pairs:
            key = normalize_header(raw_name)
            if not key:
                continue
            existing = index.get(key)
            if existing is not None and existing.column_name != selection.column_name:
                raise SchemaConflict(
                    f"Normalized header {raw_name!r} maps to both "
                    f"{existing.column_name!r} and {selection.column_name!r}"
                )
            index[key] = selection
        return index

    @staticmethod
    def _match(selection: ColumnSelection, kind: str) -> HeaderMatch:
        return HeaderMatch(
            canonical_field=selection.column_name,
            selection_mode=selection.selected,
            match_kind=kind,
        )

    def resolve(self, raw_header: str) -> HeaderMatch | None:
        if raw_header in self._canonical_exact:
            return self._match(self._canonical_exact[raw_header], "exact")

        key = normalize_header(raw_header)
        if not key:
            return None

        if key in self._project_mapping:
            return self._match(self._project_mapping[key], "project_mapping")

        if key in self._normalized_canonical:
            return self._match(
                self._normalized_canonical[key], "normalized_canonical"
            )

        if key in self._approved_alias:
            return self._match(self._approved_alias[key], "approved_alias")

        if key.startswith("attr:") and self._generic_attr is not None:
            return self._match(self._generic_attr, "attr_wildcard")
        return None

    def suggestions(self, raw_header: str, *, limit: int = 3) -> list[str]:
        key = normalize_header(raw_header)
        if not key:
            return []
        candidates = {
            normalize_header(item.column_name): item.column_name
            for item in self.selections
        }
        matches = difflib.get_close_matches(
            key, list(candidates), n=limit, cutoff=0.84
        )
        return [candidates[match] for match in matches]


# Existing schema callers retain the same public classes and pickle locations.
HeaderMatch.__module__ = "product_mvp.inputs.schema"
HeaderResolver.__module__ = "product_mvp.inputs.schema"
