"""batho/mcp/tools_impl/response_cap.py — response byte cap and error normalization"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from fastmcp.tools import ToolResult
from mcp.types import TextContent

from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    SERVER_ERROR,
    err,
    sanitize_error_text,
    sanitize_error_value,
)
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.response_cap")


def _json_default(o: Any) -> Any:
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, Iterator) and not isinstance(o, (str, bytes)):
        return None
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


_LIST_CAP_PARAMS: tuple[str, ...] = (
    "entity_types",
    "entity_categories",
    "relation_types",
    "symbol_roles",
    "metadata_filters",
    "fields",
    "metadata_keys",
    "community_ids",
    "sample_metadata_keys",
    "columns",
    "file_patterns",
    "name_globs",
)


_RESPONSE_ARRAY_PRIORITY: tuple[str, ...] = (
    "nodes",
    "edges",
    "changes",
    "rows",
    "results",
    "groups",
    "samples",
    "cards",
    "candidates",
    "members",
    "runs",
    "repos",
    "communities",
    "history",
    "path",
    "depends_on",
    "depended_on_by",
    "sections",
    "tables",
    "entries",
)


_TRUNCATION_MARKER = "response_truncated=true"


_FRAC_SCALE = 1_000_000


def _json_bytes(value: Any) -> int:
    return len(
        json.dumps(value, default=_json_default, ensure_ascii=False).encode("utf-8")
    )


def _content_bytes(blocks: list[Any] | None) -> int:
    total = 0
    for block in blocks or []:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            total += len(text.encode("utf-8"))
    return total


def _validate_list_arg_caps(arguments: Any, max_filter_list: int) -> ToolResult | None:
    if not isinstance(arguments, dict):
        return None
    for param in _LIST_CAP_PARAMS:
        value = arguments.get(param)
        if isinstance(value, (list, tuple)) and len(value) > max_filter_list:
            return err(
                f"Parameter '{param}' exceeds max_filter_list cap of {max_filter_list} ({len(value)} supplied).",
                error_type=CLIENT_ERROR,
                retryable=False,
                hint=f"Reduce '{param}' to at most {max_filter_list} entries (config: mcp.limits.max_filter_list).",
            )
    return None


def _normalize_tool_error(result: ToolResult, tool_name: str) -> ToolResult:
    structured = result.structured_content
    is_error = bool(result.is_error) or (
        isinstance(structured, dict) and structured.get("error") is True
    )
    if not is_error:
        return result
    new_content: list[Any] = []
    content_texts: list[str] = []
    for block in result.content or []:
        if isinstance(block, TextContent):
            sanitized = sanitize_error_text(block.text)
            new_content.append(TextContent(type="text", text=sanitized))
            content_texts.append(sanitized)
        else:
            new_content.append(block)
    structured_out: dict[str, Any] = (
        dict(structured) if isinstance(structured, dict) else {}
    )
    combined = "\n".join(content_texts)
    if structured_out.get("message") is None:
        derived = combined.strip()
        if derived.startswith("Error:"):
            derived = derived[len("Error:") :].strip()
        structured_out["message"] = sanitize_error_text(
            derived or f"Tool '{tool_name}' returned an error."
        )
    else:
        structured_out["message"] = sanitize_error_text(str(structured_out["message"]))
    if structured_out.get("hint") is not None:
        structured_out["hint"] = sanitize_error_text(str(structured_out["hint"]))
    if structured_out.get("details") is not None:
        structured_out["details"] = sanitize_error_value(structured_out["details"])
    structured_out["error"] = True
    if structured_out.get("error_type") not in (
        CLIENT_ERROR,
        SERVER_ERROR,
        EXTERNAL_ERROR,
    ):
        lower = structured_out["message"].lower()
        if (
            "no batho artifact" in lower
            or "artifact not found" in lower
            or "artifact is missing" in lower
            or "run 'batho build'" in lower
            or ("artifact" in lower and ("missing" in lower or "not found" in lower))
        ):
            structured_out["error_type"] = EXTERNAL_ERROR
        else:
            structured_out["error_type"] = CLIENT_ERROR
    if not isinstance(structured_out.get("retryable"), bool):
        structured_out["retryable"] = False
    if not new_content:
        text = f"Error: {structured_out['message']}"
        if structured_out.get("hint"):
            text += f"\nHint: {structured_out['hint']}"
        new_content = [TextContent(type="text", text=text)]
    return ToolResult(
        content=new_content,
        structured_content=structured_out,
        meta=result.meta,
        is_error=True,
    )


def _collect_response_arrays(
    structured: dict[str, Any],
) -> list[tuple[dict[str, Any], str, list[Any]]]:
    priority = {key: idx for idx, key in enumerate(_RESPONSE_ARRAY_PRIORITY)}
    found: list[tuple[int, str, dict[str, Any], str, list[Any]]] = []
    seen: set[int] = set()

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key in sorted(node):
                if key == "meta":
                    continue
                val = node[key]
                child_path = f"{path}.{key}" if path else key
                if isinstance(val, list) and key in priority and id(val) not in seen:
                    seen.add(id(val))
                    found.append((priority[key], child_path, node, key, val))
                _walk(val, child_path)
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")

    _walk(structured, "")
    found.sort(key=lambda item: (item[0], item[1]))
    return [(node, key, arr) for _, _, node, key, arr in found]


def _response_too_large_error(tool_name: str, size: int, max_bytes: int) -> ToolResult:
    return err(
        f"response_too_large: tool '{tool_name}' response is {size} bytes, exceeding max_response_bytes ({max_bytes}) after truncation.",
        error_type=CLIENT_ERROR,
        retryable=False,
        hint="Narrow the query scope, lower limit, or use fields/metadata_keys to reduce the response size (config: mcp.limits.max_response_bytes).",
        details={
            "error_code": "response_too_large",
            "tool": tool_name,
            "response_bytes": size,
            "max_response_bytes": max_bytes,
        },
    )


def _truncate_markdown_to_cap(text: str, max_bytes: int, note: str) -> str:
    note_bytes = len(note.encode("utf-8"))
    budget = max(0, max_bytes - note_bytes)
    encoded = text.encode("utf-8")
    if len(encoded) <= budget:
        cut = text
    else:
        cut = encoded[:budget].decode("utf-8", errors="ignore")
        last_nl = cut.rfind("\n")
        if last_nl > 0:
            cut = cut[:last_nl]
    if cut.count("```") % 2 == 1:
        cut += "\n```"
    return cut + note


def _enforce_response_cap(
    result: ToolResult,
    max_bytes: int,
    tool_name: str,
    arguments: Any,
) -> ToolResult:
    if not isinstance(result, ToolResult):
        return result
    structured = result.structured_content
    structured_size = _json_bytes(structured) if structured is not None else 0
    content_size = _content_bytes(result.content)
    structured_truncated = False
    cut_records: list[tuple[str, int, int]] = []
    meta: dict[str, Any] | None = None

    if structured_size > max_bytes:
        if not isinstance(structured, dict):
            return _response_too_large_error(tool_name, structured_size, max_bytes)
        arrays = _collect_response_arrays(structured)
        records: list[tuple[dict[str, Any], str, list[Any]]] = [
            (parent, key, list(arr)) for parent, key, arr in arrays if arr
        ]
        if not records:
            return _response_too_large_error(tool_name, structured_size, max_bytes)

        def _apply_frac(frac: int) -> int:
            for parent, key, original in records:
                kept = (len(original) * frac) // _FRAC_SCALE
                parent[key] = original[:kept]
            return _json_bytes(structured)

        def _find_frac(budget: int) -> int | None:
            if _apply_frac(0) > budget:
                return None
            if _apply_frac(_FRAC_SCALE) <= budget:
                return _FRAC_SCALE
            low, high = 0, _FRAC_SCALE
            while low + 1 < high:
                mid = (low + high) // 2
                if _apply_frac(mid) <= budget:
                    low = mid
                else:
                    high = mid
            _apply_frac(low)
            return low

        def _stamp_truncation_meta() -> None:
            nonlocal meta, structured_truncated, cut_records
            cut_records = []
            structured_truncated = False
            for parent, key, original in records:
                kept = len(parent.get(key, []))
                if kept < len(original):
                    cut_records.append((key, kept, len(original)))
                    structured_truncated = True
            meta_val = structured.get("meta")
            if not isinstance(meta_val, dict):
                meta_val = {}
                structured["meta"] = meta_val
            meta = meta_val
            meta["response_truncated"] = True
            graph = structured.get("graph")
            if isinstance(graph, dict):
                if isinstance(graph.get("nodes"), list) and "returned_nodes" in meta:
                    meta["returned_nodes"] = len(graph["nodes"])
                if isinstance(graph.get("edges"), list) and "returned_edges" in meta:
                    meta["returned_edges"] = len(graph["edges"])
            if isinstance(structured.get("truncated"), bool):
                structured["truncated"] = True
            if isinstance(meta.get("truncated"), bool):
                meta["truncated"] = True
            if not cut_records:
                return
            first_key, kept, original_len = cut_records[0]
            offsets = arguments if isinstance(arguments, dict) else {}
            existing_pg = (
                meta.get("pagination")
                if isinstance(meta.get("pagination"), dict)
                else {}
            )
            offset_raw = meta.get("offset")
            if not isinstance(offset_raw, int):
                pg_offset = existing_pg.get("offset")
                if isinstance(pg_offset, int):
                    offset_raw = pg_offset
                else:
                    arg_offset = offsets.get("offset")
                    offset_raw = arg_offset if isinstance(arg_offset, int) else 0
            total_raw = meta.get("total")
            if not isinstance(total_raw, int):
                pg_total = existing_pg.get("total")
                if isinstance(pg_total, int):
                    total_raw = pg_total
                elif first_key == "nodes" and isinstance(meta.get("total_nodes"), int):
                    total_raw = meta["total_nodes"]
                elif first_key == "edges" and isinstance(meta.get("total_edges"), int):
                    total_raw = meta["total_edges"]
                elif first_key == "rows" and isinstance(
                    structured.get("total_unfiltered"), int
                ):
                    total_raw = structured["total_unfiltered"]
                elif first_key == "results" and isinstance(
                    meta.get("total_matches"), int
                ):
                    total_raw = meta["total_matches"]
                elif first_key == "changes" and isinstance(meta.get("total"), int):
                    total_raw = meta["total"]
                elif first_key == "runs" and isinstance(
                    structured.get("total_runs"), int
                ):
                    total_raw = structured["total_runs"]
                else:
                    total_raw = original_len
            limit_raw = meta.get("limit")
            if not isinstance(limit_raw, int):
                pg_limit = existing_pg.get("limit")
                if isinstance(pg_limit, int):
                    limit_raw = pg_limit
                else:
                    arg_limit = offsets.get("limit")
                    limit_raw = (
                        arg_limit if isinstance(arg_limit, int) else original_len
                    )
            pagination = dict(existing_pg)
            pagination.update(
                {
                    "offset": offset_raw,
                    "limit": limit_raw,
                    "total": total_raw,
                    "next_offset": offset_raw + kept,
                    "truncated": True,
                }
            )
            meta["pagination"] = pagination

        # Meta fields (response_truncated + pagination) add bytes after array
        # trimming; iterate so the final serialized payload respects the cap.
        for _attempt in range(3):
            frac = _find_frac(max_bytes)
            if frac is None:
                return _response_too_large_error(
                    tool_name, _json_bytes(structured), max_bytes
                )
            _stamp_truncation_meta()
            structured_size = _json_bytes(structured)
            if structured_size <= max_bytes:
                break
        else:
            return _response_too_large_error(tool_name, structured_size, max_bytes)
        if not structured_truncated:
            return _response_too_large_error(tool_name, structured_size, max_bytes)

    content_too_big = content_size > max_bytes
    if not structured_truncated and not content_too_big:
        return result

    if meta is None and isinstance(structured, dict):
        meta_val = structured.get("meta")
        if not isinstance(meta_val, dict):
            meta_val = {}
            structured["meta"] = meta_val
        meta = meta_val
        meta["response_truncated"] = True

    next_note = ""
    if isinstance(meta, dict) and isinstance(meta.get("pagination"), dict):
        nxt = meta["pagination"].get("next_offset")
        if isinstance(nxt, int):
            next_note = f" Continue with offset={nxt}."
    note = (
        f"\n\n---\n[{_TRUNCATION_MARKER}: response truncated to fit "
        f"mcp.limits.max_response_bytes={max_bytes}.{next_note} "
        f"Narrow the query, lower limit, or use fields/metadata_keys.]"
    )
    blocks = list(result.content or [])
    text_blocks = [block for block in blocks if isinstance(block, TextContent)]
    new_blocks: list[Any] = []
    if text_blocks:
        combined_text = "\n".join(block.text for block in text_blocks)
        truncated_text = _truncate_markdown_to_cap(combined_text, max_bytes, note)
        placed = False
        for block in blocks:
            if isinstance(block, TextContent):
                if not placed:
                    new_blocks.append(TextContent(type="text", text=truncated_text))
                    placed = True
            else:
                new_blocks.append(block)
    else:
        new_blocks.append(TextContent(type="text", text=note.strip()))
    return ToolResult(
        content=new_blocks,
        structured_content=structured,
        meta=result.meta,
        is_error=result.is_error,
    )
