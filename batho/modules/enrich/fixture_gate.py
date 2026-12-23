"""Plugin fixture gate — stage-2 acceptance for `batho plugins validate`.

Loads a deterministic sample of real entities from the built artifact, applies
the candidate rules via `apply_rule_plugins(trace=True)`, and verifies each
rule:
  - hit signal: zero hits is a WARNING (sparse-target false-negative mode —
    strided sampling can miss clustered targets; escalate --entities-sample),
    not a hard failure
  - selectivity: hits < selectivity% of sampled entities
  - non-empty metadata delta (beyond the bsg.rules stamp)
Plus: no conflicts against the effective builtin rule set.

`load_gate_sample_graph` and `load_gate_builtins` are exposed so callers
validating many plugin files (e.g. `batho plugins validate` over a directory)
can build the expensive inputs once and share them via `fixture_gate`'s
`sample_graph`/`builtin_rules` parameters.
"""

from __future__ import annotations

import os
import tempfile
import threading
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="enrich_fixture_gate")

_RULE_ENGINE_LOCK = threading.RLock()


def _require_rule_engine_attr(name: str) -> Any:
    """Resolve a rule-engine facade helper, failing loudly on API drift."""
    from batho_plugin import rule_engine

    attr = getattr(rule_engine, name, None)
    if attr is None:
        raise RuntimeError(
            f"rule_engine private API drifted: missing facade attribute {name!r}"
        )
    return attr


def _candidate_rules_config(plugin_path: Path) -> dict:
    return {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": [],
        "custom_rules_path": str(plugin_path),
        "custom_rules_dir": "",
        "custom_rules_inline": [],
    }


def _inline_rules_config() -> dict:
    return {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": [],
        "custom_rules_path": None,
        "custom_rules_dir": "",
        "custom_rules_inline": [],
    }


@contextmanager
def _rule_engine_guard(*, write_cache: bool, preloaded_rules=None):
    """Run rule-engine calls without touching the on-disk rules cache.

    ``preloaded_rules`` (content mode) replaces ``load_effective_rules`` for
    the duration of the guard so ``apply_rule_plugins`` evaluates the rules
    compiled directly from inline content — path and content modes therefore
    execute the identical engine while content mode performs zero writes.
    """
    if write_cache and preloaded_rules is None:
        yield
        return

    from batho_plugin import rule_engine

    with _RULE_ENGINE_LOCK:
        orig_load = _require_rule_engine_attr("load_effective_rules")
        orig_write = getattr(rule_engine, "_write_cache", None)
        orig_cache_path = getattr(rule_engine, "_rules_cache_path", None)
        if not write_cache and (orig_write is None or orig_cache_path is None):
            raise RuntimeError(
                "rule_engine private API drifted: missing "
                "_write_cache/_rules_cache_path cache guard attributes"
            )
        disabled_cache_path = (
            Path(tempfile.gettempdir())
            / f"batho-disabled-rules-cache-{os.getpid()}"
            / "rules_cache.bin"
        )
        try:
            if preloaded_rules is not None:
                preloaded = list(preloaded_rules)

                def _load_preloaded(
                    rules_config=None,
                    root_path=None,
                    logger=None,
                    quiet=False,
                ):
                    return list(preloaded), {
                        "enabled": True,
                        "cache_hit": False,
                        "rules_loaded": len(preloaded),
                        "errors": [],
                    }

                rule_engine.load_effective_rules = _load_preloaded
            if not write_cache:
                if orig_write is None or orig_cache_path is None:
                    raise RuntimeError(
                        "rule_engine private API drifted: missing "
                        "_write_cache/_rules_cache_path cache guard attributes"
                    )

                def _noop_write_cache(cache_path, payload):
                    return None

                def _disabled_cache_path(root_path):
                    return disabled_cache_path

                rule_engine._write_cache = _noop_write_cache
                rule_engine._rules_cache_path = _disabled_cache_path
            yield
        finally:
            rule_engine.load_effective_rules = orig_load
            if not write_cache:
                if orig_write is not None:
                    rule_engine._write_cache = orig_write
                if orig_cache_path is not None:
                    rule_engine._rules_cache_path = orig_cache_path


