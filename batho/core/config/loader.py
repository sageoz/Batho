"""batho/core/config/loader.py — layered config loading, root-keyed cache, declarative env overrides."""

from __future__ import annotations

import contextvars
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import ValidationError

from batho.utils.logging import get_logger

from .models import Config

LOGGER = get_logger(__name__, component="config.loader")

EnvKind = Literal[
    "bool",
    "choice",
    "csv",
    "float",
    "int",
    "str",
    "str_allow_empty",
    "str_clearable",
]

_SKIP = object()
_INVALID = object()
_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSY_VALUES = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True, slots=True)
class EnvOverride:
    """One declarative environment-to-config-leaf override."""

    env_name: str
    paths: tuple[tuple[str, ...], ...]
    kind: EnvKind
    choices: tuple[str, ...] = ()
    warning_event: str = ""


ENV_OVERRIDES: tuple[EnvOverride, ...] = (
    EnvOverride("BATHO_LOG_LEVEL", (("logging", "level"),), "str"),
    EnvOverride("BATHO_LOG_JSON", (("logging", "json_format"),), "bool"),
    EnvOverride("BATHO_LOG_QUIET", (("logging", "quiet"),), "bool"),
    EnvOverride("BATHO_LOG_FILE", (("logging", "file"),), "str_clearable"),
    EnvOverride("BATHO_ARTIFACT_DIR", (("paths", "artifact_dir"),), "str"),
    EnvOverride("BATHO_MAX_FILE_SIZE_KB", (("indexer", "max_file_size_kb"),), "int"),
    EnvOverride("BATHO_MAX_INDEXED_FILES", (("indexer", "max_indexed_files"),), "int"),
    EnvOverride("BATHO_INDEX_WORKERS", (("indexer", "max_workers"),), "int"),
    EnvOverride("BATHO_IGNORE_PATTERNS", (("indexer", "ignore_patterns"),), "csv"),
    EnvOverride("BATHO_IGNORE_FILES", (("indexer", "ignore_files"),), "csv"),
    EnvOverride(
        "BATHO_DEFAULT_PATTERNS_FILE",
        (("indexer", "default_patterns_file"),),
        "str",
    ),
    EnvOverride("BATHO_IGNORE_DEFAULTS", (("indexer", "ignore_defaults"),), "bool"),
    EnvOverride("BATHO_PACKAGE_ROOTS", (("indexer", "package_roots"),), "csv"),
    EnvOverride("BATHO_STRICT_HASHING", (("indexer", "strict_hashing"),), "bool"),
    EnvOverride(
        "BATHO_FILE_CHANGELOG_MAX_RUNS",
        (("indexer", "file_changelog_max_runs"),),
        "int",
    ),
    EnvOverride("BATHO_WATCH_MODE", (("watch", "mode"),), "str"),
    EnvOverride(
        "BATHO_WATCH_MAX_STALENESS_MS", (("watch", "max_staleness_ms"),), "int"
    ),
    EnvOverride("BATHO_WATCH_FLUSH_THRESHOLD", (("watch", "flush_threshold"),), "int"),
    EnvOverride(
        "BATHO_GRAPH_CYCLE_DETECTION_ENABLED",
        (("graph", "cycle_detection", "enabled"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_GRAPH_CYCLE_DETECTION_FATAL",
        (("graph", "cycle_detection", "fatal"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_GRAPH_ORPHAN_PRUNING_ENABLED",
        (("graph", "orphan_pruning", "enabled"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_GRAPH_ORPHAN_PRUNING_KEEP_ENTRY_POINTS",
        (("graph", "orphan_pruning", "keep_entry_points"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_GRAPH_ORPHAN_PRUNING_KEEP_EXPORTS",
        (("graph", "orphan_pruning", "keep_exports"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_GRAPH_BACKEND",
        (("graph", "backend", "backend"),),
        "choice",
        choices=("auto", "in-memory", "arrow"),
        warning_event="invalid_graph_backend_env_ignored",
    ),
    EnvOverride(
        "BATHO_GRAPH_AUTO_THRESHOLD_FILES",
        (("graph", "backend", "auto_threshold_files"),),
        "int",
    ),
    EnvOverride(
        "BATHO_GRAPH_AUTO_THRESHOLD_ENTITIES",
        (("graph", "backend", "auto_threshold_entities"),),
        "int",
    ),
    EnvOverride(
        "BATHO_GRAPH_ARROW_STAGING_DIR",
        (("graph", "backend", "arrow_staging_dir"),),
        "str",
    ),
    EnvOverride(
        "BATHO_GRAPH_ARROW_FLUSH_ROWS",
        (("graph", "backend", "arrow_flush_rows"),),
        "int",
    ),
    EnvOverride(
        "BATHO_GRAPH_ARROW_FLUSH_BYTES_MB",
        (("graph", "backend", "arrow_flush_bytes_mb"),),
        "float",
    ),
    EnvOverride(
        "BATHO_GRAPH_ARROW_RECOMPACT_DELTA_RATIO",
        (("graph", "backend", "arrow_recompact_delta_ratio"),),
        "float",
    ),
    EnvOverride(
        "BATHO_FAIL_ON_WARNING",
        (("indexer", "fail_on_warning"), ("flags", "fail_on_warning")),
        "bool",
    ),
    EnvOverride(
        "BATHO_STRICT",
        (("indexer", "strict"), ("flags", "strict")),
        "bool",
    ),
    EnvOverride("BATHO_RULES_ENABLED", (("rules", "enabled"),), "bool"),
    EnvOverride("BATHO_RULES_BUILTIN_PLUGINS", (("rules", "builtin_plugins"),), "csv"),
    EnvOverride("BATHO_RULES_DISABLED_RULES", (("rules", "disabled_rules"),), "csv"),
    EnvOverride(
        "BATHO_RULES_CUSTOM_RULES_PATH",
        (("rules", "custom_rules_path"),),
        "str",
    ),
    EnvOverride(
        "BATHO_RULES_CUSTOM_RULES_DIR",
        (("rules", "custom_rules_dir"),),
        "str_allow_empty",
    ),
    EnvOverride(
        "BATHO_RULES_STRICT_VALIDATION",
        (("rules", "strict_validation"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_RULES_FAIL_ON_RULE_ERROR",
        (("rules", "fail_on_rule_error"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_ARTIFACT_BLOBS_CONTEXT_OVERVIEW",
        (("artifact_blobs", "run_artifacts", "context_overview"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_ARTIFACT_BLOBS_TELEMETRY_METRICS",
        (("artifact_blobs", "run_artifacts", "telemetry_metrics"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_ARTIFACT_BLOBS_STRUCTURAL_METRICS",
        (("artifact_blobs", "run_artifacts", "structural_metrics"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_ARTIFACT_BLOBS_SECURITY_AUDIT",
        (("artifact_blobs", "run_artifacts", "security_audit"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_ARTIFACT_BLOBS_ARTIFACT_PAYLOAD",
        (("artifact_blobs", "run_artifacts", "artifact_payload"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_ARTIFACT_BLOBS_DELTA_STATS",
        (("artifact_blobs", "run_artifacts", "delta_stats"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_ARTIFACT_BLOBS_RULE_STATS",
        (("artifact_blobs", "run_artifacts", "rule_stats"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_ARTIFACT_BLOBS_ENRICH_PROFILE",
        (("artifact_blobs", "run_artifacts", "enrich_profile"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_ARTIFACT_BLOBS_ENRICH_SCORE",
        (("artifact_blobs", "run_artifacts", "enrich_score"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_MEMORY_WARNING_THRESHOLD_MB",
        (("memory", "warning_threshold_mb"),),
        "float",
    ),
    EnvOverride(
        "BATHO_MEMORY_CRITICAL_THRESHOLD_MB",
        (("memory", "critical_threshold_mb"),),
        "float",
    ),
    EnvOverride(
        "BATHO_MEMORY_RSS_FLUSH_THRESHOLD_MB",
        (("memory", "rss_flush_threshold_mb"),),
        "float",
    ),
    EnvOverride(
        "BATHO_MEMORY_MAX_PER_WORKER_MB",
        (("memory", "max_per_worker_mb"),),
        "float",
    ),
    EnvOverride(
        "BATHO_COMMUNITY_DETECTION_ENABLED",
        (("community_detection", "enabled"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_COMMUNITY_DETECTION_SKIP_THRESHOLD",
        (("community_detection", "skip_threshold"),),
        "int",
    ),
    EnvOverride(
        "BATHO_COMMUNITY_DETECTION_SAMPLE_THRESHOLD",
        (("community_detection", "sample_threshold"),),
        "int",
    ),
    EnvOverride(
        "BATHO_COMMUNITY_DOMAIN_GROUPING",
        (("community_detection", "domain_grouping"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_COMMUNITY_MAX_CARD_TOKENS",
        (("community_detection", "max_card_tokens"),),
        "int",
    ),
    EnvOverride("BATHO_MCP_ENABLED", (("mcp", "enabled"),), "bool"),
    EnvOverride("BATHO_MCP_TOOLS_DISABLED", (("mcp", "tools", "disabled"),), "csv"),
    EnvOverride("BATHO_MCP_TOOLS_ENABLED", (("mcp", "tools", "enabled"),), "csv"),
    EnvOverride(
        "BATHO_MCP_SESSIONS_ENABLED", (("mcp", "sessions", "enabled"),), "bool"
    ),
    EnvOverride(
        "BATHO_MCP_SESSIONS_STORE",
        (("mcp", "sessions", "store_path"),),
        "str_clearable",
    ),
    EnvOverride(
        "BATHO_MCP_SESSIONS_AUTO_RESUME",
        (("mcp", "sessions", "auto_resume"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_BSG_PARALLEL_ENABLED", (("bsg", "parallel", "enabled"),), "bool"
    ),
    EnvOverride("BATHO_BSG_MAX_WORKERS", (("bsg", "parallel", "max_workers"),), "int"),
    EnvOverride("BATHO_BSG_CACHE_ENABLED", (("bsg", "cache", "enabled"),), "bool"),
    EnvOverride("BATHO_BSG_CACHE_TTL_DAYS", (("bsg", "cache", "ttl_days"),), "int"),
    EnvOverride(
        "BATHO_BSG_SYMBOL_RESOLUTION_ENABLED",
        (("bsg", "symbol_resolution", "enabled"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_BSG_PARSING_ERROR_RECOVERY",
        (("bsg", "parsing", "error_recovery"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_BSG_PARSING_SKIP_COMMENTS",
        (("bsg", "parsing", "skip_comments"),),
        "bool",
    ),
    EnvOverride(
        "BATHO_BSG_BIDIRECTIONAL_INCLUDE_GAPS",
        (("bsg", "bidirectional", "include_gaps"),),
        "bool",
    ),
)

CF3_ENV_OVERRIDES: tuple[EnvOverride, ...] = (
    EnvOverride(
        "BATHO_REFINEMENT_MODE",
        (("refinement_loop", "mode"),),
        "choice",
        choices=("shadow", "apply"),
        warning_event="invalid_refinement_mode_env_ignored",
    ),
    EnvOverride(
        "BATHO_REFINEMENT_UNATTENDED",
        (("refinement_loop", "unattended_enabled"),),
        "bool",
    ),
)

ALL_ENV_OVERRIDES: tuple[EnvOverride, ...] = ENV_OVERRIDES + CF3_ENV_OVERRIDES


class ConfigRootNotSetError(RuntimeError):
    """Raised when an ambient config read runs without an explicit root."""


class _ActiveRootSlot:
    """Context-local active root with a process-wide default for worker threads."""

    def __init__(self) -> None:
        self._context: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
            "_active_root", default=None
        )
        self._default: Path | None = None
        self._lock = threading.RLock()

    def set(self, value: Path | str | None) -> None:
        resolved = Path(value).resolve() if value is not None else None
        self._context.set(resolved)
        with self._lock:
            self._default = resolved

    def get(self) -> Path | None:
        local = self._context.get()
        if local is not None:
            return local
        with self._lock:
            return self._default


_active_root = _ActiveRootSlot()


class ConfigProvider:
    """Root-keyed, thread-safe cache of effective configuration dictionaries.

    Cache entries are keyed by resolved repository root; changing the active
    root never evicts other roots. The provider itself has no ambient cwd
    default — callers pass the root explicitly.
    """

    def __init__(
        self,
        loader: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self._loader = loader
        self._lock = threading.RLock()
        self._cache: dict[tuple[Path, bool], dict[str, Any]] = {}

    def get(self, root: Path | str, *, auto_create: bool = False) -> dict[str, Any]:
        resolved = Path(root).resolve()
        key = (resolved, bool(auto_create))
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                return cached
            loader = self._loader or get_config_with_root
            cfg = loader(resolved, auto_create=auto_create)
            self._cache[key] = cfg
            return cfg

    def invalidate(self, root: Path | str | None = None) -> None:
        with self._lock:
            if root is None:
                self._cache.clear()
                return
            resolved = Path(root).resolve()
            stale = [key for key in self._cache if key[0] == resolved]
            for key in stale:
                del self._cache[key]

    def cached_roots(self) -> tuple[Path, ...]:
        with self._lock:
            return tuple(sorted({key[0] for key in self._cache}))


_DEFAULT_PROVIDER = ConfigProvider()


class _RootConfigCacheAccessor:
    """Callable per-root cache entry point kept for cross-wave module callers."""

    def __call__(
        self, root_dir: Path | str, auto_create: bool = False
    ) -> dict[str, Any]:
        return _DEFAULT_PROVIDER.get(root_dir, auto_create=auto_create)

    def cache_clear(self) -> None:
        _DEFAULT_PROVIDER.invalidate()


_get_config_cached_for_root = _RootConfigCacheAccessor()


def set_active_root(root: Path | str | None) -> None:
    _active_root.set(root)


def get_active_root() -> Path:
    root = _active_root.get()
    if root is None:
        raise ConfigRootNotSetError(
            "No active Batho root is set; call set_active_root(root) or read "
            "configuration through ConfigProvider.get(root)."
        )
    return root


def get_config_for_root(
    root_dir: Path | str, auto_create: bool = False
) -> dict[str, Any]:
    return _DEFAULT_PROVIDER.get(root_dir, auto_create=auto_create)


def get_config_cached(auto_create: bool = False) -> dict[str, Any]:
    return get_config_for_root(get_active_root(), auto_create=auto_create)


def reload_config(root: Path | str | None = None) -> dict[str, Any]:
    # Explicit reload is the full-reset escape hatch; set_active_root never
    # nukes other roots' cache entries.
    if root is not None:
        resolved = Path(root).resolve()
        _DEFAULT_PROVIDER.invalidate(resolved)
        return get_config_for_root(resolved)
    active = _active_root.get()
    _DEFAULT_PROVIDER.invalidate()
    if active is None:
        return {}
    return get_config_for_root(active)


def _parse_bool(raw: str) -> bool:
    return raw.strip().lower() in _TRUTHY_VALUES


def _coerce_bool(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUTHY_VALUES:
            return True
        if lowered in _FALSY_VALUES:
            return False
    return _INVALID


def _parse_env_value(override: EnvOverride, raw: str) -> Any:
    kind = override.kind
    if kind == "str":
        return _SKIP if raw == "" else raw
    if kind == "str_allow_empty":
        return raw
    if kind == "str_clearable":
        return raw if raw != "" else None
    if kind == "int":
        try:
            return int(raw)
        except (TypeError, ValueError):
            return _SKIP
    if kind == "float":
        try:
            return float(raw)
        except (TypeError, ValueError):
            return _SKIP
    if kind == "bool":
        return _parse_bool(raw)
    if kind == "csv":
        text = raw.strip()
        if not text:
            return []
        return [item.strip() for item in text.split(",") if item.strip()]
    if kind == "choice":
        if raw == "":
            return _SKIP
        if raw in override.choices:
            return raw
        LOGGER.warning(
            override.warning_event or "invalid_env_value_ignored",
            value=raw,
            valid=list(override.choices),
        )
        return _SKIP
    return _SKIP


def _env_override_value(override: EnvOverride) -> tuple[bool, Any]:
    raw = os.getenv(override.env_name)
    if raw is None:
        return False, None
    value = _parse_env_value(override, raw)
    if value is _SKIP:
        return False, None
    return True, value


def _apply_env_overrides(
    cfg: dict[str, Any], overrides: tuple[EnvOverride, ...]
) -> None:
    for override in overrides:
        raw = os.getenv(override.env_name)
        if raw is None:
            continue
        value = _parse_env_value(override, raw)
        if value is _SKIP:
            continue
        for path in override.paths:
            _safe_set_nested(cfg, list(path), value)


def _merge_config(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = {**base}
    for key, value in override.items():
        if value is None:
            continue
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_config(merged[key], value)
        else:
            merged[key] = value
    return merged


# Schema keys removed since v2.0.0, keyed by dotted path. Stale entries in
# older batho.yaml files (any layer) are dropped before strict validation so
# upgrading repositories load cleanly; each drop logs
# `removed_config_key_ignored`. Keep in sync with the changelog's
# breaking-change notes.
REMOVED_CONFIG_KEYS: dict[tuple[str, ...], str] = {
    ("llm",): (
        "machine community labeling removed in v2.1.0; "
        "agent-authored decisions replace it"
    ),
    ("community_detection", "llm"): (
        "machine community labeling removed in v2.1.0; "
        "agent-authored decisions replace it"
    ),
    ("community_detection", "max_community_fraction"): (
        "replaced by community_detection.max_cluster_size in v2.1.0"
    ),
    ("flags", "audit_log_enabled"): "dead key removed in v2.1.0",
    ("rules", "cache_ttl"): "dead key removed in v2.1.0",
    ("plugins", "host"): "plugin host dispatch config removed in v2.1.0",
    ("artifact_blobs", "file_artifacts"): (
        "dead storage-view artifact blobs removed in v2.1.0"
    ),
    ("dependency", "cache"): "dead cache section removed in v2.1.0",
    ("dependency", "max_deps_per_manifest"): "dead key removed in v2.1.0",
    ("dependency", "introspection", "venv_auto_detect"): ("dead key removed in v2.1.0"),
    ("extraction", "cache"): "dead cache section removed in v2.1.0",
    ("bsg", "parallel", "chunk_size"): "dead key removed in v2.1.0",
    ("bsg", "cache", "max_size_mb"): "dead key removed in v2.1.0",
    ("bsg", "bidirectional", "enabled"): "dead key removed in v2.1.0",
    ("bsg", "bidirectional", "verify_integrity"): "dead key removed in v2.1.0",
    ("bsg", "bidirectional", "storage_view"): "dead key removed in v2.1.0",
    ("refinement_loop", "adjudication_call_budget"): "dead key removed in v2.1.0",
    ("refinement_loop", "ci_require"): "dead key removed in v2.1.0",
}


def _strip_removed_config_keys(config: dict[str, Any]) -> None:
    """Drop known-removed keys from a merged config dict, in place.

    Walks :data:`REMOVED_CONFIG_KEYS` dotted paths; a path whose parent
    section is absent or not a mapping is skipped silently.
    """
    for path, reason in REMOVED_CONFIG_KEYS.items():
        node: Any = config
        for segment in path[:-1]:
            if not isinstance(node, dict) or segment not in node:
                node = None
                break
            node = node[segment]
        if isinstance(node, dict) and path[-1] in node:
            del node[path[-1]]
            LOGGER.warning(
                "removed_config_key_ignored",
                key=".".join(path),
                reason=reason,
            )


def _safe_get_nested(d: Any, keys: list[str], default: Any) -> Any:
    curr = d
    for k in keys:
        if isinstance(curr, dict):
            curr = curr.get(k)
        else:
            return default
    return default if curr is None else curr


def _safe_set_nested(d: dict[str, Any], keys: list[str], val: Any) -> None:
    curr = d
    for k in keys[:-1]:
        if k not in curr or not isinstance(curr[k], dict):
            curr[k] = {}
        curr = curr[k]
    curr[keys[-1]] = val


def _section_map(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _apply_refinement_safety(
    base_cfg: dict[str, Any],
    global_refinement: dict[str, Any],
    repo_refinement: dict[str, Any],
) -> None:
    mode_override, unattended_override = CF3_ENV_OVERRIDES

    env_mode_present, env_mode = _env_override_value(mode_override)
    if env_mode_present:
        _safe_set_nested(base_cfg, ["refinement_loop", "mode"], env_mode)
    else:
        global_mode = global_refinement.get("mode")
        repo_mode = repo_refinement.get("mode")
        valid_modes = (None, "shadow", "apply")
        if global_mode in valid_modes and repo_mode in valid_modes:
            global_authorized = global_mode == "apply"
            if repo_mode == "apply" and not global_authorized:
                LOGGER.warning(
                    "cf3_clamped",
                    key="refinement_loop.mode",
                    requested="apply",
                    effective="shadow",
                    source="repo",
                    reason="widening requires global config or BATHO_REFINEMENT_MODE",
                )
            effective_mode = (
                "apply" if global_authorized and repo_mode != "shadow" else "shadow"
            )
            _safe_set_nested(base_cfg, ["refinement_loop", "mode"], effective_mode)

    env_unattended_present, env_unattended = _env_override_value(unattended_override)
    if env_unattended_present:
        _safe_set_nested(
            base_cfg,
            ["refinement_loop", "unattended_enabled"],
            bool(env_unattended),
        )
    else:
        raw_global = _coerce_bool(global_refinement.get("unattended_enabled"))
        raw_repo = _coerce_bool(repo_refinement.get("unattended_enabled"))
        if raw_global is not _INVALID and raw_repo is not _INVALID:
            global_authorized = raw_global is True
            if raw_repo is True and not global_authorized:
                LOGGER.warning(
                    "cf3_clamped",
                    key="refinement_loop.unattended_enabled",
                    requested=True,
                    effective=False,
                    source="repo",
                    reason=(
                        "widening requires global config or "
                        "BATHO_REFINEMENT_UNATTENDED"
                    ),
                )
            effective_unattended = bool(global_authorized and raw_repo is not False)
            _safe_set_nested(
                base_cfg,
                ["refinement_loop", "unattended_enabled"],
                effective_unattended,
            )


def global_config_path() -> Path:
    """User-level config layer (CF-1): ``$BATHO_CONFIG`` or the XDG default."""
    override = os.getenv("BATHO_CONFIG")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "batho" / "batho.yaml"


def _load_global_config() -> dict[str, Any]:
    """Load the global user config layer; parse/read errors fail loudly (CF-1)."""
    path = global_config_path()
    if not path.exists():
        return {}
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise RuntimeError(
            f"Failed to parse global configuration file {path}: {exc}"
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            f"Failed to read global configuration file {path}: {exc}"
        ) from exc


def get_config_with_root(
    root_dir: Path | str, auto_create: bool = False
) -> dict[str, Any]:
    """Return validated config as a plain dict, loading batho.yaml from root_dir.

    Resolution chain (CF-1): built-in model defaults ← global user config
    (``~/.config/batho/batho.yaml`` / ``$BATHO_CONFIG``) ← repo
    ``batho.yaml`` ← declarative ``BATHO_*`` env overrides. Deep merge at
    every layer; CF-3 safety keys are resolved separately so a repo layer can
    narrow but never widen unattended mutation without global/env authority.
    """
    root_resolved = Path(root_dir).resolve()
    base_cfg: dict[str, Any] = Config().model_dump()

    global_cfg = _load_global_config()
    if global_cfg:
        base_cfg = _merge_config(base_cfg, global_cfg)
    global_refinement = _section_map(global_cfg.get("refinement_loop"))

    cfg_path = root_resolved / "batho.yaml"

    if not cfg_path.exists() and auto_create:
        try:
            cfg_path.write_text(
                yaml.safe_dump(base_cfg, default_flow_style=False, sort_keys=False),
                encoding="utf-8",
            )
            LOGGER.info("config_created_default", config_file=str(cfg_path))
        except OSError as exc:
            LOGGER.warning(
                "config_create_failed",
                config_file=str(cfg_path),
                error=str(exc),
            )

    file_cfg: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            file_cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            base_cfg = _merge_config(base_cfg, file_cfg)
        except yaml.YAMLError as exc:
            LOGGER.error(
                "config_yaml_parse_error",
                config_file=cfg_path.name,
                error=str(exc),
            )
            raise RuntimeError(
                f"Failed to parse YAML configuration file {cfg_path.name}: {exc}"
            ) from exc
        except OSError as exc:
            LOGGER.error(
                "config_file_read_error",
                config_file=cfg_path.name,
                error=str(exc),
            )
            raise RuntimeError(
                f"Failed to read configuration file {cfg_path.name}: {exc}"
            ) from exc

    repo_refinement = _section_map(file_cfg.get("refinement_loop"))

    _apply_env_overrides(base_cfg, ENV_OVERRIDES)
    _apply_refinement_safety(base_cfg, global_refinement, repo_refinement)

    _strip_removed_config_keys(base_cfg)

    try:
        cfg = Config.model_validate(base_cfg)
    except ValidationError as exc:
        raise RuntimeError(
            f"Invalid Batho configuration in '{cfg_path.name}': {exc}\n"
            f"Please fix the configuration file or delete it to regenerate defaults."
        ) from exc

    cfg_dict = cfg.model_dump()
    cfg_dict["logging"]["level"] = cfg.logging.std_level

    paths = cfg_dict.setdefault("paths", {})
    from batho.utils.path_sanitizer import PathSecurityError

    for path_key in ("artifact_dir", "cache_dir", "bsg_dir"):
        val = paths.get(path_key)
        if val:
            p = Path(val)
            if not p.is_absolute():
                p = root_resolved / p
            resolved = p.resolve()
            try:
                resolved.relative_to(root_resolved)
            except ValueError:
                raise PathSecurityError(
                    f"Unsafe config path {path_key} escaping repository root: {val}"
                )
            paths[path_key] = str(resolved)

    return cfg_dict
