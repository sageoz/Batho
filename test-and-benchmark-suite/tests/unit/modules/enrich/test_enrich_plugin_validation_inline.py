"""tests/plugins/test_validate_inline.py — inline plugin validation parity and zero-write guards."""

from __future__ import annotations

import copy
import os
from pathlib import Path

from tests.support.paths import REPO_ROOT

import pytest
import yaml
from batho_plugin.rule_engine import validate_plugin_content, validate_plugin_file

ROOT = REPO_ROOT
FIXTURE_PLUGINS = ROOT / "test-and-benchmark-suite" / "tests" / "fixtures" / "plugins"

_VALID = """\
schema_version: bsg-plugin.v2
plugin_id: inline_valid
name: Inline Valid Plugin
version: 1.0.0
enabled: true
depends_on:
  - bsg_graph_foundation
rules:
  - rule_id: mark-src
    name: mark-src
    description: Mark source files
    severity: warning
    priority: 10
    enabled: true
    matchers:
      file_patterns: ["src/**"]
    actions:
      metadata:
        bsg.category: source
"""

_INVALID_SCHEMA_TYPE = """\
schema_version: bsg-plugin.v2
plugin_id: invalid_rule_schema
name: Invalid Rule Schema
version: 1.0.0
enabled: true
rules:
  - rule_id: bad-priority
    name: bad-priority
    description: Priority has the wrong type
    severity: warning
    priority: not-an-integer
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.category: source
"""

_INVALID_YAML = "schema_version: bsg-plugin.v2\nrules: [\n"

_WARNING_ONLY = """\
schema_version: bsg-plugin.v2
plugin_id: warning_only
name: Warning Only Plugin
version: 1.0.0
enabled: false
rules:
  - rule_id: catch-all
    name: catch-all
    description: Has no matchers and no derive actions
    severity: warning
    priority: 0
    enabled: true
    matchers: {}
    actions:
      metadata:
        bsg.note: catch-all
"""

_DUPLICATE_RULE = """\
schema_version: bsg-plugin.v2
plugin_id: duplicate_rule
name: Duplicate Rule Plugin
version: 1.0.0
enabled: true
rules:
  - rule_id: duplicate-id
    name: duplicate-one
    description: First rule
    severity: warning
    priority: 1
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.domain: first
  - rule_id: duplicate-id
    name: duplicate-two
    description: Second rule
    severity: warning
    priority: 2
    enabled: true
    matchers:
      entity_types: [function]
    actions:
      metadata:
        bsg.domain: second
"""

_REGEX_ERROR = """\
schema_version: bsg-plugin.v2
plugin_id: regex_error
name: Regex Error Plugin
version: 1.0.0
enabled: true
rules:
  - rule_id: bad-regex
    name: bad-regex
    description: Invalid regex pattern
    severity: warning
    priority: 1
    enabled: true
    matchers:
      entity_types: [function]
      regex_patterns:
        - pattern: "[unclosed("
          target: name
    actions:
      metadata:
        bsg.note: regex
"""

_CAPTURE_ERROR = """\
schema_version: bsg-plugin.v2
plugin_id: capture_error
name: Capture Error Plugin
version: 1.0.0
enabled: true
rules:
  - rule_id: bad-capture
    name: bad-capture
    description: References a capture group that does not exist
    severity: warning
    priority: 1
    enabled: true
    matchers:
      entity_types: [function]
      regex_patterns:
        - pattern: "^plain$"
          target: name
    actions:
      metadata:
        bsg.domain: "ext_{1}"
"""

_CAPTURE_VALID = """\
schema_version: bsg-plugin.v2
plugin_id: capture_valid
name: Capture Valid Plugin
version: 1.0.0
enabled: true
rules:
  - rule_id: good-capture
    name: good-capture
    description: References an existing capture group
    severity: warning
    priority: 1
    enabled: true
    matchers:
      entity_types: [function]
      regex_patterns:
        - pattern: "^([A-Za-z_][A-Za-z0-9_]*)$"
          target: name
    actions:
      metadata:
        bsg.domain: "ext_{1}"
"""

_CORPUS_TEXTS = {
    "valid": _VALID,
    "invalid_schema_type": _INVALID_SCHEMA_TYPE,
    "invalid_yaml": _INVALID_YAML,
    "warning_only": _WARNING_ONLY,
    "duplicate_rule": _DUPLICATE_RULE,
    "regex_error": _REGEX_ERROR,
    "capture_error": _CAPTURE_ERROR,
    "capture_valid": _CAPTURE_VALID,
}


