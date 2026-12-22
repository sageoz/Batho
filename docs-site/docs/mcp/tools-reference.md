---
sidebar_position: 5
title: "Tools Reference"
description: "Documentation for the 22-tool harness-only Batho MCP surface"
---

# MCP Tools Reference

All Batho MCP tools return dual output:
- **`content`** — Compact markdown for the AI model (token-optimized)
- **`structuredContent`** — Full JSON for programmatic consumers

All graph tools accept `repo` as an optional parameter. If omitted, the repo is resolved via the artifact-aware ladder (explicit > session > sticky default > sole artifact repo > most recently built). Use `batho_repos(action="list")` to see available repos.

## Tool Surface

The MCP server exposes a single **harness** profile: 22 `batho_*` tools covering merged reads, path/repos/maintenance, refine trial/apply, and sessions. The legacy `default` profile and legacy tool names (`graph_overview`, `get_entity`, `trace_path`, …) have been removed.

| Group | Tools |
|-------|-------|
| Orientation & search | `batho_overview`, `batho_query`, `batho_entity`, `batho_file`, `batho_impact`, `batho_context`, `batho_path` |
| Metadata, history & diagnostics | `batho_metadata`, `batho_changes`, `batho_communities`, `batho_table`, `batho_status` |
| Refinement loop | `batho_refine_plan`, `batho_refine_validate`, `batho_refine_trial`, `batho_refine_apply` |
| Verification & discovery | `batho_verify`, `batho_capabilities` |
| Registry & maintenance | `batho_repos`, `batho_maintenance` |
| Sessions | `batho_session`, `batho_session_status` |

## Tool Gating

**All 22 tools register by default** — nothing is hidden. Two config keys adjust the surface in `batho.yaml`:

```yaml
mcp:
  tools:
    # Blocklist — these tools disappear from tools/list.
    # Example: a read-only surface for shared or unattended hosts:
    disabled: []  # [batho_maintenance, batho_refine_apply, batho_refine_trial, batho_repos, batho_session]
    # Allowlist — if set, ONLY these tools register (disabled is ignored):
    enabled: null  # [batho_overview, batho_query, batho_entity, batho_file, batho_path]
```

The CLI flag `--enable-tool <name>` (repeatable) re-enables a blocklisted tool for one server process. With `mcp.sessions.enabled=false` the two session tools are absent (20 tools exposed).

Mutating tools (candidates for blocklisting on shared hosts):

| Tool | Why it mutates |
|------|----------------|
| `batho_maintenance` | Runs `build`/`patch`/`fix`/`export`/`gc`/`load` as subprocesses |
| `batho_refine_apply` | Publishes refinement plugins and community decisions into `.batho` |
| `batho_refine_trial` | Evaluates one refinement candidate, writes scratch state |
| `batho_repos` | Mutates `~/.batho/mcp-repos.json` |
| `batho_session` | Writes the durable session store |

## Annotations (MCP tool hints)

Every tool declares `ToolAnnotations` so hosts can auto-approve read-only
calls and gate destructive ones:

| Tool | readOnlyHint | destructiveHint | idempotentHint | openWorldHint |
|------|--------------|-----------------|----------------|---------------|
| `batho_capabilities` | true | false | true | false |
| `batho_changes` | true | false | true | false |
| `batho_communities` | true | false | true | false |
| `batho_context` | true | false | true | false |
| `batho_entity` | true | false | true | false |
| `batho_file` | true | false | true | false |
| `batho_impact` | true | false | true | false |
| `batho_maintenance` | false | true | false | true |
| `batho_metadata` | true | false | true | false |
| `batho_overview` | true | false | true | false |
| `batho_path` | true | false | true | false |
| `batho_query` | true | false | true | false |
| `batho_refine_apply` | false | true | true | false |
| `batho_refine_plan` | true | false | true | false |
| `batho_refine_trial` | false | true | false | false |
| `batho_refine_validate` | true | false | true | false |
| `batho_repos` | false | true | true | false |
| `batho_session` | false | false | false | false |
| `batho_session_status` | true | false | true | false |
| `batho_status` | true | false | true | false |
| `batho_table` | true | false | true | false |
| `batho_verify` | true | false | true | false |

## outputSchema (structured outputs)

