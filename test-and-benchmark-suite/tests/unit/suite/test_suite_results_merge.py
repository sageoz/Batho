"""tests/unit/suite/test_suite_results_merge.py — sharded pytest result merging."""

from __future__ import annotations

from pathlib import Path

import pytest
from tools.suite.results_merge import (
    PYTEST_RESULTS_SCHEMA,
    ResultsMergeError,
    merge_result_files,
    merge_result_payloads,
)


def _record(nodeid: str, outcome: str = "passed", duration_ms: float = 1.0) -> dict:
    return {
        "nodeid": nodeid,
        "file": nodeid.split("::")[0],
        "outcome": outcome,
        "duration_ms": duration_ms,
        "markers": ["unit"],
        "error": "",
    }


def _payload(*records: dict) -> dict:
    return {"schema": PYTEST_RESULTS_SCHEMA, "tests": list(records)}


def test_merge_result_payloads_combines_sorted_records_and_recomputes_summary():
    merged = merge_result_payloads(
        [
            (
                "shard-b",
                _payload(
                    _record("test_b.py::test_z", "skipped", 2.25),
                    _record("test_b.py::test_a", "failed", 3.0),
                ),
            ),
            ("shard-a", _payload(_record("test_a.py::test_one", "passed", 4.0))),
        ]
    )

    assert [record["nodeid"] for record in merged["tests"]] == [
        "test_a.py::test_one",
        "test_b.py::test_a",
        "test_b.py::test_z",
    ]
    assert merged["summary"] == {
        "total": 3,
        "passed": 1,
        "failed": 1,
        "skipped": 1,
        "duration_ms": 9.2,
    }


def test_merge_result_payloads_rejects_duplicate_nodeids():
    with pytest.raises(ResultsMergeError, match="duplicate nodeid"):
        merge_result_payloads(
            [
                ("shard-a", _payload(_record("test_a.py::test_one"))),
                ("shard-b", _payload(_record("test_a.py::test_one"))),
            ]
        )


def test_merge_result_payloads_rejects_schema_mismatch():
    with pytest.raises(ResultsMergeError, match="schema mismatch"):
        merge_result_payloads([("shard-a", {"schema": "other", "tests": []})])


def test_merge_result_payloads_rejects_incomplete_records():
    incomplete = _record("test_a.py::test_one")
    del incomplete["duration_ms"]

    with pytest.raises(ResultsMergeError, match="missing keys"):
        merge_result_payloads([("shard-a", _payload(incomplete))])


def test_merge_result_files_rejects_missing_shards_before_reading():
    with pytest.raises(ResultsMergeError, match="expected 5 shard result files, got 1"):
        merge_result_files(
            [Path("missing/pytest-results.json")],
            Path("unused.json"),
            expected_shards=5,
        )