@pytest.fixture
def plugin_corpus(tmp_path: Path) -> list[tuple[str, Path]]:
    corpus: list[tuple[str, Path]] = []
    for name, text in _CORPUS_TEXTS.items():
        path = tmp_path / f"{name}.yaml"
        path.write_text(text, encoding="utf-8")
        corpus.append((name, path))
    corpus.append(("fixture_golden", FIXTURE_PLUGINS / "golden_plugin.yaml"))
    corpus.append(("fixture_bad", FIXTURE_PLUGINS / "bad_plugin.yaml"))
    return corpus


def _normalize_plugin_file(result: dict) -> dict:
    normalized = copy.deepcopy(result)
    normalized["plugin_file"] = "<normalized>"
    return normalized


class TestParity:
    @pytest.mark.parametrize("strict", [False, True], ids=["lenient", "strict"])
    def test_file_and_content_results_match(
        self, plugin_corpus: list[tuple[str, Path]], strict: bool
    ):
        for name, path in plugin_corpus:
            file_result = validate_plugin_file(path, strict=strict)
            content_result = validate_plugin_content(
                path.read_text(encoding="utf-8"),
                source_name=path.as_posix(),
                strict=strict,
            )
            assert _normalize_plugin_file(content_result) == _normalize_plugin_file(
                file_result
            ), name

    def test_corpus_exercises_expected_outcomes(
        self, plugin_corpus: list[tuple[str, Path]]
    ):
        results = {
            name: validate_plugin_content(
                path.read_text(encoding="utf-8"), source_name=path.as_posix()
            )
            for name, path in plugin_corpus
        }

        assert results["valid"]["valid"] is True
        assert results["valid"]["errors"] == []
        assert results["valid"]["depends_on"] == ["bsg_graph_foundation"]
        assert results["fixture_golden"]["valid"] is True

        assert results["invalid_schema_type"]["valid"] is False
        assert results["invalid_schema_type"]["errors"]
        assert results["fixture_bad"]["valid"] is False
        assert results["invalid_yaml"]["valid"] is False
        assert any(
            "YAML parse error" in error for error in results["invalid_yaml"]["errors"]
        )

        assert results["warning_only"]["valid"] is True
        assert results["warning_only"]["warnings"]
        assert results["duplicate_rule"]["valid"] is True
        assert any(
            "duplicate rule_id" in warning
            for warning in results["duplicate_rule"]["warnings"]
        )
        assert results["regex_error"]["valid"] is True
        assert any(
            "invalid regex" in warning for warning in results["regex_error"]["warnings"]
        )
        assert results["capture_valid"]["valid"] is True
        assert results["capture_error"]["valid"] is False
        assert any(
            "capture" in error.lower() for error in results["capture_error"]["errors"]
        )

    def test_strict_promotes_warnings_to_errors(self):
        for name in ("warning_only", "duplicate_rule", "regex_error"):
            content = _CORPUS_TEXTS[name]
            lenient = validate_plugin_content(content, source_name=f"{name}.yaml")
            strict = validate_plugin_content(
                content, source_name=f"{name}.yaml", strict=True
            )
            assert lenient["valid"] is True, name
            assert lenient["warnings"], name
            assert strict["valid"] is False, name
            assert strict["errors"] == lenient["warnings"], name

        capture = validate_plugin_content(_CAPTURE_ERROR, strict=True)
        assert capture["valid"] is False
        assert capture["errors"]