All 22 tools declare an `outputSchema` (MCP 2025-06-18) matching their
`structuredContent` shape, so hosts can validate responses and render typed
UIs. `batho_capabilities` returns the effective catalog in one call; the
versioned descriptors also ship in the repo at
`test-and-benchmark-suite/tests/fixtures/golden/mcp/tool_definitions_harness_22.json`.

Tool descriptions follow a **USE when / DO NOT USE when** template (the
biggest measured lever on tool-selection accuracy), and the server ships a
top-level `instructions` string with Batho-first routing guidance.

---

## `batho_overview`

One-call read-only orientation: counts, breakdowns, communities, quality warnings.

USE FIRST in any unfamiliar codebase or workflow to obtain a deterministic
orientation snapshot without chaining separate status, community,
and quality queries. DO NOT USE for entity-level detail (use
batho_entity) or raw artifact rows (use batho_table); nothing is written.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `max_tokens` | integer | — | Maximum tokens for the content field. Default: 25000. |
| `repo` | string | — | Name of the registered repo. If None, resolves via the artifact-aware ladder: sticky default (set via batho_repos) → sole repo with an artifact → most recently built repo with an artifact (deterministic). See batho_status. |
| `response_format` | string | — | Markdown verbosity: 'summary' (default), 'concise', or 'detailed'. |

## `batho_query`

Unified ranked and filtered code-graph query tool.

USE for any code-graph search or filtered traversal: ranked name search
(``query``), entity/type/category/role relation filters, metadata
filters, deterministic edges, field/metadata projection, and pagination.
DO NOT USE for single-entity dossiers (use ``batho_entity``), file
dossiers (use ``batho_file``), or raw table access (use
``batho_table``). Returns dual-output markdown content plus
structured graph nodes/edges and meta (pagination, applied_filters,
artifact_generation).

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `confidence_threshold` | number | — | Minimum edge confidence in [0.0, 1.0]. |
| `entity_categories` | string[] | — | Entity categories to expand via ENTITY_CATEGORIES (OR within list, combined with entity_types using OR semantics). |
| `entity_types` | string[] | — | Entity types to include (case-insensitive, OR within list). |
| `fields` | string[] | — | Optional node field projection (allowed node fields or `metadata.<key>`). |
| `file_path` | string | — | Restrict to a repo-relative file path. |
| `include_metadata` | boolean | — | Include persisted node metadata. Default False. |
| `include_quarantined` | boolean | — | Include plugin-quarantined entities. Default False. |
| `include_relations` | boolean | — | Include edges in the result. Default True. |
| `include_unresolved` | boolean | — | Include unresolved reference stub entities. Default False. |
| `limit` | integer | — | Maximum nodes returned per page (1..500). Default 50. |
| `max_tokens` | integer | — | Token budget for markdown content. Default 25000. |
| `metadata_filters` | object[] | — | Metadata predicate list `[{key, op, value}]` ANDed together. |
| `metadata_keys` | string[] | — | Optional subset of metadata keys to expose. |
| `name_pattern` | string | — | Regex pattern matching entity names. |
| `offset` | integer | — | Zero-based pagination offset. Default 0. |
| `query` | string | — | Optional name substring or regex query; ranked via search_ranking. |
| `relation_direction` | string | — | Edge direction relative to returned nodes: 'both', 'outgoing', or 'incoming'. |
| `relation_types` | string[] | — | Relationship types to include on returned edges (case-insensitive, OR within list). |
| `repo` | string | — | Registered repo name. None resolves via the artifact-aware ladder. |
| `response_format` | string | — | 'concise' (default) or 'detailed' markdown content. |
| `symbol_roles` | string[] | — | Symbol roles filtering both edges and participating entities (OR within list). |

## `batho_entity`

Get a complete read-only dossier for one entity by exact id or unique name.

