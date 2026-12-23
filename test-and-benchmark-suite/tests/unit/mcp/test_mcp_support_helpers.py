"""Behavioral coverage for batho.mcp._support.helpers validation and table helpers."""

from __future__ import annotations

import json
from typing import Any

import pyarrow as pa
import pytest

from batho.mcp._support import helpers


def test_assess_regex_pattern_classifies_inputs() -> None:
    assert helpers.assess_regex_pattern("") == ("ok", None)
    assert helpers.assess_regex_pattern("def\\s+\\w+")[0] == "ok"
    status, reason = helpers.assess_regex_pattern("(a+)+")
    assert status == "unsafe"
    assert "nested quantifier" in (reason or "")

    status, reason = helpers.assess_regex_pattern(123)  # type: ignore[arg-type]
    assert status == "invalid"
    assert "must be a string" in (reason or "")

    status, reason = helpers.assess_regex_pattern("x" * 300)
    assert status == "invalid"
    assert "too long" in (reason or "")

    assert helpers.assess_regex_pattern("abc\\")[0] == "invalid"
    assert helpers.assess_regex_pattern("[abc")[0] == "invalid"
    assert helpers.assess_regex_pattern("(abc")[0] == "invalid"
    assert helpers.assess_regex_pattern("a(b")[0] == "invalid"
    # escaped metacharacters and character classes are safe
    assert helpers.assess_regex_pattern("\\[a\\]")[0] == "ok"
    assert helpers.assess_regex_pattern("[a+]")[0] == "ok"
    # valid group quantifier (not nested)
    assert helpers.assess_regex_pattern("(ab)+")[0] == "ok"


def test_suffix_matches_ranks_exact_then_suffix() -> None:
    assert helpers.suffix_matches("", ["a.py"]) == []
    candidates = [
        "src/app.py",
        "app.py",
        "other/app.py",
        "src/app.py",
        "deep/nested/app.py",
    ]
    matches = helpers.suffix_matches("app.py", candidates)
    assert matches[0] == "app.py"
    assert "src/app.py" in matches
    assert len(matches) <= helpers.MAX_SUFFIX_MATCHES

    limited = helpers.suffix_matches("app.py", candidates, limit=1)
    assert len(limited) == 1

    exact = helpers.suffix_matches("src/app.py", ["src/app.py", "app.py"])
    assert exact == ["src/app.py", "app.py"]


def test_validate_limit_offset_and_response_format() -> None:
    assert helpers.validate_limit_offset(10, 0) == (10, 0, None)
    limit, offset, err = helpers.validate_limit_offset(0, 0)
    assert err is not None and "limit must be an integer" in err.structured_content["message"]
    assert helpers.validate_limit_offset(10, -1)[2] is not None
    assert helpers.validate_limit_offset(True, 0)[2] is not None
    assert helpers.validate_limit_offset(10, True)[2] is not None
    assert helpers.validate_limit_offset(99999, 0)[2] is not None

    assert helpers.validate_response_format("concise") is None
    assert helpers.validate_response_format("fancy") is not None
    assert helpers.validate_response_format("summary", allowed=("summary",)) is None

    assert helpers.validate_positive_int("max_tokens", 5) is None
    assert helpers.validate_positive_int("max_tokens", 0) is not None
    assert helpers.validate_positive_int("max_tokens", True) is not None


def test_normalizers_and_scalar_helpers() -> None:
    assert helpers.normalize_repo_path(None) == ""
    assert helpers.normalize_repo_path("./a//b/./c.py") == "a/b/./c.py"
    assert helpers.normalize_repo_path("a\\b.py") == "a/b.py"
    assert helpers.safe_int("42") == 42
    assert helpers.safe_int("nope", default=7) == 7
    assert helpers.safe_int(True, default=3) == 3
    assert helpers.community_label({"name": "x"}) == "x"
    assert helpers.community_label({"heuristic_label": "H", "name": "x"}) == "H"
    assert helpers.community_label({"llm_label": "L", "name": "x"}) == "L"
    assert helpers.community_label({}) is None
    assert helpers.normalize_relation_type_name("calls") == "CALLS"
    assert helpers.normalize_relation_type_name("called_by") == "CALLS"
    assert helpers.normalize_relation_type_names(None) is None
    assert helpers.normalize_relation_type_names(["calls", "reads"]) == [
        "CALLS",
        "READS",
    ]


