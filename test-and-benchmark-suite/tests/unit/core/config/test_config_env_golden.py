"""tests/core/config/test_arch_core_008_env_golden.py — ARCH-CORE-008 golden.

Pins effective config output for representative existing env combinations
through the declarative override table.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from tests.support.paths import GOLDEN_ROOT
from typing import Any

import pytest
import yaml

from batho.core.config.loader import ALL_ENV_OVERRIDES, get_config_with_root

_GOLDEN = GOLDEN_ROOT / "config" / "effective_env_config.json"

_BOOL_FALSE_ENV_NAMES = frozenset(
    {
        "BATHO_LOG_QUIET",
        "BATHO_IGNORE_DEFAULTS",
        "BATHO_GRAPH_ORPHAN_PRUNING_KEEP_EXPORTS",
        "BATHO_RULES_ENABLED",
        "BATHO_ARTIFACT_BLOBS_SECURITY_AUDIT",
        "BATHO_MCP_SESSIONS_AUTO_RESUME",
        "BATHO_BSG_PARSING_ERROR_RECOVERY",
        "BATHO_BSG_BIDIRECTIONAL_INCLUDE_GAPS",
    }
)

_SPECIAL_ENV_VALUES: dict[str, str] = {
    "BATHO_LOG_LEVEL": "debug",
    "BATHO_LOG_FILE": "golden/batho.log",
    "BATHO_ARTIFACT_DIR": ".golden/artifact",
    "BATHO_DEFAULT_PATTERNS_FILE": "golden/default_ignore",
    "BATHO_IGNORE_PATTERNS": "node_modules, dist",
    "BATHO_IGNORE_FILES": "alpha.lock, beta.lock",
    "BATHO_PACKAGE_ROOTS": "packages/*, apps/*",
    "BATHO_WATCH_MODE": "fs",
    "BATHO_GRAPH_BACKEND": "arrow",
    "BATHO_GRAPH_ARROW_STAGING_DIR": ".golden/staging",
    "BATHO_GRAPH_ARROW_FLUSH_ROWS": "120",
    "BATHO_GRAPH_ARROW_RECOMPACT_DELTA_RATIO": "0.25",
    "BATHO_RULES_BUILTIN_PLUGINS": "graph_foundation, classification",
    "BATHO_RULES_DISABLED_RULES": "rule_alpha, rule_beta",
    "BATHO_RULES_CUSTOM_RULES_PATH": "golden/rules.yaml",
    "BATHO_RULES_CUSTOM_RULES_DIR": "golden/plugins",
    "BATHO_COMMUNITY_MAX_CARD_TOKENS": "321",
    "BATHO_MCP_TOOLS_DISABLED": "batho_build, batho_gc",
    "BATHO_MCP_TOOLS_ENABLED": "batho_query",
    "BATHO_MCP_SESSIONS_STORE": "golden/sessions.db",
    "BATHO_REFINEMENT_MODE": "apply",
}


def _value_for_env(env_name: str, kind: str) -> str:
    if env_name in _SPECIAL_ENV_VALUES:
        return _SPECIAL_ENV_VALUES[env_name]
    if kind == "bool":
        return "false" if env_name in _BOOL_FALSE_ENV_NAMES else "true"
    if kind == "int":
        return "17"
    if kind == "float":
        return "1.0"
    if kind == "csv":
        return "alpha, beta"
    if kind in {"str_clearable", "str_allow_empty", "str"}:
        return "golden/value"
    if kind == "choice":
        return "shadow"
    raise AssertionError(f"unhandled env kind {kind}")


def _all_env_values() -> dict[str, str]:
    return {
        override.env_name: _value_for_env(override.env_name, override.kind)
        for override in ALL_ENV_OVERRIDES
    }


def _normalize(value: Any, root: Path) -> Any:
    if isinstance(value, dict):
        return {k: _normalize(v, root) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize(v, root) for v in value]
    if isinstance(value, str):
        prefix = str(root)
        if value == prefix:
            return "<ROOT>"
        if value.startswith(prefix + os.sep):
            rel = Path(value).relative_to(root).as_posix()
            return f"<ROOT>/{rel}"
    return value


def effective_dump(
    root: Path, env: dict[str, str], repo_doc: dict[str, Any] | None = None
) -> dict[str, Any]:
    root.mkdir(parents=True, exist_ok=True)
    if repo_doc is not None:
        (root / "batho.yaml").write_text(
            yaml.safe_dump(repo_doc, sort_keys=True), encoding="utf-8"
        )
    keys = [override.env_name for override in ALL_ENV_OVERRIDES] + ["BATHO_CONFIG"]
    saved = {key: os.environ.get(key) for key in keys}
    try:
        for key in keys:
            os.environ.pop(key, None)
        os.environ["BATHO_CONFIG"] = str(root.parent / "global" / "batho.yaml")
        for key, value in env.items():
            os.environ[key] = value
        cfg = get_config_with_root(root)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return _normalize(cfg, root.resolve())


def build_combos(tmp_path: Path) -> dict[str, dict[str, Any]]:
    return {
        "defaults": effective_dump(tmp_path / "defaults", {}),
        "repo_overrides": effective_dump(
            tmp_path / "repo_overrides",
            {},
            {
                "logging": {"level": "debug"},
                "indexer": {"max_file_size_kb": 750, "ignore_files": ["x.lock"]},
                "rules": {"disabled_rules": ["rule_one"]},
                "refinement_loop": {
                    "mode": "apply",
                    "unattended_enabled": True,
                },
            },
        ),
        "all_env": effective_dump(tmp_path / "all_env", _all_env_values()),
        "empty_semantics": effective_dump(
            tmp_path / "empty_semantics",
            {
                "BATHO_LOG_FILE": "",
                "BATHO_MCP_SESSIONS_STORE": "",
                "BATHO_RULES_CUSTOM_RULES_DIR": "",
                "BATHO_IGNORE_FILES": "",
            },
            {
                "logging": {"file": "golden/yaml.log"},
                "mcp": {"sessions": {"store_path": "golden/sessions.db"}},
                "rules": {"custom_rules_dir": "golden/plugins"},
                "indexer": {"ignore_files": [".git"]},
            },
        ),
    }


def test_effective_env_config_matches_golden(tmp_path: Path) -> None:
    expected = json.loads(_GOLDEN.read_text(encoding="utf-8"))
    assert build_combos(tmp_path) == expected


if __name__ == "__main__":
    import sys

    out = Path(sys.argv[1])
    combo_root = Path(sys.argv[2])
    out.write_text(
        json.dumps(build_combos(combo_root), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
