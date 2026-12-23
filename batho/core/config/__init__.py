"""batho/core/config/__init__.py — lazy configuration package exports."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "ConfigProvider": (".loader", "ConfigProvider"),
    "ConfigRootNotSetError": (".loader", "ConfigRootNotSetError"),
    "get_config_cached": (".loader", "get_config_cached"),
    "get_config_for_root": (".loader", "get_config_for_root"),
    "get_config_with_root": (".loader", "get_config_with_root"),
    "reload_config": (".loader", "reload_config"),
    "set_active_root": (".loader", "set_active_root"),
    "get_active_root": (".loader", "get_active_root"),
    "Config": (".models", "Config"),
    "ProgressConfig": (".models", "ProgressConfig"),
    "SCHEMA_VERSIONS": (".models", "SCHEMA_VERSIONS"),
}

__all__ = [
    "ConfigProvider",
    "ConfigRootNotSetError",
    "get_config_cached",
    "get_config_for_root",
    "get_config_with_root",
    "reload_config",
    "set_active_root",
    "get_active_root",
    "Config",
    "ProgressConfig",
    "SCHEMA_VERSIONS",
]


def __getattr__(name: str) -> Any:
    target = _LAZY_IMPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name, __name__), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