class _FakeReader:
    def __init__(self, tables: dict[str, Any] | None = None) -> None:
        self.tables = tables or {}
        self.raise_on: set[str] = set()
        self.tracking: Any = {}
        self.manifest: Any = {"generation": 4}

    def read_table(self, name: str) -> Any:
        if name in self.raise_on:
            raise RuntimeError(f"boom {name}")
        table = self.tables.get(name)
        if table is None:
            return pa.table({})
        return table

    def get_all_file_tracking(self) -> Any:
        if isinstance(self.tracking, Exception):
            raise self.tracking
        return self.tracking

    def get_manifest(self) -> Any:
        if isinstance(self.manifest, Exception):
            raise self.manifest
        return self.manifest

    def get_file_artifacts_by_id(self, fid: int, include_storage: bool = False) -> Any:
        return {"agent_view": [], "rels_view": [], "storage_view": []}


def test_safe_table_manifest_and_tracking_fallbacks() -> None:
    reader = _FakeReader()
    assert reader.read_table("x").num_rows == 0

    reader.raise_on.add("missing")
    table = helpers.safe_table(reader, "missing")
    assert isinstance(table, pa.Table)
    assert table.num_rows == 0

    assert helpers.manifest_gen(reader) == 4
    reader.manifest = RuntimeError("bad manifest")
    assert helpers.manifest_gen(reader) == 0

    assert helpers.load_tracking(reader) == {}

    tracking_table = pa.table(
        {"file_path": pa.array(["a.py", "./b.py"]), "file_id": pa.array([1, 2])}
    )
    reader2 = _FakeReader({"file_tracking": tracking_table})
    reader2.tracking = RuntimeError("tracking failed")
    loaded = helpers.load_tracking(reader2)
    assert set(loaded) == {"a.py", "b.py"}

    reader3 = _FakeReader()
    reader3.tracking = {"x.py": {"file_id": 5}}
    assert helpers.load_tracking(reader3) == {"x.py": {"file_id": 5}}


def test_quarantined_entity_ids_and_metadata_filter() -> None:
    assert helpers.quarantined_entity_ids(pa.table({})) == set()
    table = pa.table(
        {
            "entity_id": pa.array(["e1", "e2", "e3"]),
            "metadata_json": pa.array(
                [
                    json.dumps({"bsg.quarantined": True}),
                    json.dumps({"bsg.category": "code"}),
                    "{bad json",
                ]
            ),
        }
    )
    ids = helpers.quarantined_entity_ids(table)
    assert ids == {"e1"}

    filtered = helpers.filter_table_by_metadata(
        table, [{"key": "bsg.category", "op": "eq", "value": "code"}]
    )
    assert filtered.num_rows == 1

    assert helpers.filter_table_by_metadata(table, None) is table
    assert helpers.filter_table_by_metadata(pa.table({}), [{"key": "k", "op": "exists"}]).num_rows == 0


def test_collect_relations_empty_table_returns_empty() -> None:
    reader = _FakeReader()
    rows = [{"entity_id": "e1", "file_id": 1}]
    result = helpers.collect_relations(
        reader,
        rows,
        fid=1,
        file_path="a.py",
        role_mask=None,
        confidence_threshold=None,
        relation_types=None,
        relation_direction="both",
    )
    assert result == []
    # no rows → empty as well
    assert (
        helpers.collect_relations(
            reader,
            [],
            fid=1,
            file_path="a.py",
            role_mask=None,
            confidence_threshold=None,
            relation_types=None,
            relation_direction="both",
        )
        == []
    )


def test_relation_filter_validators() -> None:
    mask, err = helpers.validate_rel_filters(None, None, "both")
    assert mask is None and err is None
    assert helpers.validate_rel_filters(None, None, "sideways")[1] is not None
    assert helpers.validate_rel_filters(["WriteAccess"], None, "both")[0] is not None
    assert helpers.validate_rel_filters(["NotARole"], None, "both")[1] is not None
    assert helpers.validate_rel_filters(None, 2.0, "both")[1] is not None

    assert helpers.validate_relation_types(None) == (None, None)
    assert helpers.validate_relation_types([]) == (None, None)
    assert helpers.validate_relation_types("CALLS")[1] is not None
    assert helpers.validate_relation_types(["calls"])[0] == ["CALLS"]
    assert helpers.validate_relation_types(["NOT_A_RELATION"], structural_only=True)[1] is not None

    expanded, err = helpers.expand_entity_categories(["code"], ["FUNCTION"])
    assert err is None and "FUNCTION" in expanded
    assert helpers.expand_entity_categories(["nope"], None)[1] is not None