USE for docs, specs, reviews, and QA — one call assembles what would
otherwise require separate file, community, and change-history queries.
Resolves by
exact entity_id (including unresolved: stubs) or unique exact name with
optional file_path scope; ambiguous names return AMBIGUOUS_ENTITY with
ranked candidates and missing entities return ENTITY_NOT_FOUND with
nearest real matches. Returns metadata (default on), optional source
with byte/line spans, bounded deterministic relations, leaf community,
optional capped history/delta, citations, and meta.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `entity_id` | string | — | Exact entity id (including unresolved: stubs). Mutually exclusive with name. |
| `file_path` | string | — | Optional repo-relative file path scope for name resolution. |
| `include_community` | boolean | — | Include the leaf non-absorbed community. Default True. |
| `include_delta` | boolean | — | Include up to 10 newest delta rows. Default False. |
| `include_history` | boolean | — | Include up to 10 newest history rows. Default False. |
| `include_metadata` | boolean | — | Include persisted entity metadata. Default True. |
| `include_relations` | boolean | — | Include relations touching the entity. Default True. |
| `include_source` | boolean | — | Include source code from storage_views with spans. Default False. |
| `max_source_chars` | integer | — | Maximum source characters returned when include_source=True. |
| `max_tokens` | integer | — | Maximum tokens for the markdown content. Default 25000. |
| `metadata_keys` | string[] | — | Optional subset of metadata keys to include. |
| `name` | string | — | Exact entity display name. Mutually exclusive with entity_id. |
| `relation_direction` | string | — | 'both' (default), 'outgoing', or 'incoming'. |
| `relation_types` | string[] | — | Optional list of relation types to include. |
| `repo` | string | — | Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status). |
| `response_format` | string | — | 'detailed' (default) or 'concise'. |

## `batho_file`

Get a complete read-only dossier for one tracked file.

USE when you need a file's entities, internal edges, cross-file
references, dependency summary, manifest context, and citations in
one call. Resolves exact
tracked paths after normalization (rejecting traversal/absolute paths);
missing files return FILE_NOT_FOUND with deterministic top-5 suffix
matches. Entities include all rows in the file (stubs and quarantined
included), sorted by start_line then entity_id and capped at 2000 with
entities_truncated. Metadata is included by default; fields and
metadata_keys project rows. Cross-file refs can be disabled, and
connectivity aggregates via the endpoint resolver. manifest_context
lists matching workspace_manifests rows (longest ancestor first).

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `fields` | string[] | — | Optional projection of entity node fields (or `metadata.<key>`). |
| `file_path` | string | Yes | Repo-relative path to the tracked file (forward slashes). |
| `include_connectivity` | boolean | — | Include file-level connectivity summary. Default True. |
| `include_cross_file_refs` | boolean | — | Include cross-file reference edges. Default True (null when False). |
| `include_external` | boolean | — | Include stdlib/external references in markdown connectivity. Default False. |
| `include_metadata` | boolean | — | Include persisted entity metadata. Default True. |
| `include_source` | boolean | — | Include source code from storage_views with spans. Default False. |
| `max_source_chars` | integer | — | Maximum source characters returned when include_source=True. |
| `max_tokens` | integer | — | Maximum tokens for the markdown content. Default 25000. |
| `metadata_keys` | string[] | — | Optional subset of metadata keys to include. |
| `min_confidence` | number | — | Only include edges with confidence >= this value (0.0-1.0). |
| `relation_direction` | string | — | Connectivity direction: 'both' (default), 'outgoing', or 'incoming'. |
| `relation_types` | string[] | — | Optional list of relation types to include in edges/connectivity. |
| `repo` | string | — | Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status). |
| `response_format` | string | — | 'concise' (default) or 'detailed'. |

## `batho_impact`

Compute a deterministic, read-only blast-radius impact report.

USE to answer "what depends on X / what breaks if I change X" for an
entity (exact id or unique name) or a tracked file. Performs a bounded
BFS with direction/max_depth(1..4)/relation_types(default 18 structural)/
symbol_roles/confidence filters, excludes the seed, unresolved stubs,
and quarantined entities from affected sets, and aggregates affected
entities, files, leaf non-absorbed communities, relation counts, and
fixed deterministic risk hints. Nothing is written and repeated calls
are byte-identical.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `confidence_threshold` | number | — | Optional minimum edge confidence in [0.0, 1.0]. |
| `direction` | string | — | 'incoming' (default), 'outgoing', or 'both'. |
| `include_communities` | boolean | — | Include affected leaf non-absorbed communities. Default True. |
| `limit` | integer | — | Maximum affected_entities returned, clamped to 1..500. Default 100. |
| `max_depth` | integer | — | BFS depth limit, clamped to 1..4. Default 2. |
| `max_tokens` | integer | — | Token budget for markdown content. Default 25000. |
| `relation_types` | string[] | — | Optional structural relation types; defaults to the 18 trace-traversable types. |
| `repo` | string | — | Registered repo name; omitted resolves via the artifact-aware ladder. |
| `response_format` | string | — | 'concise' (default) or 'detailed'. |
| `scope` | object | Yes | Object `{"kind": "entity" \| "file", "value": "..."}`. |
| `symbol_roles` | string[] | — | Optional symbol role filter list (OR semantics). |

