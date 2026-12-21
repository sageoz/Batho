"""batho_plugin/rule_cache.py — rules cache persistence and fingerprints.

Atomic local Green Cache read/write, source hashing, and the stable
rules-config fingerprint used to key AST cache variants.

``rules_cache.bin`` stores canonical compact UTF-8 JSON (a dict keyed by
``_CACHE_SCHEMA_VERSION``); it is written atomically via
``batho.utils.file_io.write_atomically``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from batho.utils.logging import get_logger

from batho_plugin.rule_models import (
    _CACHE_FILENAME,
    _CACHE_SCHEMA_VERSION,
    _SCHEMA_VERSION,
    RuleDefinition,
    _sort_rules_canonical,
)

_LOGGER = get_logger(__name__, component="bsg_rules")


def _hash_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _hash_file(path: Path) -> str:
    try:
        return _hash_bytes(path.read_bytes())
    except OSError as exc:
        _LOGGER.debug("rules_source_hash_missing", path=str(path), error=str(exc))
        return "__missing__"


def _rules_cache_path(root_path: Path) -> Path:
    from batho.core.config.loader import get_config_with_root
    try:
        cfg = get_config_with_root(root_path)
        cache_dir = cfg.get("paths", {}).get("cache_dir")
    except Exception as exc:
        _LOGGER.debug(
            "rules_cache_dir_fallback",
            root_path=str(root_path),
            error=str(exc),
        )
        cache_dir = ".batho/cache"
    cache_path = root_path / cache_dir
    cache_path.mkdir(parents=True, exist_ok=True)
    return cache_path / _CACHE_FILENAME


def _read_cache(cache_path: Path) -> dict[str, Any] | None:
    if not cache_path.exists():
        return None
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except Exception as exc:
        _LOGGER.debug("rules_cache_read_failed", path=str(cache_path), error=str(exc))
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != _CACHE_SCHEMA_VERSION:
        return None
    return payload


def _write_cache(cache_path: Path, payload: dict[str, Any]) -> None:
    """Write cache atomically using tempfile + os.replace to avoid race conditions.

    Uses batho.utils.file_io.write_atomically for proper multiprocessing safety.
    """
    from batho.utils.file_io import write_atomically
    success = write_atomically(
        cache_path,
        payload,
        is_json=True,
        indent=None,  # Compact JSON for cache
        ensure_parent=True,
    )
    if not success:
        raise OSError(f"Failed to write cache atomically to {cache_path}")


def _compute_source_hashes(
    builtin_plugin_paths: list[Path],
    custom_rules_path: Path | None,
    custom_rules_dir_files: list[Path] | None = None,
) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for path in sorted(builtin_plugin_paths, key=lambda item: item.as_posix()):
        hashes[path.as_posix()] = _hash_file(path)
    if custom_rules_path is not None:
        hashes[custom_rules_path.as_posix()] = _hash_file(custom_rules_path)
    for path in sorted(
        custom_rules_dir_files or [], key=lambda item: item.as_posix()
    ):
        hashes[path.as_posix()] = _hash_file(path)
    return hashes


def _rules_config_fingerprint(
    rules_config: dict[str, Any], source_hashes: dict[str, str]
) -> str:
    relevant = {
        "enabled": bool(rules_config.get("enabled", False)),
        "builtin_plugins": rules_config.get("builtin_plugins"),
        "disabled_rules": rules_config.get("disabled_rules"),
        "custom_rules_path": rules_config.get("custom_rules_path"),
        "custom_rules_dir": rules_config.get("custom_rules_dir"),
        "custom_rules_inline": rules_config.get("custom_rules_inline"),
        "strict_validation": bool(rules_config.get("strict_validation", False)),
        "plugins_overrides": rules_config.get("plugins_overrides") or {},
        "schema_version": _SCHEMA_VERSION,
        "cache_schema_version": _CACHE_SCHEMA_VERSION,
        "source_hashes": source_hashes,
    }
    payload = json.dumps(relevant, sort_keys=True, separators=(",", ":"), default=str)
    return _hash_bytes(payload.encode("utf-8"))


def _load_rules_from_cache(cache_payload: dict[str, Any]) -> list[RuleDefinition]:
    raw_rules = cache_payload.get("rules")
    if not isinstance(raw_rules, list):
        return []

    rules: list[RuleDefinition] = []
    for raw_rule in raw_rules:
        if not isinstance(raw_rule, dict):
            continue
        try:
            rules.append(RuleDefinition.from_cache_dict(raw_rule))
        except Exception as exc:
            _LOGGER.debug("cached_rule_restore_skipped", error=str(exc))
            continue
    return _sort_rules_canonical(rules)
