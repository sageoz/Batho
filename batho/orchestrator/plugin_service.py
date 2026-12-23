"""Plugin discovery and state helpers shared by CLI and MCP adapters."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="orchestrator.plugin_service")


def agent_plugins_dir_for(root: Path) -> Path:
    from batho_plugin.rule_engine import _agent_plugins_dir_for

    return _agent_plugins_dir_for(root)


def effective_custom_rules_dir(value: str, root: Path) -> Path:
    from batho_plugin.rule_engine import _effective_custom_rules_dir

    return _effective_custom_rules_dir(value, root, logger=LOGGER)


def default_plugins_dir(root: Path) -> Path:
    """Configured plugins dir (rules.custom_rules_dir) with fallback chain."""
    from batho.core.config.loader import get_config_for_root

    cfg = get_config_for_root(root)
    dir_value = (cfg.get("rules", {}) or {}).get("custom_rules_dir")
    if dir_value is None:
        try:
            return effective_custom_rules_dir(str(agent_plugins_dir_for(root)), root)
        except Exception as exc:
            LOGGER.warning(
                "invalid_rules_custom_rules_dir",
                value="null (agent-layer default)",
                error=str(exc),
            )
            return agent_plugins_dir_for(root)
    if str(dir_value).strip():
        try:
            return effective_custom_rules_dir(str(dir_value), root)
        except Exception as exc:
            LOGGER.warning(
                "invalid_rules_custom_rules_dir",
                value=str(dir_value),
                error=str(exc),
            )
            return agent_plugins_dir_for(root)
    return root / ".batho" / "plugins-disabled"


def plugin_files_in_dir(directory: Path) -> list[Path]:
    return sorted(
        p
        for p in list(directory.glob("*.yaml")) + list(directory.glob("*.yml"))
        if p.is_file()
    )


def plugin_file_state(path: Path) -> str:
    from batho_plugin.rule_engine import _plugin_file_state

    return _plugin_file_state(path)


def discover_packaged_plugins(external_cfg: Any) -> dict[str, Path]:
    from batho_plugin.rule_engine import _discover_packaged_plugins

    return _discover_packaged_plugins(external_cfg)


def plugin_alias(name: str) -> str:
    from batho_plugin.rule_engine import _plugin_alias

    return _plugin_alias(name)


def resolve_custom_rules_path(value: str, root: Path) -> Path:
    from batho_plugin.rule_engine import _resolve_custom_rules_path

    return _resolve_custom_rules_path(value, root)
