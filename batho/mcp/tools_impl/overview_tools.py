"""batho/mcp/tools_impl/overview_tools.py — legacy registration for graph_overview"""

from __future__ import annotations

import json
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import (
    TextContent,
    ToolAnnotations,
)

from batho.mcp._support import (
    artifact_error_for_resolution,
    check_artifact_for_repo,
    manifest_gen,
    quarantined_entity_ids,
    tool_meta,
    tool_output_schema,
    validate_positive_int,
    validate_response_format,
    value_counts_dict,
)
from batho.mcp.community_summaries import (
    format_communities_for_overview,
    load_communities,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.graph_builder import (
    estimate_tokens,
    format_summary,
    truncate_to_budget,
)
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas import OVERVIEW_OUTPUT_SCHEMA
from batho.modules.storage.arrow_bundle.paths import resolve_bundle_dir

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.overview_tools")


def _format_compact_overview(stats: dict, communities: list[dict]) -> str:
    """Compact markdown overview for response_format='concise'."""
    lines = [
        "## Codebase Overview (concise)",
        f"- Entities: {stats.get('total_entities', 0)} "
        f"(stubs: {stats.get('stub_entity_count', 0)}, "
        f"quarantined: {stats.get('quarantined_entities', 0)})",
        f"- Relationships: {stats.get('total_relationships', 0)} "
        f"(ambiguous edges: {stats.get('ambiguous_edge_count', 0)})",
        f"- Files: {stats.get('total_files', 0)}",
        f"- Artifact generation: {stats.get('artifact_generation', 0)}",
    ]
    breakdown = stats.get("entity_breakdown") or {}
    if breakdown:
        top_types = sorted(breakdown.items(), key=lambda kv: (-kv[1], str(kv[0])))[:5]
        lines.append(
            "- Top entity types: "
            + ", ".join(f"{k} {v}" for k, v in top_types)
        )
    rels = stats.get("relationship_breakdown") or {}
    if rels:
        top_rels = sorted(rels.items(), key=lambda kv: (-kv[1], str(kv[0])))[:5]
        lines.append(
            "- Top relationships: " + ", ".join(f"{k} {v}" for k, v in top_rels)
        )
    if communities:
        lines.append("- Communities:")
        for comm in communities[:5]:
            label = comm.get("label") if isinstance(comm, dict) else None
            if label:
                lines.append(f"  - {label}")
    return "\n".join(lines)


def register_overview_tools(app: FastMCP, rt: ToolRuntime) -> None:
    """Register legacy tools owned by this module."""
    registry = rt.registry
    default_root = rt.default_root
    watcher = rt.watcher
    limits_obj = rt.limits
    app_context = rt.app_context
    reader_pool = rt.reader_pool
    status_server_state = rt.status_server_state
    _inject_banner = rt.inject_banner

    @app.tool(
        title="Graph Overview",
        output_schema=tool_output_schema(OVERVIEW_OUTPUT_SCHEMA),
        meta=tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def graph_overview(
        repo: str | None = None,
        response_format: str = "summary",
        max_tokens: int = 25000,
    ) -> ToolResult:
        """Get a high-level overview of the codebase graph.

        USE FIRST for any unfamiliar codebase — entity counts, relationship
        breakdown, file list, and community summaries give context for all
        subsequent queries. DO NOT USE for entity-level detail (use get_entity)
        or per-file structure (use get_file_graph); and do NOT call graph_query
        or get_file_graph before this on a new codebase. Returns a markdown
        summary plus structured stats and community summaries.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder: sticky default (set_default_repo) → sole repo with an artifact → most recently built repo with an artifact (deterministic). See batho_status.
            response_format: Output verbosity: 'summary' (default, ~200 tokens), 'concise', or 'detailed'.
            max_tokens: Maximum tokens for the content field. Default: 25000.
        """
        fmt_err = validate_response_format(
            response_format, allowed=("summary", "concise", "detailed")
        )
        if fmt_err is not None:
            return fmt_err
        tokens_err = validate_positive_int("max_tokens", max_tokens)
        if tokens_err is not None:
            return tokens_err
        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = check_artifact_for_repo(entry)
            if artifact_err:
                return err(artifact_err, error_type=EXTERNAL_ERROR, hint="Run 'batho build' first to create the artifact.")
        root = str(Path(entry.path).resolve()) if entry else repo_name

        runs = reader.get_all_runs()
        if not runs:
            return err("No runs found.",
                         error_type=EXTERNAL_ERROR, hint="Run 'batho build --root <path>' first to create the artifact.")
        latest = runs[-1]

        agent_table = reader.read_table("agent_views")
        rels_table = reader.read_table("rels_views")
        tracking = reader.get_all_file_tracking()

        entity_type_counts: dict[str, int] = {}
        stub_entity_count = 0
        quarantined_count = 0
        first_party_table = agent_table
        if agent_table.num_rows > 0:
            # T13: contextual stubs are identifiable by the `unresolved:` ID
            # prefix (their type is EXTERNAL_SYMBOL in new artifacts, so the
            # type breakdown alone cannot distinguish them from materialized
            # externals). Arrow pre-filter avoids a full Python scan.
            stub_mask = pc.starts_with(agent_table.column("entity_id"), "unresolved:")
            # Aggregate instead of filter().num_rows — no table materialized
            # just to count (pc.sum of an empty mask is null -> 0).
            stub_entity_count = pc.sum(pc.cast(stub_mask, pa.int64())).as_py() or 0
            # T2-quarantine: entity-type counts and per-file counts report
            # resolved entities only; the stub count stays visible separately.
            first_party_table = agent_table.filter(pc.invert(stub_mask))
            # T3-quarantine: plugin-flagged entities (bsg.noise /
            # bsg.quarantined metadata) are likewise excluded from headline
            # counts and reported as a separate total.
            quarantined_ids = quarantined_entity_ids(first_party_table)
            quarantined_count = len(quarantined_ids)
            if quarantined_ids:
                first_party_table = first_party_table.filter(
                    pc.invert(
                        pc.is_in(
                            first_party_table.column("entity_id"),
                            value_set=pa.array(list(quarantined_ids)),
                        )
                    )
                )
            entity_type_counts = value_counts_dict(
                first_party_table.column("entity_type")
            )

        rel_type_counts: dict[str, int] = {}
        ambiguous_edge_count = 0
        if rels_table.num_rows > 0:
            rel_type_counts = value_counts_dict(rels_table.column("relation_type"))
            # T08: Count ambiguous edges. Use Arrow compute to pre-filter
            # metadata_json for rows containing '"ambiguous"' before JSON-parsing
            # only the matched subset (avoids full to_pylist on large repos).
            if "metadata_json" in rels_table.schema.names:
                import json as _json
                meta_col = rels_table.column("metadata_json")
                # Fast null-filter: only non-null rows
                non_null_mask = pc.is_valid(meta_col)
                non_null_table = rels_table.filter(non_null_mask)
                if non_null_table.num_rows > 0:
                    # Substring filter for '"ambiguous"' to narrow candidates
                    amb_mask = pc.match_substring(
                        non_null_table.column("metadata_json"), '"ambiguous"'
                    )
                    amb_table = non_null_table.filter(amb_mask)
                    # Only JSON-parse the small matched subset
                    for meta_str in amb_table.column("metadata_json").to_pylist():
                        if meta_str:
                            try:
                                meta = _json.loads(meta_str)
                                if meta.get("ambiguous"):
                                    ambiguous_edge_count += 1
                            except (ValueError, TypeError) as exc:
                                LOGGER.debug(
                                    "overview_edge_metadata_invalid",
                                    error_type=type(exc).__name__,
                                )

        files_list = []
        entity_counts_by_file: dict[str, int] = {}
        if first_party_table.num_rows > 0:
            fid_to_path = {tr.get("file_id"): fp for fp, tr in tracking.items()}
            for fid, count in value_counts_dict(
                first_party_table.column("file_id")
            ).items():
                fp = fid_to_path.get(fid)
                if fp:
                    entity_counts_by_file[fp] = count
        for fp, tr in tracking.items():
            files_list.append({"path": fp, "entities": entity_counts_by_file.get(fp, 0), "indexed": tr.get("is_indexed", False)})
        files_list.sort(key=lambda x: x["path"])

        # Resolution-quality stats: stub states (T5 persistence), dangling
        # edges, duplicate entity rows, and unindexed files with reasons.
        stub_states: dict[str, int] = {}
        if agent_table.num_rows > 0 and "metadata_json" in agent_table.schema.names:
            stub_tbl = agent_table.filter(
                pc.starts_with(agent_table.column("entity_id"), "unresolved:")
            )
            if stub_tbl.num_rows > 0:
                _meta_col = stub_tbl.column("metadata_json")
                _cand = stub_tbl.filter(
                    pc.and_(
                        pc.is_valid(_meta_col),
                        pc.match_substring_regex(_meta_col, '"stub_resolution_state"'),
                    )
                )
                for _ms in _cand.column("metadata_json").to_pylist():
                    try:
                        _m = json.loads(_ms)
                    except (ValueError, TypeError) as exc:
                        LOGGER.debug(
                            "overview_stub_metadata_invalid",
                            error_type=type(exc).__name__,
                        )
                        continue
                    _s = str(_m.get("stub_resolution_state", "pending"))
                    stub_states[_s] = stub_states.get(_s, 0) + 1
                _no_state = stub_tbl.num_rows - _cand.num_rows
                if _no_state:
                    stub_states["unknown"] = stub_states.get("unknown", 0) + _no_state

        dangling_edges = 0
        if rels_table.num_rows > 0:
            dangling_edges = pc.sum(pc.cast(
                pc.starts_with(rels_table.column("target_id"), "unresolved:"),
                pa.int64(),
            )).as_py() or 0

        duplicate_entity_rows = 0
        if agent_table.num_rows > 0:
            _counts = pc.value_counts(agent_table.column("entity_id"))
            duplicate_entity_rows = sum(
                c - 1 for c in _counts.field("counts").to_pylist() if c > 1
            )

        files_skipped = [
            {"path": fp, "reason": "not_indexed"}
            for fp, tr in sorted(tracking.items())
            if not tr.get("is_indexed", False)
        ]

        stats = {
            "total_entities": first_party_table.num_rows,
            "total_relationships": rels_table.num_rows,
            "total_files": len(tracking),
            "entity_breakdown": entity_type_counts,
            "stub_entity_count": stub_entity_count,
            "unresolved_refs": stub_entity_count,
            "stub_states": stub_states,
            "dangling_edges": dangling_edges,
            "duplicate_entity_rows": duplicate_entity_rows,
            "quarantined_entities": quarantined_count,
            "relationship_breakdown": rel_type_counts,
            "ambiguous_edge_count": ambiguous_edge_count,
            "files": files_list,
            "files_skipped": files_skipped,
            "run_id": latest.get("run_uuid"),
            "git_commit": latest.get("git_commit"),
            "artifact_generation": manifest_gen(reader),
        }

        artifact_dir = resolve_bundle_dir(root)
        communities_raw = load_communities(artifact_dir)
        try:
            from batho.core.config import get_config_cached

            _comm_cfg = get_config_cached().get("community_detection", {})
            _top_n = int(_comm_cfg.get("overview_top_n", 12))
        except Exception as exc:
            LOGGER.debug(
                "overview_community_top_n_default",
                error_type=type(exc).__name__,
            )
            _top_n = 12
        communities = format_communities_for_overview(communities_raw, top_n=_top_n)

        if response_format == "concise":
            markdown = _format_compact_overview(stats, communities)
        else:
            markdown = format_summary(stats, communities)
            if response_format == "detailed" and files_list:
                detail_lines = ["", "### All Indexed Files"]
                for fentry in files_list:
                    suffix = "" if fentry.get("indexed", False) else ", not indexed"
                    detail_lines.append(
                        f"- `{fentry['path']}` ({fentry['entities']} entities{suffix})"
                    )
                markdown += "\n".join(detail_lines)
        markdown, truncated = truncate_to_budget(markdown, max_tokens)
        if truncated:
            markdown += f"\n\n---\nTruncated to fit {max_tokens} token budget. Use graph_query with file_path filters for detailed per-file data."

        structured = {
            "overview": {
                "stats": stats,
                "communities": communities,
            },
            "meta": {
                "artifact_generation": stats["artifact_generation"],
                "tokens_used": estimate_tokens(markdown),
                "token_budget": max_tokens,
                "truncated": truncated,
                "resolved_via": resolved_via,
            },
        }
        res = ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        return _inject_banner(res, repo_name)
