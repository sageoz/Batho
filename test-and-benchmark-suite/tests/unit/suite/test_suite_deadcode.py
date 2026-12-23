"""tests/unit/suite/test_suite_deadcode.py.

Graph-based dead-code classification: tiering by usage-edge provenance and
visibility, textual/decorator/entry-point suppression, ghost-entity exclusion
for stale artifacts, deprecation and test-pin scanning.
"""

from __future__ import annotations

from tools.suite.deadcode import (
    analyze_deadcode,
    build_graph_findings,
    build_textual_usage,
    collect_decorated_symbols,
    parse_console_script_roots,
    scan_test_pins,
)


def _entity(entity_id, name, entity_type="FUNCTION", file_id=1, line=10):
    return {
        "entity_id": entity_id,
        "name": name,
        "entity_type": entity_type,
        "file_id": file_id,
        "start_line": line,
        "fqn": name,
    }


def _edge(source_file_id, target_id, relation="CALLS"):
    return {
        "file_id": source_file_id,
        "source_id": "src",
        "target_id": target_id,
        "relation_type": relation,
    }


FILES = {1: "batho/mod.py", 2: "test-and-benchmark-suite/tests/unit/x/test_x.py", 3: "batho/other.py"}


def test_production_used_symbol_is_not_reported(tmp_path):
    (tmp_path / "batho").mkdir()
    (tmp_path / "batho/mod.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    entities = [_entity("e1", "helper")]
    edges = [_edge(3, "e1")]
    findings = build_graph_findings(entities, edges, FILES, repo_root=tmp_path)
    assert findings == []


def test_zero_caller_private_is_high_confidence(tmp_path):
    (tmp_path / "batho").mkdir()
    (tmp_path / "batho/mod.py").write_text("def _helper():\n    return 1\n", encoding="utf-8")
    findings = build_graph_findings([_entity("e1", "_helper")], [], FILES, repo_root=tmp_path)
    assert len(findings) == 1
    assert findings[0]["kind"] == "zero_caller_nonpublic"
    assert findings[0]["confidence"] == "high"


def test_zero_caller_public_is_low_confidence(tmp_path):
    (tmp_path / "batho").mkdir()
    (tmp_path / "batho/mod.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    findings = build_graph_findings([_entity("e1", "helper")], [], FILES, repo_root=tmp_path)
    assert findings[0]["kind"] == "zero_caller_public"
    assert findings[0]["confidence"] == "low"


def test_test_only_symbol_classification(tmp_path):
    (tmp_path / "batho").mkdir()
    (tmp_path / "batho/mod.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    edges = [_edge(2, "e1")]  # only a test file uses it
    findings = build_graph_findings([_entity("e1", "helper")], edges, FILES, repo_root=tmp_path)
    assert findings[0]["kind"] == "test_only_symbol"


def test_dunder_never_reported(tmp_path):
    (tmp_path / "batho").mkdir()
    (tmp_path / "batho/mod.py").write_text("x = 1\n", encoding="utf-8")
    findings = build_graph_findings([_entity("e1", "__init__")], [], FILES, repo_root=tmp_path)
    assert findings == []


def test_textual_reference_in_other_file_suppresses(tmp_path):
    (tmp_path / "batho").mkdir()
    (tmp_path / "batho/mod.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    usage = {"helper": {"batho/other.py": 1}}
    findings = build_graph_findings(
        [_entity("e1", "helper")], [], FILES, repo_root=tmp_path, textual_usage=usage
    )
    assert findings == []


def test_textual_reference_same_file_needs_two_mentions(tmp_path):
    (tmp_path / "batho").mkdir()
    (tmp_path / "batho/mod.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    single = {"helper": {"batho/mod.py": 1}}
    double = {"helper": {"batho/mod.py": 2}}
    assert build_graph_findings(
        [_entity("e1", "helper")], [], FILES, repo_root=tmp_path, textual_usage=single
    )
    assert not build_graph_findings(
        [_entity("e1", "helper")], [], FILES, repo_root=tmp_path, textual_usage=double
    )


def test_entry_roots_suppressed(tmp_path):
    (tmp_path / "batho").mkdir()
    (tmp_path / "batho/mod.py").write_text("def main():\n    pass\n", encoding="utf-8")
    findings = build_graph_findings(
        [_entity("e1", "main")], [], FILES, repo_root=tmp_path, entry_roots=frozenset({"main"})
    )
    assert findings == []


def test_decorated_nonpublic_downgraded_to_low(tmp_path):
    (tmp_path / "batho").mkdir()
    (tmp_path / "batho/mod.py").write_text("def _validator():\n    pass\n", encoding="utf-8")
    findings = build_graph_findings(
        [_entity("e1", "_validator")],
        [],
        FILES,
        repo_root=tmp_path,
        decorated=frozenset({("batho/mod.py", "_validator")}),
    )
    assert findings[0]["confidence"] == "low"
    assert "framework" in findings[0]["detail"]


def test_ghost_entity_excluded_when_file_missing(tmp_path):
    findings = build_graph_findings([_entity("e1", "_helper")], [], FILES, repo_root=tmp_path)
    assert findings == []  # batho/mod.py does not exist in tmp_path


def test_ghost_entity_included_when_file_exists(tmp_path):
    (tmp_path / "batho").mkdir()
    (tmp_path / "batho/mod.py").write_text("def _helper():\n    return 1\n", encoding="utf-8")
    findings = build_graph_findings([_entity("e1", "_helper")], [], FILES, repo_root=tmp_path)
    assert len(findings) == 1


def test_collect_decorated_symbols(tmp_path):
    (tmp_path / "batho").mkdir()
    (tmp_path / "batho/mod.py").write_text(
        "import functools\n\n@functools.cache\ndef cached():\n    pass\n\ndef plain():\n    pass\n",
        encoding="utf-8",
    )
    decorated = collect_decorated_symbols(tmp_path, {"batho/mod.py"})
    assert ("batho/mod.py", "cached") in decorated
    assert ("batho/mod.py", "plain") not in decorated


def test_parse_console_script_roots(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project.scripts]\nbatho = "batho.cli.main:main"\n', encoding="utf-8"
    )
    assert parse_console_script_roots(tmp_path) == {"main"}


def test_scan_test_pins_distinguishes_conditional(tmp_path):
    tests = tmp_path / "test-and-benchmark-suite/tests/unit/x"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.xfail(reason='permanent')\n"
        "def test_pinned():\n    pass\n\n"
        "@pytest.mark.skipif(True, reason='conditional')\n"
        "def test_cond():\n    pass\n",
        encoding="utf-8",
    )
    pins = scan_test_pins(tmp_path)
    kinds = {(pin["kind"]) for pin in pins}
    assert "xfail" in kinds
    assert any(pin["reason"] == "permanent" for pin in pins)


def test_analyze_deadcode_degrades_without_artifact(tmp_path):
    (tmp_path / "batho").mkdir()
    payload = analyze_deadcode(tmp_path, artifact_dir=tmp_path / "absent")
    assert payload["artifact"]["available"] is False
    assert "error" in payload["artifact"]
    assert payload["findings"] == []
    assert payload["schema"] == "batho.suite.deadcode.v1"


def test_build_textual_usage_counts(tmp_path):
    (tmp_path / "batho").mkdir()
    (tmp_path / "batho/mod.py").write_text(
        "def helper():\n    return helper\n", encoding="utf-8"
    )
    usage = build_textual_usage(tmp_path, {"batho/mod.py"})
    assert usage["helper"]["batho/mod.py"] == 2
