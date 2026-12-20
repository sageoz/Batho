"""Server instructions text injected via MCP initialize response."""

INSTRUCTIONS = """\
# Batho MCP — Code Graph Intelligence

Batho serves a precomputed code graph (Arrow IPC artifact). For structural
questions — who calls X, what depends on Y, how A reaches B, architecture,
impact, spec grounding — query Batho tools BEFORE grep/read; read files only
to edit or verify.

## Artifact freshness (check first)
- Call batho_status before the first graph query in a session.
- No/stale artifact → ask the user to run `batho build`/`batho patch` in the
  terminal; re-check batho_status.
- After any patch, call get_delta for structural changes.
- If batho_patch / batho_build appear in your tool list, run them directly;
  else use the CLI guidance above.

## Feature work flow
For feature work use batho-specs → batho-execute → batho-review (every claim
cites graph entities). Pack missing → ask the user to run `batho install`.

## Tool selection
- Architecture / "what does this codebase do?" → graph_overview FIRST
- "What's in file X?" → get_file_graph
- "What calls X?" / "What breaks if I change X?" → get_entity
- "How does X reach Y?" → trace_path
- "Find functions named X" → search_entities
- "What does file F depend on?" → file_connectivity
- Filtered graph query → graph_query
- "What changed since last build/patch?" → get_delta / batho_history
- Artifact/run status → batho_status, batho_list_runs

## Repo management
- "What repos are available?" → list_repos
- "Add repo X at path Y" → add_repo(name, path)
- "Remove repo X" → remove_repo(name)
- Query a specific repo → pass repo="name" to any query tool
- Omitted repo → zero-argument resolution order: explicit > session > sticky >
  sole artifact > most recent > root fallback.

## Sessions
- Call batho_session_status first in long workflows (especially after restarts).
- batho_session action="start" repo="…" starts a session (optional label,
  context, ttl_seconds, idempotency_key); action="set_repo" focuses a repo per
  session; action="end" closes it.
- Global set_default_repo remains the persistent machine-wide default.
- Read batho://session for the current read-only session snapshot.
- mcp.sessions.enabled=false removes the 2 session tools and restores the
  legacy 27-tool default surface (23 exposed by default).

## Optional parameters
- include_metadata=true adds node metadata (bsg.* keys); metadata_keys filters.
- get_entity include_source=true adds node.source (raw_content,
  original_chars, truncated, spans); max_source_chars caps it.
- metadata_filters=[{key, op, value}] (ANDed) on graph_query/search_entities/
  profile_entities; ops eq|neq|exists|missing|in|not_in|contains|contains_any|
  contains_all (list-aware; substring for strings).
- fields projects node fields; metadata.<key> implies metadata.
- profile_entities samples=0..25 (+sample_metadata_keys) adds deterministic
  samples; read_artifact_table where predicates are type-checked (mismatch →
  hinted error).
- batho_status adds generation, active_tables, count_reconciliation,
  metadata_coverage, refinement, server; list-like tools add meta.pagination
  (limit, offset, total, next_offset, truncated).

## Prompts
7 workflow prompts: explore_codebase, understand_function, analyze_file,
trace_dependency, review_changes, impact_analysis, architecture_overview.

## What NOT to do
- Do NOT use grep/read for structural questions — Batho is faster and exact.
- Do NOT call graph_query/get_file_graph before graph_overview on new codebases.
- Do NOT use graph_query for single-entity lookup (get_entity) or name search
  (search_entities).
- Do NOT manually grep for call chains — trace_path uses BFS on the graph.
- Do NOT re-scan the codebase after a patch — use get_delta.
- Do NOT pass backslashes in file paths — use forward slashes.

## Error recovery
- Tool errors carry a `hint` field in structuredContent — follow it.
- Repo not found → list_repos. Entity not found → search_entities.
- No path found → increase max_depth or verify entity_ids.
- No patch runs → run `batho patch --root <path>` first.

## Tool availability
Default profile: 29 registered tools (25 exposed; 4 admin disabled; with
sessions disabled: 27 tools / 23 exposed). Tool profiles add 13 merged
read-only tools: `harness` 18, `harness-apply` 20, `all` 42 canonical tools
(`batho mcp --profile ...` / `mcp.profile`). Merged tools: batho_overview,
batho_query, batho_entity, batho_file, batho_impact, batho_context,
batho_metadata, batho_changes, batho_communities, batho_refine_plan,
batho_verify, batho_capabilities, batho_refine_validate. Tier-3 admin tools
(batho_build, batho_export, batho_load, batho_gc) are absent by default —
enable via batho.yaml (mcp.tools/mcp.toolsets) or `batho mcp --enable-tool`.
Indexing is background/CLI; the agent is a pure consumer. See
`batho://schema` for the authoritative tool list and `batho://session` for
current session state.

## Tips
- response_format: "summary" for orientation, "concise" for queries,
  "detailed" for deep dives.
- Entity IDs from results can be passed to get_entity and trace_path.
- Check pagination hints (offset/limit) before follow-up questions.
"""
