"""Immutable, JSON-serializable values and finite HTML extraction options."""
from __future__ import annotations

from dataclasses import dataclass, fields
from collections.abc import Mapping


class FrozenDict(dict):
    """A dict for existing canonical JSON encoders, without mutation methods."""

    def _immutable(self, *args, **kwargs):
        raise TypeError('Extraction values are immutable.')

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = _immutable
    __ior__ = _immutable


def freeze(value):
    if isinstance(value, Mapping):
        return FrozenDict({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(item) for item in value)
    return value


@dataclass(frozen=True)
class HtmlExtractionOptions:
    max_bytes: int = 10 * 1024 * 1024
    max_nodes: int = 50_000
    max_depth: int = 256
    max_path_chars: int = 8192
    max_total_path_chars: int = 2_000_000
    max_text_chars: int = 10 * 1024 * 1024
    max_structured_chars: int = 1_000_000
    max_structured_nodes: int = 20_000
    max_structured_depth: int = 64
    max_observations: int = 50_000
    max_observation_text_chars: int = 10 * 1024 * 1024
    max_links: int = 10_000
    max_table_cells: int = 10_000
    max_table_rows: int = 512
    max_table_columns: int = 512
    max_table_grid_slots: int = 100_000
    max_output_bytes: int = 60 * 1024 * 1024

    def __post_init__(self):
        # Installation options can tighten this composition, not make it unbounded.
        for field in fields(self):
            value, ceiling = getattr(self, field.name), field.default
            minimum = 512 * 1024 if field.name == 'max_output_bytes' else 1
            if type(value) is not int or not minimum <= value <= ceiling:
                raise ValueError(f'{field.name} must be an integer in {minimum}..{ceiling}.')

    @classmethod
    def from_value(cls, value):
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise ValueError('Expected extraction options mapping.')
        return cls(**dict(value))
