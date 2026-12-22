"""batho_plugin/rule_discovery.py — plugin catalog, homes, aliases, state.

Discovers packaged core/external rule YAMLs, resolves deprecated config
aliases (warn-once), resolves plugin homes (agent layer / legacy fallbacks)
and task/lifecycle state, and provides plugin dependency ordering helpers.
"""

from __future__ import annotations

import heapq
import warnings
from copy import deepcopy
from functools import lru_cache
from collections import defaultdict
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

import yaml
from batho_plugin.rule_seam import facade_callable

from batho.utils.logging import get_logger
from batho.utils.path_sanitizer import sanitize_path

_LOGGER = get_logger(__name__, component="bsg_rules")


_PLUGIN_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "bsg_core": "graph_foundation",
        "bsg_graph_foundation": "graph_foundation",
        "bsg_file_categorization": "classification",
        "bsg_token_optimization": "token_optimization",
        "bsg_detection_foundation": "manifests",
        "bsg_detection_cicd": "cicd",
        "bsg_detection_cloud_providers": "cloud_providers",
        "bsg_detection_test_frameworks": "test_frameworks",
        "bsg_detection_cpp": "cpp",
        "bsg_detection_csharp": "csharp",
        "bsg_detection_dart": "dart",
        "bsg_detection_elixir": "elixir",
        "bsg_detection_kotlin": "kotlin",
        "bsg_detection_php": "php",
        "bsg_detection_ruby": "ruby",
        "bsg_detection_scala": "scala",
        "bsg_detection_swift": "swift",
        "bsg_framework_angular": "angular",
        "bsg_framework_django": "django",
        "bsg_framework_flask": "flask",
        "bsg_framework_nodejs": "nodejs",
        "bsg_framework_other": "other",
        "bsg_framework_python": "python",
        "bsg_framework_react": "react",
        "bsg_framework_vue": "vue",
        "bsg_bidirectional_foundation": "bidirectional_foundation",
        "bsg_api_contract_guardian": "api_contract_guardian",
        "bsg_auth_boundary_shield": "auth_boundary_shield",
        "bsg_dependency_blast_radius": "dependency_blast_radius",
        "bsg_hardcoded_secret_catcher": "hardcoded_secret_catcher",
        "bsg_iac_drift_sentinel": "iac_drift_sentinel",
        "bsg_nplus1_query_catcher": "nplus1_query_catcher",
        "bsg_reconstruction_interceptors": "reconstruction",
        "bsg_resource_leak_preventer": "resource_leak_preventer",
        "bsg_schema_migration_enforcer": "schema_migration_enforcer",
        "bsg_silent_failure_catcher": "silent_failure_catcher",
    }
)


_EDGE_ALIASES: Mapping[str, str] = MappingProxyType(
    {
        "INHERITS_FROM": "INHERITS",
    }
)


_DEPRECATED_ALIAS_WARNED: set[str] = set()


def _alias_or_warn(
    value: str,
    aliases: Mapping[str, str],
    *,
    kind: str,
) -> str:
    canonical = aliases.get(value)
    if canonical is None:
        return value
    if value not in _DEPRECATED_ALIAS_WARNED:
        _DEPRECATED_ALIAS_WARNED.add(value)
        warnings.warn(
            f"{kind} alias '{value}' is deprecated — use '{canonical}'. "
            "Aliases are removed in the next minor release (spec F5/T31).",
            DeprecationWarning,
            stacklevel=3,
        )
    return canonical


def _plugin_alias(name: str) -> str:
    return _alias_or_warn(name, _PLUGIN_ALIASES, kind="Plugin")


def _edge_alias(edge: str) -> str:
    return _alias_or_warn(edge, _EDGE_ALIASES, kind="Edge")


def _normalize_edge_name(edge: str) -> str:
    return _edge_alias(edge.upper())


_GENERATED_MARKER_KEY = "bsg.generated"


