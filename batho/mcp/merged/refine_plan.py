"""batho/mcp/merged/refine_plan.py — MT-10 merged read-only refinement plan tool.

Consolidates refinement loop control state, candidate detection (ME-4),
residual registry state (ME-5), gap samples, rule fitness, journal tails, and a
bounded community worklist into one deterministic read-only call.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.core.schemas import metadata_is_quarantined
from batho.mcp._support import (
    artifact_preflight_error,
    community_label,
    manifest_gen,
    resolve_repo_for_ctx,
    result_meta,
    safe_int,
    tool_meta,
    tool_output_schema,
)
from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, err
from batho.mcp.merged.communities import build_candidate_graph_view
from batho.mcp.metadata import parse_metadata
from batho.mcp.status import file_paths_by_id, read_table_or_none, table_rows
from batho.modules.agent_layer.residuals import read_residuals
from batho.orchestrator.plugin_service import plugin_file_state
from batho.orchestrator.refine_loop import candidate_state, scan_plugin_hashes
from batho.utils.logging import get_logger

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from batho.mcp.merged import MergedToolContext
    from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

from batho.modules.storage.arrow_bundle.paths import review_dir

LOGGER = get_logger(__name__, component="mcp.merged.refine_plan")

TOOL_NAMES: tuple[str, ...] = ("batho_refine_plan",)

ALL_SECTION_NAMES: tuple[str, ...] = (
    "summary",
    "gaps",
    "fitness",
    "journal",
    "candidates",
    "communities",
)
ALLOWED_SECTION_TOKENS: tuple[str, ...] = (*ALL_SECTION_NAMES, "all")

MAX_SAMPLE_LIMIT = 50
MAX_COMMUNITY_LIMIT = 200
DEFAULT_SAMPLE_LIMIT = 10
DEFAULT_COMMUNITY_LIMIT = 20
DEFAULT_BUDGET_MINUTES = 45.0
DEFAULT_STALL_THRESHOLD = 3
DEFAULT_MIN_DELTA = 0.005

KNOWN_GAP_KINDS: frozenset[str] = frozenset(
    {
        "noise_path_entities_not_quarantined",
        "unresolved_stub_density",
        "low_category_coverage",
        "generated_or_vendor_files_marked_source",
        "domain_taxonomy_missing",
    }
)

_FEASIBILITY_AXES: dict[str, tuple[str, float]] = {
    "noise_path_entities_not_quarantined": ("noise", 1.0),
    "generated_or_vendor_files_marked_source": ("miscat", 1.0),
    "low_category_coverage": ("taxonomy", 0.5),
    "domain_taxonomy_missing": ("taxonomy", 0.5),
}

_NOISE_PATH_NOTE = (
    "a path is a noise path when it contains any marker or ends with any suffix"
)
_UNRESOLVED_NOTE = (
    "diagnostic axis (stub) — trial-ineligible; publish via "
    "batho_refine_apply with evidence and record the residual"
)

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "artifact_generation": {"type": "integer"},
        "journal_head": {"type": "integer"},
        "plugin_hash": {"type": "string"},
        "bundle_hash": {"type": ["string", "null"]},
        "candidate_detection": {
            "type": "object",
            "properties": {
                "pending_files": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "pending_hashes": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                },
                "plugin_dir": {"type": "string"},
                "baseline_source": {
                    "type": "object",
                    "properties": {
                        "kind": {
                            "type": "string",
                            "enum": ["attempt", "apply_published", "none"],
                        },
                        "entry_id": {"type": "string"},
                        "attempt_id": {"type": "string"},
                        "recorded_at": {"type": "string"},
                        "hash_count": {"type": "integer"},
                    },
                    "required": ["kind", "hash_count"],
                    "additionalProperties": True,
                },
                "journal_available": {"type": "boolean"},
            },
            "required": [
                "pending_files",
                "baseline_source",
                "journal_available",
            ],
            "additionalProperties": True,
        },
        "journal_available": {"type": "boolean"},
        "budget": {
            "type": "object",
            "properties": {
                "spent_min": {"type": "number"},
                "budget_min": {"type": "number"},
                "usable_min": {"type": "number"},
                "remaining_min": {"type": "number"},
            },
            "required": [
                "spent_min",
                "budget_min",
                "usable_min",
                "remaining_min",
            ],
            "additionalProperties": True,
        },
        "stall": {
            "type": "object",
            "properties": {
                "stall_streak": {"type": "integer"},
                "stall_threshold": {"type": "integer"},
            },
            "required": ["stall_streak", "stall_threshold"],
            "additionalProperties": True,
        },
        "journal": {"type": "object"},
        "residual": {"type": "array", "items": {"type": "object"}},
        "residual_status": {
            "type": "object",
            "properties": {
                "present": {"type": "boolean"},
                "schema": {"type": ["string", "null"]},
                "warnings": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": ["present", "schema", "warnings"],
            "additionalProperties": True,
        },
        "artifact_sections_available": {"type": "boolean"},
        "scope_applied": {
            "type": "string",
            "enum": ["samples_and_populations", "samples_only"],
        },
        "sections": {
            "type": "object",
            "properties": {
                "summary": {"type": "object"},
                "gaps": {
                    "type": "object",
                    "properties": {
                        "gaps": {
                            "type": "array",
                            "items": {"type": "object"},
                        },
                        "count": {"type": "integer"},
                        "total_entities": {"type": "integer"},
                        "min_delta": {"type": "number"},
                        "samples_by_gap": {
                            "type": "object",
                            "additionalProperties": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                    },
                    "required": ["gaps", "count", "total_entities", "min_delta"],
                    "additionalProperties": True,
                },
                "fitness": {"type": "object"},
                "journal": {"type": "object"},
                "candidates": {"type": "object"},
                "communities": {"type": "object"},
            },
            "additionalProperties": True,
        },
        "meta": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "resolved_via": {"type": "string"},
                "artifact_generation": {"type": "integer"},
                "section": {"type": "string"},
                "sections": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "scope": {"type": ["object", "null"]},
                "scope_applied": {"type": "string"},
                "artifact_sections_available": {"type": "boolean"},
                "run_uuid": {"type": ["string", "null"]},
                "reported_run_uuid": {"type": ["string", "null"]},
            },
            "required": ["repo", "resolved_via", "artifact_generation"],
            "additionalProperties": True,
        },
    },
    "required": [
        "artifact_generation",
        "journal_head",
        "plugin_hash",
        "bundle_hash",
        "candidate_detection",
        "journal_available",
        "budget",
        "stall",
        "journal",
        "residual",
        "residual_status",
        "artifact_sections_available",
        "scope_applied",
        "sections",
        "meta",
    ],
    "additionalProperties": True,
}


def _load_json_dict(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _load_refinement_cfg(root: Path) -> dict[str, Any]:
    try:
        from batho.core.config.loader import get_config_with_root

        cfg = get_config_with_root(root).get("refinement_loop") or {}
        if hasattr(cfg, "model_dump"):
            cfg = cfg.model_dump()
        return dict(cfg) if isinstance(cfg, dict) else {}
    except Exception as exc:
        LOGGER.debug(
            "refine_plan_config_unavailable",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        try:
            from batho.mcp.status import raw_refinement_config

            return raw_refinement_config(root)
        except Exception:
            return {}


def _journal_entries(root: Path) -> list[dict[str, Any]]:
    try:
        from batho.modules.agent_layer.journal import read_journal

        entries = read_journal(root)
        return [entry for entry in entries if isinstance(entry, dict)]
    except Exception as exc:
        LOGGER.debug(
            "refine_plan_journal_unavailable",
            root=str(root),
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return []


def _canonical_plugin_hash(plugin_hashes: dict[str, str]) -> str:
    payload = json.dumps(
        sorted((str(name), str(digest)) for name, digest in plugin_hashes.items()),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _review_dir(root: Path) -> Path:
    return review_dir(root)


def _bundle_file(root: Path, name: str) -> list[dict[str, Any]] | None:
    path = _review_dir(root) / name
    if not path.is_file():
        return None
    out: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                out.append(parsed)
    except (OSError, ValueError, TypeError) as exc:
        LOGGER.debug(
            "refine_plan_bundle_file_unavailable",
            name=name,
            error_type=type(exc).__name__,
        )
        return None
    return out


def _parse_scope(scope: Any) -> dict[str, str] | None:
    if scope is None:
        return None
    if not isinstance(scope, dict):
        raise ValueError("scope must be an object with optional 'dir' and 'file' keys")
    unknown = sorted(key for key in scope if key not in {"dir", "file"})
    if unknown:
        raise ValueError(
            f"Unknown scope keys: {unknown}. Allowed scope keys: ['dir', 'file']"
        )
    normalized: dict[str, str] = {}
    for key in ("dir", "file"):
        raw = scope.get(key)
        if raw is None:
            continue
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"scope.{key} must be a non-empty string")
        if "\x00" in raw:
            raise ValueError(f"scope.{key} contains a NUL byte")
        value = raw.strip().replace("\\", "/")
        while value.startswith("./"):
            value = value[2:]
        if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
            raise ValueError(f"scope.{key} must be repo-relative")
        parts = [part for part in value.split("/") if part not in ("", ".")]
        if any(part == ".." for part in parts):
            raise ValueError(f"scope.{key} must not contain '..'")
        normalized[key] = "/".join(parts)
        if not normalized[key]:
            if key == "dir":
                normalized[key] = ""
            else:
                raise ValueError("scope.file must be a non-empty path")
    if not normalized:
        return None
    if normalized.get("dir") == "" and "dir" in normalized:
        normalized.pop("dir")
    return normalized or None


def _scope_matches(rel_path: str | None, scope: dict[str, str] | None) -> bool:
    if scope is None:
        return True
    if not rel_path:
        return False
    path = str(rel_path).replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    wanted_file = scope.get("file")
    if wanted_file is not None and path != wanted_file:
        return False
    wanted_dir = scope.get("dir")
    if wanted_dir is not None:
        prefix = wanted_dir.rstrip("/")
        if prefix and not (path == prefix or path.startswith(prefix + "/")):
            return False
    return True


def _relative_from_root(path_value: str, root: Path) -> str:
    normalized = str(path_value).replace("\\", "/")
    root_norm = str(root).replace("\\", "/").rstrip("/")
    if root_norm and normalized.startswith(root_norm + "/"):
        return normalized[len(root_norm) + 1 :]
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _entity_records(
    reader: "BathoBundleReader",
    root: Path,
    scope: dict[str, str] | None,
) -> tuple[bool, list[dict[str, Any]]]:
    try:
        table, error = read_table_or_none(reader, "agent_views")
    except Exception as exc:
        LOGGER.debug(
            "refine_plan_agent_views_unavailable",
            error_type=type(exc).__name__,
        )
        return False, []
    if table is None or error is not None:
        return False, []
    try:
        file_by_id = file_paths_by_id(reader, root)
    except Exception as exc:
        LOGGER.debug(
            "refine_plan_file_paths_unavailable",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        file_by_id = {}
    records: list[dict[str, Any]] = []
    try:
        rows = table_rows(table)
    except Exception as exc:
        LOGGER.debug(
            "refine_plan_agent_rows_unavailable",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return False, []
    for row in rows:
        if not isinstance(row, dict):
            continue
        entity_id = str(row.get("entity_id") or "")
        if not entity_id:
            continue
        file_id = row.get("file_id", -1)
        try:
            rel_path = file_by_id.get(int(file_id))
        except (TypeError, ValueError):
            rel_path = None
        if not _scope_matches(rel_path, scope):
            continue
        records.append(
            {
                "entity_id": entity_id,
                "name": str(row.get("name") or ""),
                "entity_type": str(row.get("entity_type") or ""),
                "file": rel_path,
                "metadata": parse_metadata(row.get("metadata_json")),
            }
        )
    return True, records


def _is_noise_rel(rel_path: str | None) -> bool:
    if not rel_path:
        return False
    try:
        from batho.modules.enrich.gap_report import is_noise_path

        return bool(is_noise_path(str(rel_path)))
    except Exception as exc:
        LOGGER.debug(
            "refine_plan_noise_path_check_failed",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return False


def _record_is_quarantined(record: dict[str, Any]) -> bool:
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        return False
    return metadata_is_quarantined(metadata)


def _record_is_stub(record: dict[str, Any]) -> bool:
    if str(record.get("entity_id") or "").startswith("unresolved:"):
        return True
    metadata = record.get("metadata")
    return (
        isinstance(metadata, dict)
        and metadata.get("stub_resolution_state") == "pending"
    )


def _record_category(record: dict[str, Any]) -> str:
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        return ""
    value = metadata.get("bsg.category")
    return str(value or "").strip().upper()


def _record_has_domain(record: dict[str, Any]) -> bool:
    metadata = record.get("metadata")
    return isinstance(metadata, dict) and bool(metadata.get("bsg.domain"))


def _record_has_category(record: dict[str, Any]) -> bool:
    metadata = record.get("metadata")
    if not isinstance(metadata, dict):
        return False
    return bool(metadata.get("bsg.category"))


def _gap_population(kind: str, records: list[dict[str, Any]]) -> list[str]:
    if kind == "noise_path_entities_not_quarantined":
        return [
            record["entity_id"]
            for record in records
            if _is_noise_rel(record.get("file")) and not _record_is_quarantined(record)
        ]
    if kind == "unresolved_stub_density":
        return [
            record["entity_id"]
            for record in records
            if _record_is_stub(record)
            and not _record_is_quarantined(record)
            and not (
                isinstance(record.get("metadata"), dict)
                and record["metadata"].get("stub_resolution_state")
                in ("resolved", "pruned")
            )
        ]
    if kind == "low_category_coverage":
        return [
            record["entity_id"]
            for record in records
            if not _record_has_category(record)
        ]
    if kind == "generated_or_vendor_files_marked_source":
        return [
            record["entity_id"]
            for record in records
            if _is_noise_rel(record.get("file"))
            and _record_category(record) == "SOURCE"
        ]
    if kind == "domain_taxonomy_missing":
        return [
            record["entity_id"] for record in records if not _record_has_domain(record)
        ]
    return []


def _scope_topdir_key(record: dict[str, Any]) -> str:
    rel = str(record.get("file") or "").replace("\\", "/")
    return rel.split("/")[0] if "/" in rel else rel or "<unknown>"


def _apply_scope_to_gaps(
    gaps: list[dict[str, Any]],
    records: list[dict[str, Any]],
    *,
    include_samples: bool,
    sample_limit: int,
) -> None:
    scoped_total = len(records)
    populations = {kind: _gap_population(kind, records) for kind in KNOWN_GAP_KINDS}
    records_by_id = {record["entity_id"]: record for record in records}
    for gap in gaps:
        kind = str(gap.get("gap") or "")
        if kind not in KNOWN_GAP_KINDS:
            continue
        population = populations[kind]
        population_ids = sorted(set(population))
        gap["count"] = len(population_ids)
        if kind == "noise_path_entities_not_quarantined":
            dir_counts: Counter[str] = Counter()
            for entity_id in population_ids:
                rel = records_by_id[entity_id].get("file") or ""
                if rel:
                    dir_counts[str(rel).replace("\\", "/").split("/")[0]] += 1
            gap["by_top_dir"] = dict(
                sorted(dir_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
            )
        elif kind == "unresolved_stub_density":
            gap["ratio"] = (
                round(len(population_ids) / scoped_total, 4) if scoped_total else 0.0
            )
            all_stub_count = sum(1 for record in records if _record_is_stub(record))
            gap["quarantined_stubs"] = max(0, all_stub_count - len(population_ids))
            name_counts = Counter(
                records_by_id[entity_id].get("name") or ""
                for entity_id in population_ids
            )
            gap["top_targets"] = dict(name_counts.most_common(15))
        elif kind == "low_category_coverage":
            gap["uncategorized_pct"] = (
                round(100 * len(population_ids) / scoped_total, 1)
                if scoped_total
                else 0.0
            )
        elif kind == "domain_taxonomy_missing":
            domain_tagged = sum(1 for record in records if _record_has_domain(record))
            gap["domain_coverage_pct"] = (
                round(100 * domain_tagged / scoped_total, 1) if scoped_total else 0.0
            )
            dirs = sorted(
                {
                    str(record.get("file")).replace("\\", "/").split("/")[0]
                    for record in records
                    if record.get("file")
                    and "/" in str(record.get("file")).replace("\\", "/")
                }
            )
            gap["top_level_dirs"] = dirs
        if include_samples and sample_limit > 0:
            # stratified-proportional, never first-k — the same honesty
            # rule as the enrich profile's own samples: exotic-tail clumps
            # must not overrepresent in the evidence agents author from.
            from batho.modules.enrich.gap_report import (
                stratified_sample_ids,
                stub_class_key,
            )

            pop_records = [records_by_id[pid] for pid in population_ids]
            key_fn = (
                stub_class_key
                if kind == "unresolved_stub_density"
                else _scope_topdir_key
            )
            gap["samples"] = stratified_sample_ids(pop_records, key_fn, sample_limit)
        else:
            gap["samples"] = []
    gaps[:] = [
        gap
        for gap in gaps
        if str(gap.get("gap") or "") not in KNOWN_GAP_KINDS
        or safe_int(gap.get("count"), 0) > 0
    ]


def _samples_by_gap(
    gaps: list[dict[str, Any]],
    records: list[dict[str, Any]],
    *,
    rows_available: bool,
    scope_active: bool,
    include_samples: bool,
    sample_limit: int,
) -> dict[str, list[str]]:
    if not include_samples or sample_limit <= 0:
        return {}
    record_ids = {record["entity_id"] for record in records}
    populations = {
        kind: sorted(set(_gap_population(kind, records))) for kind in KNOWN_GAP_KINDS
    }
    result: dict[str, list[str]] = {}
    for gap in gaps:
        kind = str(gap.get("gap") or "")
        population = populations.get(kind, [])
        raw_samples = [
            str(sample)
            for sample in (gap.get("samples") or [])
            if isinstance(sample, str)
        ]
        if scope_active:
            if rows_available:
                # prefer the gap entry's own samples — the scoped
                # re-derivation already stratified them; raw population
                # first-k is the biased fallback, never the preference.
                ids = [sample for sample in raw_samples if sample in record_ids]
                if not ids:
                    ids = population if kind in KNOWN_GAP_KINDS else []
            else:
                ids = []
        else:
            if raw_samples:
                if rows_available:
                    ids = [sample for sample in raw_samples if sample in record_ids]
                else:
                    ids = raw_samples
            elif gap.get("top_targets") and rows_available:
                targets = {str(key) for key in (gap.get("top_targets") or {})}
                ids = [
                    record["entity_id"]
                    for record in records
                    if record.get("name") in targets
                    or record.get("entity_id") in targets
                ]
            else:
                ids = population if rows_available else []
            if not ids and rows_available:
                ids = population
        result[kind] = sorted(set(ids))[:sample_limit]
    return result


def _attach_noise_path_definition(gaps: list[dict[str, Any]]) -> None:
    if not any(gap.get("gap") == "noise_path_entities_not_quarantined" for gap in gaps):
        return
    try:
        from batho.modules.enrich.gap_report import noise_sets

        markers, suffixes = noise_sets()
    except Exception as exc:
        LOGGER.debug(
            "refine_plan_noise_sets_unavailable",
            error_type=type(exc).__name__,
        )
        return
    for gap in gaps:
        if gap.get("gap") == "noise_path_entities_not_quarantined":
            gap["noise_path_definition"] = {
                "markers": sorted(markers),
                "suffixes": sorted(suffixes),
                "note": _NOISE_PATH_NOTE,
            }


def _apply_feasibility(
    gaps: list[dict[str, Any]],
    total_entities: int,
    min_delta: float,
) -> None:
    for gap in gaps:
        kind = str(gap.get("gap") or "")
        count = safe_int(gap.get("count"), 0)
        if kind == "unresolved_stub_density":
            gap["feasible"] = False
            gap["feasibility_note"] = _UNRESOLVED_NOTE
            continue
        axis_and_frac = _FEASIBILITY_AXES.get(kind)
        if axis_and_frac is None or total_entities <= 0:
            continue
        axis, frac = axis_and_frac
        max_delta = round(frac * count / total_entities, 6)
        gap["target_axis"] = axis
        gap["max_delta"] = max_delta
        gap["min_delta"] = min_delta
        gap["feasible"] = max_delta >= min_delta
        gap["feasibility_note"] = (
            f"fixing all {count} entities moves {axis} pressure by at most "
            f"{max_delta} ({'≥' if gap['feasible'] else '<'} min_delta {min_delta}) — "
            + (
                "a good candidate can pass"
                if gap["feasible"]
                else "even the upper bound cannot pass: record as residual, never author"
            )
        )


def _community_worklist(
    reader: "BathoBundleReader",
    root: Path,
    *,
    scope: dict[str, str] | None,
    community_limit: int,
) -> dict[str, Any]:
    table, error = read_table_or_none(reader, "communities")
    if table is None or error is not None:
        raw_rows: list[dict[str, Any]] = []
    else:
        try:
            raw_rows = [row for row in table_rows(table) if isinstance(row, dict)]
        except Exception:
            raw_rows = []
    live_rows = [row for row in raw_rows if row.get("absorbed_into") is None]
    live_rows.sort(
        key=lambda row: (
            -safe_int(row.get("entity_count"), 0),
            safe_int(row.get("community_id"), 0),
        )
    )
    by_id = {
        safe_int(row.get("community_id"), -1): row
        for row in live_rows
        if row.get("community_id") is not None
    }
    from batho.modules.graph.community_decisions import compute_member_digest

    def _parent_label(row: dict[str, Any]) -> str | None:
        parent_id = row.get("parent_id")
        if parent_id is None:
            return None
        parent = by_id.get(safe_int(parent_id, -1))
        if parent is None:
            return None
        return community_label(parent)

    def _dominant_dirs(row: dict[str, Any], top: int = 3) -> list[str]:
        counts: Counter[str] = Counter()
        for file_path in row.get("file_paths") or []:
            directory = str(file_path).replace("\\", "/").rsplit("/", 1)[0]
            if directory.startswith(str(root)):
                directory = directory[len(str(root)) :] or "/"
            counts[directory] += 1
        return [
            directory
            for directory, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[
                :top
            ]
        ]

    rows: list[dict[str, Any]] = []
    for row in live_rows:
        if scope is not None:
            file_paths = [
                _relative_from_root(str(file_path), root)
                for file_path in (row.get("file_paths") or [])
            ]
            if not any(_scope_matches(file_path, scope) for file_path in file_paths):
                continue
        cid = safe_int(row.get("community_id"), -1)
        rows.append(
            {
                "community_id": cid,
                "label": community_label(row),
                "level": row.get("level"),
                "parent": _parent_label(row),
                "entity_count": safe_int(row.get("entity_count"), 0),
                "file_count": safe_int(row.get("file_count"), 0),
                "dominant_dirs": _dominant_dirs(row),
                "member_digest": compute_member_digest(
                    list(row.get("member_entity_ids") or [])
                ),
            }
        )
    all_rows = list(rows)
    all_row_ids = {row["community_id"] for row in all_rows}

    bundle_candidates = _bundle_file(root, "candidates.jsonl")
    if bundle_candidates is not None:
        candidates = list(bundle_candidates)
        candidates_source = "bundle"
    else:
        candidates = _derive_candidates(all_rows, root, reader=reader)
        candidates_source = "derived"
    if scope is not None:
        kept_ids = all_row_ids
        filtered: list[dict[str, Any]] = []
        for candidate in candidates:
            referenced: list[int] = []
            if isinstance(candidate.get("community_ids"), list):
                referenced.extend(
                    safe_int(cid, -1) for cid in candidate["community_ids"]
                )
            for key in ("community_id", "a", "b"):
                if candidate.get(key) is not None:
                    referenced.append(safe_int(candidate[key], -1))
            if not referenced or any(cid in kept_ids for cid in referenced):
                filtered.append(candidate)
        candidates = filtered

    candidates_total = len(candidates)
    rows_total = len(all_rows)
    limit = max(0, community_limit)
    capped_candidates = candidates[:limit]
    capped_rows = all_rows[:limit]
    return {
        "candidates": capped_candidates,
        "rows": capped_rows,
        "candidates_total": candidates_total,
        "rows_total": rows_total,
        "limit": limit,
        "community_limit": limit,
        "truncated": candidates_total > limit or rows_total > limit,
        "candidates_available": bundle_candidates is not None,
        "candidates_source": candidates_source,
    }


def _derive_candidates(
    rows: list[dict[str, Any]],
    root: Path,
    *,
    reader: Any = None,
) -> list[dict[str, Any]]:
    try:
        from batho.modules.graph.community_decisions import build_candidates
    except Exception as exc:
        LOGGER.warning(
            "refine_plan_candidate_import_failed",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return []
    min_entities = 3
    max_cluster = 50
    try:
        from batho.core.config.loader import get_config_with_root

        cfg = get_config_with_root(root).get("community_detection") or {}
        if hasattr(cfg, "model_dump"):
            cfg = cfg.model_dump()
        if isinstance(cfg, dict):
            min_entities = safe_int(
                cfg.get("min_community_entities", min_entities), min_entities
            )
            max_cluster = safe_int(
                cfg.get("max_cluster_size", max_cluster), max_cluster
            )
    except Exception as exc:
        LOGGER.debug(
            "refine_plan_candidate_cfg_unavailable",
            error_type=type(exc).__name__,
            error=str(exc),
        )
    try:
        return list(
            build_candidates(
                rows,
                build_candidate_graph_view(reader, rows),
                min_community_entities=min_entities,
                max_cluster_size=max_cluster,
            )
        )
    except Exception as exc:
        LOGGER.warning(
            "refine_plan_candidate_derivation_failed",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return []


def _plugin_dir_display(root: Path) -> str:
    try:
        from batho.modules.agent_layer import plugins_dir

        return plugins_dir(root).relative_to(root.resolve()).as_posix()
    except Exception as exc:
        LOGGER.debug(
            "refine_plan_plugin_dir_unavailable",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return ""


def _fitness_section(
    root: Path,
    enrich_score: dict[str, Any] | None,
) -> dict[str, Any]:
    rules = list((enrich_score or {}).get("rules") or [])
    rules_sorted = sorted(
        rules,
        key=lambda rule: (
            str(rule.get("plugin") or ""),
            str(rule.get("rule") or ""),
        ),
    )
    plugin_states: dict[str, str] = {}
    try:
        from batho.modules.agent_layer import plugin_files

        for plugin_file in plugin_files(root):
            plugin_states[plugin_file.name] = plugin_file_state(plugin_file)
    except Exception as exc:
        LOGGER.debug(
            "refine_plan_plugin_states_unavailable",
            error_type=type(exc).__name__,
        )
        plugin_states = {}
    return {
        "score_available": enrich_score is not None,
        "insufficient_history": bool((enrich_score or {}).get("insufficient_history")),
        "runs_analyzed": (enrich_score or {}).get("runs_analyzed"),
        "rules": rules_sorted,
        "plugin_states": plugin_states,
    }


def _journal_section(
    attempts: list[dict[str, Any]],
    published_events: list[dict[str, Any]],
    *,
    budget_block: dict[str, Any],
    stall_streak: int,
    stall_threshold: int,
    best: dict[str, Any] | None,
) -> dict[str, Any]:
    attempts_tail = []
    for entry in attempts[-10:]:
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        decision = payload.get("decision")
        if not isinstance(decision, dict):
            decision = {}
        cost = payload.get("cost")
        if not isinstance(cost, dict):
            cost = {}
        eval_before = payload.get("eval_before")
        if not isinstance(eval_before, dict):
            eval_before = {}
        eval_after = payload.get("eval")
        if not isinstance(eval_after, dict):
            eval_after = {}
        attempts_tail.append(
            {
                "attempt_id": payload.get("attempt_id", ""),
                "iteration": payload.get("iteration"),
                "declared_target": payload.get("declared_target", ""),
                "status": decision.get("status", ""),
                "reason": decision.get("reason", ""),
                "val_bpb_before": eval_before.get("val_bpb"),
                "val_bpb_after": eval_after.get("val_bpb"),
                "elapsed_min": cost.get("elapsed_min"),
            }
        )
    published_tail = []
    for entry in published_events[-5:]:
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        published_tail.append(
            {
                "applied_at": entry.get("applied_at"),
                "published_files": list(payload.get("published_files") or []),
            }
        )
    return {
        "journal_head": len(attempts),
        "attempts_tail": attempts_tail,
        "published_count": len(published_events),
        "published_tail": published_tail,
        "budget": budget_block,
        "stall_streak": stall_streak,
        "stall_threshold": stall_threshold,
        "best": best,
    }


def _markdown_summary(
    *,
    repo_name: str,
    requested: list[str],
    structured: dict[str, Any],
) -> str:
    control = structured
    lines = [
        f"## Refinement Plan — {repo_name}",
        "",
        f"- artifact_generation: {control['artifact_generation']}",
        f"- journal_head: {control['journal_head']}",
        f"- plugin_hash: {control['plugin_hash']}",
        f"- bundle_hash: {control['bundle_hash'] or '—'}",
        f"- pending_files: {len(control['candidate_detection'].get('pending_files') or [])}",
        f"- budget: {control['budget']['spent_min']}/{control['budget']['budget_min']} min remaining {control['budget']['remaining_min']}",
        f"- stall: {control['stall']['stall_streak']}/{control['stall']['stall_threshold']}",
        f"- residual: {len(control['residual'])}",
    ]
    sections = structured.get("sections") or {}
    if "summary" in requested and "summary" in sections:
        summary = sections["summary"]
        lines.extend(
            [
                "",
                "### Summary",
                f"- val_bpb: {summary.get('val_bpb')}",
                f"- best: {(summary.get('best') or {}).get('attempt_id') or '—'}",
                f"- gaps firing: {len(summary.get('gaps_firing') or [])}",
            ]
        )
    if "gaps" in requested and "gaps" in sections:
        gaps_section = sections["gaps"]
        lines.extend(
            [
                "",
                f"### Gaps ({gaps_section.get('count', 0)})",
            ]
        )
        for gap in gaps_section.get("gaps") or []:
            kind = gap.get("gap")
            count = gap.get("count", 0)
            samples = (gaps_section.get("samples_by_gap") or {}).get(kind) or []
            lines.append(
                f"- {kind}: {count} (feasible={gap.get('feasible')}, samples={len(samples)})"
            )
    if "fitness" in requested and "fitness" in sections:
        fitness = sections["fitness"]
        lines.extend(
            [
                "",
                f"### Rule Fitness ({len(fitness.get('rules') or [])} rules)",
            ]
        )
        for rule in (fitness.get("rules") or [])[:10]:
            lines.append(
                f"- {rule.get('plugin')}/{rule.get('rule')}: {rule.get('verdict')}"
            )
    if "journal" in requested and "journal" in sections:
        journal = sections["journal"]
        lines.extend(
            [
                "",
                f"### Journal ({journal.get('journal_head', 0)} attempts)",
            ]
        )
        for attempt in journal.get("attempts_tail") or []:
            lines.append(
                f"- {attempt.get('attempt_id')}: {attempt.get('status')} "
                f"{attempt.get('declared_target') or ''}".rstrip()
            )
    if "candidates" in requested:
        detection = control["candidate_detection"]
        lines.extend(
            [
                "",
                "### Candidates",
                f"- baseline: {(detection.get('baseline_source') or {}).get('kind')}",
            ]
        )
        for pending in detection.get("pending_files") or []:
            lines.append(f"- pending: {pending}")
    if "communities" in requested and "communities" in sections:
        worklist = sections["communities"].get("community_worklist") or {}
        lines.extend(
            [
                "",
                f"### Community Worklist ({len(worklist.get('candidates') or [])} candidates, {len(worklist.get('rows') or [])} rows)",
            ]
        )
        for row in (worklist.get("rows") or [])[:10]:
            lines.append(
                f"- #{row.get('community_id')} {row.get('label')} — "
                f"{row.get('entity_count', 0)} entities"
            )
    return "\n".join(lines)


def register(app: "FastMCP", ctx: "MergedToolContext") -> None:
    if "batho_refine_plan" not in ctx.allowed_names:
        return

    @app.tool(
        title="Batho Refine Plan",
        output_schema=tool_output_schema(_SCHEMA),
        meta=tool_meta("refinement", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    def batho_refine_plan(
        repo: str | None = None,
        section: str | None = None,
        sections: list[str] | None = None,
        scope: dict[str, Any] | None = None,
        include_samples: bool = True,
        sample_limit: int = DEFAULT_SAMPLE_LIMIT,
        community_limit: int = DEFAULT_COMMUNITY_LIMIT,
    ) -> ToolResult:
        """Read-only refinement plan state: control, candidates, gaps, samples, fitness, journal, residuals, communities.

        Consolidates refinement report state, ME-4 candidate detection, ME-5
        residual registry state, deterministic per-gap samples, rule fitness,
        and a capped community worklist in one read-only call. Sections:
        summary (default), gaps, fitness, journal, candidates, communities,
        or all; combine tokens with '+' or ',' or pass sections[].
        """
        allowed_hint = f"Allowed sections: {list(ALLOWED_SECTION_TOKENS)}."
        if section is not None and not isinstance(section, str):
            return err(
                "section must be a string.",
                error_type=CLIENT_ERROR,
                hint=allowed_hint,
            )
        raw_tokens: list[Any] = []
        if sections is not None:
            if not isinstance(sections, list):
                return err(
                    "sections must be a list of section strings.",
                    error_type=CLIENT_ERROR,
                    hint=allowed_hint,
                )
            raw_tokens.extend(sections)
        if isinstance(section, str):
            raw_tokens.extend(re.split(r"[+,]", section))
        if not raw_tokens:
            raw_tokens = ["summary"]
        tokens = [
            str(token).strip()
            for token in raw_tokens
            if token is not None and str(token).strip()
        ]
        if not tokens:
            return err(
                "No sections requested.",
                error_type=CLIENT_ERROR,
                hint=allowed_hint,
            )
        unknown = sorted(
            {token for token in tokens if token not in ALLOWED_SECTION_TOKENS}
        )
        if unknown:
            return err(
                f"Unknown section token(s): {unknown}.",
                error_type=CLIENT_ERROR,
                hint=allowed_hint,
            )
        if "all" in tokens:
            requested = list(ALL_SECTION_NAMES)
        else:
            requested = [name for name in ALL_SECTION_NAMES if name in tokens]

        if isinstance(include_samples, bool) is False:
            return err(
                "include_samples must be a boolean.",
                error_type=CLIENT_ERROR,
                hint="Use include_samples=true or false.",
            )
        if (
            isinstance(sample_limit, bool)
            or not isinstance(sample_limit, int)
            or sample_limit < 0
            or sample_limit > MAX_SAMPLE_LIMIT
        ):
            return err(
                f"sample_limit must be an integer between 0 and {MAX_SAMPLE_LIMIT}.",
                error_type=CLIENT_ERROR,
                hint=f"Use sample_limit={DEFAULT_SAMPLE_LIMIT} (max {MAX_SAMPLE_LIMIT}).",
            )
        if (
            isinstance(community_limit, bool)
            or not isinstance(community_limit, int)
            or community_limit < 0
            or community_limit > MAX_COMMUNITY_LIMIT
        ):
            return err(
                "community_limit must be an integer between 0 and "
                f"{MAX_COMMUNITY_LIMIT}.",
                error_type=CLIENT_ERROR,
                hint=f"Use community_limit={DEFAULT_COMMUNITY_LIMIT} (max {MAX_COMMUNITY_LIMIT}).",
            )
        try:
            normalized_scope = _parse_scope(scope)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Pass scope as {'dir': 'src'} or {'file': 'src/app.py'} (repo-relative).",
            )

        try:
            repo_name, reader, resolved_via = resolve_repo_for_ctx(repo, ctx)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Call batho_repos(action='list') to see available repos.",
            )
        registry = getattr(ctx, "registry", None)
        entry = registry.get(repo_name) if registry else None
        artifact_err = artifact_preflight_error(repo_name, entry)
        if artifact_err is not None:
            return artifact_err
        root = (
            Path(entry.path).resolve()
            if entry is not None
            else Path(repo_name).resolve()
        )

        try:
            runs = reader.get_all_runs() or []
        except Exception as exc:
            LOGGER.debug(
                "refine_plan_runs_unavailable",
                error_type=type(exc).__name__,
            )
            runs = []
        profile: dict[str, Any] | None = None
        enrich_score: dict[str, Any] | None = None
        community_review: dict[str, Any] | None = None
        latest_run_uuid: str | None = None
        reported_run_uuid: str | None = None
        if runs:
            latest_run_uuid = runs[-1].get("run_uuid")
            reported_run_uuid = latest_run_uuid
            row: dict[str, Any] = {}
            for run in reversed(runs):
                run_uuid = run.get("run_uuid")
                try:
                    candidate = reader.get_run_artifacts(run_uuid or "") or {}
                except Exception:
                    candidate = {}
                if not isinstance(candidate, dict):
                    candidate = {}
                if candidate.get("enrich_profile_json"):
                    row = candidate
                    reported_run_uuid = run_uuid
                    break
            profile = _load_json_dict(row.get("enrich_profile_json"))
            enrich_score = _load_json_dict(row.get("enrich_score_json"))
            community_review = _load_json_dict(row.get("community_review_json"))
        if not runs:
            return err(
                "No runs found in artifact.",
                error_type=EXTERNAL_ERROR,
                hint="Run 'batho build' first.",
            )

        artifact_generation = safe_int(manifest_gen(reader), 0)
        refinement_cfg = _load_refinement_cfg(root)
        try:
            min_delta = float(refinement_cfg.get("min_delta") or DEFAULT_MIN_DELTA)
        except (TypeError, ValueError):
            min_delta = DEFAULT_MIN_DELTA

        entries = _journal_entries(root)
        from batho.modules.agent_layer import APPLY_PUBLISHED_OP, ATTEMPT_OP

        attempts = [entry for entry in entries if entry.get("op") == ATTEMPT_OP]
        published_events = [
            entry for entry in entries if entry.get("op") == APPLY_PUBLISHED_OP
        ]
        try:
            budget_minutes = float(
                refinement_cfg.get("budget_minutes", DEFAULT_BUDGET_MINUTES)
            )
        except (TypeError, ValueError):
            budget_minutes = DEFAULT_BUDGET_MINUTES
        spent_min = 0.0
        for entry in attempts:
            payload = entry.get("payload")
            if not isinstance(payload, dict):
                continue
            cost = payload.get("cost")
            if not isinstance(cost, dict):
                continue
            try:
                spent_min += float(cost.get("elapsed_min") or 0)
            except (TypeError, ValueError):
                continue
        try:
            recovery_pct = float(refinement_cfg.get("recovery_budget_pct", 10.0))
        except (TypeError, ValueError):
            recovery_pct = 10.0
        usable_min = budget_minutes * (1.0 - recovery_pct / 100.0)
        budget_block = {
            "spent_min": round(spent_min, 2),
            "budget_min": budget_minutes,
            "usable_min": round(usable_min, 2),
            "remaining_min": round(max(0.0, usable_min - spent_min), 2),
        }
        stall_streak = 0
        for entry in reversed(attempts):
            payload = entry.get("payload")
            decision = payload.get("decision") if isinstance(payload, dict) else None
            status = decision.get("status") if isinstance(decision, dict) else None
            if status in ("rejected", "crashed"):
                stall_streak += 1
            else:
                break
        stall_cfg = refinement_cfg.get("stall")
        if hasattr(stall_cfg, "model_dump"):
            stall_cfg = stall_cfg.model_dump()
        if not isinstance(stall_cfg, dict):
            stall_cfg = {}
        stall_threshold = safe_int(
            stall_cfg.get("drift_k", DEFAULT_STALL_THRESHOLD),
            DEFAULT_STALL_THRESHOLD,
        )
        stall_block = {
            "stall_streak": stall_streak,
            "stall_threshold": stall_threshold,
        }
        best: dict[str, Any] | None = None
        for entry in attempts:
            payload = entry.get("payload")
            if not isinstance(payload, dict):
                continue
            decision = payload.get("decision")
            status = decision.get("status") if isinstance(decision, dict) else None
            if status != "accepted":
                continue
            eval_after = payload.get("eval")
            val_bpb = (
                eval_after.get("val_bpb") if isinstance(eval_after, dict) else None
            )
            if not isinstance(val_bpb, (int, float)) or isinstance(val_bpb, bool):
                continue
            if best is None or val_bpb < best["val_bpb"]:
                best = {
                    "attempt_id": payload.get("attempt_id", ""),
                    "val_bpb": val_bpb,
                }
        journal_section = _journal_section(
            attempts,
            published_events,
            budget_block=budget_block,
            stall_streak=stall_streak,
            stall_threshold=stall_threshold,
            best=best,
        )

        try:
            eval_record = None
            from batho.modules.enrich.scoring import build_val_bpb

            eval_record = build_val_bpb(
                profile,
                enrich_score,
                community_review,
                refinement_cfg,
            )
            if not isinstance(eval_record, dict):
                eval_record = None
        except Exception as exc:
            LOGGER.debug(
                "refine_plan_eval_score_unavailable",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            eval_record = None

        bundle_hash = (community_review or {}).get("bundle_hash")
        if not bundle_hash:
            stats_path = _review_dir(root) / "stats.json"
            if stats_path.is_file():
                try:
                    stats = json.loads(stats_path.read_text(encoding="utf-8"))
                    if isinstance(stats, dict):
                        bundle_hash = stats.get("bundle_hash")
                except (OSError, ValueError, TypeError):
                    bundle_hash = None
        if bundle_hash is not None and not isinstance(bundle_hash, str):
            bundle_hash = str(bundle_hash)

        try:
            candidate_detection = candidate_state(root)
        except Exception as exc:
            LOGGER.warning(
                "refine_plan_candidate_state_unavailable",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            candidate_detection = {
                "pending_files": [],
                "pending_hashes": {},
                "plugin_dir": _plugin_dir_display(root),
                "baseline_source": {"kind": "none", "hash_count": 0},
                "journal_available": False,
            }
        try:
            plugin_hashes = scan_plugin_hashes(root)
        except Exception as exc:
            LOGGER.warning(
                "refine_plan_plugin_hashes_unavailable",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            plugin_hashes = {}
        plugin_hash = _canonical_plugin_hash(plugin_hashes)

        try:
            residual_result = read_residuals(root)
            if not isinstance(residual_result, dict):
                raise ValueError("invalid residuals reader payload")
        except Exception as exc:
            LOGGER.warning(
                "refine_plan_residuals_unavailable",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            residual_result = {
                "present": False,
                "schema": "invalid",
                "residuals": [],
                "warnings": ["residual reader failed"],
            }
        residuals = [
            entry
            for entry in (residual_result.get("residuals") or [])
            if isinstance(entry, dict)
        ]
        residual_status = {
            "present": bool(residual_result.get("present")),
            "schema": residual_result.get("schema"),
            "warnings": list(residual_result.get("warnings") or []),
        }

        rows_available, records = _entity_records(reader, root, normalized_scope)
        scope_active = normalized_scope is not None
        scope_applied = (
            "samples_and_populations"
            if normalized_scope is None or rows_available
            else "samples_only"
        )
        artifact_sections_available = profile is not None

        raw_gaps = []
        if isinstance(profile, dict):
            profile_gaps = profile.get("gaps")
            if isinstance(profile_gaps, list):
                raw_gaps = copy.deepcopy(profile_gaps)
        gaps_list = [gap for gap in raw_gaps if isinstance(gap, dict)]
        if scope_active and rows_available:
            _apply_scope_to_gaps(
                gaps_list,
                records,
                include_samples=include_samples,
                sample_limit=sample_limit,
            )
        if scope_active and rows_available:
            total_entities = len(records)
        else:
            totals = profile.get("totals") if isinstance(profile, dict) else None
            total_entities = (
                safe_int(totals.get("entities"), 0) if isinstance(totals, dict) else 0
            )
        _attach_noise_path_definition(gaps_list)
        _apply_feasibility(gaps_list, total_entities, min_delta)
        gaps_section: dict[str, Any] = {
            "gaps": gaps_list,
            "count": len(gaps_list),
            "total_entities": total_entities,
            "min_delta": min_delta,
        }
        gaps_section["samples_by_gap"] = _samples_by_gap(
            gaps_list,
            records,
            rows_available=rows_available,
            scope_active=scope_active,
            include_samples=include_samples,
            sample_limit=sample_limit,
        )

        fitness_section = _fitness_section(root, enrich_score)

        worklist = _community_worklist(
            reader,
            root,
            scope=normalized_scope,
            community_limit=community_limit,
        )
        journal_available = bool(candidate_detection.get("journal_available", False))
        control_block: dict[str, Any] = {
            "artifact_generation": artifact_generation,
            "journal_head": len(attempts),
            "plugin_hash": plugin_hash,
            "bundle_hash": bundle_hash,
            "candidate_detection": candidate_detection,
            "journal_available": journal_available,
            "budget": budget_block,
            "stall": stall_block,
            "journal": journal_section,
            "residual": residuals,
            "residual_status": residual_status,
            "artifact_sections_available": artifact_sections_available,
        }

        gaps_firing = [
            {
                "gap": gap.get("gap"),
                "count": gap.get("count"),
                "ratio": gap.get("ratio"),
            }
            for gap in gaps_list
        ]
        summary_section: dict[str, Any] = {
            **control_block,
            "val_bpb": (eval_record or {}).get("val_bpb"),
            "components": (eval_record or {}).get("components") or {},
            "components_active": (eval_record or {}).get("components_active") or [],
            "integrity_violations": (
                ((eval_record or {}).get("integrity") or {}).get("violations") or []
            ),
            "gaps_firing": gaps_firing,
            "best": best,
            "plugin_hashes": dict(sorted(plugin_hashes.items())),
            "stall_streak": stall_streak,
            "stall_threshold": stall_threshold,
            "community_worklist": worklist,
        }
        communities_section = {
            **worklist,
            "community_worklist": worklist,
        }
        section_payloads: dict[str, dict[str, Any]] = {
            "summary": summary_section,
            "gaps": gaps_section,
            "fitness": fitness_section,
            "journal": journal_section,
            "candidates": dict(control_block),
            "communities": communities_section,
        }
        output_sections = {
            name: section_payloads[name]
            for name in ALL_SECTION_NAMES
            if name in requested
        }
        meta_section = (
            section
            if isinstance(section, str) and section.strip()
            else ("summary" if requested == ["summary"] else "+".join(requested))
        )
        meta = {
            "repo": repo_name,
            "resolved_via": resolved_via,
            "artifact_generation": artifact_generation,
            "section": meta_section,
            "sections": list(requested),
            "scope": normalized_scope,
            "scope_applied": scope_applied,
            "artifact_sections_available": artifact_sections_available,
            "run_uuid": latest_run_uuid,
            "reported_run_uuid": reported_run_uuid,
        }
        structured: dict[str, Any] = {
            **control_block,
            "scope_applied": scope_applied,
            "artifact_sections_available": artifact_sections_available,
            "sections": output_sections,
            "meta": meta,
        }
        text = _markdown_summary(
            repo_name=repo_name,
            requested=list(output_sections),
            structured=structured,
        )
        return ToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=structured,
            meta=result_meta(structured),
        )
