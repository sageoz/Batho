---
sidebar_position: 1
title: "MCP Server"
description: "Batho MCP Server — code graph intelligence for AI agents via Model Context Protocol"
---

# Batho MCP Server

The Batho MCP (Model Context Protocol) server exposes your codebase's structural intelligence to AI agents. Instead of agents issuing dozens of `grep` and `read` calls to understand your code, they query pre-built Arrow IPC artifacts with sub-millisecond latency and minimal token consumption.

## What It Does

| Capability | Description |
|-----------|-------------|
| **Zero-copy reads** | Memory-mapped Arrow IPC — no database, no parsing at query time |
| **Dual-output** | Compact markdown for the model (34–38% fewer tokens) + structured JSON for programmatic use |
| **Harness-only MCP surface (22 tools)** | Merged reads, path/repos/maintenance, refine trial/apply, and sessions. Legacy `default` profile and legacy tool names are removed. See [Tool Matrix](#tool-matrix) and [Merged Tools](/docs/mcp/tools-reference#merged-tools). |
| **Tool gating** | Secure-by-default: 4 admin tools disabled. Enable via `batho.yaml`, `--enable-tool` flag, or allowlist. See [Tool Gating](#tool-gating). |
| **Durable sessions** | `batho_session` / `batho_session_status` persist working repo, label, bounded context, and stats to a SQLite store — sessions survive server restarts and auto-resume. |
| **File watcher engine** | Optional per-repo filesystem monitoring with debounced auto-patching. Enable via `batho_repos(action="add", watch=true)`. See [File Watcher](#file-watcher-engine). |
| **Relationship filtering** | `symbol_roles`, `confidence_threshold`, and `relation_direction` filters on `batho_query`, `batho_path`, and `batho_impact`. See [Tools Reference](/docs/mcp/tools-reference). |
| **Community detection** | Greedy modularity clustering (`networkx`) produces architectural summaries at build time |
| **Multi-repo registry** | Register multiple repos via `batho_repos(action="add")` — one MCP config entry serves all repos. Registry v3 schema with stable IDs, status tracking, and auto-migration. |
| **Incremental updates** | After `batho patch`, the server serves the latest generation — no restart needed |
| **Token budgeting** | 25K token default with automatic truncation and pagination hints |

## Architecture

```mermaid
%%{init: {'theme': 'base', 'themeVariables': { 'primaryColor': '#e3f2fd', 'primaryTextColor': '#1565c0', 'primaryBorderColor': '#1976d2', 'lineColor': '#42a5f5', 'secondaryColor': '#f3e5f5', 'tertiaryColor': '#e8f5e9'}}}%%
flowchart LR
    Code["Source Code"] --> Build["batho build"]
    Build --> Arrow["Arrow IPC Artifacts"]
    Arrow --> MCP["MCP Server (stdio)"]
    Registry["~/.batho/mcp-repos.json"] --> MCP
    MCP --> Agent["AI Agent"]
    Agent -->|batho_repos| Registry

    style Code fill:#e3f2fd,stroke:#1976d2,stroke-width:2px
    style Build fill:#e8f5e9,stroke:#388e3c,stroke-width:2px
    style Arrow fill:#fff3e0,stroke:#f57c00,stroke-width:2px
    style MCP fill:#fce4ec,stroke:#c2185b,stroke-width:2px
    style Agent fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px
    style Registry fill:#e8f5e9,stroke:#388e3c,stroke-width:2px
```

<div class="sr-only">Architecture diagram showing the MCP data flow: source code is built by batho build into Arrow IPC artifacts, the MCP server reads a registry of repos, and serves queries to AI agents over stdio. Agents can add/remove repos via the registry.</div>

## Tool Matrix

### Harness-Only Tools (22)

| Tool | Purpose |
|------|---------|
| `batho_overview` | Repo orientation, community summary, artifact health |
| `batho_query` | Unified ranked/filterable search |
| `batho_entity` | Entity dossier |
| `batho_file` | File dossier |
| `batho_impact` | Blast-radius analysis |
| `batho_context` | Token-budgeted evidence bundle |
| `batho_path` | Shortest dependency path between entities |
| `batho_metadata` | Metadata catalog plus profiler presets/filters |
| `batho_changes` | Deltas, history, run summaries |
| `batho_communities` | Community summary/cards/candidates/members |
| `batho_refine_plan` | Refinement loop state/gaps/fitness/journal |
| `batho_refine_validate` | Inline plugin/decision validation |
| `batho_refine_trial` | Evaluate one refinement candidate |
| `batho_refine_apply` | Publish plugin/community refinements |
| `batho_verify` | Batch entity/file/community verification |
| `batho_capabilities` | Server/tool/artifact manifest |
| `batho_status` | Artifact/watcher health |
| `batho_repos` | Registry list/add/remove/set_default |
| `batho_table` | Raw artifact table escape hatch |
| `batho_maintenance` | build/patch/fix/export/gc/load actions |
| `batho_session` | Durable session lifecycle |
| `batho_session_status` | Session snapshot/list |

Legacy `default` profile and legacy tool names have been removed. Full
parameter reference: [Merged Tools](/docs/mcp/tools-reference#merged-tools).

## How It Works

1. **Build** — Run `batho build --root /path/to/repo` to create Arrow IPC artifacts in `.batho/artifact/`
2. **Start** — Run `batho mcp` to start the stdio-based MCP server (auto-loads `~/.batho/mcp-repos.json`)
3. **Connect** — Your AI agent (Claude Desktop, Cursor, Windsurf) connects via MCP protocol — one-time config
4. **Register** — The agent calls `batho_repos(action="add", name=..., path=...)` to register repos in the registry
5. **Query** — The agent calls tools with `repo="name"` to explore specific repos without reading raw files

The server reads artifacts using zero-copy memory-mapped I/O. No database process, no network calls, no file parsing at query time. Each tool returns dual output: markdown `content` for the model and JSON `structuredContent` for programmatic consumers.

## Tool Gating

**All 22 harness tools register by default** — nothing is hidden. Administrative lifecycle actions are exposed through `batho_maintenance` with explicit action routing (`build`/`patch`/`fix`/`export`/`gc`/`load`). Two config keys in `batho.yaml` adjust the surface:

**Option 1: `batho.yaml` (blocklist)**

```yaml
mcp:
  tools:
    # Read-only surface for shared or unattended hosts:
    disabled: ["batho_maintenance", "batho_refine_apply", "batho_refine_trial", "batho_repos", "batho_session"]
```

**Option 2: `batho.yaml` (allowlist)**

```yaml
mcp:
  tools:
    enabled: ["batho_overview", "batho_query", "batho_entity", "batho_file"]  # ONLY these register
```

When `enabled` is set, it takes precedence over `disabled` — only the allowlisted tools register.

**Option 3: CLI flag**

```bash
batho mcp --enable-tool batho_session
```

### Why Gate Tools?

Mutating tools can delete artifacts, overwrite files, or trigger expensive builds. In agent-driven workflows on shared or unattended hosts, an AI calling `batho_maintenance(action="build")` at the wrong time could wipe a carefully maintained artifact. Blocklisting the five mutating tools (`batho_maintenance`, `batho_refine_apply`, `batho_refine_trial`, `batho_repos`, `batho_session`) reduces the surface to read-only retrieval and diagnostics.

## File Watcher Engine

Batho includes an optional file watcher engine (`BathoWatcherEngine`) that monitors registered repositories for filesystem changes and automatically triggers `batho patch` runs after a configurable debounce period.

### Enabling the Watcher

Enable per-repo at registration time:

```
batho_repos(action="add", name="myapp", path="/projects/myapp", watch=true, debounce_ms=2000)
```

| Parameter | Default | Description |
|-----------|---------|-------------|
| `watch` | `false` | Enable filesystem monitoring for this repo |
| `debounce_ms` | `2000` | Milliseconds to wait after last change before patching |

### How It Works

1. **Monitor**: `watchdog` observes the repo root (respecting `.gitignore` and Batho's ignore spec)
2. **Debounce**: Rapid changes (e.g., a multi-file refactor) are batched — the patch only runs after `debounce_ms` of quiescence
3. **Patch**: A `batho patch` run is triggered automatically, producing a new artifact generation
4. **Serve**: All connected MCP server processes auto-detect the new generation on their next tool call — no restart needed

### Watcher Status

Check watcher state via `batho_status`:

```
batho_status(repo="myapp")
```

Returns watcher state (`active`/`inactive`), pending change count, last patch trigger time, and debounce timer status.

### When to Use

- **Active development**: Keep the watcher on so the graph stays fresh as you edit
- **CI/CD**: Leave the watcher off — let your pipeline control build/patch timing
- **Read-only analysis**: Leave the watcher off — no need for auto-updates if the codebase is static

## Registry v3 Schema

The repo registry (`~/.batho/mcp-repos.json`) uses a v3 schema with rich metadata per entry:

| Field | Type | Description |
|-------|------|-------------|
| `id` | string (uuid4 hex) | Stable identifier generated on add (used by dashboards and build lifecycle) |
| `name` | string | Repo name (unique key in registry) |
| `path` | string | Absolute path to repository root |
| `mode` | `local` \| `github` | Repo mode (default: `local`) |
| `branch` | string \| null | Tracked branch (optional) |
| `status` | `not_indexed` \| `indexing` \| `ready` \| `stale` \| `error` | Artifact status, derived from on-disk state |
| `last_built_at` | string (ISO 8601) \| null | Timestamp of last successful build |
| `created_at` | string (ISO 8601) | When the entry was added |
| `watch` | bool | Whether the file watcher is active for this repo |
| `debounce_ms` | int | Debounce interval for file watch events |
| `max_file_size_kb` | int \| null | Max file size override for this repo |

### Auto-Migration

Older registry entries (v2) are automatically migrated on load:
- Stable `id` fields are generated (uuid4)
- `status` is derived from the on-disk artifact (`ready` if artifact exists, `not_indexed` otherwise)
- `last_built_at` is inferred from the latest run's `completed_at` timestamp
- The migration is persisted to disk so IDs remain stable across processes

## Next Steps

- [Setup Guide](/docs/mcp/setup) — Configure the MCP server for your environment
- [Single-Repo Guide](/docs/mcp/single-repo) — Step-by-step walkthrough for one repository
- [Multi-Repo Guide](/docs/mcp/multi-repo) — Working with multiple repositories
- [Tools Reference](/docs/mcp/tools-reference) — Complete parameter and response documentation
- [CLI Reference](/docs/cli-reference/mcp-cmd) — `batho mcp` command documentation
