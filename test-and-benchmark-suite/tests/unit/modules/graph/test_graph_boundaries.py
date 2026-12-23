"""ARCH-GRAPH-028 regression tests: graph/storage boundary contracts."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.support.paths import REPO_ROOT

from batho.modules.graph.diff_engine.node_diff import NodeDiff


def _graph_module(name: str) -> Path:
    return REPO_ROOT / "batho" / "modules" / "graph" / name


def test_community_replay_has_no_unused_digest_import() -> None:
    source = _graph_module("community_replay.py").read_text(encoding="utf-8")
    assert "compute_member_digest" not in source


def test_node_diff_to_dict_includes_file_path() -> None:
    diff = NodeDiff(
        entity_id="e1",
        entity_name="foo",
        entity_type="FUNCTION",
        file_path="pkg/mod.py",
        change_kind="modified",
        changed_fields={"signature": ["a", "b"]},
        old_hash="old",
        new_hash="new",
    )
    payload = diff.to_dict()
    assert payload["file_path"] == "pkg/mod.py"
    assert payload["entity_id"] == "e1"


def test_public_candidate_discovery_api(tmp_path: Path) -> None:
    from batho.modules.graph.incremental import collect_candidate_files

    (tmp_path / "keep.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "skip.log").write_text("ignored\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("skip.log\n", encoding="utf-8")
    spec = __import__(
        "batho.utils.ignore", fromlist=["load_ignore_spec"]
    ).load_ignore_spec(tmp_path)
    names = {p.name for p in collect_candidate_files(tmp_path, ignore_spec=spec)}
    assert "keep.py" in names
    assert "skip.log" not in names


def test_rule_completion_imports_public_contract() -> None:
    tree = ast.parse(_graph_module("rule_completion.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.endswith("writer")
        ):
            for alias in node.names:
                assert not alias.name.startswith("_"), alias.name