class TestDictAndSourceName:
    def test_dict_input_matches_text_input(self, tmp_path: Path):
        path = tmp_path / "dict_plugin.yaml"
        path.write_text(_VALID, encoding="utf-8")
        parsed = yaml.safe_load(_VALID)

        from_text = validate_plugin_content(_VALID, source_name=path.as_posix())
        from_dict = validate_plugin_content(parsed, source_name=path.as_posix())
        assert from_dict == from_text
        assert from_dict["valid"] is True

    def test_source_name_propagates_to_plugin_file_and_errors(self):
        result = validate_plugin_content(
            _INVALID_SCHEMA_TYPE, source_name="inline/bad.yaml"
        )
        assert result["plugin_file"] == "inline/bad.yaml"
        assert result["valid"] is False
        assert any("inline/bad.yaml" in error for error in result["errors"])

        default_result = validate_plugin_content(_INVALID_SCHEMA_TYPE)
        assert default_result["plugin_file"] == "<inline>"
        assert any("<inline>" in error for error in default_result["errors"])

    def test_source_name_stem_used_as_plugin_identity(self):
        plugin = {
            "schema_version": "bsg-plugin.v2",
            "plugin_id": "proposal_plugin",
            "name": "Proposal Plugin",
            "version": "1.0.0",
            "enabled": True,
            "rules": [
                {
                    "rule_id": "rule-a",
                    "name": "rule-a",
                    "description": "First overlapping rule",
                    "severity": "warning",
                    "priority": 1,
                    "enabled": True,
                    "matchers": {
                        "entity_types": ["function"],
                        "name_patterns": ["^shared$"],
                    },
                    "actions": {"metadata": {"bsg.shared": "a"}},
                },
                {
                    "rule_id": "rule-b",
                    "name": "rule-b",
                    "description": "Second overlapping rule",
                    "severity": "warning",
                    "priority": 2,
                    "enabled": True,
                    "matchers": {
                        "entity_types": ["function"],
                        "name_patterns": ["^shared$"],
                    },
                    "actions": {"metadata": {"bsg.shared": "b"}},
                },
            ],
        }
        result = validate_plugin_content(
            plugin, source_name="harness/proposal_plugin.yaml"
        )
        assert result["valid"] is True
        assert result["conflict_warnings"]
        assert result["conflict_warnings"][0]["plugin_a"] == "proposal_plugin"

    def test_dict_input_is_not_mutated(self):
        plugin = {
            "schema_version": "bsg-plugin.v2",
            "plugin_id": "mutation_check",
            "name": "Mutation Check",
            "version": "1.0.0",
            "enabled": True,
            "rules": [
                {
                    "rule_id": "rule-a",
                    "name": "rule-a",
                    "description": "Rule with nested matchers",
                    "severity": "warning",
                    "priority": 1,
                    "enabled": True,
                    "matchers": {"file_patterns": ["src/**"]},
                    "actions": {"metadata": {"bsg.category": "source"}},
                }
            ],
        }
        before = copy.deepcopy(plugin)
        result = validate_plugin_content(plugin)
        assert result["valid"] is True
        assert plugin == before

    def test_invalid_content_type_is_reported_as_error(self):
        result = validate_plugin_content(123)  # type: ignore[arg-type]
        assert result["valid"] is False
        assert result["errors"] == ["Plugin content must be YAML text or a mapping"]


_SKIP_SNAPSHOT_DIRS = frozenset(
    {
        ".git",
        ".venv",
        ".batho",
        "__pycache__",
        ".pytest_cache",
        "reports",
        ".mypy_cache",
        ".ruff_cache",
        "test-repos",
        "docs-site",
        "node_modules",
    }
)


def _snapshot_tree(
    root: Path, skip_dirs: frozenset[str]
) -> dict[str, tuple[str, int, int]]:
    snapshot: dict[str, tuple[str, int, int]] = {}
    if not root.exists():
        return snapshot
    for current_root, dirnames, filenames in os.walk(root, topdown=True):
        dirnames[:] = sorted(name for name in dirnames if name not in skip_dirs)
        current = Path(current_root)
        for dirname in dirnames:
            path = current / dirname
            stat = path.lstat()
            snapshot[path.relative_to(root).as_posix()] = ("dir", 0, 0)
        for filename in sorted(filenames):
            path = current / filename
            try:
                stat = path.lstat()
            except OSError:
                continue
            snapshot[path.relative_to(root).as_posix()] = (
                "file",
                stat.st_size,
                stat.st_mtime_ns,
            )
    return snapshot


class TestZeroWrites:
    def test_inline_validation_writes_nothing(self, tmp_path: Path):
        validate_plugin_content(_VALID, source_name="warmup.yaml")

        cache_root = ROOT / ".batho" / "cache"
        before_tree = _snapshot_tree(ROOT, _SKIP_SNAPSHOT_DIRS)
        before_cache = _snapshot_tree(cache_root, frozenset({"__pycache__"}))
        cache_existed = cache_root.exists()

        samples = [
            _VALID,
            _INVALID_SCHEMA_TYPE,
            _WARNING_ONLY,
            _DUPLICATE_RULE,
            _REGEX_ERROR,
            _CAPTURE_ERROR,
            _INVALID_YAML,
        ]
        for index, content in enumerate(samples):
            for strict in (False, True):
                validate_plugin_content(
                    content, source_name=f"inline_{index}.yaml", strict=strict
                )
        validate_plugin_content(yaml.safe_load(_VALID), source_name="inline_dict.yaml")

        after_tree = _snapshot_tree(ROOT, _SKIP_SNAPSHOT_DIRS)
        after_cache = _snapshot_tree(cache_root, frozenset({"__pycache__"}))

        assert after_tree == before_tree
        assert after_cache == before_cache
        assert cache_root.exists() is cache_existed
