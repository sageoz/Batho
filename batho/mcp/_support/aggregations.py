"""batho/mcp/_support/aggregations.py — Arrow-native aggregation helpers."""

from __future__ import annotations

from typing import Any

import pyarrow.compute as pc


def value_counts_dict(column: Any) -> dict[Any, int]:
    """Count values in an Arrow column without materializing rows to Python."""
    if len(column) == 0:
        return {}
    counts = pc.value_counts(column)
    values = counts.field("values").to_pylist()
    frequencies = counts.field("counts").to_pylist()
    return {value: int(freq) for value, freq in zip(values, frequencies)}
