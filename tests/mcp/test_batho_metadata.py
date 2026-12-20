"""Tests for task-65 / MT-7: the merged read-only batho_metadata tool."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ValidationError as FastMCPValidationError
from jsonschema import Draft202012Validator

from batho.mcp.merged import MergedToolContext
from batho.mcp.merged import metadata as metadata_module
from batho.mcp.server import create_app
from batho.mcp._support import reader_for_root as _get_reader
from batho.orchestrator.build import BuildOptions, run_build


@pytest.fixture(scope="module")
def sample_artifact(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("metadata_fixture") / "sample_repo"
    root.mkdir()
    (root / "main.py").write_text(
        "from utils import helper\n"
        "from models import User\n"
        "\n"
        "def main():\n"
        "    user = User('Alice')\n"
        "    helper(user)\n"
        "    return user\n"
        "\n"
        "class App:\n"
        "    def __init__(self):\n"
        "        self.name = 'MyApp'\n"
        "\n"
        "    def run(self):\n"
        "        return main()\n",
        encoding="utf-8",
    )
    (root / "utils.py").write_text(
        "def helper(obj):\n"
        "    print(obj)\n"
        "    return obj\n"
        "\n"
        "def format_output(data):\n"
        "    return str(data)\n",
        encoding="utf-8",
    )
    (root / "models.py").write_text(
        "class User:\n"
        "    def __init__(self, name):\n"
        "        self.name = name\n"
        "\n"
        "    def get_name(self):\n"
        "        return self.name\n"
        "\n"
        "class Admin(User):\n"
        "    def __init__(self, name, level):\n"
        "        super().__init__(name)\n"
        "        self.level = level\n",
        encoding="utf-8",
    )
    result = run_build(BuildOptions(root=root))
    assert result.success, f"Build failed: {result.warnings}"
    return root


def _make_app(root: Path, profile: str = "all") -> FastMCP:
    return create_app(
        root=str(root),
        profile=profile,
        disabled_tools=set(),
        sessions_config={"enabled": False},
    )


def _synthetic_table() -> pa.Table:
    rows = [
        (
            "e1",
            "alpha.func1",
            "FUNCTION",
            1,
            1,
            2,
            {
                "bsg.category": "SOURCE",
                "bsg.language": "Python",
                "bsg.usn": ["A", "B"],
                "bsg.rules": ["R1", "R1", "R2"],
                "custom.flag": True,
                "custom.num": 3,
            },
        ),
        (
            "e2",
            "alpha.func2",
            "METHOD",
            1,
            3,
            4,
            {
                "bsg.category": "SOURCE",
                "bsg.language": "Python",
                "bsg.usn": ["A"],
                "bsg.rules": ["R2"],
                "custom.flag": False,
                "custom.num": 4,
            },
        ),
        (
            "e3",
            "beta.class1",
            "CLASS",
            2,
            1,
            5,
            {
                "bsg.category": "TEST",
                "bsg.domain": "graph",
                "bsg.language": "Rust",
                "bsg.usn": ["B", "C"],
                "bsg.rules": ["R1"],
                "custom.flag": True,
                "custom.num": 3,
            },
        ),
        (
            "e4",
            "beta.func3",
            "FUNCTION",
            2,
            6,
            7,
            {
                "bsg.category": "TEST",
                "bsg.domain": "core",
                "bsg.language": "Python",
            },
        ),
        (
            "q1",
            "vendor.gen",
            "FUNCTION",
            3,
            1,
            1,
            {
                "bsg.category": "SOURCE",
                "bsg.usn": ["A"],
                "bsg.rules": ["R1"],
                "bsg.noise": True,
            },
        ),
        (
            "q2",
            "vendor.ghost",
            "EXTERNAL_SYMBOL",
            3,
            1,
            1,
            {
                "bsg.category": "VENDOR",
                "bsg.quarantined": True,
            },
        ),
    ]
    return pa.table({
        "entity_id": pa.array([row[0] for row in rows], type=pa.string()),
        "name": pa.array([row[1] for row in rows], type=pa.string()),
        "entity_type": pa.array([row[2] for row in rows], type=pa.string()),
        "file_id": pa.array([row[3] for row in rows], type=pa.int64()),
        "start_line": pa.array([row[4] for row in rows], type=pa.int64()),
        "end_line": pa.array([row[5] for row in rows], type=pa.int64()),
        "metadata_json": pa.array(
            [json.dumps(row[6], sort_keys=True) for row in rows], type=pa.string()
        ),
    })


@pytest.fixture
def synthetic_env(
    sample_artifact: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FastMCP, Path]:
    from batho.mcp._support import app_context_for

    app = _make_app(sample_artifact, profile="all")
    ctx = app_context_for(app)
    assert ctx is not None
    reader = ctx.reader_pool.get_by_root(str(sample_artifact))
    table = _synthetic_table()
    original_get_table = reader._get_table

    def fake_get_table(name: str) -> pa.Table:
        if name == "agent_views":
            return table
        return original_get_table(name)

    monkeypatch.setattr(reader, "_get_table", fake_get_table)
    monkeypatch.setattr(
        reader,
        "get_all_file_tracking",
        lambda: {
            "alpha/a.py": {"file_id": 1},
            "beta/b.py": {"file_id": 2},
            "vendor/v.py": {"file_id": 3},
        },
    )
    monkeypatch.setattr(reader, "get_manifest", lambda: {"generation": 7})
    return app, sample_artifact


def _by_key(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["key"]: entry for entry in payload["key_catalog"]}


async def _catalog(app: FastMCP, **kwargs: Any) -> dict[str, Any]:
    res = await app.call_tool("batho_metadata", kwargs)
    assert not res.is_error, res.content[0].text
    return res.structured_content


@pytest.mark.asyncio
async def test_catalog_counts_coverage_types_and_ordering(synthetic_env):
    app, _root = synthetic_env
    sc = await _catalog(app)
    assert sc["artifact_generation"] == 7
    assert sc["rows_total"] == 6
    assert sc["rows_scanned"] == 4
    assert sc["meta"]["artifact_generation"] == 7
    assert sc["meta"]["repo"]
    assert sc["meta"]["resolved_via"]

    keys = [entry["key"] for entry in sc["key_catalog"]]
    assert keys == [
        "bsg.category",
        "bsg.domain",
        "bsg.language",
        "bsg.rules",
        "bsg.usn",
        "custom.flag",
        "custom.num",
    ]
    catalog = _by_key(sc)
    category = catalog["bsg.category"]
    assert category["value_type"] == "string"
    assert category["count"] == 4
    assert category["coverage_pct"] == 100.0
    assert category["distinct_count"] == 2
    assert category["top_values"] == [
        {"value": "SOURCE", "count": 2},
        {"value": "TEST", "count": 2},
    ]

    language = catalog["bsg.language"]
    assert language["count"] == 4
    assert language["coverage_pct"] == 100.0
    assert language["top_values"] == [
        {"value": "Python", "count": 3},
        {"value": "Rust", "count": 1},
    ]

    domain = catalog["bsg.domain"]
    assert domain["count"] == 2
    assert domain["coverage_pct"] == 50.0
    assert domain["top_values"] == [
        {"value": "core", "count": 1},
        {"value": "graph", "count": 1},
    ]

    flag = catalog["custom.flag"]
    assert flag["value_type"] == "bool"
    assert flag["count"] == 3
    assert flag["coverage_pct"] == 75.0
    assert flag["top_values"] == [
        {"value": True, "count": 2},
        {"value": False, "count": 1},
    ]

    number = catalog["custom.num"]
    assert number["value_type"] == "number"
    assert number["count"] == 3
    assert number["coverage_pct"] == 75.0
    assert number["distinct_count"] == 2
    assert number["top_values"] == [
        {"value": 3, "count": 2},
        {"value": 4, "count": 1},
    ]


@pytest.mark.asyncio
async def test_list_valued_keys_flatten_top_values_and_distinct(synthetic_env):
    app, _root = synthetic_env
    sc = await _catalog(app)
    catalog = _by_key(sc)

    usn = catalog["bsg.usn"]
    assert usn["value_type"] == "list"
    assert usn["count"] == 3
    assert usn["coverage_pct"] == 75.0
    assert usn["distinct_count"] == 3
    assert usn["top_values"] == [
        {"value": ["A", "B"], "count": 1},
        {"value": ["A"], "count": 1},
        {"value": ["B", "C"], "count": 1},
    ]

    rules = catalog["bsg.rules"]
    assert rules["value_type"] == "list"
    assert rules["count"] == 3
    assert rules["distinct_count"] == 3
    assert rules["top_values"] == [
        {"value": ["R1", "R1", "R2"], "count": 1},
        {"value": ["R1"], "count": 1},
        {"value": ["R2"], "count": 1},
    ]

    res = await app.call_tool(
        "batho_metadata", {"keys": ["bsg.usn"], "samples": 2}
    )
    assert not res.is_error
    entry = res.structured_content["key_catalog"][0]
    assert entry["key"] == "bsg.usn"
    assert [s["entity_id"] for s in entry["samples"]] == ["e1", "e2"]
    assert entry["samples"][0]["value"] == ["A", "B"]


@pytest.mark.asyncio
async def test_include_quarantined_changes_counts_and_catalog(synthetic_env):
    app, _root = synthetic_env
    sc = await _catalog(app, include_quarantined=True)
    assert sc["rows_total"] == 6
    assert sc["rows_scanned"] == 6
    catalog = _by_key(sc)
    assert catalog["bsg.noise"]["count"] == 1
    assert catalog["bsg.noise"]["coverage_pct"] == 16.7
    assert catalog["bsg.quarantined"]["count"] == 1
    assert catalog["bsg.category"]["count"] == 6
    assert catalog["bsg.category"]["distinct_count"] == 3
    assert catalog["bsg.language"]["count"] == 4
    assert catalog["bsg.language"]["coverage_pct"] == 66.7


@pytest.mark.asyncio
async def test_keys_subset_validation_and_catalog_selection(synthetic_env):
    app, _root = synthetic_env

    sc = await _catalog(app, keys=["custom.num", "bsg.category"])
    assert [e["key"] for e in sc["key_catalog"]] == [
        "bsg.category",
        "custom.num",
    ]
    assert sc["meta"]["pagination"]["total"] == 2

    sc_unknown = await _catalog(app, keys=["bsg.not_present"])
    assert sc_unknown["key_catalog"] == []
    assert sc_unknown["meta"]["pagination"]["total"] == 0

    res = await app.call_tool("batho_metadata", {"keys": [""]})
    assert res.is_error
    assert res.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata_filter, expected_rows",
    [
        ({"key": "bsg.category", "op": "eq", "value": "SOURCE"}, 2),
        ({"key": "bsg.category", "op": "neq", "value": "SOURCE"}, 2),
        ({"key": "bsg.domain", "op": "exists"}, 2),
        ({"key": "bsg.domain", "op": "missing"}, 2),
        ({"key": "bsg.category", "op": "in", "value": ["TEST"]}, 2),
        ({"key": "bsg.category", "op": "not_in", "value": ["TEST"]}, 2),
        ({"key": "bsg.usn", "op": "contains", "value": "A"}, 2),
        ({"key": "bsg.usn", "op": "contains_any", "value": ["C", "A"]}, 3),
        ({"key": "bsg.usn", "op": "contains_all", "value": ["A", "B"]}, 1),
        ({"key": "bsg.language", "op": "contains", "value": "Pyth"}, 3),
        ({"key": "bsg.not_present", "op": "missing"}, 4),
    ],
)
async def test_metadata_filter_ops_matrix(
    synthetic_env, metadata_filter, expected_rows
):
    app, _root = synthetic_env
    sc = await _catalog(app, metadata_filters=[metadata_filter])
    assert sc["rows_scanned"] == expected_rows
    if expected_rows:
        assert all(
            entry["count"] <= expected_rows for entry in sc["key_catalog"]
        )
    else:
        assert sc["key_catalog"] == []


@pytest.mark.asyncio
async def test_metadata_filter_category_coverage_uses_scanned_denominator(
    synthetic_env,
):
    app, _root = synthetic_env
    sc = await _catalog(
        app,
        metadata_filters=[{"key": "bsg.category", "op": "eq", "value": "TEST"}],
    )
    assert sc["rows_scanned"] == 2
    catalog = _by_key(sc)
    assert catalog["bsg.category"]["count"] == 2
    assert catalog["bsg.category"]["coverage_pct"] == 100.0
    assert catalog["bsg.category"]["top_values"] == [{"value": "TEST", "count": 2}]
    assert catalog["bsg.rules"]["count"] == 1
    assert catalog["bsg.rules"]["coverage_pct"] == 50.0

    empty = await _catalog(
        app,
        metadata_filters=[{"key": "bsg.category", "op": "eq", "value": "NOPE"}],
    )
    assert empty["rows_total"] == 6
    assert empty["rows_scanned"] == 0
    assert empty["key_catalog"] == []


@pytest.mark.asyncio
async def test_metadata_filter_errors(synthetic_env):
    app, _root = synthetic_env
    bad_filters = [
        [{"key": "x", "op": "regex_match", "value": "a"}],
        [{"key": "x", "op": "eq"}],
        [{"key": "x", "op": "in", "value": "not-a-list"}],
        [{"key": "x", "op": "contains", "value": ["a"]}],
        [{"key": "", "op": "exists"}],
    ]
    for filters in bad_filters:
        res = await app.call_tool("batho_metadata", {"metadata_filters": filters})
        assert res.is_error, filters
        assert res.structured_content["error_type"] == "client_error"
        assert "Invalid metadata filter" in res.content[0].text

    with pytest.raises(FastMCPValidationError):
        await app.call_tool("batho_metadata", {"metadata_filters": "not-a-list"})


@pytest.mark.asyncio
async def test_single_group_by_pagination_and_samples(synthetic_env):
    app, _root = synthetic_env
    sc = await _catalog(
        app, group_by="type", limit=2, offset=0, samples=1
    )
    assert sc["group_by"] == "type"
    assert sc["total_matched"] == 4
    assert sc["distinct_groups"] == 3
    assert sc["truncated"] is True
    assert [(g["value"], g["count"]) for g in sc["groups"]] == [
        ("FUNCTION", 2),
        ("CLASS", 1),
    ]
    assert sc["groups"][0]["samples"] == [
        {
            "entity_id": "e1",
            "name": "alpha.func1",
            "entity_type": "FUNCTION",
            "file": "alpha/a.py",
            "start_line": 1,
            "end_line": 2,
        }
    ]
    pagination = sc["meta"]["pagination"]
    assert pagination == {
        "limit": 2,
        "offset": 0,
        "total": 3,
        "next_offset": 2,
        "truncated": True,
    }
    assert sc["meta"]["group_by"] == "type"
    assert [e["key"] for e in sc["key_catalog"]] == [
        "bsg.category",
        "bsg.domain",
    ]
    assert sc["meta"]["catalog_pagination"] == {
        "limit": 2,
        "offset": 0,
        "total": 7,
        "next_offset": 2,
        "truncated": True,
    }

    page2 = await _catalog(
        app, group_by="type", limit=2, offset=2, samples=1
    )
    assert [(g["value"], g["count"]) for g in page2["groups"]] == [
        ("METHOD", 1)
    ]
    assert page2["truncated"] is False
    assert page2["meta"]["pagination"] == {
        "limit": 2,
        "offset": 2,
        "total": 3,
        "next_offset": None,
        "truncated": False,
    }
    assert [e["key"] for e in page2["key_catalog"]] == [
        "bsg.language",
        "bsg.rules",
    ]
    assert page2["meta"]["catalog_pagination"]["offset"] == 2
    assert page2["meta"]["catalog_pagination"]["next_offset"] == 4
    assert page2["groups"][0]["samples"][0]["entity_id"] == "e2"


@pytest.mark.asyncio
async def test_group_by_metadata_key_and_filters(synthetic_env):
    app, _root = synthetic_env
    sc = await _catalog(
        app, group_by="metadata:bsg.category", samples=1
    )
    assert [(g["value"], g["count"]) for g in sc["groups"]] == [
        ("SOURCE", 2),
        ("TEST", 2),
    ]
    assert sc["groups"][0]["samples"][0]["entity_id"] == "e1"
    assert sc["groups"][1]["samples"][0]["entity_id"] == "e3"

    filtered = await _catalog(
        app,
        group_by="type",
        metadata_filters=[{"key": "bsg.category", "op": "eq", "value": "TEST"}],
        samples=1,
    )
    assert filtered["total_matched"] == 2
    assert [(g["value"], g["count"]) for g in filtered["groups"]] == [
        ("CLASS", 1),
        ("FUNCTION", 1),
    ]
    assert all("samples" in group for group in filtered["groups"])
    assert filtered["groups"][0]["samples"][0]["entity_id"] == "e3"


@pytest.mark.asyncio
async def test_multi_group_by_sections_have_own_pagination_and_samples(
    synthetic_env,
):
    app, _root = synthetic_env
    sc = await _catalog(
        app,
        group_by=["type", "dir"],
        limit=1,
        offset=0,
        samples=1,
    )
    assert sc["meta"]["group_by"] == ["type", "dir"]
    assert len(sc["sections"]) == 2
    type_section, dir_section = sc["sections"]
    assert type_section["group_by"] == "type"
    assert type_section["groups"][0]["value"] == "FUNCTION"
    assert type_section["groups"][0]["count"] == 2
    assert type_section["groups"][0]["samples"][0]["entity_id"] == "e1"
    assert type_section["distinct_groups"] == 3
    assert type_section["pagination"] == {
        "limit": 1,
        "offset": 0,
        "total": 3,
        "next_offset": 1,
        "truncated": True,
    }
    assert type_section["truncated"] is True

    assert dir_section["group_by"] == "dir"
    assert [(g["value"], g["count"]) for g in dir_section["groups"]] == [
        ("alpha", 2)
    ]
    assert dir_section["groups"][0]["samples"][0]["entity_id"] == "e1"
    assert dir_section["distinct_groups"] == 2
    assert dir_section["pagination"] == {
        "limit": 1,
        "offset": 0,
        "total": 2,
        "next_offset": 1,
        "truncated": True,
    }
    assert [s["group_by"] for s in sc["meta"]["sections"]] == ["type", "dir"]
    for meta_section, section in zip(sc["meta"]["sections"], sc["sections"], strict=True):
        assert meta_section["pagination"] == section["pagination"]
    assert [e["key"] for e in sc["key_catalog"]] == ["bsg.category"]
    assert sc["meta"]["catalog_pagination"] == {
        "limit": 1,
        "offset": 0,
        "total": 7,
        "next_offset": 1,
        "truncated": True,
    }
    assert "groups" not in sc


@pytest.mark.asyncio
async def test_samples_deterministic_entity_id_asc(synthetic_env):
    app, _root = synthetic_env
    kwargs = {"samples": 2}
    r1 = await app.call_tool("batho_metadata", kwargs)
    r2 = await app.call_tool("batho_metadata", kwargs)
    assert r1.structured_content == r2.structured_content

    catalog = _by_key(r1.structured_content)
    language = catalog["bsg.language"]
    assert [s["entity_id"] for s in language["samples"]] == [
        "e1",
        "e2",
        "e3",
        "e4",
    ][:2]
    usn = catalog["bsg.usn"]
    assert [s["entity_id"] for s in usn["samples"]] == ["e1", "e2"]
    assert set(language["samples"][0]) == {
        "entity_id",
        "name",
        "entity_type",
        "file",
        "start_line",
        "end_line",
        "value",
    }

    grouped = await _catalog(app, group_by="type", samples=2)
    for group in grouped["groups"]:
        ids = [sample["entity_id"] for sample in group["samples"]]
        assert ids == sorted(ids)
        assert len(ids) <= min(2, group["count"])
        assert set(group["samples"][0]) == {
            "entity_id",
            "name",
            "entity_type",
            "file",
            "start_line",
            "end_line",
        }


@pytest.mark.asyncio
async def test_key_catalog_pagination_and_limit_cap(synthetic_env):
    app, _root = synthetic_env
    sc = await _catalog(app, limit=2, offset=1)
    assert [e["key"] for e in sc["key_catalog"]] == [
        "bsg.domain",
        "bsg.language",
    ]
    assert sc["meta"]["pagination"] == {
        "limit": 2,
        "offset": 1,
        "total": 7,
        "next_offset": 3,
        "truncated": True,
    }

    last = await _catalog(app, limit=2, offset=6)
    assert [e["key"] for e in last["key_catalog"]] == ["custom.num"]
    assert last["meta"]["pagination"] == {
        "limit": 2,
        "offset": 6,
        "total": 7,
        "next_offset": None,
        "truncated": False,
    }

    beyond = await _catalog(app, limit=2, offset=50)
    assert beyond["key_catalog"] == []
    assert beyond["meta"]["pagination"]["truncated"] is False

    capped = await _catalog(app, limit=5000)
    assert capped["meta"]["pagination"]["limit"] == 1000
    assert len(capped["key_catalog"]) == 7


@pytest.mark.asyncio
async def test_key_top_values_zero_omits_and_value_validation(synthetic_env):
    app, _root = synthetic_env
    sc = await _catalog(app, key_top_values=0)
    for entry in sc["key_catalog"]:
        assert "top_values" not in entry

    sc_top = await _catalog(app, key_top_values=1)
    for entry in sc_top["key_catalog"]:
        assert len(entry["top_values"]) <= 1

    for bad in (-1, 21):
        res = await app.call_tool("batho_metadata", {"key_top_values": bad})
        assert res.is_error
        assert res.structured_content["error_type"] == "client_error"


@pytest.mark.asyncio
async def test_input_validation(synthetic_env):
    app, _root = synthetic_env
    bad_kwargs_list = [
        {"samples": -1},
        {"samples": 26},
        {"limit": 0},
        {"offset": -1},
        {"group_by": ""},
        {"group_by": "bogus"},
        {"group_by": ["type", "bogus"]},
        {"group_by": ["type"] * 7},
        {"group_by": "metadata:"},
    ]
    for kwargs in bad_kwargs_list:
        res = await app.call_tool("batho_metadata", kwargs)
        assert res.is_error, kwargs
        assert res.structured_content["error_type"] == "client_error"
        assert res.structured_content["retryable"] is False

    with pytest.raises(FastMCPValidationError):
        await app.call_tool("batho_metadata", {"samples": "not-an-int"})
    with pytest.raises(FastMCPValidationError):
        await app.call_tool("batho_metadata", {"limit": "many"})


@pytest.mark.asyncio
async def test_schema_title_meta_annotations_and_validation(synthetic_env):
    app, _root = synthetic_env
    tools = await app.list_tools()
    tool_map = {tool.name: tool for tool in tools}
    assert "batho_metadata" in tool_map
    tool = tool_map["batho_metadata"]
    assert isinstance(tool.title, str) and tool.title.strip()
    assert tool.meta["batho.toolset"] == "refinement"
    assert tool.meta["batho.read_only"] is True
    assert tool.meta["batho.output_schema"] is True
    annotations = tool.annotations
    assert annotations.readOnlyHint is True
    assert annotations.destructiveHint is False
    assert annotations.openWorldHint is False
    assert annotations.idempotentHint is True
    assert metadata_module.TOOL_NAMES == ("batho_metadata",)

    schema = tool.output_schema
    assert schema.get("x-batho-schema-version") == 1
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)

    payloads = [
        await _catalog(app),
        await _catalog(app, samples=2),
        await _catalog(app, key_top_values=0),
        await _catalog(app, group_by="type", samples=1),
        await _catalog(app, group_by=["type", "dir"], limit=1),
        await _catalog(app, include_quarantined=True, metadata_filters=[
            {"key": "bsg.noise", "op": "exists"}
        ]),
    ]
    for payload in payloads:
        errors = sorted(
            validator.iter_errors(payload), key=lambda err: list(err.path)
        )
        assert not errors, "\n".join(
            f"{list(err.path)}: {err.message}" for err in errors
        )

    err_res = await app.call_tool("batho_metadata", {"samples": 99})
    assert err_res.is_error
    errors = list(validator.iter_errors(err_res.structured_content))
    assert not errors


@pytest.mark.asyncio
async def test_real_built_fixture_catalog_matches_rows(sample_artifact):
    app = _make_app(sample_artifact, profile="harness")
    res = await app.call_tool("batho_metadata", {"repo": None, "samples": 2})
    assert not res.is_error
    payload = res.structured_content
    reader = _get_reader(str(sample_artifact))
    rows = reader._get_table("agent_views").to_pylist()
    assert payload["rows_total"] == len(rows)
    assert payload["key_catalog"]
    keys = [entry["key"] for entry in payload["key_catalog"]]
    bsg_keys = [key for key in keys if key.startswith("bsg.")]
    other_keys = [key for key in keys if not key.startswith("bsg.")]
    assert keys == bsg_keys + other_keys
    assert bsg_keys == sorted(bsg_keys)
    assert other_keys == sorted(other_keys)
    for entry in payload["key_catalog"]:
        assert entry["value_type"] in {"string", "list", "bool", "number", "mixed"}
        assert entry["coverage_pct"] == (
            round(entry["count"] / payload["rows_scanned"] * 100, 1)
            if payload["rows_scanned"]
            else 0.0
        )
        ids = [sample["entity_id"] for sample in entry.get("samples", [])]
        assert ids == sorted(ids)


@pytest.mark.asyncio
async def test_no_writes_to_artifact(synthetic_env):
    app, root = synthetic_env

    def snapshot() -> dict[str, tuple[int, int, str]]:
        out: dict[str, tuple[int, int, str]] = {}
        batho_dir = root / ".batho"
        for path in sorted(batho_dir.rglob("*")):
            if path.is_file():
                stat = path.stat()
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
                out[str(path.relative_to(root))] = (
                    stat.st_size,
                    stat.st_mtime_ns,
                    digest,
                )
        return out

    before = snapshot()
    await _catalog(
        app,
        keys=["bsg.category", "bsg.usn"],
        group_by=["type", "dir"],
        metadata_filters=[{"key": "bsg.category", "op": "exists"}],
        samples=2,
        include_quarantined=True,
        limit=2,
        offset=0,
        key_top_values=5,
    )
    after = snapshot()
    assert after == before


def test_profile_registration_and_default_exclusion(sample_artifact):
    default_names = {
        tool.name
        for tool in asyncio.run(
            _make_app(sample_artifact, profile="default").list_tools()
        )
    }
    assert "batho_metadata" not in default_names
    for profile in ("harness", "harness-apply", "all"):
        names = {
            tool.name
            for tool in asyncio.run(
                _make_app(sample_artifact, profile=profile).list_tools()
            )
        }
        assert "batho_metadata" in names, profile

    app = FastMCP("gated")
    ctx = MergedToolContext(
        profile="harness",
        allowed_names=frozenset(),
        app=app,
    )
    metadata_module.register(app, ctx)
    assert asyncio.run(app.list_tools()) == []