@lru_cache(maxsize=1024)
def _packaged_plugin_is_generated_for(path_str: str, mtime_ns: int, size: int) -> bool:
    """Stat-keyed cache for :func:`_packaged_plugin_is_generated`.

    Plugin discovery runs once per rule load and the packaged YAMLs are
    re-parsed every time; the guardrail verdict is a pure function of the
    file bytes, so it is keyed on (path, mtime, size) and reused.
    """
    return _packaged_plugin_is_generated_uncached(Path(path_str))


def _packaged_plugin_is_generated(path: Path) -> bool:
    """True when a packaged rule plugin carries ``bsg.generated: true``.

    Generated plugins are per-repo calibrate output — their only legitimate
    home is ``rules.custom_rules_dir``. Packaged packs (core/external) are
    product surface and must never ship them (plugin-pack-hygiene guardrail).

    The check parses the YAML and inspects ``rules[].actions.metadata`` plus
    top-level plugin metadata with strict ``is True`` identity — text
    scanning false-positived on comments (``false # ... true``) and
    false-negatived on YAML boolean variants (``yes``/``on``/``1``), quoted
    keys, and space-before-colon. Unreadable/unparseable files fail closed:
    treated as generated (rejected with a loud warning) rather than silently
    cataloged.
    """
    try:
        st = path.stat()
    except OSError:
        return _packaged_plugin_is_generated_uncached(path)
    return _packaged_plugin_is_generated_for(str(path), st.st_mtime_ns, st.st_size)


def _packaged_plugin_is_generated_uncached(path: Path) -> bool:
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        _LOGGER.warning(
            "packaged_plugin_unreadable",
            path=str(path),
            error=str(exc),
            reason="treating as generated (fail-closed)",
        )
        return True
    if not isinstance(doc, dict):
        return False
    metadata_sources: list[Any] = [doc.get("metadata")]
    for raw_rule in doc.get("rules") or []:
        if not isinstance(raw_rule, dict):
            continue
        actions = raw_rule.get("actions")
        if isinstance(actions, dict):
            metadata_sources.append(actions.get("metadata"))
    return any(
        isinstance(metadata, dict) and metadata.get(_GENERATED_MARKER_KEY) is True
        for metadata in metadata_sources
    )


def _discover_packaged_plugins(
    external_cfg: dict[str, Any] | None = None,
) -> dict[str, Path]:
    plugin_paths: dict[str, Path] = {}

    from batho_plugin.packs import _is_rule_plugin_file

    # T09/T10/T32: the SDK core pack carries every builtin v2 rule plugin
    # alongside the data packs (batho_plugin/core/**). Only files declaring a
    # bsg-plugin schema count — data packs share the tree and must not enter
    # the rule catalog.
    sdk_core = facade_callable("_sdk_core_dir", _sdk_core_dir)()
    if sdk_core is not None and sdk_core.exists():
        for ext in ("*.yaml", "*.yml"):
            for path in sorted(sdk_core.rglob(ext)):
                if not _is_rule_plugin_file(path):
                    continue
                if _packaged_plugin_is_generated(path):
                    _LOGGER.warning(
                        "packaged_generated_plugin_rejected",
                        path=str(path),
                        reason=(
                            "generated plugins are per-repo artifacts; they "
                            "are only valid in rules.custom_rules_dir"
                        ),
                    )
                    continue
                plugin_paths[path.stem] = path

    # T26: the external pack is opt-in — its rule plugins enter the catalog
    # only when plugins.external.enabled; `select` allowlists by stem.
    ext_cfg = external_cfg or {}
    if ext_cfg.get("enabled", False):
        try:
            from batho_plugin.external import discover_external_rule_files

            select = ext_cfg.get("select") or []
            for path in discover_external_rule_files(select=select):
                # T32: a stem already claimed by the core pack must not be
                # silently shadowed (spec §16.3 has core/bidirectional/
                # reconstruction.yaml vs external/interceptors/
                # reconstruction.yaml) — namespace the external key.
                stem = path.stem
                if _packaged_plugin_is_generated(path):
                    _LOGGER.warning(
                        "packaged_generated_plugin_rejected",
                        path=str(path),
                        reason=(
                            "generated plugins are per-repo artifacts; they "
                            "are only valid in rules.custom_rules_dir"
                        ),
                    )
                    continue
                plugin_paths[
                    stem if stem not in plugin_paths else f"external/{stem}"
                ] = path
        except ImportError as exc:
            # The external pack is opt-in — a broken/missing module while
            # enabled must surface, not silently yield zero external rules.
            _LOGGER.warning(
                "external_pack_import_failed",
                module="batho_plugin.external",
                error=str(exc),
            )
    return plugin_paths


