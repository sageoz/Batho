"""tests/core/config/test_arch_core_008_env_table.py — ARCH-CORE-008.

Declarative env override table, unified truthy parsing, and explicit
empty-string semantics for clearable/disable-able keys.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.core.config.loader import get_config_with_root


def test_arch_core_008_truthy_parsing_unified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BATHO_LOG_JSON", "on")
    monkeypatch.setenv("BATHO_FAIL_ON_WARNING", "on")
    monkeypatch.setenv("BATHO_STRICT", "on")
    monkeypatch.setenv("BATHO_IGNORE_DEFAULTS", " On ")
    cfg = get_config_with_root(tmp_path)
    assert cfg["logging"]["json_format"] is True
    assert cfg["flags"]["fail_on_warning"] is True
    assert cfg["indexer"]["fail_on_warning"] is True
    assert cfg["flags"]["strict"] is True
    assert cfg["indexer"]["strict"] is True
    assert cfg["indexer"]["ignore_defaults"] is True


def test_arch_core_008_truthy_false_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BATHO_LOG_JSON", "off")
    monkeypatch.setenv("BATHO_FAIL_ON_WARNING", "0")
    monkeypatch.setenv("BATHO_STRICT", "false")
    cfg = get_config_with_root(tmp_path)
    assert cfg["logging"]["json_format"] is False
    assert cfg["flags"]["fail_on_warning"] is False
    assert cfg["flags"]["strict"] is False


def test_arch_core_008_empty_custom_rules_dir_disables_scanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BATHO_RULES_CUSTOM_RULES_DIR", "")
    cfg = get_config_with_root(tmp_path)
    assert cfg["rules"]["custom_rules_dir"] == ""


def test_arch_core_008_empty_log_file_clears_yaml_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "batho.yaml").write_text(
        "logging:\n  file: /tmp/batho.log\n", encoding="utf-8"
    )
    assert get_config_with_root(tmp_path)["logging"]["file"] == "/tmp/batho.log"
    monkeypatch.setenv("BATHO_LOG_FILE", "")
    assert get_config_with_root(tmp_path)["logging"]["file"] is None


def test_arch_core_008_empty_session_store_path_clears_yaml_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "batho.yaml").write_text(
        "mcp:\n  sessions:\n    store_path: /tmp/sessions.db\n", encoding="utf-8"
    )
    assert (
        get_config_with_root(tmp_path)["mcp"]["sessions"]["store_path"]
        == "/tmp/sessions.db"
    )
    monkeypatch.setenv("BATHO_MCP_SESSIONS_STORE", "")
    assert get_config_with_root(tmp_path)["mcp"]["sessions"]["store_path"] is None


def test_arch_core_008_declarative_env_table_structure() -> None:
    from batho.core.config.loader import ALL_ENV_OVERRIDES

    assert len(ALL_ENV_OVERRIDES) >= 50
    seen: set[str] = set()
    allowed_kinds = {
        "bool",
        "choice",
        "csv",
        "float",
        "int",
        "str",
        "str_allow_empty",
        "str_clearable",
    }
    for override in ALL_ENV_OVERRIDES:
        assert override.env_name.startswith("BATHO_")
        assert override.env_name not in seen
        seen.add(override.env_name)
        assert override.kind in allowed_kinds
        assert override.paths
        assert all(isinstance(path, tuple) and path for path in override.paths)
        if override.kind == "choice":
            assert override.choices


def test_arch_core_008_env_csv_empty_yields_empty_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BATHO_IGNORE_PATTERNS", "")
    cfg = get_config_with_root(tmp_path)
    assert cfg["indexer"]["ignore_patterns"] == []