## `batho_context`

Build a deterministic, token-budgeted evidence bundle for a scope.

USE for grounded evidence gathering over one entity, file, community,
or query: returns ordered evidence items (entity/file/community/
relation/source) with citations, a canonical ordering digest that
pins repeatable retrieval, greedy token budgeting, and offset
continuation. DO NOT USE for raw table reads (batho_table) or
for mutations — this tool is read-only.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `artifact_generation` | integer | — | Optional expected artifact generation; mismatch returns STALE_GENERATION. |
| `depth` | integer | — | Entity neighbor traversal depth, 0..3. Default 1. |
| `include_community` | boolean | — | Include community evidence for entity scope. Default True. |
| `include_metadata` | boolean | — | Include persisted entity metadata. Default True. |
| `include_relations` | boolean | — | Include relation evidence. Default True. |
| `include_source` | boolean | — | Include source evidence when available. Default True. |
| `metadata_keys` | string[] | — | Optional subset of metadata keys to include. |
| `offset` | integer | — | Zero-based evidence offset for continuation. Default 0. |
| `repo` | string | — | Registered repo name. None resolves via the artifact-aware ladder. |
| `scope` | object | Yes | Object `{kind: "entity"\|"file"\|"community"\|"query", value}`. |
| `token_budget` | integer | — | Maximum estimated tokens of evidence, 256..50000. Default 8000. |

## `batho_path`

Find the shortest dependency path between two entities in the code graph using BFS.

USE for multi-hop 'how does A reach B' or 'what is the call chain from
A to B' — BFS over the pre-built graph with relation types at each hop.
DO NOT USE grep to trace call chains, and do NOT use this for
single-hop caller lookup (use batho_entity) or name search (use
batho_query first to resolve entity_ids). Returns the ordered path
with depth and per-hop relation types.

Traversal is default-deny: only whitelisted structural edge kinds are
expanded (CALLS > INHERITS/IMPLEMENTS > IMPORTS > READS/WRITES >
CONTAINS > other structural relations). Non-structural kinds —
RATIONALE_FOR or any future annotation/inferred relation —
are never traversed, even if they would shorten the path, and an
explicit relation_types filter can only narrow the whitelist. Among
equal-length paths, the one whose earliest hops use higher-priority
edge kinds is returned; remaining ties resolve deterministically by
entity_id ordering. meta.edge_priority reports the preference order,
the edge kinds used, and any non-structural kinds excluded.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `confidence_threshold` | number | — | Only traverse edges with confidence >= threshold (0.0 to 1.0). Confidence tiers: 1.0 (directly extracted), 0.95 (exact match), 0.90 (stdlib method), 0.85 (import map), 0.75 (parent chain), 0.70 (scope qualified), 0.65 (receiver type), 0.0 (unresolved). |
| `fields` | string[] | — | Optional projection of path-node fields (e.g. ["id","name", "metadata.bsg.category"]); structural entity_id/relation_type/direction are always retained. |
| `include_metadata` | boolean | — | If True, include persisted entity metadata on path nodes. Default False. |
| `max_depth` | integer | — | Maximum BFS depth. Default: 5. Maximum: 20. |
| `metadata_keys` | string[] | — | Optional subset of metadata keys to include (with include_metadata=True). |
| `relation_direction` | string | — | Direction of edges to traverse during BFS. 'outgoing' (default): follow edges where entity is the source (source→target). 'incoming': follow edges where entity is the target (reverse BFS, target→source). 'both': follow edges in either direction. |
| `relation_types` | string[] | — | Filter to specific relation types (e.g. ['CALLS']). |
| `repo` | string | — | Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status). |
| `response_format` | string | — | 'concise' (default), 'detailed'. |
| `source_entity_id` | string | Yes | Entity ID or display name of the starting point. |
| `symbol_roles` | string[] | — | Filter relationships by symbol role (e.g. ['Import']). Valid roles: Definition, Import, WriteAccess, ReadAccess, Generated, Declaration, Dynamic, Heuristic. Only edges matching ANY specified role are traversed (OR semantics). |
| `target_entity_id` | string | Yes | Entity ID or display name of the destination. |