def _sdk_core_dir() -> Path | None:
    """``batho_plugin/core/`` — the mandatory foundation pack's directory."""
    try:
        import batho_plugin.core as _core

        return Path(_core.__file__).resolve().parent
    except ImportError as exc:
        _LOGGER.warning("core_pack_dir_unavailable", error=str(exc))
        return None


def list_builtin_plugins() -> list[str]:
    discovered = set(_discover_packaged_plugins().keys())
    discovered.update(_PLUGIN_ALIASES.keys())
    return sorted(discovered)


def effective_rules_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Fold ``plugins.overrides`` into the rules config as ``plugins_overrides``.

    Single construction site for the merge — every rules consumer (serial
    ``_bsg_rules``, the parallel ``bsg_cfg_payload["rules"]`` passed to
    ``extract_and_emit_parallel``, and ``plugins_apply``'s narrowed config)
    must see the same effective config or the rules_fingerprint and loaded
    rule set silently diverge between paths.
    """
    rules_cfg = cfg.get("rules", {}) if isinstance(cfg, dict) else {}
    plugins_cfg = cfg.get("plugins", {}) if isinstance(cfg, dict) else {}
    if isinstance(rules_cfg, dict) and isinstance(plugins_cfg, dict):
        overrides = plugins_cfg.get("overrides")
        if overrides:
            rules_cfg = {**rules_cfg, "plugins_overrides": overrides}
        external = plugins_cfg.get("external")
        if isinstance(external, dict) and external:
            rules_cfg = {**rules_cfg, "plugins_external": external}
    return rules_cfg if isinstance(rules_cfg, dict) else {}


@lru_cache(maxsize=512)
def _read_yaml_with_text_cached(path_str: str, mtime_ns: int, size: int) -> tuple[Any, str]:
    """Stat-keyed cache for :func:`_read_yaml_with_text`.

    The parsed document is shared between loads of the same plugin file (a
    gate run loads the builtin set once per stage); callers may normalize
    the document in place, so each call gets its own deep copy.
    """
    text = Path(path_str).read_text(encoding="utf-8")
    return yaml.safe_load(text), text


def _read_yaml_with_text(path: Path) -> tuple[Any, str]:
    try:
        st = path.stat()
    except OSError:
        text = path.read_text(encoding="utf-8")
        return yaml.safe_load(text), text
    data, text = _read_yaml_with_text_cached(str(path), st.st_mtime_ns, st.st_size)
    return deepcopy(data), text


INACTIVE_PLUGIN_STATES = frozenset({"discarded", "retired"})
"""Terminal lifecycle states excluded from the effective ruleset.

``discarded`` — RB-1: a rejected trial candidate, flipped by the loop.
``retired`` — superseded by migration: the file's live rules were copied
verbatim (same rule_ids) into a replacement file, so unloading this one
produces zero stamp churn. Tombstones stay on disk as the audit trail;
they never load, never shadow, never validate as candidates.
"""


def _plugin_file_state(path: Path) -> str:
    """Declared lifecycle ``state`` of a plugin file (bsg-plugin.v2
    optional key, val_bpb spec RB-1). Unknown/unreadable ⇒ ``active``
    (fail-open for loading; a malformed file still fails validation loudly
    rather than being silently skipped)."""
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        _LOGGER.debug("plugin_file_state_unreadable", path=str(path), error=str(exc))
        return "active"
    if isinstance(doc, dict) and doc.get("state"):
        return str(doc["state"])
    return "active"


def _resolve_custom_rules_path(path_value: str, root_path: Path) -> Path:
    """Resolve a user-supplied custom rules path relative to the repo root.

    The result is routed through `sanitize_path` so that absolute paths,
    traversal, and other unsafe inputs are rejected before the file is read.
    """
    return sanitize_path(path_value, base_dir=root_path, allow_absolute=True)


def _effective_custom_rules_dir(
    dir_value: str,
    root_path: Path,
    logger: Any | None = None,
) -> Path:
    """Effective custom rules directory for a configured value.

    Single source of truth for the default-only legacy fallback (shared by
    runtime rule loading and `batho plugins validate`). The custom dir has
    historical homes, newest first: the agent-layer plugins dir
    (``.batho/agent/plugins`` — the current default), ``batho-plugins/``
    (the 2.0.x default), and the legacy ``.batho/plugins``. When the
    configured value — under ANY spelling of one of those homes — resolves
    to a home that is absent, fall back to the NEXT home in the chain that
    exists, so upgrading repositories keep loading their rules. Explicitly
    configured paths outside the chain never fall back.
    """
    log = logger or _LOGGER
    resolved = _resolve_custom_rules_path(str(dir_value), root_path)
    if not resolved.exists():
        chain = [
            _agent_plugins_dir_for(root_path),
            (root_path / "batho-plugins").resolve(),
            (root_path / ".batho" / "plugins").resolve(),
        ]
        for index, home in enumerate(chain):
            if resolved.resolve() == home:
                for legacy in chain[index + 1 :]:
                    if legacy.is_dir():
                        log.warning(
                            "legacy_custom_rules_dir_fallback",
                            legacy=str(legacy),
                            current=str(resolved),
                        )
                        return legacy
                break
    return resolved


def _agent_plugins_dir_for(root_path: Path) -> Path:
    """Default agent-layer plugins dir for a root (layout-independent).

    Resolves through the agent layer so a custom ``paths.artifact_dir``
    layout moves the default home with it; falls back to the literal
    default-layout path when the bundle layout cannot be resolved.
    """
    try:
        from batho.modules.agent_layer import plugins_dir as _plugins_dir

        return _plugins_dir(root_path).resolve()
    except Exception as exc:
        _LOGGER.debug(
            "agent_plugins_dir_fallback",
            root_path=str(root_path),
            error=str(exc),
        )
        return (root_path / ".batho" / "agent" / "plugins").resolve()


def _topological_plugin_order(
    entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Stable topological order over plugin entries by declared plugin_id.

    Dependencies are plugin_ids from ``depends_on``. Missing dependencies add
    no edge (reported separately). Cyclic components are appended in original
    deterministic order so their rules still load/validate in lenient mode.
    """
    id_to_indices: dict[str, list[int]] = defaultdict(list)
    for index, entry in enumerate(entries):
        id_to_indices[str(entry["plugin_id"])].append(index)
    n = len(entries)
    dependencies: dict[int, set[int]] = {i: set() for i in range(n)}
    dependents: dict[int, set[int]] = defaultdict(set)
    for index, entry in enumerate(entries):
        for dep in entry.get("deps") or []:
            for target_index in id_to_indices.get(str(dep), ()):
                # Self-dependency is a cycle; keep the edge so cycle detection
                # sees it, but never let it block compiling the plugin.
                if target_index != index:
                    dependencies[index].add(target_index)
                    dependents[target_index].add(index)
    indegree = {i: len(dependencies[i]) for i in range(n)}
    import heapq

    ready = [i for i in range(n) if indegree[i] == 0]
    heapq.heapify(ready)
    ordered_indices: list[int] = []
    while ready:
        current = heapq.heappop(ready)
        ordered_indices.append(current)
        for dependent in sorted(dependents.get(current, ())):
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(ready, dependent)

    remaining = [i for i in range(n) if i not in set(ordered_indices)]
    cycle_issues: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if str(entry["plugin_id"]) in (entry.get("deps") or []):
            pid = str(entry["plugin_id"])
            cycle_issues.append(
                {
                    "plugin": pid,
                    "cycle": [pid],
                    "resolution": "remove the self-dependency from depends_on",
                }
            )
    # Deterministic SCC decomposition (Tarjan) over remaining cyclic nodes.
    index_counter = [0]
    stack: list[int] = []
    on_stack: set[int] = set()
    indices: dict[int, int] = {}
    lowlinks: dict[int, int] = {}

    def _strongconnect(v: int) -> None:
        indices[v] = index_counter[0]
        lowlinks[v] = index_counter[0]
        index_counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(dependencies.get(v, ())):
            if w not in remaining_set:
                continue
            if w not in indices:
                _strongconnect(w)
                lowlinks[v] = min(lowlinks[v], lowlinks[w])
            elif w in on_stack:
                lowlinks[v] = min(lowlinks[v], indices[w])
        if lowlinks[v] == indices[v]:
            component: list[int] = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                component.append(w)
                if w == v:
                    break
            # Only cycles (size > 1) or explicit self-dependencies.
            if len(component) > 1:
                ids = sorted({str(entries[i]["plugin_id"]) for i in component})
                cycle_issues.append(
                    {
                        "plugin": ids[0],
                        "cycle": ids,
                        "resolution": "remove or break the depends_on cycle",
                    }
                )

    remaining_set = set(remaining)
    for node in sorted(remaining):
        if node in remaining_set and node not in indices:
            _strongconnect(node)
    cycle_issues.sort(
        key=lambda item: (item.get("plugin", ""), tuple(item.get("cycle", [])))
    )
    ordered = [entries[i] for i in ordered_indices] + [entries[i] for i in remaining]
    return ordered, cycle_issues


def _detect_dependency_issues(
    plugin_dependencies: dict[str, list[str]],
    loaded_plugins: set[str],
    cycle_issues: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Identify missing and cyclic plugin dependencies.

    Missing issues carry keys: plugin, missing, resolution. Cycle issues carry
    keys: plugin, cycle, resolution.
    """
    issues: list[dict[str, Any]] = []
    for plugin_id, deps in sorted(plugin_dependencies.items()):
        for dep in deps:
            if dep not in loaded_plugins:
                issues.append(
                    {
                        "plugin": plugin_id,
                        "missing": dep,
                        "resolution": (
                            f"add plugin_id '{dep}' (or enable its plugin) in "
                            "rules.builtin_plugins / custom plugin sources"
                        ),
                    }
                )
    if cycle_issues:
        issues.extend(cycle_issues)
    return issues


def _rule_ids_by_plugin_file(paths: list[Path]) -> dict[str, Path]:
    """Map rule_id → declaring file for a plugin home's YAMLs (cheap scan).

    Drives dual-home rule-id precedence (spec-03 A4). Tolerant by design:
    unparseable files contribute no ids here — the main loader surfaces
    their errors when it compiles them.
    """
    ids: dict[str, Path] = {}
    for path in sorted(paths, key=lambda item: item.as_posix()):
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception as exc:
            _LOGGER.debug(
                "plugin_rule_id_scan_unreadable",
                path=str(path),
                error=str(exc),
            )
            continue
        if not isinstance(doc, dict):
            continue
        if str(doc.get("state") or "active") in INACTIVE_PLUGIN_STATES:
            continue
        for raw_rule in doc.get("rules") or []:
            if not isinstance(raw_rule, dict):
                continue
            rule_id = str(raw_rule.get("rule_id") or "").strip()
            if rule_id and rule_id not in ids:
                ids[rule_id] = path
    return ids
