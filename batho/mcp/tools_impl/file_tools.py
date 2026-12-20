"""batho/mcp/tools_impl/file_tools.py — legacy registration for get_file_graph, file_connectivity"""

from __future__ import annotations

import json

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
    canonicalize_input_path,
    file_paths_map,
    manifest_gen,
    resolve_field_projection,
    tool_meta,
    tool_output_schema,
    validate_positive_int,
    validate_rel_filters,
    validate_response_format,
)
from batho.mcp.entity_resolution import (
    KIND_EXTERNAL_PACKAGE,
    KIND_EXTERNAL_STDLIB,
    KIND_EXTERNAL_UNRESOLVED,
    external_ref_root,
    get_resolver,
    is_unresolved,
    redirect_endpoint,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    err,
)
from batho.mcp.graph_builder import (
    build_dual_output,
    build_meta,
    estimate_tokens,
    format_file_connectivity,
    normalize_legacy_rel_rows,
    truncate_to_budget,
)
from batho.mcp.metadata import (
    MetadataFilterError,
    validate_metadata_keys,
)
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas import (
    FILE_CONNECTIVITY_OUTPUT_SCHEMA,
    FILE_GRAPH_OUTPUT_SCHEMA,
)
from batho.utils.path_sanitizer import PathSecurityError

from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.file_tools")