---

## `batho_metadata`

Explore persisted entity metadata: key catalog, coverage, groups, and samples.

Use this merged read-only tool to discover which metadata keys exist
and how complete they are before browsing or refining. Returns a
deterministic key catalog (counts, coverage, value types, distinct and
top values, optional samples), filtered by shared metadata predicates
and optionally grouped by profile-style entity keys. Presets:
stub_disposition, domain_coverage, noise_paths, category_coverage.
DO NOT use for raw table reads (batho_table), single-entity lookup
(batho_entity), or graph traversal (batho_query).

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `entity_types` | string[] | — | — |
| `file_patterns` | string[] | — | — |
| `group_by` | string \| string[] | — | — |
| `include_quarantined` | boolean | — | — |
| `key_top_values` | integer | — | — |
| `keys` | string[] | — | — |
| `limit` | integer | — | — |
| `metadata_filters` | object[] | — | — |
| `name_globs` | string[] | — | — |
| `offset` | integer | — | — |
| `preset` | string | — | — |
| `repo` | string | — | — |
| `sample_metadata_keys` | string[] | — | — |
| `samples` | integer | — | — |
| `top_n` | integer | — | — |

## `batho_changes`

View run deltas, inclusive run ranges, and run summaries in one call.

USE as the single changes/history view: select one run with run_id
(default selects the latest patch
run) or an inclusive since/to_run_id range by runs order (since alone
spans through the latest run). Filter by change_kind, entity_type
(uppercase-normalized), and file_path. Returns selected run summaries,
normalized changes sorted (run order asc, file_path asc, entity_id asc,
change_kind asc), stats, affected communities, and pagination. Set
summary_only=true to omit changes (pagination null); missing tables
degrade to empty lists with meta notes. Nothing is written.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `change_kind` | string | — | Filter to 'added', 'removed', 'modified', or 'renamed'. |
| `entity_type` | string | — | Filter by entity type (case-insensitive, normalized uppercase). |
| `file_path` | string | — | Filter to a repo-relative file path. |
| `include_community_impact` | boolean | — | Include affected communities from the communities table. Default True. |
| `limit` | integer | — | Maximum changes returned per page (1..500; larger values capped). Default 100. |
| `offset` | integer | — | Zero-based pagination offset. Default 0. |
| `repo` | string | — | Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status). |
| `response_format` | string | — | 'concise' (default) or 'detailed'. |
| `run_id` | string | — | Specific run id to inspect. Mutually exclusive with since/to_run_id. |
| `since` | string | — | Inclusive range start run id in runs order. Alone, spans to the latest run. |
| `summary_only` | boolean | — | Omit changes and return stats/communities only; pagination is null. Default False. |
| `to_run_id` | string | — | Inclusive range end run id in runs order. Alone, spans from the earliest run. |

## `batho_communities`

Read community views: summary, cards, candidates, members, or full detail.

USE in refinement and harness workflows for deterministic community
worklists, evidence cards with member_digest anchors, merge/split
candidates, paginated member lists, and full provenance rows
(labels, label_source/model, parentage, absorption, digests).
DO NOT USE for entity lookup (use batho_entity) or raw table reads
(use batho_table). Labels come only from the communities
table; nothing is written.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `community_ids` | integer[] | — | Optional community-id filter (max 100). Required for detail='members'. |
| `detail` | string | — | View: 'summary' (default), 'cards', 'candidates', 'members', or 'detail'. |
| `include_absorbed` | boolean | — | Include communities absorbed by merges (default false). |
| `limit` | integer | — | Page size (default 200, max 1000). |
| `max_tokens` | integer | — | Maximum tokens for markdown content. Default 25000. |
| `offset` | integer | — | Zero-based offset (default 0). |
| `repo` | string | — | Registered repo name; omitted resolves via the artifact-aware ladder. |
| `response_format` | string | — | Markdown verbosity: 'concise' (default) or 'detailed'. |

## `batho_table`

Get raw rows from an artifact table with projection, one predicate, and hard caps — the Level-2 escape hatch behind the bespoke tools.

