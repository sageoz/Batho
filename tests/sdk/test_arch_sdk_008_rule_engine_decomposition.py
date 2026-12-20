"""ARCH-SDK-008 regression tests: rule-engine decomposition + facade parity.

The former 5,856-line ``rule_engine.py`` god object must be split into
cohesive modules behind the existing public facade, with one shared matcher
kernel for the full-graph and per-file apply paths. The per-file path must
not reconstruct dead AST-edge adjacency indexes.
"""

from __future__ import annotations

import ast
import importlib
import inspect
from pathlib import Path

import pytest

from batho.core.schemas import Entity, EntityType
from batho.modules.graph.builder.codegraph import InMemoryGraph
from batho_plugin import rule_engine
from batho_plugin.rule_engine import (
    apply_bsg_rules_to_entities,
    apply_rule_plugins,
    load_effective_rules,
)

_PLUGIN_DIR = Path(__file__).resolve().parents[2] / "sdk" / "batho_plugin"

_COHESIVE_MODULES = (
    "rule_models",
    "rule_schema",
    "rule_discovery",
    "rule_loader",
    "rule_match",
    "rule_actions",
    "rule_apply",
    "rule_telemetry",
    "semantic_overlay",
)

_FACADE_EXPORTS = (
    "RuleDefinition",
    "RuleMatch",
    "RuleActions",
    "RuleApplicationError",
    "rule_sort_key",
    "load_effective_rules",
    "apply_rule_plugins",
    "apply_bsg_rules_to_entities",
    "apply_semantic_overlay",
    "validate_plugin_content",
    "validate_plugin_file",
    "build_rule_telemetry",
    "rule_referenced_metadata_keys",
    "effective_rules_config",
    "list_builtin_plugins",
    "_discover_packaged_plugins",
    "_sdk_core_dir",
    "_apply_rule_actions",
    "_load_plugin_document_raw",
    "_rule_from_plugin_rule",
    "_register_rule",
    "_sort_rules_canonical",
    "_detect_rule_conflicts",
    "_plugin_alias",
    "_edge_alias",
    "_effective_custom_rules_dir",
    "_agent_plugins_dir_for",
    "_plugin_file_state",
    "_resolve_custom_rules_path",
    "_matches_regex_patterns",
    "_substitute_capture_refs",
    "_CaptureReferenceError",
    "_write_cache",
    "_rules_cache_path",
    "_SCHEMA_VERSION",
    "_derive_semantic_relations",
)


def _physical_lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def test_arch_sdk_008_rule_engine_decomposition_loc_ceiling() -> None:
    """No SDK rule/semantic module exceeds the 800-line structural ceiling."""
    oversized = {
        path.relative_to(_PLUGIN_DIR).as_posix(): _physical_lines(path)
        for path in sorted(_PLUGIN_DIR.rglob("*.py"))
        if "__pycache__" not in path.parts and _physical_lines(path) > 800
    }
    assert not oversized, f"modules over 800 LOC: {oversized}"


def test_arch_sdk_008_cohesive_modules_and_facade_are_wired() -> None:
    for module_name in _COHESIVE_MODULES:
        importlib.import_module(f"batho_plugin.{module_name}")

    missing = [name for name in _FACADE_EXPORTS if not hasattr(rule_engine, name)]
    assert not missing, f"facade lost exported names: {missing}"

    for name in (
        "RuleDefinition",
        "RuleMatch",
        "RuleActions",
        "load_effective_rules",
        "apply_rule_plugins",
        "apply_bsg_rules_to_entities",
        "validate_plugin_content",
        "apply_semantic_overlay",
        "build_rule_telemetry",
    ):
        obj = getattr(rule_engine, name)
        owner = getattr(obj, "__module__", "")
        assert owner != "batho_plugin.rule_engine", (
            f"{name} is still implemented in the facade ({owner})"
        )


def test_arch_sdk_008_shared_matcher_kernel_used_by_both_paths() -> None:
    match_mod = importlib.import_module("batho_plugin.rule_match")
    apply_mod = importlib.import_module("batho_plugin.rule_apply")

    assert hasattr(match_mod, "_matches_rule")
    assert hasattr(match_mod, "MatchCapabilities")
    assert hasattr(match_mod, "FULL_GRAPH_MATCH_CAPABILITIES")
    assert hasattr(match_mod, "PER_FILE_MATCH_CAPABILITIES")

    full_src = inspect.getsource(apply_mod.apply_rule_plugins)
    per_file_src = inspect.getsource(apply_mod.apply_bsg_rules_to_entities)
    assert "_matches_rule" in full_src
    assert "_matches_rule" in per_file_src
    assert "FULL_GRAPH_MATCH_CAPABILITIES" in full_src
    assert "PER_FILE_MATCH_CAPABILITIES" in per_file_src
    # Dead AST adjacency index construction was removed from the per-file path.
    assert "outbound" not in per_file_src
    assert "inbound" not in per_file_src


