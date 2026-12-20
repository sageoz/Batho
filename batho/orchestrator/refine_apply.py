"""Application service for the refinement publication pipeline."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pyarrow.compute as pc
from batho.core.schemas import metadata_is_quarantined
from batho.utils.file_io import InterProcessLock
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="orchestrator.refine_apply")


def _default_validation_report() -> dict[str, Any]:
    return {"validated_files": 0, "passed": True, "errors": [], "warnings": []}


@dataclass
class RefineApplyOptions:
    root: Path
    dry_run: bool = False
    skip_plugins: bool = False
    skip_communities: bool = False
    selectivity: float | None = None
    decisions_path: Path | None = None
    source: str = "mcp"
    model: str = ""
    reader: Any = None


@dataclass
class RefineApplyResult:
    validation_report: dict[str, Any] = field(default_factory=_default_validation_report)
    plugins_report: dict[str, Any] = field(default_factory=lambda: {"applied": False})
    communities_report: dict[str, Any] = field(default_factory=lambda: {"applied": False})
    bundle_hash: str | None = None
    aborted: str | None = None
    error: str | None = None
    communities_failed: bool = False


def _quarantined_entity_ids(table: Any) -> set[str]:
    if table.num_rows == 0 or "metadata_json" not in table.schema.names:
        return set()
    meta_col = table.column("metadata_json")
    candidates = table.filter(
        pc.and_(
            pc.is_valid(meta_col),
            pc.match_substring_regex(meta_col, '"bsg\\.(noise|quarantined)"'),
        )
    )
    if candidates.num_rows == 0:
        return set()
    ids: set[str] = set()
    for eid, meta_str in zip(
        candidates.column("entity_id").to_pylist(),
        candidates.column("metadata_json").to_pylist(),
    ):
        try:
            meta = json.loads(meta_str)
        except (ValueError, TypeError) as exc:
            LOGGER.debug("refine_population_meta_parse_failed", error=str(exc))
            continue
        if metadata_is_quarantined(meta):
            ids.add(eid)
    return ids


def _validate_plugins(
    root: Path,
    options: RefineApplyOptions,
) -> dict[str, Any]:
    from batho.modules.enrich.plugin_validation import (
        validate_plugin_paths,
        validate_result_ok,
    )
    from batho.orchestrator.plugin_service import (
        default_plugins_dir,
        plugin_files_in_dir,
    )

    plugin_dir = default_plugins_dir(root)
    targets = plugin_files_in_dir(plugin_dir) if plugin_dir.is_dir() else []
    results: list[dict[str, Any]] = validate_plugin_paths(
        targets,
        root,
        selectivity_pct=float(options.selectivity) if options.selectivity else 10.0,
        sample_size=2000,
    )
    all_ok = all(validate_result_ok(r) for r in results)
    file_errors = []
    for r in results:
        if validate_result_ok(r):
            continue
        errs = [str(e) for e in (r.get("errors") or [])]
        gate = r.get("gate") or {}
        for gr in (gate.get("rules") or []):
            if gr.get("verdict") == "error":
                reasons = "; ".join(gr.get("reasons") or []) or "failed"
                errs.append(f"fixture gate — {gr.get('rule')}: {reasons}")
        if not errs:
            errs.append("validation failed (no detail reported — see structured_content.validation)")
        file_errors.append({"file": r.get("plugin_file", ""), "errors": errs})
    file_warnings = [
        {"file": r.get("plugin_file", ""), "warnings": r.get("warnings") or []}
        for r in results if r.get("warnings")
    ]
    for r in results:
        gate = r.get("gate") or {}
        gate_warns = [
            f"{gr.get('rule')}: {('; '.join(gr.get('reasons') or [])) or 'zero sampled hits'}"
            for gr in (gate.get("rules") or []) if gr.get("verdict") == "warn"
        ]
        if gate_warns:
            file_warnings.append({"file": r.get("plugin_file", ""), "warnings": gate_warns})
    return {
        "validated_files": len(results),
        "passed": all_ok,
        "errors": file_errors,
        "warnings": file_warnings,
    }


def _population_after(reader: Any, root: Path) -> dict[str, Any]:
    from batho.modules.enrich.gap_report import noise_sets

    av = reader.read_table("agent_views")
    quarantined_ids = _quarantined_entity_ids(av)
    root_str = str(root)
    file_by_id: dict[int, str] = {}
    for fpath, tr in reader.get_all_file_tracking().items():
        rel = fpath
        if rel.startswith(root_str):
            rel = rel[len(root_str) + 1:]
        file_by_id[int(tr.get("file_id", -1))] = rel
    try:
        noise_markers, noise_suffixes = noise_sets()
    except Exception as exc:
        LOGGER.warning("refine_population_noise_sets_failed", error=str(exc))
        noise_markers, noise_suffixes = (), ()

    def _is_noise_rel(rel: str | None) -> bool:
        r = (rel or "").replace("\\", "/")
        if any(m in r for m in noise_markers):
            return True
        return any(r.endswith(s) for s in noise_suffixes)

    pop: dict[str, Any] = {"total_entities": av.num_rows}
    domain_tagged = category_tagged = 0
    pending = first_party = noise_unq = 0
    fp_prefixes = ("batho.", "self.", "db.", "..models.")
    for r in av.to_pylist():
        raw_md = r.get("metadata_json")
        meta: dict[str, Any] = {}
        if raw_md:
            try:
                meta = json.loads(raw_md)
            except (ValueError, TypeError) as exc:
                LOGGER.debug("refine_population_row_meta_parse_failed", error=str(exc))
                meta = {}
        if meta.get("bsg.domain"):
            domain_tagged += 1
        if meta.get("bsg.category"):
            category_tagged += 1
        if r["entity_id"] in quarantined_ids:
            continue
        if (str(r.get("entity_type") or "").upper() == "EXTERNAL_SYMBOL"
                and meta.get("stub_resolution_state") == "pending"):
            pending += 1
            nm = str(r.get("name") or "")
            if any(nm.startswith(p) for p in fp_prefixes):
                first_party += 1
        if _is_noise_rel(file_by_id.get(int(r.get("file_id", -1)))):
            noise_unq += 1
    pop.update({
        "pending_stubs": pending,
        "pending_stubs_first_party_looking": first_party,
        "missing_domain": pop["total_entities"] - domain_tagged,
        "missing_category": pop["total_entities"] - category_tagged,
        "unquarantined_noise": noise_unq,
    })
    return pop


def _execute(
    options: RefineApplyOptions,
    root: Path,
    reader: Any,
) -> RefineApplyResult:
    from batho.orchestrator.communities_apply import (
        CommunitiesApplyOptions,
        run_communities_apply,
    )
    from batho.orchestrator.plugins_apply import (
        PluginsApplyOptions,
        run_plugins_apply,
    )

    dry_run = options.dry_run
    validation_report = _default_validation_report()
    plugins_report: dict[str, Any] = {"applied": False}
    communities_report: dict[str, Any] = {"applied": False}

    if not options.skip_plugins:
        validation_report = _validate_plugins(root, options)
        if not validation_report["passed"]:
            return RefineApplyResult(
                validation_report=validation_report,
                plugins_report=plugins_report,
                communities_report=communities_report,
                aborted="validation_failed",
            )

    if not options.skip_plugins:
        apply_result = run_plugins_apply(
            PluginsApplyOptions(root=root, dry_run=dry_run)
        )
        plugins_report = {
            "applied": apply_result.success and not dry_run,
            "dry_run": dry_run,
            "success": apply_result.success,
            "run_uuid": apply_result.run_uuid,
            "entities_updated": apply_result.entities_updated,
            "rules_applied": apply_result.rules_applied,
            "files_rewritten": apply_result.files_rewritten,
            "errors": apply_result.errors,
            "warnings": apply_result.warnings,
        }
        if not apply_result.success:
            return RefineApplyResult(
                validation_report=validation_report,
                plugins_report=plugins_report,
                communities_report=communities_report,
                aborted="plugins_apply_failed",
                error=apply_result.message,
            )
        if not dry_run:
            try:
                from batho.modules.agent_layer import APPLY_PUBLISHED_OP
                from batho.modules.agent_layer.journal import append_journal_entries
                from batho.orchestrator.refine_loop import scan_plugin_hashes

                published_hashes = scan_plugin_hashes(root)
                append_journal_entries(root, [{
                    "op": APPLY_PUBLISHED_OP,
                    "payload": {
                        "plugin_hashes": published_hashes,
                        "published_files": sorted(published_hashes),
                    },
                    "source_file": f"refine_apply ({options.source})",
                    "member_digest": None,
                    "member_ids": [],
                }])
                plugins_report["journaled"] = "apply_published"
            except Exception as exc:
                plugins_report["journaled"] = f"failed: {exc}"

            try:
                plugins_report["population_after"] = _population_after(reader, root)
                hits = dict(apply_result.rule_hits or {})
                ordered_hits = sorted(hits.items(), key=lambda kv: (-kv[1], kv[0]))
                plugins_report["rule_hits"] = [
                    {"rule_id": k, "hits": v} for k, v in ordered_hits[:50]
                ]
                if len(ordered_hits) > 50:
                    plugins_report["rule_hits_truncated"] = True
            except Exception as exc:
                plugins_report["population_after_error"] = str(exc)

    if not options.skip_communities:
        from batho.modules.agent_layer import decisions_dir
        from batho.modules.agent_layer.decision_fragments import collect_fragments

        dp = (
            options.decisions_path
            if options.decisions_path is not None
            else decisions_dir(root) / "decisions.json"
        )
        if dp.exists() or collect_fragments(root):
            ca = run_communities_apply(
                CommunitiesApplyOptions(
                    root=root,
                    decisions_path=dp,
                    dry_run=dry_run,
                    source=options.source,
                    model=options.model,
                )
            )
            status = ca.status
            communities_report = {
                "applied": status == "applied" and not dry_run,
                "dry_run": dry_run,
                "status": status,
                "decisions_path": str(dp),
            }
            if status in ("rejected", "locked"):
                communities_report["errors"] = ca.errors or ([ca.error] if ca.error else [])
            elif status in ("noop", "dry_run", "applied"):
                stats = ca.stats or {}
                communities_report.update({
                    "applied_entries": stats.get("applied", 0),
                    "already_applied": stats.get("already_applied", 0),
                    "skipped": stats.get("skipped", 0),
                    "fragments_merged": ca.fragments_merged,
                    "fragment_counts": ca.fragment_counts or {},
                    "stale": [
                        {"kind": o.get("kind"), "index": o.get("index"),
                         "reason": o.get("reason", "")}
                        for o in (stats.get("entry_outcomes") or [])
                        if o.get("outcome") == "stale"
                    ],
                    "errors": [],
                })
                if status == "dry_run":
                    communities_report["changed_rows"] = ca.changed_rows
            elif status == "invalid_decisions":
                communities_report["errors"] = [ca.error]
        else:
            communities_report = {
                "applied": False,
                "skipped": True,
                "reason": "no decisions file",
                "decisions_path": str(dp),
            }

    bundle_hash = None
    runs = reader.get_all_runs()
    if runs:
        cr_row = reader.get_run_artifacts(runs[-1].get("run_uuid") or "") or {}
        try:
            cr_raw = cr_row.get("community_review_json")
            cr = json.loads(cr_raw) if cr_raw else None
        except (ValueError, TypeError):
            cr = None
        bundle_hash = (cr or {}).get("bundle_hash")

    communities_failed = (
        not options.skip_communities
        and not dry_run
        and communities_report.get("status") not in (None, "applied", "noop")
    )
    return RefineApplyResult(
        validation_report=validation_report,
        plugins_report=plugins_report,
        communities_report=communities_report,
        bundle_hash=bundle_hash,
        communities_failed=communities_failed,
    )


def run_refine_apply(options: RefineApplyOptions) -> RefineApplyResult:
    """Run validation, plugin apply, and community apply under one live lock."""
    from batho.modules.storage.arrow_bundle.paths import (
        batho_lock_path,
        resolve_bundle_dir,
    )

    root = Path(options.root).resolve()
    reader = options.reader
    if reader is None:
        from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

        reader = BathoBundleReader(resolve_bundle_dir(root))

    if options.dry_run:
        return _execute(options, root, reader)

    lock_path = batho_lock_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = InterProcessLock(lock_path)
    try:
        lock.__enter__()
    except RuntimeError as exc:
        LOGGER.warning("refine_apply_lock_contended", error=str(exc))
        return RefineApplyResult(
            aborted="locked",
            error=str(exc),
            validation_report=_default_validation_report(),
            plugins_report={"applied": False},
            communities_report={"applied": False},
        )
    try:
        return _execute(options, root, reader)
    finally:
        lock.__exit__(None, None, None)
