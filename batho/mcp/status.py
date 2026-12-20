"""batho/mcp/status.py — health, coverage, and count-reconciliation helpers for batho_status.

PR-7 (task-44): reusable read-only helpers backing ``batho_status``'s additive
health blocks and reused by later Spec-02 merged tools. Every helper degrades
to ``unverifiable``/empty values when an artifact table is missing or
unreadable; nothing here writes to disk or raises on corrupt artifacts.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from batho.core.schemas import metadata_is_quarantined
from batho.mcp.metadata import parse_metadata
from batho.modules.storage.arrow_bundle.schemas import ALL_SCHEMAS
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.status")

RECONCILE_VIEW_TABLES: tuple[str, ...] = (
    "agent_views",
    "rels_views",
    "file_tracking",
)

KNOWN_BSG_KEYS: tuple[str, ...] = (
    "bsg.category",
    "bsg.domain",
    "bsg.generated",
    "bsg.index_id",
    "bsg.language",
    "bsg.noise",
    "bsg.quarantined",
    "bsg.rules",
    "bsg.service_tag",
    "bsg.usn",
)

def _is_missing_table(table: Any) -> bool:
    if table is None:
        return True
    schema = getattr(table, "schema", None)
    if schema is not None:
        return not list(getattr(schema, "names", ()) or ())
    return not hasattr(table, "num_rows")


def read_table_or_none(reader: Any, table_name: str) -> tuple[Any | None, str | None]:
    """Return (arrow_table, None) or (None, reason) — never raises."""
    if reader is None:
        return None, f"{table_name}: no reader"
    getter = getattr(reader, "read_table", None)
    if getter is None:
        return None, f"{table_name}: reader has no read_table"
    try:
        table = getter(table_name)
    except Exception as exc:
        LOGGER.warning(
            "status_table_unreadable", table=table_name, error=str(exc)
        )
        return None, f"{table_name}: unreadable"
    if _is_missing_table(table):
        return None, f"{table_name}: missing"
    return table, None


def table_rows(table: Any) -> list[dict[str, Any]]:
    try:
        rows = table.to_pylist()
    except Exception as exc:
        LOGGER.warning("status_rows_unreadable", error=str(exc))
        return []
    return rows if isinstance(rows, list) else []


def safe_manifest(reader: Any) -> dict[str, Any]:
    getter = getattr(reader, "get_manifest", None)
    if getter is None:
        return {}
    try:
        manifest = getter()
    except Exception as exc:
        LOGGER.warning("status_manifest_unreadable", error=str(exc))
        return {}
    return manifest if isinstance(manifest, dict) else {}


def artifact_identity(reader: Any) -> dict[str, Any]:
    """Return artifact schema version + generation (degraded on failure)."""
    manifest = safe_manifest(reader)
    schema_version = manifest.get("schema_version")
    if schema_version is not None and not isinstance(schema_version, str):
        schema_version = str(schema_version)
    generation_raw = manifest.get("generation", 0)
    try:
        generation = int(generation_raw)
    except (TypeError, ValueError):
        generation = 0
    return {
        "artifact_schema_version": schema_version,
        "generation": generation,
    }


def active_tables(reader: Any) -> list[dict[str, Any]]:
    """Row counts for artifact tables present in the active bundle, sorted."""
    manifest = safe_manifest(reader)
    active_files = manifest.get("active_files")
    manifest_names = (
        set(str(k) for k in active_files)
        if isinstance(active_files, dict)
        else set()
    )
    candidate_names = sorted(set(ALL_SCHEMAS) | manifest_names)
    out: list[dict[str, Any]] = []
    for table_name in candidate_names:
        table, error = read_table_or_none(reader, table_name)
        if error is not None:
            if table_name in manifest_names:
                out.append({
                    "table": table_name,
                    "error": "unreadable" if "unreadable" in error else "missing",
                })
            continue
        out.append({"table": table_name, "rows": int(table.num_rows)})
    return out


def _unique_entity_count(table: Any) -> int:
    """Count unique non-null entity_id values in an agent_views table."""
    try:
        rows = int(table.num_rows)
    except Exception:
        return 0
    if rows == 0:
        return 0
    schema_names = list(getattr(table.schema, "names", ()) or ())
    if "entity_id" not in schema_names:
        return rows
    try:
        import pyarrow.compute as pc

        value = pc.count_distinct(table.column("entity_id")).as_py()
        return int(value or 0)
    except Exception:
        try:
            seen = {
                value for value in table.column("entity_id").to_pylist()
                if value is not None
            }
            return len(seen)
        except Exception as exc:
            LOGGER.warning("status_unique_entity_count_failed", error=str(exc))
            return rows


def reconcile_counts(reader: Any) -> dict[str, Any]:
    """Reconcile latest completed run counts against active views.

    Semantics:
      - entities: run.entity_count is compared against the **unique**
        ``entity_id`` count in ``agent_views``. Precompiled extraction can
        preserve duplicate-named entity rows sharing one entity_id, so raw
        rows may exceed unique entities; duplicate rows are surfaced in
        ``details.agent_views.duplicate_rows`` without producing false drift.
      - relationships: run.rel_count is compared against the raw
        ``rels_views`` row count.
      - files: run.file_count is compared against the raw ``file_tracking``
        row count (includes synthetic tracking rows such as
        ``__external_symbols__``).

    ``views`` keeps the raw row counts for each view. ``details`` exposes
    both raw rows and the unique/duplicate entity breakdown. Returns
    ``status="ok"`` when deltas are zero, ``"drift"`` when they are not
    (the delta is surfaced, never zeroed), or ``"unverifiable"`` when the
    runs/views tables are missing, unreadable, and/or lack a completed run.
    """
    runs_table, runs_error = read_table_or_none(reader, "runs")

    views: dict[str, int | None] = {}
    view_tables: dict[str, Any] = {}
    view_errors: list[str] = []
    for table_name in RECONCILE_VIEW_TABLES:
        table, error = read_table_or_none(reader, table_name)
        if error is not None:
            views[table_name] = None
            view_errors.append(error)
        else:
            view_tables[table_name] = table
            views[table_name] = int(table.num_rows)

    agent_table = view_tables.get("agent_views")
    agent_unique: int | None = None
    agent_duplicates: int | None = None
    if agent_table is not None and views.get("agent_views") is not None:
        agent_unique = _unique_entity_count(agent_table)
        agent_duplicates = max(0, int(views["agent_views"]) - agent_unique)

    details: dict[str, Any] = {
        "agent_views": {
            "rows": views.get("agent_views"),
            "unique_entities": agent_unique,
            "duplicate_rows": agent_duplicates,
        },
        "rels_views": {"rows": views.get("rels_views")},
        "file_tracking": {"rows": views.get("file_tracking")},
    }

    runs_row: dict[str, Any] | None = None
    runs_row_error: str | None = runs_error
    if runs_table is not None:
        rows = table_rows(runs_table)
        schema_names = list(getattr(runs_table.schema, "names", ()) or ())
        if "status" in schema_names:
            completed = [
                row for row in rows
                if str(row.get("status") or "") == "completed"
            ]
        else:
            completed = rows
        if completed:
            row = completed[-1]
            runs_row = {
                "run_uuid": row.get("run_uuid"),
                "entity_count": row.get("entity_count"),
                "rel_count": row.get("rel_count"),
                "file_count": row.get("file_count"),
            }
        else:
            runs_row_error = "runs: no completed run"

    errors = [e for e in [runs_row_error, *view_errors] if e]
    if runs_row is None or view_errors:
        note = "cannot reconcile counts"
        if errors:
            note += ": " + "; ".join(errors)
        return {
            "status": "unverifiable",
            "runs_row": runs_row,
            "views": views,
            "details": details,
            "delta": None,
            "note": note,
        }

    entity_count = runs_row.get("entity_count")
    rel_count = runs_row.get("rel_count")
    file_count = runs_row.get("file_count")
    if not all(isinstance(v, int) for v in (entity_count, rel_count, file_count)):
        return {
            "status": "unverifiable",
            "runs_row": runs_row,
            "views": views,
            "details": details,
            "delta": None,
            "note": "cannot reconcile counts: latest completed run has non-integer counts",
        }

    effective_entities = (
        int(agent_unique) if agent_unique is not None else int(views["agent_views"])
    )
    delta = {
        "entities": effective_entities - entity_count,
        "relationships": int(views["rels_views"]) - rel_count,
        "files": int(views["file_tracking"]) - file_count,
    }
    is_drift = any(value != 0 for value in delta.values())
    if is_drift:
        note = (
            f"latest completed run {runs_row.get('run_uuid')} differs from active "
            f"views (entities {delta['entities']:+d}, relationships "
            f"{delta['relationships']:+d}, files {delta['files']:+d}); "
            "post-run enrichment or stale run counts — delta reported, not zeroed"
        )
        return {
            "status": "drift",
            "runs_row": runs_row,
            "views": views,
            "details": details,
            "delta": delta,
            "note": note,
        }
    note = (
        f"latest completed run {runs_row.get('run_uuid')} counts match active views "
        f"(entities={entity_count}, relationships={rel_count}, files={file_count})"
    )
    return {
        "status": "ok",
        "runs_row": runs_row,
        "views": views,
        "details": details,
        "delta": delta,
        "note": note,
    }


def _empty_metadata_coverage() -> dict[str, Any]:
    return {
        "rows_total": 0,
        "rows_scanned": 0,
        "keys": [],
        "coverage_pct": {},
        "gaps": {
            "missing_domain": 0,
            "missing_category": 0,
            "unquarantined_noise": 0,
            "pending_stubs": 0,
            "pending_stubs_unquarantined": 0,
        },
    }


def file_paths_by_id(reader: Any, root: str | Path | None) -> dict[int, str]:
    tracking: dict[str, Any] = {}
    getter = getattr(reader, "get_all_file_tracking", None)
    if getter is not None:
        try:
            result = getter()
            if isinstance(result, dict):
                tracking = result
        except Exception as exc:
            LOGGER.debug("status_file_tracking_unavailable", error=str(exc))
    if not tracking:
        table, error = read_table_or_none(reader, "file_tracking")
        if table is not None and error is None:
            for row in table_rows(table):
                path = row.get("file_path")
                if isinstance(path, str):
                    tracking[path] = row

    root_str = ""
    if root is not None:
        try:
            root_str = str(Path(root).resolve())
        except Exception:
            root_str = str(root)
    out: dict[int, str] = {}
    for file_path, row in tracking.items():
        if not isinstance(row, dict):
            continue
        path = str(file_path).replace("\\", "/")
        if root_str:
            normalized_root = root_str.replace("\\", "/")
            if path == normalized_root:
                path = ""
            elif path.startswith(normalized_root + "/"):
                path = path[len(normalized_root) + 1:]
        try:
            file_id = int(row.get("file_id", -1))
        except (TypeError, ValueError):
            continue
        out[file_id] = path
    return out


def _noise_matchers() -> tuple[tuple[str, ...], tuple[str, ...]]:
    try:
        from batho.modules.enrich.gap_report import noise_sets
        markers, suffixes = noise_sets()
        return tuple(sorted(markers)), tuple(sorted(suffixes))
    except Exception as exc:
        LOGGER.debug("status_noise_sets_unavailable", error=str(exc))
        return (), ()


def metadata_coverage(
    reader: Any,
    *,
    root: str | Path | None = None,
    include_quarantined: bool = False,
) -> dict[str, Any]:
    """Metadata coverage over non-quarantined agent_views rows by default.

    Mirrors ``profile_entities``'s default quarantine exclusion for key
    coverage and noise gaps. Pending stubs are counted over **all** rows
    regardless of quarantine so ``gaps.pending_stubs`` matches
    ``graph_overview.stub_states.pending``; the actionable non-quarantined
    subset is exposed as ``gaps.pending_stubs_unquarantined``.
    """
    table, error = read_table_or_none(reader, "agent_views")
    if table is None or error is not None:
        return _empty_metadata_coverage()

    rows = table_rows(table)
    rows_total = len(rows)
    file_paths = file_paths_by_id(reader, root)
    noise_markers, noise_suffixes = _noise_matchers()

    def _is_noise(file_id: Any) -> bool:
        try:
            rel = file_paths.get(int(file_id), "")
        except (TypeError, ValueError):
            rel = ""
        if not rel:
            return False
        normalized = rel.replace("\\", "/").lower()
        if any(marker in normalized for marker in noise_markers):
            return True
        return any(normalized.endswith(suffix) for suffix in noise_suffixes)

    rows_scanned = 0
    key_counts: dict[str, int] = {}
    domain_tagged = 0
    category_tagged = 0
    unquarantined_noise = 0
    pending_stubs = 0
    pending_stubs_unquarantined = 0

    for row in rows:
        meta = parse_metadata(row.get("metadata_json"))
        if meta.get("bsg.domain"):
            domain_tagged += 1
        if meta.get("bsg.category"):
            category_tagged += 1
        quarantined = metadata_is_quarantined(meta)
        entity_type = str(row.get("entity_type") or "").upper()
        entity_id = str(row.get("entity_id") or "")
        is_pending_stub = (
            meta.get("stub_resolution_state") == "pending"
            and (
                entity_id.startswith("unresolved:")
                or entity_type in {"EXTERNAL_SYMBOL", "UNRESOLVED"}
            )
        )
        if is_pending_stub:
            pending_stubs += 1
            if not quarantined:
                pending_stubs_unquarantined += 1
        if quarantined and not include_quarantined:
            continue
        rows_scanned += 1
        for key in meta:
            if isinstance(key, str) and key.startswith("bsg."):
                key_counts[key] = key_counts.get(key, 0) + 1
        if _is_noise(row.get("file_id")):
            unquarantined_noise += 1

    all_keys = sorted(set(KNOWN_BSG_KEYS) | set(key_counts))
    keys: list[dict[str, Any]] = []
    coverage_pct: dict[str, float] = {}
    for key in all_keys:
        count = key_counts.get(key, 0)
        pct = round(count / rows_scanned * 100, 1) if rows_scanned else 0.0
        keys.append({"key": key, "count": count, "coverage_pct": pct})
        coverage_pct[key] = pct

    return {
        "rows_total": rows_total,
        "rows_scanned": rows_scanned,
        "keys": keys,
        "coverage_pct": coverage_pct,
        "gaps": {
            "missing_domain": rows_total - domain_tagged,
            "missing_category": rows_total - category_tagged,
            "unquarantined_noise": unquarantined_noise,
            "pending_stubs": pending_stubs,
            "pending_stubs_unquarantined": pending_stubs_unquarantined,
        },
    }


def raw_refinement_config(root: Path) -> dict[str, Any]:
    try:
        import yaml

        cfg_path = root / "batho.yaml"
        if not cfg_path.exists():
            return {}
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        section = raw.get("refinement_loop") if isinstance(raw, dict) else None
        return dict(section) if isinstance(section, dict) else {}
    except Exception as exc:
        LOGGER.debug(
            "status_refinement_raw_config_unavailable",
            root=str(root),
            error=str(exc),
        )
        return {}


def refinement_status(root: str | Path | None) -> dict[str, Any]:
    """Refinement loop config echo + journal head (read-only, degrades)."""
    cfg: dict[str, Any] = {}
    if root is not None:
        try:
            from batho.core.config.loader import get_config_with_root

            raw = get_config_with_root(Path(root)).get("refinement_loop") or {}
            if hasattr(raw, "model_dump"):
                raw = raw.model_dump()
            if isinstance(raw, dict):
                cfg = dict(raw)
        except Exception as exc:
            LOGGER.warning(
                "status_refinement_config_unavailable",
                root=str(root),
                error=str(exc),
            )
            cfg = raw_refinement_config(Path(root))

    journal_head = 0
    if root is not None:
        try:
            from batho.modules.agent_layer import ATTEMPT_OP
            from batho.modules.agent_layer.journal import read_journal

            journal_head = sum(
                1 for entry in read_journal(Path(root))
                if entry.get("op") == ATTEMPT_OP
            )
        except Exception as exc:
            LOGGER.debug("status_journal_unavailable", root=str(root), error=str(exc))

    return {
        "enabled": bool(cfg.get("enabled", True)),
        "mode": str(cfg.get("mode") or "shadow"),
        "unattended_enabled": bool(cfg.get("unattended_enabled", False)),
        "journal_head": int(journal_head),
    }


def server_status(
    version: str,
    tool_count: int,
    transport: str = "stdio",
) -> dict[str, Any]:
    """Effective server block for batho_status."""
    try:
        count = int(tool_count)
    except (TypeError, ValueError):
        count = 0
    return {
        "version": str(version),
        "tool_count": count,
        "transport": str(transport or "stdio"),
    }
