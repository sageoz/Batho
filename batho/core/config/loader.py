"""Logic to load, merge, and cache Batho configuration."""

from __future__ import annotations

import contextvars
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from .models import Config

logger = None


def _get_logger():
    global logger
    if logger is None:
        from batho.utils.logging import get_logger
        logger = get_logger(__name__)
    return logger


_active_root: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "_active_root", default=None
)


def set_active_root(root: Path) -> None:
    _active_root.set(root.resolve())
    _get_config_cached_for_root.cache_clear()  # Bust cache on root switch


def get_active_root() -> Path:
    return _active_root.get() or Path.cwd()


def _env(name: str, default: str | None = None) -> str | None:
    val = os.getenv(name, default)
    return val if val else default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (ValueError, TypeError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (ValueError, TypeError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def _env_list(name: str) -> list[str] | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    raw = raw.strip()
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _merge_config(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = {**base}
    for key, value in override.items():
        if value is None:
            # Explicit YAML null = "not set": keep the schema default so
            # configs written by newer Batho versions (e.g. v1.4.3 writes
            # dependency.stdlib.languages: null) still load on older models.
            continue
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_config(merged[key], value)
        else:
            merged[key] = value
    return merged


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


def global_config_path() -> Path:
    """User-level config layer (CF-1): ``$BATHO_CONFIG`` or the XDG default."""
    override = os.getenv("BATHO_CONFIG")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "batho" / "batho.yaml"


def _load_global_config() -> dict[str, Any]:
    """Load the global user config layer. Absent file = no-op (model
    defaults apply); the loader never creates it implicitly. Parse/read
    errors fail loudly — a silently-ignored global file would degrade
    safety settings the user believes are active (CF-1)."""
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


def get_config_with_root(root_dir: Path, auto_create: bool = False) -> dict[str, Any]:
    """Return validated config as a plain dict, loading batho.yaml from root_dir.

    Resolution chain (CF-1): built-in model defaults ← global user config
    (``~/.config/batho/batho.yaml`` / ``$BATHO_CONFIG``) ← repo
    ``batho.yaml`` ← ``BATHO_*`` env overrides. Deep merge at every layer.

    If batho.yaml does not exist and auto_create is True, it is created with
    default configuration options. Otherwise, the default config is returned
    without writing to disk.
    """
    base_cfg: dict[str, Any] = Config().model_dump()

    global_cfg = _load_global_config()
    if global_cfg:
        base_cfg = _merge_config(base_cfg, global_cfg)
    global_refinement = (
        global_cfg.get("refinement_loop")
        if isinstance(global_cfg.get("refinement_loop"), dict)
        else {}
    )

    cfg_path = root_dir / "batho.yaml"

    if not cfg_path.exists() and auto_create:
        try:
            cfg_path.write_text(
                yaml.safe_dump(base_cfg, default_flow_style=False, sort_keys=False),
                encoding="utf-8",
            )
            _get_logger().info("config_created_default", config_file=str(cfg_path))
        except OSError as exc:
            _get_logger().warning(
                "config_create_failed",
                config_file=str(cfg_path),
                error=str(exc),
            )

    if cfg_path.exists():
        try:
            file_cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            base_cfg = _merge_config(base_cfg, file_cfg)
        except yaml.YAMLError as exc:
            _get_logger().error(
                "config_yaml_parse_error",
                config_file=cfg_path.name,
                error=str(exc),
            )
            raise RuntimeError(
                f"Failed to parse YAML configuration file {cfg_path.name}: {exc}"
            ) from exc
        except OSError as exc:
            _get_logger().error(
                "config_file_read_error",
                config_file=cfg_path.name,
                error=str(exc),
            )
            raise RuntimeError(
                f"Failed to read configuration file {cfg_path.name}: {exc}"
            ) from exc

    # Logging overrides
    _safe_set_nested(
        base_cfg,
        ["logging", "level"],
        _env("BATHO_LOG_LEVEL", _safe_get_nested(base_cfg, ["logging", "level"], "ERROR"))
        or _safe_get_nested(base_cfg, ["logging", "level"], "ERROR"),
    )
    _safe_set_nested(
        base_cfg,
        ["logging", "quiet"],
        _env_bool("BATHO_LOG_QUIET", _safe_get_nested(base_cfg, ["logging", "quiet"], False)),
    )
    env_log_json = os.getenv("BATHO_LOG_JSON")
    if env_log_json is not None:
        _safe_set_nested(
            base_cfg,
            ["logging", "json_format"],
            env_log_json.lower() in {"1", "true", "yes"},
        )
    env_log_file = _env("BATHO_LOG_FILE")
    if env_log_file is not None:
        _safe_set_nested(base_cfg, ["logging", "file"], env_log_file)

    # Paths overrides
    env_artifact_dir = _env("BATHO_ARTIFACT_DIR")
    if env_artifact_dir is not None:
        _safe_set_nested(base_cfg, ["paths", "artifact_dir"], env_artifact_dir)

    # Indexer overrides
    _safe_set_nested(
        base_cfg,
        ["indexer", "max_file_size_kb"],
        _env_int("BATHO_MAX_FILE_SIZE_KB", _safe_get_nested(base_cfg, ["indexer", "max_file_size_kb"], 500)),
    )
    _safe_set_nested(
        base_cfg,
        ["indexer", "max_indexed_files"],
        _env_int("BATHO_MAX_INDEXED_FILES", _safe_get_nested(base_cfg, ["indexer", "max_indexed_files"], 200_000)),
    )
    _safe_set_nested(
        base_cfg,
        ["indexer", "max_workers"],
        _env_int("BATHO_INDEX_WORKERS", _safe_get_nested(base_cfg, ["indexer", "max_workers"], 0)),
    )
    env_ignore_patterns = _env_list("BATHO_IGNORE_PATTERNS")
    if env_ignore_patterns is not None:
        _safe_set_nested(base_cfg, ["indexer", "ignore_patterns"], env_ignore_patterns)
    env_ignore_files = _env_list("BATHO_IGNORE_FILES")
    if env_ignore_files is not None:
        _safe_set_nested(base_cfg, ["indexer", "ignore_files"], env_ignore_files)
    env_default_patterns_file = _env("BATHO_DEFAULT_PATTERNS_FILE")
    if env_default_patterns_file is not None:
        _safe_set_nested(base_cfg, ["indexer", "default_patterns_file"], env_default_patterns_file)
    _safe_set_nested(
        base_cfg,
        ["indexer", "ignore_defaults"],
        _env_bool("BATHO_IGNORE_DEFAULTS", _safe_get_nested(base_cfg, ["indexer", "ignore_defaults"], True)),
    )
    env_package_roots = _env_list("BATHO_PACKAGE_ROOTS")
    if env_package_roots is not None:
        _safe_set_nested(base_cfg, ["indexer", "package_roots"], env_package_roots)
    _safe_set_nested(
        base_cfg,
        ["indexer", "strict_hashing"],
        _env_bool("BATHO_STRICT_HASHING", _safe_get_nested(base_cfg, ["indexer", "strict_hashing"], False)),
    )
    _safe_set_nested(
        base_cfg,
        ["indexer", "file_changelog_max_runs"],
        _env_int("BATHO_FILE_CHANGELOG_MAX_RUNS", _safe_get_nested(base_cfg, ["indexer", "file_changelog_max_runs"], 100)),
    )

    # Watch overrides
    env_watch_mode = _env("BATHO_WATCH_MODE")
    if env_watch_mode is not None:
        _safe_set_nested(base_cfg, ["watch", "mode"], env_watch_mode)
    _safe_set_nested(
        base_cfg,
        ["watch", "max_staleness_ms"],
        _env_int("BATHO_WATCH_MAX_STALENESS_MS", _safe_get_nested(base_cfg, ["watch", "max_staleness_ms"], 60000)),
    )
    _safe_set_nested(
        base_cfg,
        ["watch", "flush_threshold"],
        _env_int("BATHO_WATCH_FLUSH_THRESHOLD", _safe_get_nested(base_cfg, ["watch", "flush_threshold"], 300)),
    )

    # Graph overrides
    _safe_set_nested(
        base_cfg,
        ["graph", "cycle_detection", "enabled"],
        _env_bool("BATHO_GRAPH_CYCLE_DETECTION_ENABLED", _safe_get_nested(base_cfg, ["graph", "cycle_detection", "enabled"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["graph", "cycle_detection", "fatal"],
        _env_bool("BATHO_GRAPH_CYCLE_DETECTION_FATAL", _safe_get_nested(base_cfg, ["graph", "cycle_detection", "fatal"], False)),
    )
    _safe_set_nested(
        base_cfg,
        ["graph", "orphan_pruning", "enabled"],
        _env_bool("BATHO_GRAPH_ORPHAN_PRUNING_ENABLED", _safe_get_nested(base_cfg, ["graph", "orphan_pruning", "enabled"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["graph", "orphan_pruning", "keep_entry_points"],
        _env_bool("BATHO_GRAPH_ORPHAN_PRUNING_KEEP_ENTRY_POINTS", _safe_get_nested(base_cfg, ["graph", "orphan_pruning", "keep_entry_points"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["graph", "orphan_pruning", "keep_exports"],
        _env_bool("BATHO_GRAPH_ORPHAN_PRUNING_KEEP_EXPORTS", _safe_get_nested(base_cfg, ["graph", "orphan_pruning", "keep_exports"], True)),
    )

    # Graph backend overrides
    env_graph_backend = _env("BATHO_GRAPH_BACKEND")
    if env_graph_backend is not None:
        if env_graph_backend in ("auto", "in-memory", "arrow"):
            _safe_set_nested(base_cfg, ["graph", "backend", "backend"], env_graph_backend)
        else:
            # An invalid env value must NOT reach Pydantic validation: a
            # ValidationError here triggers full batho.yaml regeneration,
            # discarding all user settings over a one-time typo.
            _get_logger().warning(
                "invalid_graph_backend_env_ignored",
                value=env_graph_backend,
                valid=["auto", "in-memory", "arrow"],
            )
    _safe_set_nested(
        base_cfg,
        ["graph", "backend", "auto_threshold_files"],
        _env_int("BATHO_GRAPH_AUTO_THRESHOLD_FILES", _safe_get_nested(base_cfg, ["graph", "backend", "auto_threshold_files"], 500)),
    )
    _safe_set_nested(
        base_cfg,
        ["graph", "backend", "auto_threshold_entities"],
        _env_int("BATHO_GRAPH_AUTO_THRESHOLD_ENTITIES", _safe_get_nested(base_cfg, ["graph", "backend", "auto_threshold_entities"], 30_000)),
    )
    env_arrow_staging_dir = _env("BATHO_GRAPH_ARROW_STAGING_DIR")
    if env_arrow_staging_dir is not None:
        _safe_set_nested(base_cfg, ["graph", "backend", "arrow_staging_dir"], env_arrow_staging_dir)
    _safe_set_nested(
        base_cfg,
        ["graph", "backend", "arrow_flush_rows"],
        _env_int("BATHO_GRAPH_ARROW_FLUSH_ROWS", _safe_get_nested(base_cfg, ["graph", "backend", "arrow_flush_rows"], 5000)),
    )
    _safe_set_nested(
        base_cfg,
        ["graph", "backend", "arrow_flush_bytes_mb"],
        _env_float("BATHO_GRAPH_ARROW_FLUSH_BYTES_MB", _safe_get_nested(base_cfg, ["graph", "backend", "arrow_flush_bytes_mb"], 1.0)),
    )
    _safe_set_nested(
        base_cfg,
        ["graph", "backend", "arrow_recompact_delta_ratio"],
        _env_float("BATHO_GRAPH_ARROW_RECOMPACT_DELTA_RATIO", _safe_get_nested(base_cfg, ["graph", "backend", "arrow_recompact_delta_ratio"], 0.10)),
    )

    # Flags overrides
    env_fail_on_warning = os.getenv("BATHO_FAIL_ON_WARNING")
    env_strict = os.getenv("BATHO_STRICT")
    if env_fail_on_warning is not None:
        val = env_fail_on_warning.lower() in {"1", "true", "yes"}
        _safe_set_nested(base_cfg, ["indexer", "fail_on_warning"], val)
        _safe_set_nested(base_cfg, ["flags", "fail_on_warning"], val)
    if env_strict is not None:
        val = env_strict.lower() in {"1", "true", "yes"}
        _safe_set_nested(base_cfg, ["indexer", "strict"], val)
        _safe_set_nested(base_cfg, ["flags", "strict"], val)
    _safe_set_nested(
        base_cfg,
        ["flags", "audit_log_enabled"],
        _env_bool("BATHO_AUDIT_LOG_ENABLED", _safe_get_nested(base_cfg, ["flags", "audit_log_enabled"], True)),
    )

    # Rules overrides
    _safe_set_nested(
        base_cfg,
        ["rules", "enabled"],
        _env_bool("BATHO_RULES_ENABLED", _safe_get_nested(base_cfg, ["rules", "enabled"], True)),
    )
    env_builtin_plugins = _env_list("BATHO_RULES_BUILTIN_PLUGINS")
    if env_builtin_plugins is not None:
        _safe_set_nested(base_cfg, ["rules", "builtin_plugins"], env_builtin_plugins)
    env_disabled_rules = _env_list("BATHO_RULES_DISABLED_RULES")
    if env_disabled_rules is not None:
        _safe_set_nested(base_cfg, ["rules", "disabled_rules"], env_disabled_rules)
    env_custom_rules_path = _env("BATHO_RULES_CUSTOM_RULES_PATH")
    if env_custom_rules_path is not None:
        _safe_set_nested(base_cfg, ["rules", "custom_rules_path"], env_custom_rules_path)
    env_custom_rules_dir = _env("BATHO_RULES_CUSTOM_RULES_DIR")
    if env_custom_rules_dir is not None:
        _safe_set_nested(base_cfg, ["rules", "custom_rules_dir"], env_custom_rules_dir)
    _safe_set_nested(
        base_cfg,
        ["rules", "strict_validation"],
        _env_bool("BATHO_RULES_STRICT_VALIDATION", _safe_get_nested(base_cfg, ["rules", "strict_validation"], False)),
    )
    _safe_set_nested(
        base_cfg,
        ["rules", "fail_on_rule_error"],
        _env_bool("BATHO_RULES_FAIL_ON_RULE_ERROR", _safe_get_nested(base_cfg, ["rules", "fail_on_rule_error"], False)),
    )
    _safe_set_nested(
        base_cfg,
        ["rules", "cache_ttl"],
        _env_int("BATHO_RULES_CACHE_TTL", _safe_get_nested(base_cfg, ["rules", "cache_ttl"], 3600)),
    )

    # Artifact blobs overrides (per-blob fine-grained flags)
    _safe_set_nested(
        base_cfg,
        ["artifact_blobs", "file_artifacts", "bsg_agent_view"],
        _env_bool("BATHO_ARTIFACT_BLOBS_BSG_AGENT_VIEW", _safe_get_nested(base_cfg, ["artifact_blobs", "file_artifacts", "bsg_agent_view"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["artifact_blobs", "file_artifacts", "bsg_storage_view"],
        _env_bool("BATHO_ARTIFACT_BLOBS_BSG_STORAGE_VIEW", _safe_get_nested(base_cfg, ["artifact_blobs", "file_artifacts", "bsg_storage_view"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["artifact_blobs", "file_artifacts", "bsg_rel_view"],
        _env_bool("BATHO_ARTIFACT_BLOBS_BSG_REL_VIEW", _safe_get_nested(base_cfg, ["artifact_blobs", "file_artifacts", "bsg_rel_view"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["artifact_blobs", "run_artifacts", "context_overview"],
        _env_bool("BATHO_ARTIFACT_BLOBS_CONTEXT_OVERVIEW", _safe_get_nested(base_cfg, ["artifact_blobs", "run_artifacts", "context_overview"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["artifact_blobs", "run_artifacts", "telemetry_metrics"],
        _env_bool("BATHO_ARTIFACT_BLOBS_TELEMETRY_METRICS", _safe_get_nested(base_cfg, ["artifact_blobs", "run_artifacts", "telemetry_metrics"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["artifact_blobs", "run_artifacts", "structural_metrics"],
        _env_bool("BATHO_ARTIFACT_BLOBS_STRUCTURAL_METRICS", _safe_get_nested(base_cfg, ["artifact_blobs", "run_artifacts", "structural_metrics"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["artifact_blobs", "run_artifacts", "security_audit"],
        _env_bool("BATHO_ARTIFACT_BLOBS_SECURITY_AUDIT", _safe_get_nested(base_cfg, ["artifact_blobs", "run_artifacts", "security_audit"], False)),
    )
    _safe_set_nested(
        base_cfg,
        ["artifact_blobs", "run_artifacts", "artifact_payload"],
        _env_bool("BATHO_ARTIFACT_BLOBS_ARTIFACT_PAYLOAD", _safe_get_nested(base_cfg, ["artifact_blobs", "run_artifacts", "artifact_payload"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["artifact_blobs", "run_artifacts", "delta_stats"],
        _env_bool("BATHO_ARTIFACT_BLOBS_DELTA_STATS", _safe_get_nested(base_cfg, ["artifact_blobs", "run_artifacts", "delta_stats"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["artifact_blobs", "run_artifacts", "rule_stats"],
        _env_bool("BATHO_ARTIFACT_BLOBS_RULE_STATS", _safe_get_nested(base_cfg, ["artifact_blobs", "run_artifacts", "rule_stats"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["artifact_blobs", "run_artifacts", "enrich_profile"],
        _env_bool("BATHO_ARTIFACT_BLOBS_ENRICH_PROFILE", _safe_get_nested(base_cfg, ["artifact_blobs", "run_artifacts", "enrich_profile"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["artifact_blobs", "run_artifacts", "enrich_score"],
        _env_bool("BATHO_ARTIFACT_BLOBS_ENRICH_SCORE", _safe_get_nested(base_cfg, ["artifact_blobs", "run_artifacts", "enrich_score"], True)),
    )

    # Memory overrides
    _safe_set_nested(
        base_cfg,
        ["memory", "warning_threshold_mb"],
        _env_float("BATHO_MEMORY_WARNING_THRESHOLD_MB", _safe_get_nested(base_cfg, ["memory", "warning_threshold_mb"], 800.0)),
    )
    _safe_set_nested(
        base_cfg,
        ["memory", "critical_threshold_mb"],
        _env_float("BATHO_MEMORY_CRITICAL_THRESHOLD_MB", _safe_get_nested(base_cfg, ["memory", "critical_threshold_mb"], 1500.0)),
    )
    _safe_set_nested(
        base_cfg,
        ["memory", "rss_flush_threshold_mb"],
        _env_float("BATHO_MEMORY_RSS_FLUSH_THRESHOLD_MB", _safe_get_nested(base_cfg, ["memory", "rss_flush_threshold_mb"], 1000.0)),
    )
    _safe_set_nested(
        base_cfg,
        ["memory", "max_per_worker_mb"],
        _env_float("BATHO_MEMORY_MAX_PER_WORKER_MB", _safe_get_nested(base_cfg, ["memory", "max_per_worker_mb"], 150.0)),
    )

    # Community detection overrides
    _safe_set_nested(
        base_cfg,
        ["community_detection", "enabled"],
        _env_bool("BATHO_COMMUNITY_DETECTION_ENABLED", _safe_get_nested(base_cfg, ["community_detection", "enabled"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["community_detection", "skip_threshold"],
        _env_int("BATHO_COMMUNITY_DETECTION_SKIP_THRESHOLD", _safe_get_nested(base_cfg, ["community_detection", "skip_threshold"], 200_000)),
    )
    _safe_set_nested(
        base_cfg,
        ["community_detection", "sample_threshold"],
        _env_int("BATHO_COMMUNITY_DETECTION_SAMPLE_THRESHOLD", _safe_get_nested(base_cfg, ["community_detection", "sample_threshold"], 100_000)),
    )
    # T15: hierarchical domain tier
    _safe_set_nested(
        base_cfg,
        ["community_detection", "domain_grouping"],
        _env_bool("BATHO_COMMUNITY_DOMAIN_GROUPING", _safe_get_nested(base_cfg, ["community_detection", "domain_grouping"], True)),
    )
    # Community card token budget (review bundle + carry-forward evidence surface)
    _safe_set_nested(
        base_cfg,
        ["community_detection", "max_card_tokens"],
        _env_int("BATHO_COMMUNITY_MAX_CARD_TOKENS", _safe_get_nested(base_cfg, ["community_detection", "max_card_tokens"], 200)),
    )

    # MCP overrides
    _safe_set_nested(
        base_cfg,
        ["mcp", "enabled"],
        _env_bool("BATHO_MCP_ENABLED", _safe_get_nested(base_cfg, ["mcp", "enabled"], True)),
    )
    env_mcp_tools_disabled = _env_list("BATHO_MCP_TOOLS_DISABLED")
    if env_mcp_tools_disabled is not None:
        _safe_set_nested(base_cfg, ["mcp", "tools", "disabled"], env_mcp_tools_disabled)
    env_mcp_tools_enabled = _env_list("BATHO_MCP_TOOLS_ENABLED")
    if env_mcp_tools_enabled is not None:
        _safe_set_nested(base_cfg, ["mcp", "tools", "enabled"], env_mcp_tools_enabled)

    # MCP session overrides
    _safe_set_nested(
        base_cfg,
        ["mcp", "sessions", "enabled"],
        _env_bool(
            "BATHO_MCP_SESSIONS_ENABLED",
            _safe_get_nested(base_cfg, ["mcp", "sessions", "enabled"], True),
        ),
    )
    env_mcp_sessions_store = _env("BATHO_MCP_SESSIONS_STORE")
    if env_mcp_sessions_store is not None:
        _safe_set_nested(
            base_cfg, ["mcp", "sessions", "store_path"], env_mcp_sessions_store
        )
    _safe_set_nested(
        base_cfg,
        ["mcp", "sessions", "auto_resume"],
        _env_bool(
            "BATHO_MCP_SESSIONS_AUTO_RESUME",
            _safe_get_nested(base_cfg, ["mcp", "sessions", "auto_resume"], True),
        ),
    )

    # BSG overrides
    _safe_set_nested(
        base_cfg,
        ["bsg", "parallel", "enabled"],
        _env_bool("BATHO_BSG_PARALLEL_ENABLED", _safe_get_nested(base_cfg, ["bsg", "parallel", "enabled"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["bsg", "parallel", "max_workers"],
        _env_int("BATHO_BSG_MAX_WORKERS", _safe_get_nested(base_cfg, ["bsg", "parallel", "max_workers"], 16)),
    )
    _safe_set_nested(
        base_cfg,
        ["bsg", "parallel", "chunk_size"],
        _env_int("BATHO_BSG_CHUNK_SIZE", _safe_get_nested(base_cfg, ["bsg", "parallel", "chunk_size"], 50)),
    )
    _safe_set_nested(
        base_cfg,
        ["bsg", "cache", "enabled"],
        _env_bool("BATHO_BSG_CACHE_ENABLED", _safe_get_nested(base_cfg, ["bsg", "cache", "enabled"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["bsg", "cache", "max_size_mb"],
        _env_int("BATHO_BSG_CACHE_MAX_SIZE_MB", _safe_get_nested(base_cfg, ["bsg", "cache", "max_size_mb"], 1024)),
    )
    _safe_set_nested(
        base_cfg,
        ["bsg", "cache", "ttl_days"],
        _env_int("BATHO_BSG_CACHE_TTL_DAYS", _safe_get_nested(base_cfg, ["bsg", "cache", "ttl_days"], 30)),
    )
    _safe_set_nested(
        base_cfg,
        ["bsg", "symbol_resolution", "enabled"],
        _env_bool("BATHO_BSG_SYMBOL_RESOLUTION_ENABLED", _safe_get_nested(base_cfg, ["bsg", "symbol_resolution", "enabled"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["bsg", "parsing", "error_recovery"],
        _env_bool("BATHO_BSG_PARSING_ERROR_RECOVERY", _safe_get_nested(base_cfg, ["bsg", "parsing", "error_recovery"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["bsg", "parsing", "skip_comments"],
        _env_bool("BATHO_BSG_PARSING_SKIP_COMMENTS", _safe_get_nested(base_cfg, ["bsg", "parsing", "skip_comments"], False)),
    )
    _safe_set_nested(
        base_cfg,
        ["bsg", "bidirectional", "enabled"],
        _env_bool("BATHO_BSG_BIDIRECTIONAL_ENABLED", _safe_get_nested(base_cfg, ["bsg", "bidirectional", "enabled"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["bsg", "bidirectional", "include_gaps"],
        _env_bool("BATHO_BSG_BIDIRECTIONAL_INCLUDE_GAPS", _safe_get_nested(base_cfg, ["bsg", "bidirectional", "include_gaps"], True)),
    )
    _safe_set_nested(
        base_cfg,
        ["bsg", "bidirectional", "verify_integrity"],
        _env_bool("BATHO_BSG_BIDIRECTIONAL_VERIFY_INTEGRITY", _safe_get_nested(base_cfg, ["bsg", "bidirectional", "verify_integrity"], False)),
    )
    _safe_set_nested(
        base_cfg,
        ["bsg", "bidirectional", "storage_view"],
        _env_bool("BATHO_BSG_BIDIRECTIONAL_STORAGE_VIEW", _safe_get_nested(base_cfg, ["bsg", "bidirectional", "storage_view"], False)),
    )

    # Refinement-loop env overrides (session-level, highest — CF-1).
    env_refine_mode = _env("BATHO_REFINEMENT_MODE")
    if env_refine_mode is not None:
        if env_refine_mode in ("shadow", "apply"):
            _safe_set_nested(base_cfg, ["refinement_loop", "mode"], env_refine_mode)
        else:
            # Invalid env value must not reach Pydantic validation (same
            # posture as the graph-backend env guard above).
            _get_logger().warning(
                "invalid_refinement_mode_env_ignored",
                value=env_refine_mode,
                valid=["shadow", "apply"],
            )
    env_refine_unattended = os.getenv("BATHO_REFINEMENT_UNATTENDED")
    if env_refine_unattended is not None:
        _safe_set_nested(
            base_cfg,
            ["refinement_loop", "unattended_enabled"],
            env_refine_unattended.lower() in {"1", "true", "yes", "on"},
        )

    # CF-3 safety guard: ``mode``/``unattended_enabled`` may be narrowed by
    # any layer but widened only by env. Repo files arrive from checkouts —
    # the least-trusted layer — so a repo cannot re-enable unattended
    # mutation a user's global config disabled. Effective mode = strictest
    # of (global, repo) when env did not set it; unattended = AND of both.
    if env_refine_mode is None:
        repo_mode = _safe_get_nested(base_cfg, ["refinement_loop", "mode"], "shadow")
        if global_refinement.get("mode") == "shadow" or repo_mode == "shadow":
            _safe_set_nested(base_cfg, ["refinement_loop", "mode"], "shadow")
    if env_refine_unattended is None:
        repo_unattended = _safe_get_nested(
            base_cfg, ["refinement_loop", "unattended_enabled"], False
        )
        if global_refinement.get("unattended_enabled") is False or (
            repo_unattended is False
        ):
            _safe_set_nested(
                base_cfg, ["refinement_loop", "unattended_enabled"], False
            )

    try:
        cfg = Config.model_validate(base_cfg)
    except ValidationError as exc:
        raise RuntimeError(
            f"Invalid Batho configuration in '{cfg_path.name}': {exc}\n"
            f"Please fix the configuration file or delete it to regenerate defaults."
        ) from exc

    # Unknown top-level sections are silently dropped by model validation —
    # surface them so a typo'd section doesn't die quietly.
    unknown_sections = sorted(set(base_cfg) - set(Config.model_fields))
    if unknown_sections:
        _get_logger().warning(
            "config_unknown_sections_ignored",
            sections=unknown_sections,
            config_file=str(cfg_path),
        )

    cfg_dict = cfg.model_dump()
    cfg_dict["logging"]["level"] = cfg.logging.std_level

    # Sanitize and validate paths configuration to prevent traversal attacks
    paths = cfg_dict.setdefault("paths", {})
    from batho.utils.path_sanitizer import PathSecurityError
    root_resolved = root_dir.resolve()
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
                raise PathSecurityError(f"Unsafe config path {path_key} escaping repository root: {val}")
            paths[path_key] = str(resolved)

    return cfg_dict


@lru_cache(maxsize=None)
def _get_config_cached_for_root(root_dir: Path, auto_create: bool = False) -> dict[str, Any]:
    return get_config_with_root(root_dir, auto_create=auto_create)


def get_config_cached(auto_create: bool = False) -> dict[str, Any]:
    return _get_config_cached_for_root(get_active_root(), auto_create)


def reload_config() -> dict[str, Any]:
    _get_config_cached_for_root.cache_clear()
    return get_config_cached()
