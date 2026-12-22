"""tests/unit/suite/test_suite_coverage_map.py — coverage aggregation."""

from __future__ import annotations

from tools.suite.coverage_map import _matches_any, module_coverage


def test_glob_matching():
    assert _matches_any("batho/core/config/loader.py", ["batho/core/**"])
    assert not _matches_any("batho/mcp/server.py", ["batho/core/**"])
    assert _matches_any("batho_cli.py", ["batho_cli.py"])
    assert not _matches_any("batho/cli/x.py", ["batho_cli.py"])


def test_module_coverage_aggregates_only_matching_files():
    coverage = {
        "files": {
            "batho/core/a.py": {"summary": {"num_statements": 100, "covered_lines": 80, "missing_lines": 20, "percent_covered": 80.0}},
            "batho/core/sub/b.py": {"summary": {"num_statements": 100, "covered_lines": 40, "missing_lines": 60, "percent_covered": 40.0}},
            "batho/other/c.py": {"summary": {"num_statements": 50, "covered_lines": 50, "missing_lines": 0, "percent_covered": 100.0}},
        }
    }
    result = module_coverage(coverage, ["batho/core/**"])
    assert result["statements"] == 200
    assert result["covered"] == 120
    assert result["line_pct"] == 60.0
    assert len(result["files"]) == 2


def test_module_coverage_empty_when_no_match():
    result = module_coverage({"files": {}}, ["batho/core/**"])
    assert result["statements"] == 0
    assert result["line_pct"] == 0.0
