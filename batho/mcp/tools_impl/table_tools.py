"""batho/mcp/tools_impl/table_tools.py — registration for batho_table"""

from __future__ import annotations

import json
from typing import Any

from fastmcp import FastMCP
from fastmcp.tools import ToolResult
from mcp.types import (
    TextContent,
    ToolAnnotations,
)

from batho.mcp._support import (
    artifact_error_for_resolution,
    check_artifact_for_repo,
    pagination_block,
    tool_meta,
    tool_output_schema,
)
from batho.mcp.errors import (
    CLIENT_ERROR,
    EXTERNAL_ERROR,
    err,
)
from batho.mcp.tools_impl.runtime import ToolRuntime
from batho.mcp.tools_impl.schemas_admin import READ_ARTIFACT_TABLE_OUTPUT_SCHEMA
from batho.utils.logging import get_logger

LOGGER = get_logger(__name__, component="mcp.tools.table_tools")


def register_table_tools(app: FastMCP, rt: ToolRuntime) -> None:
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
        title="Read Artifact Table",
        output_schema=tool_output_schema(READ_ARTIFACT_TABLE_OUTPUT_SCHEMA),
        meta=tool_meta("refinement", True),
        annotations=ToolAnnotations(
            readOnlyHint=True,
            openWorldHint=False,
            destructiveHint=False,
            idempotentHint=True,
        ),
    )
    def batho_table(
        repo: str | None = None,
        table: str = "agent_views",
        describe: bool = False,
        columns: list[str] | None = None,
        where: dict[str, Any] | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> ToolResult:
        """Get raw rows from an artifact table with projection, one predicate, and hard caps — the Level-2 escape hatch behind the bespoke tools.

        USE only when the bespoke tools cannot express the need
        (batho_refine_plan for loop state, batho_communities for community
        bundles, batho_metadata for aggregations — those return the engine's
        computed truth; this returns raw rows). Call with describe=true
        FIRST to learn the schema — never guess column names. DO NOT USE for
        aggregations (the tool never groups — that is batho_metadata), for
        single-entity lookup (batho_entity), or for graph traversal
        (batho_query). Returns {rows, total_unfiltered, truncated,
        columns_returned}; row cap 1000; metadata_json is parsed only when
        explicitly requested via columns; describe=true returns
        {tables: [{table, columns, row_count}]} instead of rows.

        Args:
            repo: Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status).
            table: Allowlisted logical table: agent_views | file_tracking | communities | rels_views | runs | run_artifacts | storage_views | workspace_manifests — or "all" with describe=true.
            describe: Return the schema (column names + Arrow types + row counts) instead of rows; ignores columns/where/limit/offset.
            columns: Column projection (unknown columns are rejected with the available list). metadata_json is parsed to a dict only when requested here.
            where: Single predicate {column, op, value}; op: eq | neq | lt | gt | starts_with | is_null | not_null. No conjunctive queries — need one? ask for a bespoke tool.
            limit: Row cap, clamped to 1000 (default 200).
            offset: Row offset after the predicate, before the cap.
        """
        allowlist = (
            "agent_views",
            "file_tracking",
            "communities",
            "rels_views",
            "runs",
            "run_artifacts",
            "storage_views",
            "workspace_manifests",
        )
        if table not in allowlist and not (describe and table == "all"):
            return err(
                f"Table '{table}' is not allowlisted.",
                error_type=CLIENT_ERROR,
                hint=f"Allowed tables: {list(allowlist)} (or 'all' with describe=true).",
            )
        ops_allowed = {"eq", "neq", "lt", "gt", "starts_with", "is_null", "not_null"}
        if where is not None:
            if (
                not isinstance(where, dict)
                or "column" not in where
                or where.get("op") not in ops_allowed
            ):
                return err(
                    f"Invalid where predicate: {where!r}.",
                    error_type=CLIENT_ERROR,
                    hint=f"Needs {{column, op, value}} with op in {sorted(ops_allowed)} "
                    "(value not required for is_null/not_null).",
                )
        try:
            repo_name, reader, resolved_via = app_context.resolve_repo(repo)
        except ValueError as e:
            return err(
                str(e),
                error_type=CLIENT_ERROR,
                hint="Call batho_repos(action='list') to see available repos.",
            )
        _artifact_entry = registry.get(repo_name) if registry else None
        artifact_error = artifact_error_for_resolution(repo_name, _artifact_entry)
        if artifact_error is not None:
            return artifact_error
        entry = registry.get(repo_name) if registry else None
        if entry:
            artifact_err = check_artifact_for_repo(entry)
            if artifact_err:
                return err(
                    artifact_err,
                    error_type=EXTERNAL_ERROR,
                    hint="Run 'batho build' first to create the artifact.",
                )

        import pyarrow.compute as pc

        # ---- describe mode: schema discovery, never guess columns ---------
        if describe:
            describe_tables = list(allowlist) if table == "all" else [table]
            sections: list[dict[str, Any]] = []
            for t in describe_tables:
                try:
                    t_src = reader.read_table(t)
                except Exception as exc:
                    LOGGER.debug(
                        "read_artifact_table_describe_failed",
                        table=t,
                        error_type=type(exc).__name__,
                    )
                    sections.append(
                        {"table": t, "error": "table unavailable in this artifact"}
                    )
                    continue
                cols = [
                    {"name": name, "type": str(t_src.schema.field(name).type)}
                    for name in t_src.schema.names
                ]
                section: dict[str, Any] = {
                    "table": t,
                    "columns": cols,
                    "row_count": t_src.num_rows,
                }
                if t == "run_artifacts":
                    section["payload_guarded"] = True
                    section["note"] = (
                        "multi-MB *_json payload columns are excluded from the "
                        "default view — project them explicitly via columns"
                    )
                sections.append(section)
            structured = {
                "tables": sections,
                "meta": {
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "describe": True,
                    "pagination": pagination_block(
                        limit=len(sections),
                        offset=0,
                        total=len(sections),
                        returned=len(sections),
                    ),
                },
            }
            lines = []
            for s in sections:
                if "error" in s:
                    lines.append(f"- {s['table']}: {s['error']}")
                    continue
                names = ", ".join(c["name"] for c in s["columns"])
                guard = " (payload-guarded)" if s.get("payload_guarded") else ""
                lines.append(f"- {s['table']} ({s['row_count']} rows){guard}: {names}")
            res = ToolResult(
                content=[
                    TextContent(
                        type="text",
                        text=(
                            f"## Artifact schema — {repo_name}\n\n" + "\n".join(lines)
                        ),
                    )
                ],
                structured_content=structured,
            )
            return _inject_banner(res, repo_name)

        src = reader.read_table(table)
        if src.num_rows == 0:
            empty_limit = max(1, min(int(limit), 1000))
            empty_offset = max(0, int(offset))
            structured = {
                "rows": [],
                "total_unfiltered": 0,
                "truncated": False,
                "columns_returned": [],
                "meta": {
                    "repo": repo_name,
                    "resolved_via": resolved_via,
                    "table": table,
                    "offset": empty_offset,
                    "limit": empty_limit,
                    "pagination": pagination_block(
                        limit=empty_limit,
                        offset=empty_offset,
                        total=0,
                        returned=0,
                    ),
                },
            }
            res = ToolResult(
                content=[TextContent(type="text", text=f"## {table} — empty")],
                structured_content=structured,
            )
            return _inject_banner(res, repo_name)

        schema_names = list(src.schema.names)
        if columns:
            unknown = [c for c in columns if c not in schema_names]
            if unknown:
                return err(
                    f"Unknown columns: {unknown}.",
                    error_type=CLIENT_ERROR,
                    hint=f"Available columns in {table}: {schema_names}",
                )

        filtered = src
        if where:
            col = where["column"]
            if col not in schema_names:
                return err(
                    f"Unknown where column '{col}'.",
                    error_type=CLIENT_ERROR,
                    hint=f"Available columns in {table}: {schema_names}",
                )
            op, value = where["op"], where.get("value")
            col_arr = filtered.column(col)
            # Type-aware predicate teaching (run-3: `absorbed_into neq ""`
            # crashed with a raw pyarrow kernel error — int32 vs string).
            # A mismatch must be a teaching error, never a kernel traceback.
            if op not in ("is_null", "not_null") and value is not None:
                import pyarrow as pa

                col_type = src.schema.field(col).type
                type_name = str(col_type)
                is_str = pa.types.is_string(col_type) or pa.types.is_large_string(
                    col_type
                )
                is_num = pa.types.is_integer(col_type) or pa.types.is_floating(col_type)
                mismatches: list[str] = []
                if is_str and not isinstance(value, str):
                    mismatches.append(
                        f"column '{col}' is {type_name} — pass a string operand "
                        f"(or use is_null/not_null)"
                    )
                elif is_num and isinstance(value, str):
                    mismatches.append(
                        f"column '{col}' is {type_name} — pass a number, not a string "
                        f"(or use is_null/not_null for absence checks)"
                    )
                elif pa.types.is_boolean(col_type) and not isinstance(value, bool):
                    mismatches.append(f"column '{col}' is boolean — pass true/false")
                if op == "starts_with" and not is_str:
                    mismatches.append(
                        f"starts_with requires a string column; '{col}' is {type_name}"
                    )
                if mismatches:
                    return err(
                        f"Type mismatch in where predicate: {mismatches[0]}",
                        error_type=CLIENT_ERROR,
                        hint=f"Call with describe=true to see column types; "
                        f"available columns in {table}: {schema_names}",
                    )
            if op == "eq":
                filtered = filtered.filter(pc.equal(col_arr, value))
            elif op == "neq":
                filtered = filtered.filter(pc.not_equal(col_arr, value))
            elif op == "lt":
                filtered = filtered.filter(pc.less(col_arr, value))
            elif op == "gt":
                filtered = filtered.filter(pc.greater(col_arr, value))
            elif op == "starts_with":
                filtered = filtered.filter(pc.starts_with(col_arr, str(value)))
            elif op == "is_null":
                filtered = filtered.filter(pc.is_null(col_arr))
            elif op == "not_null":
                filtered = filtered.filter(pc.is_valid(col_arr))

        total_unfiltered = filtered.num_rows
        limit_clamped = max(1, min(int(limit), 1000))
        offset_clamped = max(0, int(offset))
        window = filtered.slice(offset_clamped, limit_clamped)

        # Projection. run_artifacts payload columns are opt-in only — the
        # default view is metadata (run_uuid, created_at), never the blobs.
        heavy = {"run_artifacts"} and table == "run_artifacts"
        payload_cols = {
            c for c in schema_names if c.endswith("_json") and c != "metadata_json"
        }
        if columns:
            proj = columns
        elif heavy:
            proj = [c for c in schema_names if c not in payload_cols]
        else:
            proj = schema_names

        rows = window.select(proj).to_pylist()
        if "metadata_json" in proj:
            parsed = []
            for r in rows:
                raw = r.get("metadata_json")
                if isinstance(raw, str):
                    try:
                        r["metadata_json"] = json.loads(raw)
                    except (ValueError, TypeError) as exc:
                        LOGGER.debug(
                            "read_artifact_table_metadata_invalid",
                            table=table,
                            error_type=type(exc).__name__,
                        )
                parsed.append(r)
            rows = parsed

        pagination = pagination_block(
            limit=limit_clamped,
            offset=offset_clamped,
            total=total_unfiltered,
            returned=len(rows),
        )
        truncated = pagination["truncated"]
        structured = {
            "rows": rows,
            "total_unfiltered": total_unfiltered,
            "truncated": truncated,
            "columns_returned": proj,
            "meta": {
                "repo": repo_name,
                "resolved_via": resolved_via,
                "table": table,
                "offset": offset_clamped,
                "limit": limit_clamped,
                "pagination": pagination,
            },
        }

        # Task: rows must be VISIBLE in text — a header-only text payload
        # made the L2 escape hatch blind (the 3rd-run "omitting rows" report:
        # the agent saw "30 rows" and zero rows). Render the first 20 rows
        # compactly; the full set stays in structured_content.
        def _fmt_cell(v: Any) -> str:
            s = v if isinstance(v, str) else json.dumps(v, default=str)
            return s if len(s) <= 80 else s[:77] + "..."

        text_rows = [
            " | ".join(f"{k}={_fmt_cell(v)}" for k, v in r.items()) for r in rows[:20]
        ]
        body = "\n".join(text_rows) if text_rows else "(no rows)"
        tail = ""
        if len(rows) > 20:
            tail = f"\n(+{len(rows) - 20} more rows in structured_content.rows)"
        elif truncated:
            tail = "\n(more rows available — raise limit or paginate via offset)"
        res = ToolResult(
            content=[
                TextContent(
                    type="text",
                    text=(
                        f"## {table} — {len(rows)} rows "
                        f"(of {total_unfiltered} after filter; truncated: {truncated})\n\n"
                        f"{body}{tail}"
                    ),
                )
            ],
            structured_content=structured,
        )
        return _inject_banner(res, repo_name)
