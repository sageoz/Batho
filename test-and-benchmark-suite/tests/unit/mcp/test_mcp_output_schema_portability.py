"""Nullable output-schema portability contracts for MCP tool schemas."""

from __future__ import annotations

from typing import Any

import pytest
from jsonschema import Draft202012Validator

from batho.mcp._support.schemas import mark_schema, tool_output_schema


def _assert_no_type_arrays(node: Any) -> None:
    if isinstance(node, dict):
        assert not isinstance(node.get("type"), list), node
        for value in node.values():
            _assert_no_type_arrays(value)
    elif isinstance(node, list):
        for item in node:
            _assert_no_type_arrays(item)


def test_mark_schema_splits_nullable_type_arrays_into_single_type_branches() -> None:
    schema = mark_schema(
        {
            "type": "object",
            "properties": {
                "name": {"type": ["string", "null"], "description": "optional name"},
                "tags": {"type": ["array", "null"], "items": {"type": ["string", "null"]}},
                "payload": {
                    "type": ["object", "null"],
                    "properties": {"count": {"type": ["integer", "null"]}},
                    "required": ["count"],
                    "additionalProperties": True,
                },
                "value": {"type": ["integer", "number"]},
            },
        }
    )
    _assert_no_type_arrays(schema)
    props = schema["properties"]
    assert [b["type"] for b in props["name"]["anyOf"]] == ["string", "null"]
    assert props["name"]["description"] == "optional name"
    assert [b["type"] for b in props["tags"]["anyOf"]] == ["array", "null"]
    assert [b["type"] for b in props["tags"]["anyOf"][0]["items"]["anyOf"]] == [
        "string",
        "null",
    ]
    assert props["payload"]["anyOf"][0]["required"] == ["count"]
    assert props["payload"]["anyOf"][0]["additionalProperties"] is True
    assert props["payload"]["anyOf"][1]["type"] == "null"
    assert [b["type"] for b in props["value"]["anyOf"]] == ["integer", "number"]


def test_tool_output_schema_has_only_single_type_dialects() -> None:
    schema = tool_output_schema(
        {
            "type": "object",
            "properties": {
                "repo": {"type": ["string", "null"]},
                "next_offset": {"type": ["integer", "null"]},
            },
            "required": ["repo"],
        }
    )
    _assert_no_type_arrays(schema)
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    assert list(validator.iter_errors({"repo": None})) == []
    assert list(validator.iter_errors({"repo": "sample"})) == []
    assert list(validator.iter_errors({"repo": 7})) != []


@pytest.mark.parametrize(
    "schema",
    [
        {"type": ["string", "null"], "enum": ["a", None]},
        {"type": ["array", "null"], "minItems": 1},
    ],
)
def test_split_type_array_preserves_validation_keywords(schema: dict[str, Any]) -> None:
    marked = mark_schema(dict(schema))
    _assert_no_type_arrays(marked)
    Draft202012Validator.check_schema(marked)
    assert [b["type"] for b in marked["anyOf"]] == [schema["type"][0], "null"]
    assert marked["anyOf"][1]["type"] == "null"
    if "enum" in schema:
        assert marked["enum"] == schema["enum"]
    if "minItems" in schema:
        assert marked["anyOf"][0]["minItems"] == 1