USE only when the bespoke tools cannot express the need
(batho_refine_plan for loop state, batho_communities for community
bundles, batho_metadata for aggregations — those return the engine's
computed truth; this returns raw rows). Call with describe=true
FIRST to learn the schema — never guess column names. DO NOT USE for
aggregations (the tool never groups — that is batho_metadata), for
single-entity lookup (batho_entity), or for graph traversal
(batho_query). Returns `{rows, total_unfiltered, truncated,
columns_returned}`; row cap 1000; metadata_json is parsed only when
explicitly requested via columns; describe=true returns
`{tables: [{table, columns, row_count}]}` instead of rows.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `columns` | string[] | — | Column projection (unknown columns are rejected with the available list). metadata_json is parsed to a dict only when requested here. |
| `describe` | boolean | — | Return the schema (column names + Arrow types + row counts) instead of rows; ignores columns/where/limit/offset. |
| `limit` | integer | — | Row cap, clamped to 1000 (default 200). |
| `offset` | integer | — | Row offset after the predicate, before the cap. |
| `repo` | string | — | Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status). |
| `table` | string | — | Allowlisted logical table: agent_views \| file_tracking \| communities \| rels_views \| runs \| run_artifacts \| storage_views \| workspace_manifests — or "all" with describe=true. |
| `where` | object | — | Single predicate `{column, op, value}`; op: eq \| neq \| lt \| gt \| starts_with \| is_null \| not_null. No conjunctive queries — need one? ask for a bespoke tool. |

## `batho_status`

Show artifact and watcher status for one or all repos.

USE FIRST in any session to verify the artifact exists and is fresh
(staleness banner, sync state, run count) before running graph queries.
DO NOT USE for code structure questions (use graph tools) or to change
state (it is read-only). Returns per-repo artifact presence, run count,
latest run, watcher state, and pending files.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `repo` | string | — | Name of the registered repo. If None, shows status for all repos. |

---

## `batho_refine_plan`

Read-only refinement plan state: control, candidates, gaps, samples, fitness, journal, residuals, communities.

Consolidates refinement report state, ME-4 candidate detection, ME-5
residual registry state, deterministic per-gap samples, rule fitness,
and a capped community worklist in one read-only call. Sections:
summary (default), gaps, fitness, journal, candidates, communities,
or all; combine tokens with '+' or ',' or pass sections[].

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `community_limit` | integer | — | — |
| `include_samples` | boolean | — | — |
| `repo` | string | — | — |
| `sample_limit` | integer | — | — |
| `scope` | object | — | — |
| `section` | string | — | — |
| `sections` | string[] | — | — |

## `batho_refine_validate`

Validate inline plugin YAML and community decision JSON without writing anything.

USE to pre-validate proposed refinement content against the current
artifact: plugin schema plus the inline fixture-gate batch (sibling
conflicts, shared sample, selectivity cap) and community decision
validation (v2/v1 canonical or v2 fragments, drift anchors reported as
warnings and skipped entries). Results preserve input order and never
write plugins, decisions, journal, caches, review files, or the
artifact. DO NOT USE to apply or publish changes (use batho_refine_apply) or
to validate files on disk (inline content is required).

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `artifact_generation` | integer | — | Optional artifact generation pin; mismatch returns a client_error envelope with the STALE_GENERATION details block (`{code, error_code, artifact_generation, requested_artifact_generation}`) shared with batho_verify. Unlike verify's batch-per-entry success envelope, refine_validate fails the call as a structured client error. |
| `files` | object[] | Yes | Non-empty list (max 50) of `{path, kind: "plugin"\|"community_decisions", content}`. Each content is at most 1 MiB UTF-8; path is a unique relative identifier (&lt;=512 chars, no NUL, absolute paths, or '..' segments) and never touches the filesystem. |
| `repo` | string | — | Name of the registered repo. If None, resolves via the artifact-aware ladder: sticky default (set via batho_repos) → sole repo with an artifact → most recently built repo with an artifact (deterministic). See batho_status. |
| `selectivity` | number | — | Fixture-gate selectivity cap percent (&gt;0 and &lt;=100). Default 10.0. |
| `validate_fixtures` | boolean | — | Run the inline fixture gate for plugins. False degrades plugin results to schema-only with degraded=true and fixture_result=null. Default True. |

## `batho_refine_trial`

