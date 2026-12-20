"""batho/mcp/merged/changes.py — MT-8 merged read-only changes/history tool.

One deterministic read-only call unifies single-run deltas (``get_delta``),
inclusive run ranges (``batho_history``), run summaries (``batho_list_runs``),
filters, summary-only mode, pagination, and affected-community impact. Missing
tables degrade to empty markers; nothing is written to disk.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pyarrow as pa
from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent, ToolAnnotations

from batho.mcp.community_summaries import load_communities
from batho.mcp.delta_reader import find_latest_patch_run
from batho.mcp.errors import CLIENT_ERROR, EXTERNAL_ERROR, err
from batho.mcp.tools import (
    _PAGINATION_SCHEMA,
    _check_artifact_for_repo,
    _file_paths_map,
    _manifest_gen,
    _mark_schema,
    _pagination_block,
    _resolve_repo,
    _resolve_repo_target,
    _tool_meta,
    _tool_output_schema,
)
from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.merged.changes")

TOOL_NAMES: tuple[str, ...] = ("batho_changes",)

DEFAULT_LIMIT: int = 100
MAX_LIMIT: int = 500
RECENT_RUN_HINT_LIMIT: int = 5

VALID_CHANGE_KINDS: tuple[str, ...] = (
    "added",
    "removed",
    "modified",
    "renamed",
)
_VALID_CHANGE_KIND_SET: frozenset[str] = frozenset(VALID_CHANGE_KINDS)
VALID_RESPONSE_FORMATS: frozenset[str] = frozenset({"concise", "detailed"})
_CHANGELOG_REQUIRED_COLUMNS: frozenset[str] = frozenset(
    {"run_uuid", "entity_id", "change_kind"}
)

_SCHEMA_RUN: dict[str, Any] = {
    "type": "object",
    "properties": {
        "run_uuid": {"type": "string"},
        "run_type": {"type": "string"},
        "started_at": {"type": "string"},
        "status": {"type": "string"},
        "git_commit": {"type": ["string", "null"]},
        "git_branch": {"type": ["string", "null"]},
        "entity_count": {"type": "integer"},
        "rel_count": {"type": "integer"},
        "file_count": {"type": "integer"},
    },
    "required": [
        "run_uuid",
        "run_type",
        "started_at",
        "status",
        "git_commit",
        "git_branch",
        "entity_count",
        "rel_count",
        "file_count",
    ],
    "additionalProperties": True,
}

_SCHEMA_CHANGE: dict[str, Any] = {
    "type": "object",
    "properties": {
        "run_uuid": {"type": "string"},
        "file_path": {"type": "string"},
        "entity_id": {"type": "string"},
        "entity_name": {"type": "string"},
        "entity_type": {"type": "string"},
        "change_kind": {"type": "string"},
        "changed_fields": {
            "type": "array",
            "items": {"type": "string"},
        },
        "old_hash": {"type": ["string", "null"]},
        "new_hash": {"type": ["string", "null"]},
    },
    "required": [
        "run_uuid",
        "file_path",
        "entity_id",
        "entity_name",
        "entity_type",
        "change_kind",
        "changed_fields",
        "old_hash",
        "new_hash",
    ],
    "additionalProperties": True,
}

_SCHEMA_STATS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "total": {"type": "integer"},
        "by_change_kind": {
            "type": "object",
            "additionalProperties": {"type": "integer"},
        },
        "by_entity_type": {
            "type": "object",
            "additionalProperties": {"type": "integer"},
        },
    },
    "required": ["total", "by_change_kind", "by_entity_type"],
    "additionalProperties": True,
}

_SCHEMA_COMMUNITY: dict[str, Any] = {
    "type": "object",
    "properties": {
        "community_id": {"type": "integer"},
        "label": {"type": "string"},
        "changed_entity_count": {"type": "integer"},
    },
    "required": ["community_id", "label", "changed_entity_count"],
    "additionalProperties": True,
}

_SCHEMA_PAGINATION_NULLABLE: dict[str, Any] = {
    "anyOf": [_PAGINATION_SCHEMA, {"type": "null"}],
}

_SCHEMA_META: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "resolved_via": {"type": "string"},
        "artifact_generation": {"type": "integer"},
        "applied_filters": {"type": "object"},
        "pagination": _SCHEMA_PAGINATION_NULLABLE,
        "changelog_unavailable": {"type": "boolean"},
        "runs_unavailable": {"type": "boolean"},
        "communities_unavailable": {"type": "boolean"},
    },
    "required": [
        "repo",
        "resolved_via",
        "artifact_generation",
        "applied_filters",
        "pagination",
    ],
    "additionalProperties": True,
}

SCHEMA: dict[str, Any] = _mark_schema({
    "type": "object",
    "properties": {
        "artifact_generation": {"type": "integer"},
        "runs": {"type": "array", "items": _SCHEMA_RUN},
        "changes": {"type": "array", "items": _SCHEMA_CHANGE},
        "stats": _SCHEMA_STATS,
        "affected_communities": {
            "type": "array",
            "items": _SCHEMA_COMMUNITY,
        },
        "summary_only": {"type": "boolean"},
        "meta": _SCHEMA_META,
    },
    "required": [
        "artifact_generation",
        "runs",
        "stats",
        "affected_communities",
        "summary_only",
        "meta",
    ],
    "additionalProperties": True,
})

CHANGES_OUTPUT_SCHEMA = SCHEMA


def _safe_table(reader: Any, logical_name: str) -> pa.Table:
    try:
        table = reader.read_table(logical_name)
    except Exception as exc:
        LOGGER.warning(
            "changes_table_read_failed",
            table=logical_name,
            error_type=type(exc).__name__,
        )
        return pa.table({})
    if not isinstance(table, pa.Table):
        return pa.table({})
    return table


def _resolve_repo_for_ctx(
    repo: str | None,
    ctx: Any,
) -> tuple[str, BathoBundleReader, str]:
    try:
        return _resolve_repo(repo, ctx.default_root)
    except ValueError:
        registry = getattr(ctx, "registry", None)
        if registry is None:
            raise
        target, resolved_via = _resolve_repo_target(
            repo, registry, ctx.default_root
        )
        entry = registry.get(target)
        if entry is not None:
            return target, BathoBundleReader(entry.artifact_dir), resolved_via
        artifact_dir = resolve_bundle_dir(target)
        return target, BathoBundleReader(artifact_dir), resolved_via


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_path(path: Any) -> str:
    if path is None:
        return ""
    normalized = str(path).replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    while "//" in normalized:
        normalized = normalized.replace("//", "/")
    return normalized


def _normalize_changed_fields(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text[0] in '[{"':
            try:
                parsed = json.loads(text)
            except (ValueError, TypeError):
                return [text]
            return _normalize_changed_fields(parsed)
        return [text]
    if isinstance(value, dict):
        return [str(key) for key in sorted(value.keys()) if str(key)]
    if isinstance(value, (list, tuple, set)):
        items = sorted(value, key=str) if isinstance(value, set) else value
        out: list[str] = []
        for item in items:
            if item is None:
                continue
            if isinstance(item, str):
                nested_text = item.strip()
                if not nested_text:
                    continue
                if nested_text.startswith("["):
                    try:
                        nested = json.loads(nested_text)
                    except (ValueError, TypeError):
                        out.append(nested_text)
                        continue
                    if isinstance(nested, list):
                        out.extend(_normalize_changed_fields(nested))
                        continue
                out.append(nested_text)
            else:
                out.append(str(item))
        return out
    return [str(value)]


def _run_type(run_uuid: str) -> str:
    if run_uuid.startswith("plugins_apply_"):
        return "plugins_apply"
    return run_uuid.split("_", 1)[0] if "_" in run_uuid else "unknown"


def _normalize_run(row: dict[str, Any]) -> dict[str, Any]:
    run_uuid = str(row.get("run_uuid") or "")
    commit = row.get("git_commit")
    branch = row.get("git_branch")
    return {
        "run_uuid": run_uuid,
        "run_type": _run_type(run_uuid),
        "started_at": str(row.get("started_at") or ""),
        "status": str(row.get("status") or ""),
        "git_commit": None if commit is None else str(commit),
        "git_branch": None if branch is None else str(branch),
        "entity_count": _safe_int(row.get("entity_count"), 0),
        "rel_count": _safe_int(row.get("rel_count"), 0),
        "file_count": _safe_int(row.get("file_count"), 0),
    }


def _load_runs(
    reader: Any,
) -> tuple[list[dict[str, Any]], bool]:
    table = _safe_table(reader, "runs")
    if not table.schema.names:
        return [], False
    try:
        rows = [
            dict(row)
            for row in table.to_pylist()
            if isinstance(row, dict)
        ]
    except Exception as exc:
        LOGGER.warning(
            "changes_runs_read_failed",
            error_type=type(exc).__name__,
        )
        return [], False
    return rows, True


def _recent_run_ids(runs_raw: list[dict[str, Any]]) -> list[str]:
    recent = []
    for row in runs_raw[-RECENT_RUN_HINT_LIMIT:][::-1]:
        run_uuid = str(row.get("run_uuid") or "")
        if run_uuid:
            recent.append(run_uuid)
    return recent


def _unknown_run_error(
    param: str,
    value: str,
    recent: list[str],
) -> ToolResult:
    recent_text = ", ".join(recent) if recent else "(none)"
    return err(
        f"Unknown {param}: run '{value}' was not found in the artifact runs table.",
        error_type=CLIENT_ERROR,
        hint=(
            f"Recent run ids (newest first): {recent_text}. "
            f"Pass one of these run ids or omit {param}."
        ),
        details={
            "parameter": param,
            "run_id": value,
            "recent_run_ids": recent,
        },
    )


def _select_runs(
    *,
    reader: Any,
    runs_raw: list[dict[str, Any]],
    run_id: str | None,
    since: str | None,
    to_run_id: str | None,
) -> tuple[list[dict[str, Any]], ToolResult | None]:
    recent = _recent_run_ids(runs_raw)
    order_map: dict[str, int] = {}
    for idx, row in enumerate(runs_raw):
        run_uuid = str(row.get("run_uuid") or "")
        if run_uuid and run_uuid not in order_map:
            order_map[run_uuid] = idx

    if run_id is not None:
        if run_id not in order_map:
            return [], _unknown_run_error("run_id", run_id, recent)
        return [runs_raw[order_map[run_id]]], None

    if since is not None or to_run_id is not None:
        if since is not None and since not in order_map:
            return [], _unknown_run_error("since", since, recent)
        if to_run_id is not None and to_run_id not in order_map:
            return [], _unknown_run_error("to_run_id", to_run_id, recent)
        if not runs_raw:
            param = "since" if since is not None else "to_run_id"
            value = since if since is not None else str(to_run_id)
            return [], _unknown_run_error(param, value, recent)
        start = order_map[since] if since is not None else 0
        end = (
            order_map[to_run_id]
            if to_run_id is not None
            else len(runs_raw) - 1
        )
        if start > end:
            return [], err(
                (
                    f"Empty run range: since '{since}' comes after "
                    f"to_run_id '{to_run_id}' in runs order."
                ),
                error_type=CLIENT_ERROR,
                hint="Pass since/to_run_id in ascending runs order, or omit one bound.",
            )
        return runs_raw[start : end + 1], None

    if not runs_raw:
        return [], None
    latest = find_latest_patch_run(reader)
    if latest is None:
        return [], None
    idx = order_map.get(latest)
    if idx is None:
        return [], None
    return [runs_raw[idx]], None


def _load_changelog(
    reader: Any,
) -> tuple[list[dict[str, Any]], bool]:
    table = _safe_table(reader, "file_changelog")
    names = set(table.schema.names)
    if not names or not _CHANGELOG_REQUIRED_COLUMNS.issubset(names):
        return [], False
    try:
        rows = [
            dict(row)
            for row in table.to_pylist()
            if isinstance(row, dict)
        ]
    except Exception as exc:
        LOGGER.warning(
            "changes_changelog_read_failed",
            error_type=type(exc).__name__,
        )
        return [], False
    return rows, True


def _load_file_paths(reader: Any) -> dict[Any, str]:
    try:
        return _file_paths_map(reader)
    except Exception as exc:
        LOGGER.warning(
            "changes_file_paths_unavailable",
            error_type=type(exc).__name__,
        )
        return {}


def _change_path(row: dict[str, Any], file_paths: dict[Any, str]) -> str:
    raw_path = row.get("file_path")
    if isinstance(raw_path, str) and raw_path:
        return raw_path
    file_id = row.get("file_id")
    try:
        lookup = file_paths.get(file_id)
    except TypeError:
        lookup = None
    return str(lookup or "")


def _normalize_change(
    row: dict[str, Any],
    file_paths: dict[Any, str],
) -> dict[str, Any]:
    old_hash = row.get("old_hash")
    new_hash = row.get("new_hash")
    return {
        "run_uuid": str(row.get("run_uuid") or ""),
        "file_path": _change_path(row, file_paths),
        "entity_id": str(row.get("entity_id") or ""),
        "entity_name": str(row.get("entity_name") or ""),
        "entity_type": str(row.get("entity_type") or ""),
        "change_kind": str(row.get("change_kind") or ""),
        "changed_fields": _normalize_changed_fields(row.get("changed_fields")),
        "old_hash": None if old_hash is None else str(old_hash),
        "new_hash": None if new_hash is None else str(new_hash),
    }


def _change_sort_key(
    change: dict[str, Any],
    run_order: dict[str, int],
) -> tuple[Any, ...]:
    return (
        run_order.get(change["run_uuid"], len(run_order)),
        change["file_path"],
        change["entity_id"],
        change["change_kind"],
        change["entity_name"],
        change["entity_type"],
        change["old_hash"] or "",
        change["new_hash"] or "",
        tuple(change["changed_fields"]),
    )


def _load_communities(reader: Any) -> list[dict[str, Any]] | None:
    table = _safe_table(reader, "communities")
    if table.schema.names:
        try:
            return [
                dict(row)
                for row in table.to_pylist()
                if isinstance(row, dict)
            ]
        except Exception as exc:
            LOGGER.warning(
                "changes_communities_read_failed",
                error_type=type(exc).__name__,
            )
            return None
    try:
        artifact_dir = Path(reader.artifact_dir)
    except Exception:
        return None
    try:
        from batho.modules.storage.arrow_bundle.manager import BathoBundleManager

        if not artifact_dir.is_dir():
            return None
        if BathoBundleManager(artifact_dir).active_path("communities") is None:
            return None
    except Exception:
        return None
    try:
        rows = load_communities(artifact_dir)
    except Exception as exc:
        LOGGER.warning(
            "changes_communities_load_failed",
            error_type=type(exc).__name__,
        )
        return None
    return [
        dict(row)
        for row in rows
        if isinstance(row, dict)
    ] if isinstance(rows, list) else []


def _affected_communities(
    community_rows: list[dict[str, Any]],
    changed_entity_ids: set[str],
) -> list[dict[str, Any]]:
    if not changed_entity_ids:
        return []
    has_children: set[int] = set()
    for row in community_rows:
        parent = row.get("parent_id")
        if parent is None:
            continue
        try:
            has_children.add(int(parent))
        except (TypeError, ValueError):
            continue
    entries: list[dict[str, Any]] = []
    for row in community_rows:
        if row.get("absorbed_into") is not None:
            continue
        cid_raw = row.get("community_id")
        if cid_raw is None:
            continue
        try:
            cid = int(cid_raw)
        except (TypeError, ValueError):
            continue
        if cid in has_children:
            continue
        members = row.get("member_entity_ids") or []
        if not isinstance(members, (list, tuple, set)):
            members = []
        member_ids = {
            str(member)
            for member in members
            if member is not None
        }
        overlap = changed_entity_ids.intersection(member_ids)
        if not overlap:
            continue
        label = (
            row.get("llm_label")
            or row.get("heuristic_label")
            or row.get("name")
            or f"community-{cid}"
        )
        entries.append({
            "community_id": cid,
            "label": str(label),
            "changed_entity_count": len(overlap),
        })
    entries.sort(
        key=lambda entry: (
            entry["community_id"],
            entry["label"],
        )
    )
    return entries


def _render_markdown(
    structured: dict[str, Any],
    response_format: str,
) -> str:
    meta = structured["meta"]
    runs = structured["runs"]
    stats = structured["stats"]
    affected = structured["affected_communities"]
    lines: list[str] = [
        f"## Batho Changes — {meta.get('repo', '')}",
        (
            f"- Artifact generation: {meta.get('artifact_generation', 0)} "
            f"(resolved via: {meta.get('resolved_via', '')})"
        ),
        f"- Runs: {len(runs)}",
        (
            f"- Changes: {stats['total']} total"
            + (" (summary only)" if structured["summary_only"] else "")
        ),
    ]
    if stats["by_change_kind"]:
        lines.append(
            "- By change kind: "
            + ", ".join(
                f"{kind}={count}"
                for kind, count in sorted(stats["by_change_kind"].items())
            )
        )
    if stats["by_entity_type"]:
        lines.append(
            "- By entity type: "
            + ", ".join(
                f"{etype}={count}"
                for etype, count in sorted(stats["by_entity_type"].items())
            )
        )
    lines.append("")
    lines.append("### Runs")
    if not runs:
        lines.append("- (none)")
    else:
        for run in runs:
            line = (
                f"- `{run['run_uuid']}` [{run['run_type']}] "
                f"{run['status']} {run['started_at']}"
            )
            if response_format == "detailed":
                line += (
                    f" (commit: {run['git_commit'] or 'N/A'}, "
                    f"branch: {run['git_branch'] or 'N/A'}, "
                    f"entities: {run['entity_count']}, "
                    f"rels: {run['rel_count']}, "
                    f"files: {run['file_count']})"
                )
            elif run.get("git_commit"):
                line += f" (commit: {run['git_commit']})"
            lines.append(line)
    if structured["summary_only"]:
        lines.extend(["", "### Changes", "- (omitted; summary_only=true)"])
    else:
        changes = structured.get("changes", [])
        lines.extend(["", f"### Changes ({len(changes)})"])
        if not changes:
            lines.append("- (none)")
        else:
            for change in changes:
                base = (
                    f"- [{change['change_kind']}] {change['entity_name']} "
                    f"[{change['entity_type']}] in `{change['file_path']}`"
                )
                if response_format == "detailed":
                    base += f" (`{change['entity_id']}`)"
                    lines.append(base)
                    if change["changed_fields"]:
                        lines.append(
                            "  Changed: " + ", ".join(change["changed_fields"])
                        )
                    if change["old_hash"] or change["new_hash"]:
                        lines.append(
                            f"  Hash: {change['old_hash'] or '?'} → "
                            f"{change['new_hash'] or '?'}"
                        )
                else:
                    lines.append(base)
    lines.extend(["", "### Affected Communities"])
    if meta.get("communities_unavailable"):
        lines.append("- (communities table unavailable)")
    elif not affected:
        lines.append("- (none)")
    else:
        for community in affected:
            lines.append(
                f"- [{community['community_id']}] {community['label']} — "
                f"{community['changed_entity_count']} changed entities"
            )
    return "\n".join(lines)


def register(app: FastMCP, ctx: Any) -> None:
    if "batho_changes" not in ctx.allowed_names:
        return

    @app.tool(
        title="Batho Changes",
        output_schema=_tool_output_schema(SCHEMA),
        meta=_tool_meta("retrieval", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    def batho_changes(
        repo: str | None = None,
        run_id: str | None = None,
        since: str | None = None,
        to_run_id: str | None = None,
        change_kind: str | None = None,
        entity_type: str | None = None,
        file_path: str | None = None,
        include_community_impact: bool = True,
        summary_only: bool = False,
        limit: int = DEFAULT_LIMIT,
        offset: int = 0,
        response_format: str = "concise",
    ) -> ToolResult:
        """View run deltas, inclusive run ranges, and run summaries in one call.

        USE as the single changes/history view: select one run with run_id
        (same changelog rows as get_delta; default selects the latest patch
        run) or an inclusive since/to_run_id range by runs order (since alone
        spans through the latest run). Filter by change_kind, entity_type
        (uppercase-normalized), and file_path. Returns selected run summaries,
        normalized changes sorted (run order asc, file_path asc, entity_id asc,
        change_kind asc), stats, affected communities, and pagination. Set
        summary_only=true to omit changes (pagination null); missing tables
        degrade to empty lists with meta notes. Nothing is written.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            run_id: Specific run id to inspect. Mutually exclusive with since/to_run_id.
            since: Inclusive range start run id in runs order. Alone, spans to the latest run.
            to_run_id: Inclusive range end run id in runs order. Alone, spans from the earliest run.
            change_kind: Filter to 'added', 'removed', 'modified', or 'renamed'.
            entity_type: Filter by entity type (case-insensitive, normalized uppercase).
            file_path: Filter to a repo-relative file path.
            include_community_impact: Include affected communities from the communities table. Default True.
            summary_only: Omit changes and return stats/communities only; pagination is null. Default False.
            limit: Maximum changes returned per page (1..500; larger values capped). Default 100.
            offset: Zero-based pagination offset. Default 0.
            response_format: 'concise' (default) or 'detailed'.
        """
        if response_format not in VALID_RESPONSE_FORMATS:
            return err(
                f"Invalid response_format: '{response_format}'. Valid values: ['concise', 'detailed'].",
                error_type=CLIENT_ERROR,
                hint="Use 'concise' (default) or 'detailed'.",
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            return err(
                f"limit must be an integer between 1 and {MAX_LIMIT}.",
                error_type=CLIENT_ERROR,
                hint=f"Use limit={DEFAULT_LIMIT} (default, capped at {MAX_LIMIT}).",
            )
        limit = min(limit, MAX_LIMIT)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            return err(
                "offset must be a non-negative integer.",
                error_type=CLIENT_ERROR,
                hint="Use offset=0 for the first page.",
            )
        if not isinstance(include_community_impact, bool):
            return err(
                "include_community_impact must be a boolean.",
                error_type=CLIENT_ERROR,
                hint="Use include_community_impact=true or false.",
            )
        if not isinstance(summary_only, bool):
            return err(
                "summary_only must be a boolean.",
                error_type=CLIENT_ERROR,
                hint="Use summary_only=true or false.",
            )

        normalized_run_id: str | None = None
        if run_id is not None:
            if not isinstance(run_id, str) or not run_id.strip():
                return err(
                    "run_id must be a non-empty string.",
                    error_type=CLIENT_ERROR,
                    hint="Pass a run id from the runs list or omit run_id.",
                )
            normalized_run_id = run_id.strip()

        normalized_since: str | None = None
        if since is not None:
            if not isinstance(since, str) or not since.strip():
                return err(
                    "since must be a non-empty string.",
                    error_type=CLIENT_ERROR,
                    hint="Pass a run id from the runs list or omit since.",
                )
            normalized_since = since.strip()

        normalized_to_run_id: str | None = None
        if to_run_id is not None:
            if not isinstance(to_run_id, str) or not to_run_id.strip():
                return err(
                    "to_run_id must be a non-empty string.",
                    error_type=CLIENT_ERROR,
                    hint="Pass a run id from the runs list or omit to_run_id.",
                )
            normalized_to_run_id = to_run_id.strip()

        if normalized_run_id is not None and (
            normalized_since is not None or normalized_to_run_id is not None
        ):
            return err(
                "run_id is mutually exclusive with since/to_run_id.",
                error_type=CLIENT_ERROR,
                hint="Pass either run_id, or since and/or to_run_id, not both.",
            )

        if change_kind is not None:
            if (
                not isinstance(change_kind, str)
                or change_kind not in _VALID_CHANGE_KIND_SET
            ):
                return err(
                    f"Invalid change_kind: '{change_kind}'. Valid values: {list(VALID_CHANGE_KINDS)}.",
                    error_type=CLIENT_ERROR,
                    hint="Use 'added', 'removed', 'modified', or 'renamed'.",
                )

        normalized_entity_type: str | None = None
        if entity_type is not None:
            if not isinstance(entity_type, str) or not entity_type.strip():
                return err(
                    "entity_type must be a non-empty string.",
                    error_type=CLIENT_ERROR,
                    hint="Pass an entity type like 'FUNCTION' or 'CLASS'.",
                )
            normalized_entity_type = entity_type.strip().upper()

        normalized_file_path: str | None = None
        if file_path is not None:
            if not isinstance(file_path, str) or not file_path.strip():
                return err(
                    "file_path must be a non-empty string.",
                    error_type=CLIENT_ERROR,
                    hint="Pass a repo-relative path like 'src/app.py'.",
                )
            normalized_file_path = _normalize_path(file_path)
            if not normalized_file_path:
                return err(
                    "file_path must be a non-empty repo-relative path.",
                    error_type=CLIENT_ERROR,
                    hint="Pass a repo-relative path like 'src/app.py'.",
                )

        try:
            repo_name, reader, resolved_via = _resolve_repo_for_ctx(repo, ctx)
        except ValueError as exc:
            return err(
                str(exc),
                error_type=CLIENT_ERROR,
                hint="Call list_repos to see available repos.",
            )

        entry = (
            ctx.registry.get(repo_name)
            if getattr(ctx, "registry", None)
            else None
        )
        if entry is not None:
            artifact_err = _check_artifact_for_repo(entry)
            if artifact_err:
                return err(
                    artifact_err,
                    error_type=EXTERNAL_ERROR,
                    hint="Run 'batho build' first to create the artifact.",
                )
        root = str(Path(entry.path).resolve()) if entry is not None else repo_name
        manifest_path = resolve_bundle_dir(root) / "meta.json"
        if not manifest_path.exists():
            return err(
                f"No Batho artifact found at {manifest_path.parent}.",
                error_type=EXTERNAL_ERROR,
                hint="Run 'batho build' first to create the artifact.",
            )

        generation = _manifest_gen(reader)
        runs_raw, runs_available = _load_runs(reader)
        selected_run_rows, select_err = _select_runs(
            reader=reader,
            runs_raw=runs_raw,
            run_id=normalized_run_id,
            since=normalized_since,
            to_run_id=normalized_to_run_id,
        )
        if select_err is not None:
            return select_err

        output_runs = [_normalize_run(row) for row in selected_run_rows]
        selected_uuids = [run["run_uuid"] for run in output_runs]
        selected_uuid_set = {uuid for uuid in selected_uuids if uuid}
        run_order: dict[str, int] = {}
        for idx, row in enumerate(runs_raw):
            uuid = str(row.get("run_uuid") or "")
            if uuid and uuid not in run_order:
                run_order[uuid] = idx
        for idx, uuid in enumerate(selected_uuids):
            if uuid and uuid not in run_order:
                run_order[uuid] = idx

        changelog_raw, changelog_available = _load_changelog(reader)
        file_paths = _load_file_paths(reader) if changelog_raw else {}

        filtered_changes: list[dict[str, Any]] = []
        if changelog_available and selected_uuid_set:
            for row in changelog_raw:
                row_run_uuid = str(row.get("run_uuid") or "")
                if row_run_uuid not in selected_uuid_set:
                    continue
                if change_kind is not None:
                    if str(row.get("change_kind") or "") != change_kind:
                        continue
                if normalized_entity_type is not None:
                    if (
                        str(row.get("entity_type") or "").upper()
                        != normalized_entity_type
                    ):
                        continue
                if normalized_file_path is not None:
                    row_path = _normalize_path(
                        _change_path(row, file_paths)
                    )
                    if row_path != normalized_file_path:
                        continue
                filtered_changes.append(_normalize_change(row, file_paths))

        filtered_changes.sort(
            key=lambda change: _change_sort_key(change, run_order)
        )

        by_change_kind: dict[str, int] = {}
        by_entity_type: dict[str, int] = {}
        changed_entity_ids: set[str] = set()
        for change in filtered_changes:
            kind = change["change_kind"]
            entity_type_value = change["entity_type"]
            by_change_kind[kind] = by_change_kind.get(kind, 0) + 1
            by_entity_type[entity_type_value] = (
                by_entity_type.get(entity_type_value, 0) + 1
            )
            if change["entity_id"]:
                changed_entity_ids.add(change["entity_id"])

        stats: dict[str, Any] = {
            "total": len(filtered_changes),
            "by_change_kind": {
                key: by_change_kind[key] for key in sorted(by_change_kind)
            },
            "by_entity_type": {
                key: by_entity_type[key] for key in sorted(by_entity_type)
            },
        }

        if summary_only:
            pagination: dict[str, Any] | None = None
            page_changes: list[dict[str, Any]] = []
        else:
            page_changes = filtered_changes[offset : offset + limit]
            pagination = _pagination_block(
                limit=limit,
                offset=offset,
                total=len(filtered_changes),
                returned=len(page_changes),
            )

        applied_filters: dict[str, Any] = {}
        if normalized_run_id is not None:
            applied_filters["run_id"] = normalized_run_id
        if normalized_since is not None:
            applied_filters["since"] = normalized_since
        if normalized_to_run_id is not None:
            applied_filters["to_run_id"] = normalized_to_run_id
        if change_kind is not None:
            applied_filters["change_kind"] = change_kind
        if normalized_entity_type is not None:
            applied_filters["entity_type"] = normalized_entity_type
        if normalized_file_path is not None:
            applied_filters["file_path"] = normalized_file_path

        meta: dict[str, Any] = {
            "repo": repo_name,
            "resolved_via": resolved_via,
            "artifact_generation": generation,
            "applied_filters": applied_filters,
            "pagination": pagination,
        }
        if not runs_available:
            meta["runs_unavailable"] = True
        if not changelog_available:
            meta["changelog_unavailable"] = True

        if include_community_impact:
            community_rows = _load_communities(reader)
            if community_rows is None:
                affected_communities: list[dict[str, Any]] = []
                meta["communities_unavailable"] = True
            else:
                affected_communities = _affected_communities(
                    community_rows,
                    changed_entity_ids,
                )
        else:
            affected_communities = []

        structured: dict[str, Any] = {
            "artifact_generation": generation,
            "runs": output_runs,
            "changes": page_changes,
            "stats": stats,
            "affected_communities": affected_communities,
            "summary_only": summary_only,
            "meta": meta,
        }
        if summary_only:
            structured.pop("changes")

        markdown = _render_markdown(structured, response_format)
        return ToolResult(
            content=[TextContent(type="text", text=markdown)],
            structured_content=structured,
        )