def test_arch_sdk_008_facade_is_not_a_second_implementation() -> None:
    facade = _PLUGIN_DIR / "rule_engine.py"
    tree = ast.parse(facade.read_text(encoding="utf-8"))
    implementations = [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.name not in ("_facade_callable",)
    ]
    assert not implementations, (
        f"facade should re-export, not define logic: {implementations}"
    )


def test_arch_sdk_008_full_and_per_file_parity(tmp_path: Path) -> None:
    """Shared matcher kernel preserves identical per-file vs full-graph
    matching/action outcomes for non-bidirectional, non-AST-edge rules."""
    src = tmp_path / "src" / "mod.py"
    src.parent.mkdir(parents=True)
    src.write_text("def work_fn():\n    return 'token'\n", encoding="utf-8")
    entity = Entity(
        type=EntityType.FUNCTION,
        name="work_fn",
        file=str(src),
        start_line=1,
        end_line=2,
        start_byte=0,
        end_byte=20,
        signature="work_fn()",
        metadata={"kind": "route", "docstring": "abcdef"},
        id_override=f"{src}::work_fn",
    )

    plugin = tmp_path / "rich.yaml"
    plugin.write_text(
        """schema_version: bsg-plugin.v2
plugin_id: parity_probe
name: Parity Probe
version: 1.0.0
enabled: true
rules:
  - rule_id: match-rich
    name: Match Rich
    description: rich matcher parity probe
    severity: info
    priority: 10
    enabled: true
    matchers:
      entity_types: [function]
      name_patterns: ["work_*"]
      file_patterns: ["**/src/*.py"]
      content_patterns: ["return"]
      regex_patterns:
        - pattern: "work_(?P<suffix>\\\\w+)"
      metadata_conditions:
        - key: kind
          operator: eq
          value: route
    actions:
      metadata:
        bsg.match_rich: "work_{suffix}"
      add_usn_tags: [Handled]
      derive_service_tag: true
      when:
        all:
          - key: docstring
            operator: exists
  - rule_id: disabled-when
    name: Disabled When
    description: when gate probe
    severity: info
    priority: 5
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.when_skipped: true
      when:
        all:
          - key: missing
            operator: exists
""",
        encoding="utf-8",
    )
    cfg = {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": [],
        "custom_rules_path": str(plugin),
        "custom_rules_dir": "",
    }
    rules, stats = load_effective_rules(cfg, tmp_path, quiet=True)
    assert stats["errors"] == []
    assert [r.rule_id for r in rules] == ["match-rich", "disabled-when"]

    graph = InMemoryGraph(entities={entity.id: entity})
    apply_rule_plugins(graph, tmp_path, cfg)

    per_file_entity = Entity(
        type=entity.type,
        name=entity.name,
        file=entity.file,
        start_line=entity.start_line,
        end_line=entity.end_line,
        start_byte=entity.start_byte,
        end_byte=entity.end_byte,
        signature=entity.signature,
        metadata=dict(entity.metadata or {}),
        id_override=entity.id,
    )
    updated, _audit = apply_bsg_rules_to_entities(
        entities=[per_file_entity],
        relationships=[],
        rules=rules,
        root_path=str(tmp_path),
        file_path=str(src),
    )

    full_meta = graph.get_entity(entity.id).metadata or {}
    per_file_meta = updated[0].metadata or {}
    assert per_file_meta.get("bsg.match_rich") == "work_fn"
    assert full_meta.get("bsg.match_rich") == "work_fn"
    assert per_file_meta.get("bsg.rules") == ["match-rich"]
    assert full_meta.get("bsg.rules") == ["match-rich"]
    assert per_file_meta.get("bsg.usn") == full_meta.get("bsg.usn")
    assert per_file_meta.get("bsg.service_tag") == full_meta.get("bsg.service_tag")
    assert "bsg.when_skipped" not in per_file_meta
    assert "bsg.when_skipped" not in full_meta
