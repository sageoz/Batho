"""batho_plugin/rule_loader.py — effective rule loading pipeline.

Resolves selected built-in/custom plugin sources, compiles rules in
dependency order, applies overrides/disablement, records deterministic
diagnostics and persists the rules cache. ``load_effective_rules`` is split
into source-selection, entry-collection, compilation and finalize phases.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from batho_plugin.rule_cache import (
    _compute_source_hashes,
    _load_rules_from_cache,
    _read_cache,
    _rules_cache_path,
    _rules_config_fingerprint,
    _write_cache,
)
from batho_plugin.rule_compile import (
    _normalize_plugin_document,
    _rule_from_plugin_rule,
)
from batho_plugin.rule_conflicts import _detect_rule_conflicts
from batho_plugin.rule_discovery import (
    INACTIVE_PLUGIN_STATES,
    _agent_plugins_dir_for,
    _detect_dependency_issues,
    _discover_packaged_plugins,
    _effective_custom_rules_dir,
    _plugin_alias,
    _plugin_file_state,
    _read_yaml_with_text,
    _resolve_custom_rules_path,
    _rule_ids_by_plugin_file,
    _topological_plugin_order,
)
from batho_plugin.rule_models import (
    _CACHE_SCHEMA_VERSION,
    _SCHEMA_VERSION,
    RuleDefinition,
    _register_rule,
    _sort_rules_canonical,
)
from batho_plugin.rule_overrides import _apply_rule_overrides
from batho_plugin.rule_schema import (
    _load_plugin_document_raw,
    _make_error_handler,
    _validate_plugin_document,
)
from batho_plugin.rule_seam import facade_callable

from batho.utils.logging import get_logger

_LOGGER = get_logger(__name__, component="bsg_rules")


def _initial_load_stats(enabled: bool, cache_path: Path) -> dict[str, Any]:
    return {
        "enabled": enabled,
        "cache_hit": False,
        "cache_path": cache_path.as_posix(),
        "builtin_plugins_requested": 0,
        "builtin_plugins_loaded": 0,
        "rules_loaded": 0,
        "rules_disabled": 0,
        "custom_inline_count": 0,
        "custom_file_count": 0,
        "custom_dir_files": 0,
        "custom_dir_rule_count": 0,
        "overrides_applied": 0,
        "shadowed_rules": [],
        "errors": [],
    }


def _select_builtin_plugins(
    cfg: dict[str, Any],
    log: Any,
    stats: dict[str, Any],
    handle_error: Any,
    quiet: bool,
) -> list[tuple[str, str, Path]]:
    auto_load_all = bool(cfg.get("auto_load_all_plugins", True))
    builtin_plugins = cfg.get("builtin_plugins")
    external_cfg = cfg.get("plugins_external") or {}
    discover = facade_callable("_discover_packaged_plugins", _discover_packaged_plugins)

    if auto_load_all:
        plugin_catalog = discover(external_cfg)
        builtin_plugins = list(plugin_catalog.keys())
        if quiet:
            log.debug(
                "bsg_auto_loading_all_plugins",
                plugin_count=len(builtin_plugins),
                plugins=builtin_plugins,
            )
        else:
            log.info(
                "bsg_auto_loading_all_plugins",
                plugin_count=len(builtin_plugins),
                plugins=builtin_plugins,
            )
    elif builtin_plugins is None:
        builtin_plugins = ["graph_foundation"]

    if not isinstance(builtin_plugins, list):
        handle_error("rules.builtin_plugins must be a list")
        builtin_plugins = []

    plugin_catalog = discover(external_cfg)
    selected_plugins: list[tuple[str, str, Path]] = []
    seen_plugins: set[str] = set()

    for raw_name in builtin_plugins:
        alias_name = str(raw_name).strip()
        if not alias_name:
            continue
        canonical_name = _plugin_alias(alias_name)

        if canonical_name in seen_plugins:
            continue

        plugin_path = plugin_catalog.get(canonical_name)
        if plugin_path is None:
            handle_error(f"Unknown built-in rule plugin: {alias_name}")
            continue

        selected_plugins.append((alias_name, canonical_name, plugin_path))
        seen_plugins.add(canonical_name)

    stats["builtin_plugins_requested"] = len(builtin_plugins)
    return selected_plugins


def _resolve_custom_sources(
    cfg: dict[str, Any],
    root_path: Path,
    log: Any,
    handle_error: Any,
) -> tuple[Path | None, list[Path], dict[str, set[str]]]:
    custom_rules_path: Path | None = None
    custom_rules_path_value = cfg.get("custom_rules_path")
    if custom_rules_path_value:
        try:
            custom_rules_path = _resolve_custom_rules_path(
                str(custom_rules_path_value), root_path
            )
        except Exception as exc:
            handle_error(
                f"Failed to resolve custom rule file '{custom_rules_path_value}': {exc}"
            )

    custom_rules_dir: Path | None = None
    custom_rules_dir_value = cfg.get("custom_rules_dir")
    if custom_rules_dir_value is None:
        custom_rules_dir = _effective_custom_rules_dir(
            str(_agent_plugins_dir_for(root_path)), root_path, logger=log
        )
    elif str(custom_rules_dir_value).strip():
        try:
            custom_rules_dir = _effective_custom_rules_dir(
                str(custom_rules_dir_value), root_path, logger=log
            )
        except Exception as exc:
            handle_error(
                f"Failed to resolve custom rules directory '{custom_rules_dir_value}': {exc}"
            )

    custom_rules_dir_files: list[Path] = []
    if custom_rules_dir is not None:
        if custom_rules_dir.is_dir():
            custom_rules_dir_files = sorted(
                {
                    path
                    for pattern in ("*.yaml", "*.yml")
                    for path in custom_rules_dir.glob(pattern)
                },
                key=lambda item: item.as_posix(),
            )
        elif custom_rules_dir.exists():
            handle_error(
                f"rules.custom_rules_dir '{custom_rules_dir}' is not a directory"
            )

    repo_shadowed_rule_ids: dict[str, set[str]] = {}
    try:
        from batho.modules.agent_layer import plugins_dir as _agent_plugins_dir

        agent_plugins = _agent_plugins_dir(root_path)
        explicitly_disabled = (
            custom_rules_dir_value is not None
            and not str(custom_rules_dir_value).strip()
        )
        if explicitly_disabled:
            agent_plugins = None  # type: ignore[assignment]
        elif custom_rules_dir is not None:
            try:
                if custom_rules_dir.resolve() == agent_plugins.resolve():
                    agent_plugins = None  # type: ignore[assignment]
            except OSError as exc:
                log.debug(
                    "agent_plugins_dir_resolve_failed",
                    error=str(exc),
                )
        if agent_plugins is not None and agent_plugins.is_dir():
            agent_files = sorted(
                {
                    path
                    for pattern in ("*.yaml", "*.yml")
                    for path in agent_plugins.glob(pattern)
                },
                key=lambda item: item.as_posix(),
            )
            if agent_files:
                repo_rule_files = _rule_ids_by_plugin_file(custom_rules_dir_files)
                agent_rule_files = _rule_ids_by_plugin_file(agent_files)
                for rule_id in sorted(set(repo_rule_files) & set(agent_rule_files)):
                    repo_path = repo_rule_files[rule_id]
                    log.warning(
                        "rule_shadowed",
                        rule_id=rule_id,
                        shadowed_path=repo_path.as_posix(),
                        shadowing_path=agent_rule_files[rule_id].as_posix(),
                        reason=(
                            "agent-layer plugin takes precedence over the "
                            "repo-root definition"
                        ),
                    )
                    repo_shadowed_rule_ids.setdefault(repo_path.as_posix(), set()).add(
                        rule_id
                    )
                custom_rules_dir_files = list(custom_rules_dir_files) + agent_files
    except Exception as exc:
        log.warning("agent_plugins_dir_scan_failed", error=str(exc))

    active_dir_files: list[Path] = []
    for _state_path in custom_rules_dir_files:
        _state = _plugin_file_state(_state_path)
        if _state in INACTIVE_PLUGIN_STATES:
            log.warning(
                "plugin_skipped_state",
                path=_state_path.as_posix(),
                state=_state,
                reason=(
                    f"plugin lifecycle state is {_state} — excluded from "
                    "the effective ruleset (val_bpb RB-1 / retirement)"
                ),
            )
            continue
        active_dir_files.append(_state_path)
    custom_rules_dir_files = active_dir_files
    if custom_rules_path is not None:
        _single_state = _plugin_file_state(custom_rules_path)
        if _single_state in INACTIVE_PLUGIN_STATES:
            log.warning(
                "plugin_skipped_state",
                path=custom_rules_path.as_posix(),
                state=_single_state,
                reason=(
                    f"plugin lifecycle state is {_single_state} — excluded from "
                    "the effective ruleset (val_bpb RB-1 / retirement)"
                ),
            )
            custom_rules_path = None

    return custom_rules_path, custom_rules_dir_files, repo_shadowed_rule_ids


class _PluginEntryCollector:
    """Mutable accumulator for plugin docs and provenance metadata."""

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []
        self.dependencies: dict[str, list[str]] = {}
        self.versions: dict[str, str] = {}
        self.schema_versions: dict[str, str] = {}
        self.plugin_files: dict[str, str] = {}

    def add(
        self,
        *,
        kind: str,
        plugin_name: str,
        plugin_doc: dict[str, Any],
        plugin_schema_version: str,
        plugin_path: Path | None,
        alias_name: str = "",
        skip_rule_ids: set[str] | None = None,
    ) -> None:
        plugin_id = str(plugin_doc.get("plugin_id") or plugin_name)
        version = str(plugin_doc.get("version", "1.0.0"))
        deps = [
            str(dep).strip()
            for dep in (plugin_doc.get("depends_on") or [])
            if str(dep).strip()
        ]
        if deps:
            self.dependencies.setdefault(plugin_id, [])
            for dep in deps:
                if dep not in self.dependencies[plugin_id]:
                    self.dependencies[plugin_id].append(dep)
        self.versions[plugin_id] = version
        self.schema_versions[plugin_id] = plugin_schema_version
        if plugin_path is not None:
            self.plugin_files[plugin_name] = plugin_path.as_posix()
        self.entries.append(
            {
                "kind": kind,
                "plugin_name": plugin_name,
                "plugin_id": plugin_id,
                "plugin_doc": plugin_doc,
                "schema_version": plugin_schema_version,
                "path": plugin_path,
                "alias_name": alias_name,
                "deps": deps,
                "skip_rule_ids": skip_rule_ids or set(),
            }
        )


def _load_builtin_entries(
    selected_plugins: list[tuple[str, str, Path]],
    collector: _PluginEntryCollector,
    stats: dict[str, Any],
    handle_error: Any,
) -> None:
    for alias_name, plugin_name, plugin_path in selected_plugins:
        try:
            raw_data, source_text = _read_yaml_with_text(plugin_path)
            plugin_doc = _load_plugin_document_raw(
                raw_data,
                plugin_path.as_posix(),
                source_text,
                plugin_name,
                plugin_name,
            )
        except Exception as exc:
            handle_error(f"Invalid built-in plugin '{alias_name}': {exc}")
            continue
        if not plugin_doc.get("enabled", True):
            continue
        stats["builtin_plugins_loaded"] += 1
        collector.add(
            kind="builtin",
            plugin_name=plugin_name,
            plugin_doc=plugin_doc,
            plugin_schema_version=str(
                plugin_doc.get("schema_version", _SCHEMA_VERSION)
            ),
            plugin_path=plugin_path,
            alias_name=alias_name,
        )


def _load_inline_entries(
    cfg: dict[str, Any],
    collector: _PluginEntryCollector,
    stats: dict[str, Any],
    handle_error: Any,
) -> None:
    custom_inline = cfg.get("custom_rules_inline") or []
    if not isinstance(custom_inline, list):
        handle_error("rules.custom_rules_inline must be a list")
        custom_inline = []
    stats["custom_inline_count"] = len(custom_inline)
    if not custom_inline:
        return
    try:
        inline_raw = {
            "schema_version": _SCHEMA_VERSION,
            "plugin_id": "custom_inline",
            "name": "custom_inline",
            "version": "1.0.0",
            "enabled": True,
            "rules": custom_inline,
        }
        _validate_plugin_document(
            inline_raw,
            "rules.custom_rules_inline",
            "",
            schema_version=_SCHEMA_VERSION,
        )
        inline_doc = _normalize_plugin_document(
            inline_raw, "custom_inline", "custom_inline"
        )
        collector.add(
            kind="inline",
            plugin_name="custom_inline",
            plugin_doc=inline_doc,
            plugin_schema_version=_SCHEMA_VERSION,
            plugin_path=None,
        )
    except Exception as exc:
        handle_error(f"Invalid inline custom rules: {exc}")


def _load_custom_entries(
    custom_rules_path: Path | None,
    custom_rules_dir_files: list[Path],
    repo_shadowed_rule_ids: dict[str, set[str]],
    collector: _PluginEntryCollector,
    stats: dict[str, Any],
    handle_error: Any,
) -> None:
    custom_plugin_files: list[tuple[Path, str, str]] = []
    if custom_rules_path is not None:
        custom_plugin_files.append((custom_rules_path, "custom_file", "custom_file"))
    for path in custom_rules_dir_files:
        if custom_rules_path is not None and path == custom_rules_path:
            continue
        custom_plugin_files.append((path, f"custom_dir:{path.name}", "custom_dir"))

    for plugin_path, plugin_name, kind in custom_plugin_files:
        try:
            raw_data, source_text = _read_yaml_with_text(plugin_path)
            plugin_doc = _load_plugin_document_raw(
                raw_data,
                plugin_path.as_posix(),
                source_text,
                plugin_name,
                plugin_path.stem,
            )
            rules_in_file = len(plugin_doc.get("rules", []))
            stats["custom_file_count"] += rules_in_file
            if kind == "custom_dir":
                stats["custom_dir_rule_count"] += rules_in_file
            if not plugin_doc.get("enabled", True):
                continue
            skip_rule_ids = repo_shadowed_rule_ids.get(plugin_path.as_posix())
            collector.add(
                kind=kind,
                plugin_name=plugin_name,
                plugin_doc=plugin_doc,
                plugin_schema_version=str(
                    plugin_doc.get("schema_version", _SCHEMA_VERSION)
                ),
                plugin_path=plugin_path,
                skip_rule_ids=skip_rule_ids,
            )
        except yaml.YAMLError as exc:
            line_hint = None
            mark = getattr(exc, "problem_mark", None)
            if mark is not None:
                line_hint = int(mark.line) + 1
            if line_hint is not None:
                handle_error(
                    f"Failed to parse custom rule file '{plugin_path}': "
                    f"line {line_hint}: {exc}"
                )
            else:
                handle_error(f"Failed to parse custom rule file '{plugin_path}': {exc}")
        except Exception as exc:
            handle_error(f"Failed to load custom rule file '{plugin_path}': {exc}")


def _compile_plugin_entries(
    plugin_entries: list[dict[str, Any]],
    stats: dict[str, Any],
    handle_error: Any,
) -> tuple[dict[str, RuleDefinition], list[dict[str, Any]]]:
    rules_by_id: dict[str, RuleDefinition] = {}
    ordered_entries, cycle_issues = _topological_plugin_order(plugin_entries)
    for entry in ordered_entries:
        plugin_doc = entry["plugin_doc"]
        plugin_name = entry["plugin_name"]
        plugin_schema_version = entry["schema_version"]
        plugin_bidirectional = bool(plugin_doc.get("bidirectional", False))
        skip_rule_ids = entry["skip_rule_ids"]
        kind = entry["kind"]
        plugin_path = entry["path"]
        alias_name = entry["alias_name"]
        for raw_rule in plugin_doc.get("rules", []):
            try:
                if (
                    skip_rule_ids
                    and isinstance(raw_rule, dict)
                    and str(raw_rule.get("rule_id") or "").strip() in skip_rule_ids
                ):
                    continue
                compiled = _rule_from_plugin_rule(
                    plugin_name,
                    raw_rule,
                    schema_version=plugin_schema_version,
                    plugin_bidirectional=plugin_bidirectional,
                )
                _register_rule(rules_by_id, compiled, stats)
            except Exception as exc:
                rule_label = (
                    str(raw_rule.get("rule_id") or "?")
                    if isinstance(raw_rule, dict)
                    else "?"
                )
                if kind == "builtin":
                    handle_error(
                        f"Invalid built-in plugin '{alias_name}': "
                        f"rule '{rule_label}': {exc}"
                    )
                elif kind == "inline":
                    handle_error(
                        f"Invalid inline custom rules: rule '{rule_label}': {exc}"
                    )
                else:
                    handle_error(
                        f"Failed to load custom rule file '{plugin_path}': "
                        f"rule '{rule_label}': {exc}"
                    )
    return rules_by_id, cycle_issues


def _filter_effective_rules(
    rules_by_id: dict[str, RuleDefinition],
    disabled_rules: set[str],
    stats: dict[str, Any],
) -> list[RuleDefinition]:
    effective_rules: list[RuleDefinition] = []
    for rule in _sort_rules_canonical(rules_by_id.values()):
        if not rule.enabled:
            stats["rules_disabled"] += 1
            continue
        if rule.rule_id in disabled_rules:
            stats["rules_disabled"] += 1
            continue
        effective_rules.append(rule)
    stats["rules_loaded"] = len(effective_rules)
    return effective_rules


def _record_load_diagnostics(
    effective_rules: list[RuleDefinition],
    collector: _PluginEntryCollector,
    cycle_issues: list[dict[str, Any]],
    stats: dict[str, Any],
    strict_validation: bool,
    log: Any,
) -> None:
    dependency_issues = _detect_dependency_issues(
        collector.dependencies,
        loaded_plugins=set(collector.versions.keys()),
        cycle_issues=cycle_issues,
    )
    conflict_warnings = _detect_rule_conflicts(effective_rules)

    stats["plugin_files"] = dict(sorted(collector.plugin_files.items()))
    stats["plugin_versions"] = dict(sorted(collector.versions.items()))
    stats["plugin_schema_versions"] = dict(sorted(collector.schema_versions.items()))
    stats["dependency_issues"] = dependency_issues
    stats["conflict_warnings"] = conflict_warnings

    for issue in dependency_issues:
        if issue.get("cycle"):
            msg = "plugin dependency cycle: " + " -> ".join(issue.get("cycle"))
        else:
            msg = (
                f"plugin dependency issue: {issue.get('plugin')} -> "
                f"{issue.get('missing')}"
            )
        if strict_validation:
            stats["errors"].append(msg)
        else:
            log.warning("bsg_plugin_dependency_issue", **issue)

    if strict_validation and conflict_warnings:
        for warning in conflict_warnings:
            stats["errors"].append(
                f"conflict: rules {warning['rule_a']} and {warning['rule_b']} overlap "
                f"on {warning['overlap']}"
            )


def _build_cache_payload(
    *,
    config_fingerprint: str,
    source_hashes: dict[str, str],
    effective_rules: list[RuleDefinition],
    stats: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": _CACHE_SCHEMA_VERSION,
        "config_fingerprint": config_fingerprint,
        "source_hashes": source_hashes,
        "rules": [rule.to_cache_dict() for rule in effective_rules],
        "load_stats": {
            "enabled": stats.get("enabled", False),
            "builtin_plugins_requested": stats.get("builtin_plugins_requested", 0),
            "builtin_plugins_loaded": stats.get("builtin_plugins_loaded", 0),
            "rules_loaded": stats.get("rules_loaded", 0),
            "rules_disabled": stats.get("rules_disabled", 0),
            "custom_inline_count": stats.get("custom_inline_count", 0),
            "custom_file_count": stats.get("custom_file_count", 0),
            "custom_dir_files": stats.get("custom_dir_files", 0),
            "custom_dir_rule_count": stats.get("custom_dir_rule_count", 0),
            "overrides_applied": stats.get("overrides_applied", 0),
            "shadowed_rules": list(stats.get("shadowed_rules", [])),
            "errors": list(stats.get("errors", [])),
            "plugin_versions": dict(stats.get("plugin_versions", {})),
            "plugin_schema_versions": dict(stats.get("plugin_schema_versions", {})),
            "plugin_files": dict(stats.get("plugin_files", {})),
            "dependency_issues": list(stats.get("dependency_issues", [])),
            "conflict_warnings": list(stats.get("conflict_warnings", [])),
        },
    }


def load_effective_rules(
    rules_config: dict[str, Any] | None,
    root_path: Path,
    logger: Any | None = None,
    quiet: bool = False,
) -> tuple[list[RuleDefinition], dict[str, Any]]:
    """Load, validate, and cache enabled built-in and custom rules.

    Args:
        quiet: When True, suppress info-level plugin discovery logging
               (used in worker processes to avoid log spam).
    """

    log = logger or _LOGGER
    cfg = rules_config or {}
    enabled = bool(cfg.get("enabled", False))
    strict_validation = bool(cfg.get("strict_validation", False))
    cache_path = facade_callable("_rules_cache_path", _rules_cache_path)(root_path)
    stats = _initial_load_stats(enabled, cache_path)
    if not enabled:
        return [], stats

    disabled_rules = {
        str(name).strip().lower()
        for name in (cfg.get("disabled_rules") or [])
        if str(name).strip()
    }
    handle_error = _make_error_handler(
        stats,
        strict_validation,
        log,
        "bsg_rule_validation_error",
    )
    selected_plugins = _select_builtin_plugins(cfg, log, stats, handle_error, quiet)
    (
        custom_rules_path,
        custom_rules_dir_files,
        repo_shadowed_rule_ids,
    ) = _resolve_custom_sources(cfg, root_path, log, handle_error)
    stats["custom_dir_files"] = len(custom_rules_dir_files)

    source_hashes = _compute_source_hashes(
        builtin_plugin_paths=[item[2] for item in selected_plugins],
        custom_rules_path=custom_rules_path,
        custom_rules_dir_files=custom_rules_dir_files,
    )
    config_fingerprint = _rules_config_fingerprint(cfg, source_hashes)
    stats["rules_fingerprint"] = config_fingerprint

    cache_payload = _read_cache(cache_path)
    if cache_payload is not None:
        if (
            cache_payload.get("config_fingerprint") == config_fingerprint
            and cache_payload.get("source_hashes") == source_hashes
        ):
            cached_rules = _load_rules_from_cache(cache_payload)
            cached_stats = cache_payload.get("load_stats")
            if isinstance(cached_stats, dict):
                stats.update({k: v for k, v in cached_stats.items() if k != "errors"})
                cached_errors = cached_stats.get("errors")
                if isinstance(cached_errors, list):
                    stats["errors"] = cached_errors
            stats["cache_hit"] = True
            stats["rules_loaded"] = len(cached_rules)
            return cached_rules, stats

    collector = _PluginEntryCollector()
    _load_builtin_entries(selected_plugins, collector, stats, handle_error)
    _load_inline_entries(cfg, collector, stats, handle_error)
    _load_custom_entries(
        custom_rules_path,
        custom_rules_dir_files,
        repo_shadowed_rule_ids,
        collector,
        stats,
        handle_error,
    )
    rules_by_id, cycle_issues = _compile_plugin_entries(
        collector.entries, stats, handle_error
    )
    rules_by_id = _apply_rule_overrides(
        rules_by_id=rules_by_id,
        overrides=cfg.get("plugins_overrides") or cfg.get("rule_overrides") or {},
        strict_validation=strict_validation,
        stats=stats,
        logger=log,
    )
    effective_rules = _filter_effective_rules(rules_by_id, disabled_rules, stats)
    _record_load_diagnostics(
        effective_rules,
        collector,
        cycle_issues,
        stats,
        strict_validation,
        log,
    )
    cache_to_store = _build_cache_payload(
        config_fingerprint=config_fingerprint,
        source_hashes=source_hashes,
        effective_rules=effective_rules,
        stats=stats,
    )
    try:
        facade_callable("_write_cache", _write_cache)(cache_path, cache_to_store)
    except Exception as exc:
        log.warning(
            "bsg_rule_cache_write_failed",
            cache_path=cache_path.as_posix(),
            error=str(exc),
        )
    return effective_rules, stats


def rules_fingerprint_for_config(
    rules_config: dict[str, Any] | None,
    root_path: Path,
) -> str:
    """Stable digest of the effective rules config + plugin source contents.

    Used to key AST cache variants: per-file rules stamp metadata onto
    entities before caching, so a changed rule set (plugin file edits,
    disabled_rules, builtin_plugins, plugins.overrides, custom_rules_dir
    contents) must produce a new variant or pre-rule entities resurface
    from cache.

    Returns "" when rules are disabled/absent or fingerprinting fails
    (callers treat "" as "no rules dimension in the variant").
    """
    if not rules_config or not bool(rules_config.get("enabled", False)):
        return ""
    try:
        loader = facade_callable("load_effective_rules", load_effective_rules)
        _, stats = loader(rules_config, Path(root_path), quiet=True)
    except Exception as exc:
        _LOGGER.debug(
            "rules_fingerprint_failed",
            root_path=str(root_path),
            error=str(exc),
        )
        return ""
    return str(stats.get("rules_fingerprint") or "")