def register_file_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="Get File Graph",
        output_schema=tool_output_schema(FILE_GRAPH_OUTPUT_SCHEMA),
        meta=tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def get_file_graph(
        file_path: str,
        repo: str | None = None,
        include_cross_file_refs: bool = True,
        response_format: str = "concise",
        max_tokens: int = 25000,
        include_metadata: bool = False,
        metadata_keys: list[str] | None = None,
        fields: list[str] | None = None,
    ) -> ToolResult:
        """Get all entities and relationships within a single file.

        USE instead of reading the whole file when you need its structure —
        all entities and relationships in one call, optionally with cross-file
        reference stubs. DO NOT USE read/grep for file structure, and do NOT
        use graph_query for single-file analysis (this is faster and more
        complete). Returns graph.nodes + graph.edges scoped to the file.

        Args:
            file_path: Path to the file (relative to repo root, forward slashes).
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            include_cross_file_refs: If True (default), includes stub entities from cross-file references.
            response_format: 'concise' (default), 'detailed'.
            max_tokens: Maximum tokens for content field. Default: 25000.
            include_metadata: If True, include persisted entity metadata (bsg.* keys, etc.)
                in node `metadata` fields. Default False (metadata: {}).
            metadata_keys: Optional subset of metadata keys to include (with include_metadata=True).
            fields: Optional projection of node fields (e.g. ["id","name","file",
                "metadata.bsg.category"]). Only requested node fields are emitted.
        """
        fmt_err = validate_response_format(response_format)
        if fmt_err is not None:
            return fmt_err
        tokens_err = validate_positive_int("max_tokens", max_tokens)
        if tokens_err is not None:
            return tokens_err
        try:
            metadata_keys = validate_metadata_keys(metadata_keys)
            projection, eff_include_metadata, eff_metadata_keys = resolve_field_projection(
                fields, include_metadata, metadata_keys
            )
        except (ValueError, MetadataFilterError) as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="metadata_keys must be a list of strings; fields must be valid node fields or metadata.<key>.")
        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(str(e), error_type=CLIENT_ERROR, hint="Call list_repos to see available repos.")
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error

        try:
            norm_fp = canonicalize_input_path(str(file_path))
        except PathSecurityError as exc:
            return err(
                f"Invalid file_path: {exc}",
                error_type=CLIENT_ERROR,
                hint="Pass a repo-relative forward-slash path (e.g. 'src/main.py').",
            )
        fid = reader.file_id_for_path(norm_fp)
        if fid is None:
            return err(f"File not indexed: {norm_fp}",
                         error_type=CLIENT_ERROR, hint="Use graph_overview to see all indexed files.")

        file_artifacts = reader.get_file_artifacts_by_id(fid, include_storage=True)
        agent_rows = file_artifacts.get("agent_view", []) if file_artifacts else []
        rels_rows = file_artifacts.get("rels_view", []) if file_artifacts else []
        storage_rows = file_artifacts.get("storage_view", []) if file_artifacts else []
        # T15: re-classify legacy inverse types so output matches fresh artifacts.
        rels_rows = normalize_legacy_rel_rows(rels_rows)

        # T20-display: rewrite stub endpoints to their resolved definitions
        # for display (raw stub id preserved in metadata.stub_id), matching
        # trace_path / graph_query semantics.
        if rels_rows:
            fg_resolver = get_resolver(reader)
            fg_cache: dict[str, str] = {}
            for r in rels_rows:
                tid = r.get("target_id", "")
                if is_unresolved(tid):
                    new_tid = redirect_endpoint(fg_resolver, tid, fg_cache)
                    if new_tid != tid:
                        r["target_id"] = new_tid
                        try:
                            dmeta = json.loads(r.get("metadata_json") or "{}")
                        except (ValueError, TypeError):
                            dmeta = {}
                        dmeta["stub_id"] = tid
                        r["metadata_json"] = json.dumps(dmeta)

        if include_cross_file_refs and rels_rows:
            agent_table = reader.read_table("agent_views")
            if agent_table.num_rows > 0:
                known_ids = {r.get("entity_id", "") for r in agent_rows}
                cross_ids = set()
                for rel in rels_rows:
                    sid = rel.get("source_id", "")
                    tid = rel.get("target_id", "")
                    if sid and sid not in known_ids:
                        cross_ids.add(sid)
                    if tid and tid not in known_ids:
                        cross_ids.add(tid)
                if cross_ids:
                    mask = pc.is_in(agent_table.column("entity_id"), value_set=pa.array(list(cross_ids)))
                    matched = agent_table.filter(mask)
                    if matched.num_rows > 0:
                        agent_rows.extend(matched.to_pylist())

        file_paths = file_paths_map(reader)
        gen = manifest_gen(reader)

        # T21: file-level connectivity (both directions) via endpoint resolution.
        resolver = get_resolver(reader)
        outgoing_agg: dict[str, dict[str, int]] = {}
        incoming_agg: dict[str, dict[str, int]] = {}
        for rel, sf, tf in resolver.cross_file_edges():
            rt = rel.get("relation_type", "")
            if sf == fid:
                outgoing_agg.setdefault(resolver.path_for_file(tf) or f"file:{tf}", {}).setdefault(rt, 0)
                outgoing_agg[resolver.path_for_file(tf) or f"file:{tf}"][rt] += 1
            elif tf == fid:
                incoming_agg.setdefault(resolver.path_for_file(sf) or f"file:{sf}", {}).setdefault(rt, 0)
                incoming_agg[resolver.path_for_file(sf) or f"file:{sf}"][rt] += 1
        file_dependencies = {
            "outgoing": [
                {"file": fp, "relations": rels} for fp, rels in sorted(outgoing_agg.items())
            ],
            "incoming": [
                {"file": fp, "relations": rels} for fp, rels in sorted(incoming_agg.items())
            ],
        }

        markdown, structured = build_dual_output(
            agent_rows, rels_rows, file_paths,
            storage_rows=storage_rows if response_format == "detailed" else None,
            response_format=response_format, max_tokens=max_tokens,
            offset=0, limit=len(agent_rows),
            total_nodes=len(agent_rows), total_edges=len(rels_rows),
            artifact_generation=gen,
            resolver=resolver,
            include_metadata=eff_include_metadata,
            metadata_keys=eff_metadata_keys,
            max_metadata_value_chars=limits_obj.max_metadata_value_chars,
            projection=projection,
        )
        structured.setdefault("meta", {})["resolved_via"] = resolved_via
        structured["file_dependencies"] = file_dependencies
        res = ToolResult(content=[TextContent(type="text", text=markdown)], structured_content=structured)
        return _inject_banner(res, repo_name, file_path=norm_fp)

    @app.tool(
        title="File Connectivity",
        output_schema=tool_output_schema(FILE_CONNECTIVITY_OUTPUT_SCHEMA),
        meta=tool_meta("retrieval", True),
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False, destructiveHint=False, idempotentHint=True),
    )
    def file_connectivity(
        file_path: str,
        repo: str | None = None,
        direction: str = "both",
        include_external: bool = False,
        min_confidence: float | None = None,
        response_format: str = "concise",
        max_tokens: int = 25000,
    ) -> ToolResult:
        """Get file-level connectivity: which files this file depends on and which files depend on it.

        USE instead of reading imports — cross-file references are resolved to
        their defining files and aggregated per file with relation-type counts
        and confidence. Ideal for dependency-graph UIs and impact analysis
        ("who breaks if I change this file?"). DO NOT USE for entity-level
        callers (use get_entity) or intra-file structure (use get_file_graph).
        Returns depends_on / depended_on_by cell lists with direction-aware
        `via` symbol names, plus external stdlib/unresolved stats.

        Args:
            file_path: Path to the file (relative to repo root, forward slashes).
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            direction: 'outgoing' (files this file depends on), 'incoming'
                (files that depend on it), or 'both' (default).
            include_external: If True, includes stdlib/external references. Default: False.
            min_confidence: Only include edges with confidence >= this value (0.0-1.0).
            response_format: 'concise' (default), 'detailed'.
            max_tokens: Maximum tokens for content field. Default: 25000.
        """
        _role_mask, validation_err = validate_rel_filters(None, min_confidence, direction)
        if validation_err is not None:
            return validation_err
        fmt_err = validate_response_format(response_format)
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

        try:
            norm_fp = canonicalize_input_path(str(file_path))
        except PathSecurityError as exc:
            return err(
                f"Invalid file_path: {exc}",
                error_type=CLIENT_ERROR,
                hint="Pass a repo-relative forward-slash path (e.g. 'src/main.py').",
            )
        fid = reader.file_id_for_path(norm_fp)
        if fid is None:
            return err(f"File not indexed: {norm_fp}",
                         error_type=CLIENT_ERROR, hint="Use graph_overview to see all indexed files.")

        resolver = get_resolver(reader)
        gen = manifest_gen(reader)

        outgoing_rows = [(rel, sf, tf) for rel, sf, tf in resolver.cross_file_edges() if sf == fid]
        incoming_rows = [(rel, sf, tf) for rel, sf, tf in resolver.cross_file_edges() if tf == fid]
        if direction == "outgoing":
            incoming_rows = []
        elif direction == "incoming":
            outgoing_rows = []

        def _aggregate(rows: list[tuple[dict, int, int]]) -> list[dict]:
            buckets: dict[str, dict[str, dict]] = {}
            for rel, sf, tf in rows:
                conf = rel.get("confidence")
                if min_confidence is not None and (conf if conf is not None else 1.0) < min_confidence:
                    continue
                other_fid = tf if sf == fid else sf
                other_fp = resolver.path_for_file(other_fid) or f"file:{other_fid}"
                rt = rel.get("relation_type", "")
                cell = buckets.setdefault(other_fp, {}).setdefault(
                    rt, {"count": 0, "max_confidence": 0.0, "via": []},
                )
                cell["count"] += 1
                cell["max_confidence"] = max(cell["max_confidence"], conf if conf is not None else 1.0)
                # Direction-aware via naming: outgoing rows name the referenced
                # (remote) symbol; incoming rows name the referencing (caller)
                # symbol — "other.py depends on us via their_caller".
                via_eid = rel.get("target_id", "") if sf == fid else rel.get("source_id", "")
                via_name = resolver.name_for(via_eid)
                if via_name and via_name not in cell["via"]:
                    cell["via"].append(via_name)
            return [
                {
                    "file": fp,
                    "relations": {
                        rt: {
                            "count": cell["count"],
                            "max_confidence": round(cell["max_confidence"], 3),
                            "via": cell["via"],
                        }
                        for rt, cell in sorted(rels.items())
                    },
                }
                for fp, rels in sorted(buckets.items())
            ]

        depends_on = _aggregate(outgoing_rows)
        depended_on_by = _aggregate(incoming_rows)

        external: dict = {"stdlib": [], "packages": [], "unresolved_count": 0}
        file_rels = reader.get_file_artifacts_by_id(fid).get("rels_view", [])
        for rel in file_rels:
            if rel.get("relation_type") == "CONTAINS":
                continue
            tgt = resolver.resolve(rel.get("target_id", ""))
            if tgt.kind == KIND_EXTERNAL_STDLIB:
                # Parse the stdlib root via the resolver's stub_fqn (single
                # choke point for stub-ID parsing) so dot-normalized Rust
                # scoped refs (unresolved:scope::std.io.Write) report "std"
                # instead of the bare last segment. Resolved stdlib ids
                # (batho stdlib <lang> <ns> <mod>) yield the module name.
                root = external_ref_root(rel["target_id"])
                if root:
                    external["stdlib"].append(root)
            elif tgt.kind == KIND_EXTERNAL_PACKAGE:
                root = external_ref_root(rel["target_id"])
                if root:
                    external["packages"].append(root)
            elif tgt.kind == KIND_EXTERNAL_UNRESOLVED:
                external["unresolved_count"] += 1
        external["stdlib"] = sorted(set(external["stdlib"]))
        external["packages"] = sorted(set(external["packages"]))

        stats = {
            "outgoing_files": len(depends_on),
            "incoming_files": len(depended_on_by),
            "unresolved_stubs": external["unresolved_count"],
            "artifact_generation": gen,
        }

        markdown = format_file_connectivity(
            norm_fp, depends_on, depended_on_by,
            external=external if include_external else None,
            stats=stats,
            detailed=(response_format == "detailed"),
        )
        truncated_md, was_truncated = truncate_to_budget(markdown, max_tokens)
        if was_truncated:
            truncated_md += f"\n\n---\nTruncated to fit {max_tokens} token budget."

        structured = {
            "file": norm_fp,
            "depends_on": depends_on,
            "depended_on_by": depended_on_by,
            "external": external,
            "stats": stats,
            "meta": build_meta(
                total_nodes=stats["outgoing_files"] + stats["incoming_files"],
                total_edges=stats["outgoing_files"] + stats["incoming_files"],
                returned_nodes=len(depends_on) + len(depended_on_by),
                returned_edges=len(depends_on) + len(depended_on_by),
                offset=0, limit=len(depends_on) + len(depended_on_by),
                truncated=was_truncated, generation=gen,
                tokens_used=estimate_tokens(truncated_md), token_budget=max_tokens,
            ),
        }
        structured["meta"]["resolved_via"] = resolved_via
        res = ToolResult(content=[TextContent(type="text", text=truncated_md)], structured_content=structured)
        return _inject_banner(res, repo_name, file_path=norm_fp)
