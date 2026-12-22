"""Server instructions text injected via MCP initialize response."""

INSTRUCTIONS = """\
# Batho MCP — Code Graph Intelligence

Batho serves a precomputed code graph (Arrow IPC artifact). For structural
questions — who calls X, what depends on Y, how A reaches B, architecture,
impact, spec grounding — query Batho tools BEFORE grep/read; read files only
to edit or verify.

## Artifact freshness (check first)
- Call batho_status before the first graph query in a session.
- No/stale artifact → run batho_maintenance(action="build") or
  batho_maintenance(action="patch"); if batho_maintenance is not in your tool
  list, ask the user to run `batho build`/`batho patch` in the terminal.
  Re-check batho_status.
- After any patch, call batho_changes for structural changes.

## Feature work flow
For feature work use batho-specs → batho-execute → batho-review (every claim
cites graph entities). Pack missing → ask the user to run `batho install`.

## Tool selection
- Architecture / "what does this codebase do?" → batho_overview FIRST
- "What's in file X?" / "What does file F depend on?" → batho_file
- "What calls X?" → batho_entity (incoming relations)
- "What breaks if I change X?" → batho_impact (blast radius)
- "How does X reach Y?" → batho_path (BFS over the graph)
- "Find functions named X" / filtered graph query → batho_query
- Token-budgeted evidence bundle for a scope → batho_context
- "What changed since last build/patch?" → batho_changes
- Community structure/worklists → batho_communities
- Metadata catalog / key profiling → batho_metadata
- Artifact/run status → batho_status
- Raw artifact rows (escape hatch) → batho_table
- Verify entity/file/community references → batho_verify
- Server identity/effective tools/vocabulary → batho_capabilities

## Repo management
- "What repos are available?" → batho_repos(action="list")
- "Add repo X at path Y" → batho_repos(action="add", name=..., path=...)
- "Remove repo X" → batho_repos(action="remove", name=...)
- Persistent machine-wide default → batho_repos(action="set_default")
- Query a specific repo → pass repo="name" to any query tool
- Omitted repo → zero-argument resolution order: explicit > session > sticky >
  sole artifact > most recent > root fallback.

## Sessions
- Call batho_session_status first in long workflows (especially after restarts).
- batho_session action="start" repo="…" starts a session (optional label,
  context, ttl_seconds, idempotency_key); action="set_repo" focuses a repo per
  session; action="end" closes it.
- Read batho://session for the current read-only session snapshot.
- mcp.sessions.enabled=false removes the 2 session tools (20 tools exposed).

## Optional parameters
- include_metadata=true adds node metadata (bsg.* keys); metadata_keys filters.
- batho_entity/batho_file include_source=true adds source with byte/line
  spans; max_source_chars caps it.
- metadata_filters=[{key, op, value}] (ANDed) on batho_query/batho_metadata;
  ops eq|neq|exists|missing|in|not_in|contains|contains_any|contains_all
  (list-aware; substring for strings).
- batho_status adds generation, active_tables, count_reconciliation,
  metadata_coverage, refinement, server; list-like tools add meta.pagination
  (limit, offset, total, next_offset, truncated).

## Prompts
7 workflow prompts: explore_codebase, understand_function, analyze_file,
trace_dependency, review_changes, impact_analysis, architecture_overview.

## What NOT to do
- Do NOT use grep/read for structural questions — Batho is faster and exact.
- Do NOT call batho_query/batho_file before batho_overview on new codebases.
- Do NOT use batho_query with regex for plain name search — pass the exact
  name and let ranking resolve it.
- Do NOT manually grep for call chains — batho_path uses BFS on the graph.
- Do NOT re-scan the codebase after a patch — use batho_changes.
- Do NOT pass backslashes in file paths — use forward slashes.

## Error recovery
- Tool errors carry a `hint` field in structuredContent — follow it.
- Repo not found → batho_repos(action="list"). Entity not found → batho_query.
- No path found → increase max_depth or verify entity_ids.
- No patch runs → run batho_maintenance(action="patch") or `batho patch` first.

## Tips
- response_format: "summary" for orientation, "concise" for queries,
  "detailed" for deep dives.
- Entity IDs from results can be passed to batho_entity and batho_path.
- Check pagination hints (offset/limit) before follow-up questions.
- See `batho://schema` for the authoritative tool list and `batho://session`
  for current session state.
"""