def _failure_result(
    errors: list[str],
    selectivity_pct: float,
    *,
    sample_size: int = 0,
    plugin_class: str | None = None,
    load_errors: list[str] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "passed": False,
        "sample_size": int(sample_size),
        "selectivity_pct": float(selectivity_pct),
        "selectivity_passed": False,
        "rules": [],
        "candidate_conflicts": [],
        "errors": list(errors),
    }
    if plugin_class is not None:
        result["plugin_class"] = plugin_class
    if load_errors is not None:
        result["load_errors"] = list(load_errors)
    return result


_PINNED_VERSION_RE = None  # lazily compiled


def _candidate_plugin_meta(plugin_path: Path) -> dict:
    """Top-level plugin metadata the gate needs before rule evaluation.

    Reads only the header fields (``plugin_id``, ``version``, ``class``) —
    cheap yaml load; the full rule compile happens later via
    ``load_effective_rules``.
    """
    import yaml

    try:
        doc = yaml.safe_load(plugin_path.read_text(encoding="utf-8"))
    except Exception as exc:
        LOGGER.warning(
            "fixture_gate_plugin_meta_read_failed",
            filepath=plugin_path.as_posix(),
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return {}
    if not isinstance(doc, dict):
        return {}
    return doc


def _candidate_plugin_meta_from_content(content: str | dict[str, Any]) -> dict:
    """Top-level plugin metadata for inline content (header fields only)."""
    import yaml

    if isinstance(content, dict):
        return content
    if not isinstance(content, str):
        return {}
    try:
        doc = yaml.safe_load(content)
    except Exception:
        return {}
    return doc if isinstance(doc, dict) else {}


def _compile_candidate_content(
    content: str | dict[str, Any],
    source_name: str,
    root: Path,
) -> tuple[list, dict[str, Any]]:
    """Compile inline plugin content using the path-mode rule-loader semantics.

    Mirrors the custom-file branch of ``load_effective_rules`` (normalization,
    schema validation, rule compilation, name dedup, enabled filtering) while
    keeping the candidate plugin identity ``custom_file`` so conflict records
    match path mode, and without touching the filesystem or rules cache.
    """
    import yaml

    stats: dict[str, Any] = {
        "enabled": True,
        "cache_hit": False,
        "rules_loaded": 0,
        "custom_file_count": 0,
        "shadowed_rules": [],
        "errors": [],
    }
    try:
        from batho_plugin.rule_engine import rule_sort_key

        if isinstance(content, str):
            source_text = content
            raw_data = yaml.safe_load(source_text)
        elif isinstance(content, dict):
            source_text = ""
            raw_data = deepcopy(content)
        else:
            raise ValueError("Plugin content must be YAML text or a mapping")

        load_raw = _require_rule_engine_attr("_load_plugin_document_raw")
        default_schema_version = _require_rule_engine_attr("_SCHEMA_VERSION")
        rule_from_plugin_rule = _require_rule_engine_attr("_rule_from_plugin_rule")
        register_rule = _require_rule_engine_attr("_register_rule")

        plugin_stem = Path(source_name).stem or source_name
        plugin_doc = load_raw(
            raw_data,
            source_name,
            source_text,
            "custom_file",
            plugin_stem,
        )
        plugin_schema_version = str(
            plugin_doc.get("schema_version", default_schema_version)
        )
        rules_in_file = len(plugin_doc.get("rules", []))
        stats["custom_file_count"] = rules_in_file
        plugin_bidirectional = bool(plugin_doc.get("bidirectional", False))
        rules_by_id: dict[str, Any] = {}
        for raw_rule in plugin_doc.get("rules", []):
            compiled = rule_from_plugin_rule(
                "custom_file",
                raw_rule,
                schema_version=plugin_schema_version,
                plugin_bidirectional=plugin_bidirectional,
            )
            register_rule(rules_by_id, compiled, stats)
        effective_rules = []
        for rule in sorted(rules_by_id.values(), key=rule_sort_key):
            if not rule.enabled:
                continue
            effective_rules.append(rule)
        stats["rules_loaded"] = len(effective_rules)
        return effective_rules, stats
    except yaml.YAMLError as exc:
        line_hint = None
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            line_hint = int(mark.line) + 1
        if line_hint is not None:
            stats["errors"].append(
                f"Failed to parse custom rule file '{source_name}': "
                f"line {line_hint}: {exc}"
            )
        else:
            stats["errors"].append(
                f"Failed to parse custom rule file '{source_name}': {exc}"
            )
    except Exception as exc:
        stats["errors"].append(
            f"Failed to load custom rule file '{source_name}': {exc}"
        )
    return [], stats


def _pinned_version_ok(version: Any) -> bool:
    """``class: core`` requires a pinned semver (no latest/*/empty)."""
    global _PINNED_VERSION_RE
    if _PINNED_VERSION_RE is None:
        import re

        _PINNED_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
    return bool(_PINNED_VERSION_RE.match(str(version or "")))


def _golden_registry() -> dict:
    """Load the core-pack golden manifest (plugin_id → golden test entry)."""
    import json

    try:
        import batho_plugin.core as _core

        manifest = Path(_core.__file__).resolve().parent / "golden_manifest.json"
        if manifest.exists():
            data = json.loads(manifest.read_text(encoding="utf-8"))
            return data.get("plugins", {}) or {}
    except Exception:
        pass
    return {}


def _core_class_errors(plugin_meta: dict) -> list:
    """``class: core`` gate (spec §4.5): pinned version + golden registration.

    Returns a list of error strings (empty when the plugin is not core-class
    or all requirements pass). Core plugins are selectivity-cap exempt but
    not verification-exempt.
    """
    if str(plugin_meta.get("class") or "standard") != "core":
        return []
    errors = []
    plugin_id = str(plugin_meta.get("plugin_id") or "")
    version = plugin_meta.get("version")
    if not _pinned_version_ok(version):
        errors.append(f"class:core requires a pinned semver version, got {version!r}")
    if plugin_id not in _golden_registry():
        errors.append(
            f"class:core plugin '{plugin_id}' is not registered in the "
            "golden manifest (sdk/batho_plugin/core/golden_manifest.json)"
        )
    return errors


def load_gate_sample_graph(root: Path, sample_size: int = 2000):
    """Load the deterministic entity sample the fixture gate runs against.

    Returns ``(graph, error)`` — ``graph`` is an ``InMemoryGraph`` containing
    the evenly-strided entity/relationship sample, or ``None`` with a
    human-readable ``error`` string on failure. Artifact-load exceptions are
    converted into error strings so `plugins validate` exits cleanly instead
    of crashing on a corrupt or unreadable bundle.
    """
    from batho.modules.graph.builder.codegraph import InMemoryGraph
    from batho.modules.storage.arrow_bundle import resolve_bundle_dir
    from batho.modules.storage.arrow_bundle.bundle import BathoBundle
    from batho.orchestrator.shared import load_graph_from_artifact

    # Guard before BathoBundle construction — it eagerly mkdirs the artifact
    # dir; `plugins validate` shouldn't create .batho/ on a bare checkout.
    if not resolve_bundle_dir(root).exists():
        return None, "no artifact — run `batho build` first"

    db = BathoBundle(root)
    run_uuid = db.get_latest_run_id()
    if run_uuid is None:
        return None, "no artifact — run `batho build` first"
    run_internal_id = db.get_run_internal_id(run_uuid)
    try:
        graph, _views, _tracking, _eid_map = load_graph_from_artifact(
            db, run_internal_id, root, include_storage=False
        )
    except Exception as exc:
        return None, f"artifact load failed: {exc}"
    if not graph.entities:
        return None, "artifact contains no entities"

    # Deterministic sample: sorted ids, evenly strided.
    sorted_ids = sorted(graph.entities.keys())
    step = max(1, len(sorted_ids) // max(sample_size, 1))
    sample_ids = set(sorted_ids[::step][:sample_size])
    sample_entities = {eid: graph.entities[eid] for eid in sample_ids}
    sample_rels = [
        r
        for r in graph.relationships
        if r.source_id in sample_ids and r.target_id in sample_ids
    ]
    return (
        InMemoryGraph(entities=dict(sample_entities), relationships=list(sample_rels)),
        None,
    )


def _rule_writes_satisfied(rule, hit_eids: list[str], before_meta: dict) -> bool:
    """True when every hit entity already carries the rule's writes.

    Distinguishes "previously applied plugin" (idempotent re-apply — the
    metadata/tags are already present) from a genuine no-op on a clean
    artifact. Only ``actions.metadata`` and ``actions.add_usn_tags`` can be
    pre-verified this way; derivation actions can't be precomputed.
    """
    meta_writes = dict(rule.actions.metadata or {})
    tags = set(rule.actions.add_usn_tags or ())
    if not meta_writes and not tags:
        return False
    for eid in hit_eids:
        before = before_meta.get(eid) or {}
        if any(before.get(key) != value for key, value in meta_writes.items()):
            return False
        if tags and not tags.issubset(set(before.get("bsg.usn") or [])):
            return False
    return True


def load_gate_builtins(root: Path) -> list:
    """Load the effective builtin rule set for the candidate conflict check."""
    from batho_plugin.rule_engine import load_effective_rules

    builtin_cfg = {
        "enabled": True,
        "auto_load_all_plugins": True,
        "builtin_plugins": [],
        "custom_rules_path": None,
        "custom_rules_dir": "",
        "custom_rules_inline": [],
    }
    rules, _load_stats = load_effective_rules(builtin_cfg, root)
    return list(rules)


def fixture_gate(
    plugin_path: Path | None = None,
    root: Path | None = None,
    sample_size: int = 2000,
    selectivity_pct: float = 10.0,
    *,
    content: str | dict[str, Any] | None = None,
    source_name: str = "<inline>",
    sample_graph=None,
    builtin_rules=None,
    extra_candidate_rules=None,
    write_cache: bool = False,
) -> dict[str, Any]:
    """Apply candidate rules to a deterministic entity sample; per-rule verdicts.

    Path mode takes ``plugin_path``; inline mode takes ``content`` (YAML text
    or a parsed mapping) and ``source_name``. Both evaluate the identical
    compiled rules and produce matching verdicts/reasons/conflicts. Content
    mode never writes plugin files, artifact files, or the rules cache.

    ``sample_graph``/``builtin_rules`` may be precomputed via
    ``load_gate_sample_graph``/``load_gate_builtins`` so directory-wide
    validation loads the artifact and builtin rules once instead of per file.
    ``extra_candidate_rules`` carries the *other* candidate files' compiled
    rules in directory mode so the conflict stage also checks cross-file
    overlaps (ENR-06), not just builtin-vs-candidate.
    """
    from batho_plugin.rule_engine import (
        apply_rule_plugins,
        load_effective_rules,
        rule_sort_key,
    )

    from batho.modules.graph.builder.codegraph import InMemoryGraph

    detect_rule_conflicts = _require_rule_engine_attr("_detect_rule_conflicts")

    content_mode = content is not None
    if not content_mode and plugin_path is None:
        return _failure_result(
            ["fixture_gate requires plugin_path or content"], selectivity_pct
        )
    if root is None:
        root = plugin_path.resolve().parent if plugin_path is not None else Path(".")
    root = Path(root)
    if content_mode:
        write_cache = False

    if sample_graph is None:
        sample_graph, load_err = load_gate_sample_graph(root, sample_size)
        if load_err is not None:
            return _failure_result([load_err], selectivity_pct)
    total_sampled = max(len(sample_graph.entities), 1)

    # T20: plugin class gate (spec §4.5). class:core skips the selectivity
    # cap (load-bearing rules are intentionally broad) but must be version-
    # pinned and golden-test registered.
    if content_mode:
        plugin_meta = _candidate_plugin_meta_from_content(content)
    else:
        plugin_meta = _candidate_plugin_meta(plugin_path)
    plugin_class = str(plugin_meta.get("class") or "standard")
    # Per-file selectivity permit (bsg-plugin.v2 `selectivity_pct`): the cap
    # a file legitimately needs travels in the document — without it, every
    # re-validation of an already-accepted broad-population file fails the
    # default cap and blocks unrelated publications. Schema-validated range
    # (0, 50]; the clamp here is defensive for hand-edited/gate-only paths.
    file_permit = plugin_meta.get("selectivity_pct")
    if isinstance(file_permit, (int, float)) and not isinstance(file_permit, bool):
        permit = float(file_permit)
        if 0 < permit <= 50:
            selectivity_pct = permit
    core_errors = _core_class_errors(plugin_meta)
    if core_errors:
        return _failure_result(
            core_errors,
            selectivity_pct,
            sample_size=total_sampled,
            plugin_class=plugin_class,
        )

    # Work on a private copy — apply_rule_plugins mutates entity metadata
    # (and may append derived relationships) in place. Callers sharing one
    # sample across plugin files must still gate each file against the
    # pristine pre-apply state.
    sample_graph = InMemoryGraph(
        entities={eid: deepcopy(ent) for eid, ent in sample_graph.entities.items()},
        relationships=[deepcopy(r) for r in sample_graph.relationships],
    )

    if content_mode:
        rules, load_stats = _compile_candidate_content(content, source_name, root)
        rules_cfg = _inline_rules_config()
    else:
        rules_cfg = _candidate_rules_config(plugin_path)
        if write_cache:
            rules, load_stats = load_effective_rules(rules_cfg, root)
        else:
            with _rule_engine_guard(write_cache=False):
                rules, load_stats = load_effective_rules(rules_cfg, root)
    if not rules:
        return _failure_result(
            ["no rules compiled from plugin"],
            selectivity_pct,
            sample_size=total_sampled,
            plugin_class=plugin_class,
            load_errors=list(load_stats.get("errors") or []),
        )
    candidate_ids = {r.rule_id for r in rules}

    # Conflict check: builtin set + this file's rules + any sibling
    # candidates (directory mode). Intra-file overlaps are already surfaced
    # by stage-1 strict validation; here they dedupe harmlessly.
    if builtin_rules is None:
        if write_cache:
            builtin_rules = load_gate_builtins(root)
        else:
            with _rule_engine_guard(write_cache=False):
                builtin_rules = load_gate_builtins(root)
    conflicts_all = detect_rule_conflicts(
        list(builtin_rules) + list(rules) + list(extra_candidate_rules or [])
    )
    candidate_conflicts = [
        w
        for w in conflicts_all
        if w.get("rule_a") in candidate_ids or w.get("rule_b") in candidate_ids
    ]

    before_meta = {
        eid: dict(ent.metadata or {}) for eid, ent in sample_graph.entities.items()
    }
    if content_mode:
        with _rule_engine_guard(write_cache=False, preloaded_rules=rules):
            stats = apply_rule_plugins(
                graph=sample_graph,
                root_path=root,
                rules_config=rules_cfg,
                trace=True,
            )
    elif write_cache:
        stats = apply_rule_plugins(
            graph=sample_graph,
            root_path=root,
            rules_config=rules_cfg,
            trace=True,
        )
    else:
        with _rule_engine_guard(write_cache=False):
            stats = apply_rule_plugins(
                graph=sample_graph,
                root_path=root,
                rules_config=rules_cfg,
                trace=True,
            )

    rule_hits = stats.get("rule_hits") or {}
    total_sampled = max(len(sample_graph.entities), 1)
    rule_verdicts = []
    gate_pass = True
    selectivity_passed = True

    for rule in rules:
        name = rule.name
        rule_id = rule.rule_id
        hits = int(rule_hits.get(rule_id, 0))
        hit_pct = round(100 * hits / total_sampled, 2)

        # entities that gained this rule in bsg.rules
        hit_eids = [
            eid
            for eid, ent in sample_graph.entities.items()
            if rule_id in ((ent.metadata or {}).get("bsg.rules") or [])
        ]
        # metadata delta beyond the bsg.rules stamp
        delta_nonempty = (
            any(
                {
                    k: v
                    for k, v in (sample_graph.entities[eid].metadata or {}).items()
                    if k != "bsg.rules"
                }
                != {
                    k: v
                    for k, v in before_meta.get(eid, {}).items()
                    if k != "bsg.rules"
                }
                for eid in hit_eids
            )
            if hit_eids
            else False
        )

        reasons = []
        verdict = "pass"
        # class:core plugins are load-bearing engine rules: the artifact
        # sample is not their fixture corpus, so sample-based verdicts
        # (zero hits / selectivity / no-op idempotency) don't apply —
        # golden tests carry the behavioral gate (T30).
        core_class = plugin_class == "core"
        if hits == 0:
            if core_class:
                reasons.append(
                    "zero hits on sampled entities (core class — covered by golden tests)"
                )
            else:
                # Sparse-target false-negative mode: the evenly-strided
                # sample can miss a valid rule whose few real targets
                # cluster off-stride (demonstrated by the repo's own
                # noise_fixtures.yaml). Zero hits is a warning with an
                # escalation path, not a hard failure.
                verdict = "warn"
                reasons.append(
                    "zero hits on sampled entities — possibly a sparse-target "
                    "false negative (strided sampling misses rules whose few "
                    "targets cluster off-stride); escalate with "
                    "--entities-sample to confirm"
                )
        elif hit_pct >= selectivity_pct and not core_class:
            verdict = "fail"
            selectivity_passed = False
            reasons.append(
                f"selectivity breach: {hit_pct}% ≥ {selectivity_pct}% of sample"
            )
        if hits > 0 and not delta_nonempty:
            if hit_eids and _rule_writes_satisfied(rule, hit_eids, before_meta):
                reasons.append(
                    "idempotent: writes already present on sampled entities "
                    "(plugin previously applied)"
                )
            elif not core_class:
                verdict = "fail"
                reasons.append("no-op: hits produced no metadata/tag delta")
        if candidate_conflicts:
            for w in candidate_conflicts:
                if w.get("rule_a") == rule_id or w.get("rule_b") == rule_id:
                    verdict = "fail"
                    reasons.append(f"conflict: {w.get('overlap', w)}")
        if verdict == "fail":
            gate_pass = False

        rule_verdicts.append(
            {
                "rule": name,
                "rule_id": rule_id,
                "hits": int(hits),
                "hit_pct": float(hit_pct),
                "entities_matched": len(hit_eids),
                "delta_nonempty": delta_nonempty,
                "verdict": verdict,
                "reasons": reasons,
                "evidence": sorted(hit_eids)[:5],
            }
        )

    return {
        "passed": gate_pass,
        "plugin_class": plugin_class,
        "sample_size": int(total_sampled),
        "selectivity_pct": float(selectivity_pct),
        "selectivity_passed": selectivity_passed,
        "rules": rule_verdicts,
        "candidate_conflicts": candidate_conflicts,
        "errors": [],
    }


def _compile_candidate_batch(
    candidates: list[dict[str, Any]],
    root: Path,
    *,
    write_cache: bool,
) -> dict[Any, list]:
    """Compile gate candidates once in deterministic source order.

    Single implementation used by inline and path-mode validation. Path
    candidates are compiled through the real rule loader; inline candidates
    use ``_compile_candidate_content`` (same raw-schema validation semantics).
    Per-candidate failures are logged and yield an empty sibling rule set.
    """
    from batho_plugin.rule_engine import load_effective_rules, rule_sort_key

    ordered = sorted(
        candidates,
        key=lambda item: (
            str(item.get("source_name", "")),
            str(item.get("key", item.get("index", ""))),
        ),
    )
    compiled: dict[Any, list] = {}
    for entry in ordered:
        key = entry.get("key", entry.get("index"))
        try:
            if entry.get("content") is not None:
                rules, _stats = _compile_candidate_content(
                    entry["content"],
                    entry["source_name"],
                    Path(entry.get("root", root)),
                )
            else:
                path = Path(entry["path"])
                rules_cfg = _candidate_rules_config(path)
                if write_cache:
                    rules, _stats = load_effective_rules(
                        rules_cfg, Path(entry.get("root", root))
                    )
                else:
                    with _rule_engine_guard(write_cache=False):
                        rules, _stats = load_effective_rules(
                            rules_cfg, Path(entry.get("root", root))
                        )
            compiled[key] = sorted(rules, key=rule_sort_key)
        except Exception as exc:
            log_event = str(
                entry.get("log_event") or "fixture_gate_sibling_compile_failed"
            )
            payload: dict[str, Any] = {
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
            if entry.get("content") is not None:
                payload["source_name"] = str(entry.get("source_name", ""))
            else:
                payload["path"] = Path(entry["path"]).as_posix()
            LOGGER.warning(log_event, **payload)
            compiled[key] = []
    return compiled


def _ordered_candidate_rules(
    candidates: list[dict[str, Any]],
) -> dict[int, list]:
    """Compile inline gate candidates once, deterministically ordered."""
    return _compile_candidate_batch(
        [
            {
                "key": entry.get("index"),
                "index": entry.get("index"),
                "source_name": entry.get("source_name", ""),
                "content": entry.get("content"),
                "root": entry.get("root"),
                "log_event": "fixture_gate_sibling_compile_failed",
            }
            for entry in candidates
        ],
        Path(candidates[0]["root"]) if candidates else Path("."),
        write_cache=False,
    )


def run_fixture_gates_batch(
    candidates: list[dict[str, Any]],
    root: Path,
    sample_size: int,
    selectivity_pct: float,
    *,
    write_cache: bool = False,
) -> dict[Any, dict[str, Any]]:
    """Shared stage-2 batch runner for path and inline plugin validation.

    Loads the entity sample and builtin rules once, compiles sibling
    candidates once, and runs ``fixture_gate`` per candidate. ``candidates``
    entries carry ``key``, ``source_name`` and either ``path`` (path mode) or
    ``content`` (inline mode). Returns ``{key: gate_result}``.
    """
    root = Path(root)
    keys = [entry.get("key", entry.get("index")) for entry in candidates]
    try:
        sample_graph, load_err = load_gate_sample_graph(root, sample_size)
    except Exception as exc:
        sample_graph, load_err = None, f"artifact load failed: {exc}"

    gate_builtins = None
    if load_err is None:
        try:
            if write_cache:
                gate_builtins = load_gate_builtins(root)
            else:
                with _rule_engine_guard(write_cache=False):
                    gate_builtins = load_gate_builtins(root)
        except Exception as exc:
            load_err = f"builtin rules load failed: {exc}"

    if load_err is not None:
        return {key: _failure_result([load_err], selectivity_pct) for key in keys}

    compiled_siblings: dict[Any, list] = {}
    if len(candidates) > 1:
        compiled_siblings = _compile_candidate_batch(
            candidates, root, write_cache=write_cache
        )

    gates: dict[Any, dict[str, Any]] = {}
    for entry in candidates:
        key = entry.get("key", entry.get("index"))
        others: list = []
        if len(candidates) > 1:
            for other_entry in candidates:
                other_key = other_entry.get("key", other_entry.get("index"))
                if other_key == key:
                    continue
                others.extend(compiled_siblings.get(other_key, []))
        path_value = entry.get("path")
        content_value = entry.get("content")
        try:
            gates[key] = fixture_gate(
                Path(path_value) if path_value is not None else None,
                root,
                sample_size=sample_size,
                selectivity_pct=selectivity_pct,
                content=content_value if content_value is not None else None,
                source_name=str(entry.get("source_name", "<inline>")),
                sample_graph=sample_graph,
                builtin_rules=gate_builtins,
                extra_candidate_rules=others,
                write_cache=write_cache if content_value is None else False,
            )
        except Exception as exc:
            gates[key] = _failure_result(
                [f"fixture gate error: {exc}"], selectivity_pct
            )
    return gates


def validate_plugin_batch(
    files: list[tuple[str, str | dict[str, Any]]],
    root: Path,
    *,
    selectivity_pct: float = 10.0,
    sample_size: int = 2000,
    validate_fixtures: bool = True,
    write_cache: bool = False,
) -> list[dict[str, Any]]:
    """Validate inline plugin documents in one batch.

    Stage 1 runs ME-1 content validation with the CLI/``refine_apply``
    strict/lenient split (``valid`` from strict; gate eligibility from
    lenient). Stage 2 shares one sample-graph and builtin-rule load across all
    gate-eligible files and runs the inline fixture gate with ENR-06 sibling
    conflict checks. With ``validate_fixtures=False`` the sample graph is never
    loaded, per-file results report ``degraded: true`` and
    ``fixture_result: null`` (no ``gate`` key). Results preserve input order.
    """
    from batho_plugin.rule_engine import validate_plugin_content

    root = Path(root)
    entries: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    for index, (source_name, content) in enumerate(files):
        strict = validate_plugin_content(content, source_name=source_name, strict=True)
        if strict.get("valid"):
            gate_eligible = True
        else:
            lenient = validate_plugin_content(
                content, source_name=source_name, strict=False
            )
            gate_eligible = bool(lenient.get("valid"))
        results.append(strict)
        entries.append(
            {
                "index": index,
                "source_name": source_name,
                "content": content,
                "root": root,
                "result": strict,
                "gate_eligible": gate_eligible,
            }
        )

    if not validate_fixtures:
        for result in results:
            result["degraded"] = True
            result["fixture_result"] = None
        return results

    candidates = [entry for entry in entries if entry["gate_eligible"]]
    if not candidates:
        for result in results:
            result["degraded"] = False
            result["fixture_result"] = None
        return results

    batch_candidates = [
        {
            "key": entry["index"],
            "source_name": entry["source_name"],
            "content": entry["content"],
            "root": entry["root"],
            "log_event": "fixture_gate_sibling_compile_failed",
        }
        for entry in candidates
    ]
    gates = run_fixture_gates_batch(
        batch_candidates,
        root,
        sample_size,
        selectivity_pct,
        write_cache=write_cache,
    )

    eligible_indexes = {entry["index"] for entry in candidates}
    for entry in entries:
        result = entry["result"]
        if entry["index"] not in eligible_indexes:
            result["degraded"] = False
            result["fixture_result"] = None
            continue
        gate = gates.get(entry["index"])
        if gate is None:
            gate = _failure_result(
                ["fixture gate error: missing batch result"], selectivity_pct
            )
        result["gate"] = gate
        result["fixture_result"] = gate
        result["degraded"] = False
    return results
