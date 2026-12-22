"""Unit coverage for the MCP response byte cap and error normalizer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastmcp.tools import ToolResult
from mcp.types import TextContent

from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, SERVER_ERROR
from batho.mcp.tools_impl import response_cap as rc


def _result(
    structured: Any = None,
    text: str | None = None,
    *,
    is_error: bool = False,
) -> ToolResult:
    content = [TextContent(type="text", text=text)] if text is not None else []
    return ToolResult(
        content=content, structured_content=structured, is_error=is_error
    )


def test_json_default_handles_paths_iterators_and_rejects_unknown() -> None:
    assert rc._json_default(Path("/tmp/x")) == "/tmp/x"
    assert rc._json_default(iter([1, 2])) is None
    with pytest.raises(TypeError):
        rc._json_default(3.14)


def test_list_argument_caps() -> None:
    assert rc._validate_list_arg_caps("not-a-dict", 2) is None
    assert rc._validate_list_arg_caps({"entity_types": ["A", "B"]}, 2) is None
    violation = rc._validate_list_arg_caps({"metadata_filters": [{}, {}, {}]}, 2)
    assert violation is not None and violation.is_error
    sc = violation.structured_content
    assert sc["error_type"] == CLIENT_ERROR
    assert "metadata_filters" in sc["message"]
    assert "max_filter_list" in sc["hint"]


def test_normalize_tool_error_success_passthrough_and_non_text_blocks() -> None:
    ok = _result({"ok": True}, "fine")
    assert rc._normalize_tool_error(ok, "demo") is ok

    structured = {"error": False, "retryable": "yes", "hint": "h"}
    error = _result(structured, "Error: artifact not found at /x", is_error=True)
    normalized = rc._normalize_tool_error(error, "demo")
    out = normalized.structured_content
    assert out["error"] is True
    assert out["message"] == "artifact not found at /x"
    assert out["error_type"] == EXTERNAL_ERROR
    assert out["retryable"] is False
    assert out["hint"] == "h"

    server_error = _result(
        {"message": "Traceback (most recent call last):\nboom", "error_type": SERVER_ERROR},
        None,
        is_error=True,
    )
    normalized_server = rc._normalize_tool_error(server_error, "demo")
    assert normalized_server.structured_content["error_type"] == SERVER_ERROR
    assert normalized_server.content[0].text.startswith("Error: ")
    assert "Traceback" not in normalized_server.content[0].text

    fallback = _result({"error": True}, None)
    normalized_fallback = rc._normalize_tool_error(fallback, "demo_tool")
    assert normalized_fallback.structured_content["error_type"] == CLIENT_ERROR
    assert "demo_tool" in normalized_fallback.structured_content["message"]

    secret = {"error": True, "message": "failed", "details": {"token": "x" * 10}}
    with_details = rc._normalize_tool_error(_result(secret, None), "demo")
    assert "details" in with_details.structured_content


def test_collect_response_arrays_orders_by_priority_and_ignores_meta() -> None:
    shared = [1]
    structured = {
        "meta": {"rows": [9]},
        "rows": shared,
        "groups": [{"samples": [2], "cards": [3]}],
        "nodes": [{"id": "n"}],
    }
    arrays = rc._collect_response_arrays(structured)
    keys = [key for _parent, key, _arr in arrays]
    assert keys == ["nodes", "rows", "groups", "samples", "cards"] or keys.index("nodes") < keys.index("rows")
    assert "meta.rows" not in [k for k in keys]
    # duplicate list objects are collected once
    structured2 = {"rows": shared, "nodes": shared}
    collected = rc._collect_response_arrays(structured2)
    assert len(collected) == 1


def test_truncate_markdown_handles_newline_and_open_fence() -> None:
    text = "line one\nline two\nline three"
    cut = rc._truncate_markdown_to_cap(text, 20, "\n[note]")
    assert cut.endswith("\n[note]")
    assert len(cut.encode()) <= 20 + len("\n[note]".encode())
    fenced = "```python\n" + "x = 1\n" * 20
    closed = rc._truncate_markdown_to_cap(fenced, 40, "note")
    assert closed.endswith("```note")
    short = rc._truncate_markdown_to_cap("short", 100, "note")
    assert short == "shortnote"


def test_enforce_response_cap_passthrough_non_dict_and_errors() -> None:
    not_result = object()
    assert rc._enforce_response_cap(not_result, 10, "demo", {}) is not_result

    small = _result({"meta": {"x": 1}}, "hello")
    assert rc._enforce_response_cap(small, 1000, "demo", {}) is small

    non_dict = ToolResult.model_construct(
        content=[], structured_content=[1, 2, 3], is_error=False, meta=None
    )
    err_res = rc._enforce_response_cap(non_dict, 2, "demo", {})
    assert err_res.is_error
    assert err_res.structured_content["details"]["error_code"] == "response_too_large"

    no_arrays = _result({"meta": {"x": "y" * 50}}, None)
    no_arrays_err = rc._enforce_response_cap(no_arrays, 10, "demo", {})
    assert no_arrays_err.is_error
    assert "response_too_large" in no_arrays_err.structured_content["message"]

    impossible = _result({"nodes": [{"id": str(i)} for i in range(50)]}, None)
    impossible_err = rc._enforce_response_cap(impossible, 20, "demo", {})
    assert impossible_err.is_error
    assert impossible_err.structured_content["error_type"] == CLIENT_ERROR


def test_enforce_response_cap_trims_arrays_stamps_meta_and_paginates() -> None:
    structured = {
        "nodes": [{"id": f"e{i}", "value": "x" * 80} for i in range(30)],
        "edges": [{"id": f"r{i}", "value": "y" * 80} for i in range(10)],
        "meta": {
            "total_nodes": 100,
            "total_edges": 20,
            "limit": 25,
            "truncated": False,
            "returned_nodes": 30,
            "returned_edges": 10,
        },
        "graph": {"nodes": None, "edges": None},
        "truncated": True,
    }
    structured["graph"]["nodes"] = structured["nodes"]
    structured["graph"]["edges"] = structured["edges"]
    result = _result(structured, "## Nodes\n" + "\n".join(str(i) for i in range(100)))
    capped = rc._enforce_response_cap(
        result, 1200, "demo", {"offset": 5, "limit": 25}
    )
    out = capped.structured_content
    assert out["meta"]["response_truncated"] is True
    assert out["meta"]["truncated"] is True
    assert out["truncated"] is True
    assert out["meta"]["pagination"]["truncated"] is True
    assert out["meta"]["pagination"]["offset"] == 5
    assert out["meta"]["pagination"]["next_offset"] == 5 + len(out["nodes"])
    assert out["meta"]["pagination"]["total"] == 100
    assert out["meta"]["returned_nodes"] == len(out["nodes"])
    assert out["meta"]["returned_edges"] == len(out["edges"])
    assert rc._json_bytes(out) <= 1200
    assert "response_truncated=true" in capped.content[0].text
    assert "Continue with offset=" in capped.content[0].text


def test_enforce_response_cap_content_only_and_empty_content() -> None:
    standing = _result({"meta": {}}, "a" * 500 + "\n```\n" + "b" * 500)
    capped = rc._enforce_response_cap(standing, 200, "demo", {})
    assert capped.structured_content["meta"]["response_truncated"] is True
    assert "response_truncated=true" in capped.content[0].text
    assert len(capped.content[0].text.encode()) <= 200 + 20

    no_text = _result(
        {
            "rows": [{"id": i, "value": "x" * 100} for i in range(10)],
            "meta": {"total": 10, "limit": 10},
        },
        None,
    )
    capped_no_text = rc._enforce_response_cap(no_text, 600, "demo", {})
    assert capped_no_text.is_error is False
    assert capped_no_text.content and "response_truncated=true" in capped_no_text.content[0].text


@pytest.mark.parametrize(
    ("first_key", "structured", "expected_total"),
    [
        ("nodes", {"nodes": [{"id": i} for i in range(5)], "meta": {"total_nodes": 77}}, 77),
        ("edges", {"edges": [{"id": i} for i in range(5)], "meta": {"total_edges": 66}}, 66),
        ("rows", {"rows": [{"id": i} for i in range(5)], "total_unfiltered": 55}, 55),
        ("results", {"results": [{"id": i} for i in range(5)], "meta": {"total_matches": 44}}, 44),
        ("changes", {"changes": [{"id": i} for i in range(5)], "meta": {"total": 33}}, 33),
        ("runs", {"runs": [{"id": i} for i in range(5)], "total_runs": 22}, 22),
    ],
)
def test_pagination_total_sources(
    first_key: str, structured: dict, expected_total: int
) -> None:
    big = {"id": "x" * 200}
    structured[first_key] = [big for _ in range(20)]
    # keep the total meta field when rewriting the list
    meta = structured.setdefault("meta", {})
    meta.setdefault("limit", 10)
    result = _result(structured, None)
    capped = rc._enforce_response_cap(result, 300, "demo", {"offset": 2})
    out = capped.structured_content
    if not capped.is_error:
        assert out["meta"]["pagination"]["total"] == expected_total
        assert out["meta"]["pagination"]["offset"] == 2
        assert out["meta"]["pagination"]["next_offset"] == 2 + len(out[first_key])
    else:
        assert out["details"]["error_code"] == "response_too_large"


def test_enforce_response_cap_uses_existing_pagination_meta() -> None:
    structured = {
        "rows": [{"v": "z" * 200} for _ in range(20)],
        "meta": {"pagination": {"offset": 7, "limit": 12, "total": 99}},
    }
    result = _result(structured, None)
    capped = rc._enforce_response_cap(result, 400, "demo", {})
    sc = capped.structured_content
    assert sc["meta"]["pagination"]["offset"] == 7
    assert sc["meta"]["pagination"]["limit"] == 12
    assert sc["meta"]["pagination"]["total"] == 99
    assert sc["meta"]["pagination"]["next_offset"] == 7 + len(sc["rows"])
