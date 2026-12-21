"""batho/utils/__init__.py — lazy utility helpers for Batho core."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_IMPORTS: dict[str, tuple[str, str]] = {
    "CLIOutput": (".cli_output", "CLIOutput"),
    "compute_bytes_hash": (".hash", "compute_bytes_hash"),
    "compute_file_hash": (".hash", "compute_file_hash"),
    "compute_file_hash_cached": (".hash", "compute_file_hash_cached"),
    "compute_string_hash": (".hash", "compute_string_hash"),
    "normalize_to_utf8": (".encoding", "normalize_to_utf8"),
    "load_ignore_spec": (".ignore", "load_ignore_spec"),
    "is_ignored": (".ignore", "is_ignored"),
    "get_logger": (".logging", "get_logger"),
    "get_log_level": (".logging", "get_log_level"),
    "configure_logging": (".logging", "configure_logging"),
    "configure_logging_from_dict": (".logging", "configure_logging_from_dict"),
}

__all__ = [
    "compute_bytes_hash",
    "compute_string_hash",
    "compute_file_hash",
    "compute_file_hash_cached",
    "normalize_to_utf8",
    "CLIOutput",
    "load_ignore_spec",
    "is_ignored",
    "get_logger",
    "get_log_level",
    "configure_logging",
    "configure_logging_from_dict",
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