Run one supervised refinement trial: evaluate the pending plugin candidate on an isolated generation (shadow by default; the live artifact is never touched).

USE as the loop's evaluator — one trial per proposal: write the
candidate plugin YAML into .batho/agent/plugins/, then call this and
read the typed outcome (accepted / rejected / no_proposal / stalled /
budget_exhausted / crashed). The supervisor owns evaluation,
publication, budgets, and the ledger. May take several minutes
(baseline eval + scratch apply + score). mode="apply" publishes
accepted candidates immediately but requires
refinement_loop.unattended_enabled in the repo's batho.yaml.
DO NOT USE for publication without evaluation (use batho_refine_apply) or for loop state (use batho_refine_plan). Returns the typed outcome with
val_bpb before/after, declared target, deltas, and any RB-1 flipped
files (rejected candidates leave the ruleset automatically).

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `budget_minutes` | number | — | Wall-clock budget override for this trial's gate (default: refinement_loop.budget_minutes=45, cumulative over the journal). |
| `mode` | string | — | 'shadow' (default — evaluate only) or 'apply' (publish accepted candidates; config-gated). |
| `repo` | string | — | Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status). |

## `batho_refine_apply`

Run the refinement publication pipeline: auto-validate the plugin folder, then apply plugin metadata and community decisions (either or both, whichever exist).

USE as the loop's publication step after a trial outcome you want to
land — it is the "next lifecycle apply" the shadow mode defers to.
Stage 0 auto-validates every plugin file (schema + fixture gate;
any schema/fixture-gate error aborts the apply fail-closed with the
per-file report; warnings pass through). Stage 1 applies the full
effective plugin ruleset (publishes accepted-shadow candidates,
lands apply-only populations, strips rejected files' stamps per
RB-1, replays the journal). Stage 2 applies
.batho/agent/decisions/decisions.json when it exists (labels,
merges, splits — idempotent; replayed entries report
already_applied). Run batho_refine_trial first; batho_refine_apply publishes
what the ruleset currently says. dry_run=True validates and
previews everything with no writes — the safe first call.
DO NOT USE for evaluation (use batho_refine_trial) or loop state
(use batho_refine_plan). Returns the per-stage report and the refreshed
bundle hash.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `decisions_path` | string | — | Explicit decisions file path (default: .batho/agent/decisions/decisions.json). |
| `dry_run` | boolean | — | Validate and preview all stages with no writes. |
| `model` | string | — | Model tag for label_model (free form). |
| `repo` | string | — | Name of the registered repo. If None, resolves via the artifact-aware ladder (sticky default → sole artifact repo → most recently built; see batho_status). |
| `selectivity` | number | — | Fixture-gate selectivity cap override for Stage 0 (default 10; pass e.g. 30 for intentionally-broad rules). |
| `skip_communities` | boolean | — | Skip the community-decisions stage. |
| `skip_plugins` | boolean | — | Skip the plugin-metadata stage. |
| `source` | string | — | Harness tag for label_source (e.g. devin, claude-code). |

---

## `batho_verify`

Deterministically verify citation entities, spans, and community ids.

USE to batch-verify ids, exact names (with optional file scope),
file:line spans, and community ids against the current artifact
generation in one read-only call. When id is supplied with name or
file, all supplied fields must match the resolved row; a mismatch
yields not_found with the canonical row as the nearest match. Returns
input-ordered results with
explicit statuses (verified, not_found, ambiguous, stale_generation,
invalid_span), canonical entity fields, real-only nearest matches (top
5) or sorted ambiguity candidates (cap 10), community labels and
absorption targets, and a stale-generation error when the optional
artifact_generation pin does not match. Nothing is written.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `artifact_generation` | integer | — | Optional expected artifact generation; mismatch marks every result stale_generation and reports a top-level error. |
| `community_ids` | array | — | Optional list (max 500) of integer community ids to verify (including absorbed communities). |
| `entities` | array | — | List (max 500) of `{id?, name?, file?, start_line?, end_line?}` citation entries; each entry needs at least id or name. |
| `repo` | string | — | Name of the registered repo. If None, resolves via the artifact-aware ladder: sticky default (set via batho_repos) → sole repo with an artifact → most recently built repo with an artifact (deterministic). See batho_status. |

## `batho_capabilities`

Return the manifest of server, artifact, vocabulary, and featured tools.

