"""Metadata projection helpers for MCP tool outputs.

PR-1 (task-38): opt-in entity metadata exposure on existing graph tools.
Parses ``agent_views.metadata_json``, applies key filtering and value caps,
and renders a deterministic compact markdown line. Defaults (include_metadata
False) preserve the pre-existing ``metadata: {}`` output byte-for-byte.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

DEFAULT_MAX_METADATA_VALUE_CHARS = 2000
TRUNCATION_SUFFIX = "…[truncated]"
MAX_METADATA_FILTERS = 256

# Existing strict ops (semantics unchanged) + new list-aware ops (PR-3).
METADATA_FILTER_OPS = frozenset(
    {
        "eq",
        "neq",
        "exists",
        "missing",
        "in",
        "not_in",
        "contains",
        "contains_any",
        "contains_all",
    }
)
_PRESENCE_OPS = frozenset({"exists", "missing"})
_LIST_VALUE_OPS = frozenset({"in", "not_in", "contains_any", "contains_all"})


class MetadataFilterError(ValueError):
    """Validation error for metadata_filters (message is client-facing)."""


def validate_metadata_filters(
    filters: list[dict[str, Any]] | None,
    *,
    max_filters: int | None = None,
) -> list[dict[str, Any]] | None:
    """Validate metadata_filters; returns normalized copy or None.

    Raises MetadataFilterError with a teaching message (index + allowed ops).
    """
    if filters is None:
        return None
    if not isinstance(filters, list):
        raise MetadataFilterError(
            "metadata_filters must be a list of {key, op, value} objects"
        )
    cap = MAX_METADATA_FILTERS if max_filters is None else max_filters
    if len(filters) > cap:
        raise MetadataFilterError(f"too many metadata_filters ({len(filters)} > {cap})")
    allowed = ", ".join(sorted(METADATA_FILTER_OPS))
    normalized: list[dict[str, Any]] = []
    for idx, mf in enumerate(filters):
        if not isinstance(mf, dict):
            raise MetadataFilterError(
                f"metadata_filters[{idx}] must be an object {{key, op, value}}"
            )
        key = mf.get("key")
        op = mf.get("op")
        if not isinstance(key, str) or not key:
            raise MetadataFilterError(
                f"metadata_filters[{idx}] requires a non-empty string 'key'"
            )
        if op not in METADATA_FILTER_OPS:
            raise MetadataFilterError(
                f"metadata_filters[{idx}] has unknown op {op!r}; allowed ops: {allowed}"
            )
        if op not in _PRESENCE_OPS and "value" not in mf:
            raise MetadataFilterError(
                f"metadata_filters[{idx}] (op={op!r}) requires a 'value'"
            )
        value = mf.get("value")
        if op in _LIST_VALUE_OPS and not isinstance(value, list):
            raise MetadataFilterError(
                f"metadata_filters[{idx}] (op={op!r}) requires 'value' to be a list"
            )
        if op == "contains" and isinstance(value, (list, dict)):
            raise MetadataFilterError(
                f"metadata_filters[{idx}] (op='contains') requires a scalar 'value'"
            )
        normalized.append(
            {"key": key, "op": op, "value": value}
            if op not in _PRESENCE_OPS
            else {"key": key, "op": op}
        )
    return normalized


def _contains_element(actual: Any, value: Any) -> bool:
    if isinstance(actual, list):
        return any(element == value for element in actual)
    if isinstance(actual, str):
        return isinstance(value, str) and value in actual
    return False


def metadata_matches(
    metadata: dict[str, Any], filters: list[dict[str, Any]] | None
) -> bool:
    """Return True iff metadata matches all filters (AND)."""
    if not filters:
        return True
    for mf in filters:
        key = str(mf.get("key"))
        op = str(mf.get("op"))
        value = mf.get("value")
        present = key in metadata
        actual = metadata.get(key)
        if op == "missing":
            ok = not present
        elif op == "exists":
            ok = present
        elif not present:
            # Existing fail-closed behavior preserved: eq/neq/in/not_in on a
            # missing key do not match.
            ok = False
        elif op == "eq":
            ok = actual == value
        elif op == "neq":
            ok = actual != value
        elif op == "in":
            ok = actual in (value or [])
        elif op == "not_in":
            ok = actual not in (value or [])
        elif op == "contains":
            ok = _contains_element(actual, value)
        elif op == "contains_any":
            ok = any(_contains_element(actual, v) for v in value)
        elif op == "contains_all":
            ok = all(_contains_element(actual, v) for v in value)
        else:
            ok = False
        if not ok:
            return False
    return True


def validate_metadata_keys(metadata_keys: list[str] | None) -> list[str] | None:
    """Validate the ``metadata_keys`` tool argument.

    Raises ValueError with a message suitable for a CLIENT error response.
    """
    if metadata_keys is None:
        return None
    if not isinstance(metadata_keys, (list, tuple)):
        raise ValueError("metadata_keys must be a list of strings")
    cleaned: list[str] = []
    for key in metadata_keys:
        if not isinstance(key, str) or not key:
            raise ValueError("metadata_keys must contain only non-empty strings")
        cleaned.append(key)
    return cleaned


def parse_metadata(metadata_raw: Any) -> dict[str, Any]:
    """Parse ``metadata_json`` (str/dict/None) into a dict; never raises."""
    if metadata_raw is None:
        return {}
    if isinstance(metadata_raw, dict):
        return metadata_raw
    if isinstance(metadata_raw, (bytes, bytearray)):
        try:
            metadata_raw = metadata_raw.decode("utf-8")
        except Exception:
            return {}
    if isinstance(metadata_raw, str):
        if not metadata_raw.strip():
            return {}
        try:
            parsed = json.loads(metadata_raw)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def project_metadata(
    metadata_raw: Any,
    *,
    include_metadata: bool = False,
    metadata_keys: list[str] | None = None,
    max_metadata_value_chars: int = DEFAULT_MAX_METADATA_VALUE_CHARS,
) -> tuple[dict[str, Any], list[str]]:
    """Return ``(projected_metadata, truncated_keys)``.

    - ``include_metadata=False`` -> ``({}, [])`` (default: legacy behaviour).
    - Keys are filtered by ``metadata_keys`` (if given) and sorted
      alphabetically for deterministic output.
    - Top-level string values longer than ``max_metadata_value_chars`` are
      truncated with ``…[truncated]`` and their keys returned in
      ``truncated_keys``.
    """
    if not include_metadata:
        return {}, []
    parsed = parse_metadata(metadata_raw)
    if not parsed:
        return {}, []
    if metadata_keys is not None:
        wanted = set(metadata_keys)
        keys = sorted(k for k in parsed if k in wanted)
    else:
        keys = sorted(parsed)
    projected: dict[str, Any] = {}
    truncated: list[str] = []
    cap = max_metadata_value_chars
    for key in keys:
        value = parsed[key]
        if isinstance(value, str) and cap is not None and cap >= 0 and len(value) > cap:
            projected[key] = value[:cap] + TRUNCATION_SUFFIX
            truncated.append(key)
        else:
            projected[key] = value
    return projected, truncated


def format_metadata_value(value: Any) -> str:
    """JSON-encode a metadata value for the compact markdown line."""
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def format_metadata_line(
    metadata: dict[str, Any],
    *,
    truncated: list[str] | None = None,
) -> str:
    """Render deterministic ``metadata: k=v, …`` line (empty string if none)."""
    if not metadata:
        return ""
    parts = [
        f"{key}={format_metadata_value(metadata[key])}" for key in sorted(metadata)
    ]
    line = "metadata: " + ", ".join(parts)
    if truncated:
        line += f" (truncated: {', '.join(sorted(truncated))})"
    return line


def metadata_line_for_row(
    row: dict[str, Any],
    *,
    include_metadata: bool = False,
    metadata_keys: list[str] | None = None,
    max_metadata_value_chars: int = DEFAULT_MAX_METADATA_VALUE_CHARS,
) -> str:
    if not include_metadata:
        return ""
    projected, truncated = project_metadata(
        row.get("metadata_json"),
        include_metadata=True,
        metadata_keys=metadata_keys,
        max_metadata_value_chars=max_metadata_value_chars,
    )
    return format_metadata_line(projected, truncated=truncated)


# ---------------------------------------------------------------------------
# PR-4: fields / metadata projection
# ---------------------------------------------------------------------------

ALLOWED_NODE_FIELDS: tuple[str, ...] = (
    "id",
    "type",
    "name",
    "file",
    "start_line",
    "end_line",
    "signature",
    "is_exported",
    "fqn",
    "parent_id",
    "start_byte",
    "end_byte",
    "metadata",
    "metadata_truncated",
)


@dataclass(frozen=True)
class NodeProjection:
    """Parsed ``fields`` projection: top-level fields + dotted metadata keys."""

    fields: tuple[str, ...]
    metadata_keys: tuple[str, ...]


def parse_fields(fields: Any) -> NodeProjection | None:
    """Validate/parse a ``fields`` list; raises ValueError with client message."""
    if fields is None:
        return None
    if not isinstance(fields, list) or not fields:
        raise ValueError(
            "fields must be a non-empty list of field names; allowed: "
            + ", ".join(ALLOWED_NODE_FIELDS)
            + " or metadata.<key>"
        )
    top: list[str] = []
    meta_keys: list[str] = []
    seen: set[str] = set()
    for item in fields:
        if not isinstance(item, str) or not item:
            raise ValueError("fields must contain only non-empty strings")
        if item in seen:
            continue
        seen.add(item)
        if item.startswith("metadata."):
            key = item[len("metadata.") :]
            if not key or key.startswith(".") or key.endswith(".") or ".." in key:
                raise ValueError(
                    f"Invalid metadata field path {item!r}; use 'metadata.<key>'"
                )
            meta_keys.append(key)
        elif item in ALLOWED_NODE_FIELDS:
            top.append(item)
        else:
            raise ValueError(
                f"Unknown field {item!r}; allowed fields: "
                + ", ".join(ALLOWED_NODE_FIELDS)
                + " or metadata.<key>"
            )
    return NodeProjection(tuple(top), tuple(meta_keys))


def effective_metadata_options(
    projection: NodeProjection | None,
    include_metadata: bool,
    metadata_keys: list[str] | None,
) -> tuple[bool, list[str] | None]:
    """Resolve include_metadata/metadata_keys with dotted fields selectors."""
    if projection is None:
        return include_metadata, metadata_keys
    include = (
        include_metadata
        or bool(projection.metadata_keys)
        or "metadata" in projection.fields
    )
    if projection.metadata_keys:
        return include, list(projection.metadata_keys)
    return include, metadata_keys


def project_node(
    node: dict[str, Any], projection: NodeProjection | None
) -> dict[str, Any]:
    """Return node projected to requested fields (canonical key order)."""
    if projection is None:
        return node
    wanted = set(projection.fields)
    include_meta = "metadata" in wanted or bool(projection.metadata_keys)
    meta_key_set = set(projection.metadata_keys) if projection.metadata_keys else None
    out: dict[str, Any] = {}
    for field in ALLOWED_NODE_FIELDS:
        if field == "metadata":
            if include_meta:
                meta = node.get("metadata") or {}
                if meta_key_set is not None:
                    meta = {k: v for k, v in meta.items() if k in meta_key_set}
                out["metadata"] = meta
        elif field == "metadata_truncated":
            if field in wanted and field in node:
                out["metadata_truncated"] = node[field]
        elif field in wanted and field in node:
            out[field] = node[field]
    return out