USE as a deterministic single-call discovery probe for self-description
and routing: server identity/version/profile, effective registered
tools, artifact generation/schema/tables/reconciliation, entity and
relation vocabularies, metadata key summaries, and feature flags.
Works without an artifact (artifact.available=false) and never writes
to disk. DO NOT USE for code-structure queries (use batho_overview or
batho_query) or raw artifact rows (use batho_table).

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `repo` | string | — | Optional repo name or root. If omitted, tries the artifact-aware repo ladder; resolution failures degrade to artifact.available=false. |

---

## `batho_repos`

Manage the MCP repo registry: list, add, remove, or set default.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `action` | string | — | — |
| `debounce_ms` | integer | — | — |
| `flush_threshold` | integer | — | — |
| `max_file_size_kb` | integer | — | — |
| `max_staleness_ms` | integer | — | — |
| `name` | string | — | — |
| `path` | string | — | — |
| `watch` | boolean | — | — |
| `watch_mode` | string | — | — |

## `batho_maintenance`

Run an explicit admin lifecycle action: build, patch, fix, export, gc, or load.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `action` | string | Yes | — |
| `artifact_path` | string | — | — |
| `category` | string | — | — |
| `deep` | boolean | — | — |
| `dry_run` | boolean | — | — |
| `filter_pattern` | string | — | — |
| `force` | boolean | — | — |
| `full` | boolean | — | — |
| `graph_backend` | string | — | — |
| `include_relationships` | boolean | — | — |
| `index_id` | string | — | — |
| `json_mode` | boolean | — | — |
| `max_file_size_kb` | integer | — | — |
| `max_workers` | integer | — | — |
| `older_than` | string | — | — |
| `output` | string | — | — |
| `parallel` | boolean | — | — |
| `phase` | string | — | — |
| `repo` | string | — | — |
| `run_uuid` | string | — | — |
| `subcommand` | string | — | — |
| `target` | string | — | — |
| `token_budget` | integer | — | — |
| `view` | string | — | — |

---

## `batho_session`

Run session lifecycle actions (start, resume, set_repo, end) for a persistent Batho MCP session.

USE to keep a working repo, label, bounded context, and stats across
calls and restarts; call action="start" before long workflows,
action="resume" with a session_id to rebind an existing session,
action="set_repo" to focus a registered repo for zero-argument calls
(the global registry default stays unchanged), and action="end" when done.
DO NOT USE for querying code structure (use graph tools), for a
persistent machine-wide repo preference (use batho_repos(action='set_default')), or for
read-only inspection (use batho_session_status). Returns a structured
session snapshot with active-repo resolution, warnings, stats, and
metadata.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `action` | string | Yes | Lifecycle verb: 'start', 'resume', 'set_repo', or 'end'. |
| `context` | object | — | Optional bounded JSON object context for 'start' (&lt;=8 KiB, nesting &lt;=4). |
| `idempotency_key` | string | — | Optional idempotency key for 'start' (&lt;=128 chars). |
| `label` | string | — | Optional human-readable label for 'start' (&lt;=120 printable chars). |
| `reason` | string | — | Optional audit reason for 'end' (&lt;=200 chars). |
| `repo` | string | — | For 'start', optional initial active repo; for 'set_repo', a registered repo name or null to clear. |
| `session_id` | string | — | Required for 'resume'; optional target session for 'set_repo' and 'end' (defaults to the current bound session). |
| `ttl_seconds` | integer | — | Optional requested TTL in seconds for 'start'/'resume' (clamped). |

## `batho_session_status`

Show the current session or list the caller's sessions with resolution context.

USE first in long workflows and after restarts to inspect session
state, active repo, effective zero-argument resolution, stats, and
recent events without mutating session state. DO NOT USE to
start/resume/end sessions or change the active repo (use
batho_session), and do NOT USE for code structure questions (use graph
tools). Returns a structured session snapshot with effective_resolution
and server blocks, or sorted summaries for view='all'.

### Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `include_context` | boolean | — | Include bounded context when true (default True). |
| `include_events` | integer | — | Number of recent events to include (0..100; default 0). |
| `include_stats` | boolean | — | Include per-tool stats when true (default True). |
| `session_id` | string | — | Optional session id (defaults to the current bound session). |
| `view` | string | — | 'current' (default) for one snapshot, or 'all' for owned session summaries. |
