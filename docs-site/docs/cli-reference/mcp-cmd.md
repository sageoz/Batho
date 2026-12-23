---
title: "batho mcp"
description: "Start the Batho MCP server"
---

# `batho mcp`

Start the Batho MCP (Model Context Protocol) server on stdio transport. AI agents connect via MCP to query pre-built code graph artifacts.

## Description

The `mcp` subcommand starts a stdio-based MCP server that reads pre-built `.batho` Arrow IPC artifacts. It uses zero-copy memory-mapped I/O for sub-millisecond query latency. The server auto-loads `~/.batho/mcp-repos.json` at startup and exposes the 22-tool harness-only surface: merged reads (`batho_overview`, `batho_query`, `batho_entity`, `batho_file`, `batho_impact`, `batho_context`, `batho_metadata`, `batho_changes`, `batho_communities`), path/repos/maintenance (`batho_path`, `batho_repos`, `batho_maintenance`, `batho_table`, `batho_status`), the refinement loop (`batho_refine_plan`, `batho_refine_validate`, `batho_refine_trial`, `batho_refine_apply`), verification/discovery (`batho_verify`, `batho_capabilities`), and sessions (`batho_session`, `batho_session_status`). All 22 register by default — see [Tool Gating](/docs/mcp#tool-gating) for blocklisting and allowlists.

## Usage

```bash
batho mcp [options]
```

## Options

- `--root PATH`
  Repository root directory containing the `.batho/artifact/` directory. Defaults to the current working directory. **Optional** — if `~/.batho/mcp-repos.json` contains repo entries, the server starts in multi-repo mode and `--root` is not needed.
- `--profile {harness}`
  MCP tool profile to expose. `harness` is the only profile and the default; overrides `mcp.profile` from `batho.yaml`.
- `--enable-tool TOOL_NAME`
  Re-enable a tool removed by the `mcp.tools.disabled` blocklist (repeatable).
- `--list-tools`
  Print the effective tool names for the selected profile and exit without starting the server. Combine with `--json` for deterministic full tool descriptors (name, title, description, inputSchema, outputSchema, annotations, profiles).
- `--no-watch`
  Do not start the watcher engine.
- `--session-store PATH`
  Override the session store path (`mcp.sessions.store_path` in `batho.yaml`). Relative paths must resolve inside `.batho/agent/` under `--root`.
- `--no-session-auto-resume`
  Disable stdio session auto-resume for this server process.

## Repo Resolution

The server resolves which repo to query in this order:

1. **`repo` tool parameter** — `batho_overview(repo="myapp")` (highest priority)
2. **Registry default** — First entry in `~/.batho/mcp-repos.json`
3. **`--root` flag** — `batho mcp --root /path/to/repo` (backward compat)
4. **Current working directory** — `cd /path/to/repo && batho mcp` (auto-detection)

If no artifact is found, the server logs a warning but still starts. Tool calls will return an error guiding the user to run `batho build` first.

## Examples

```bash
# Registry mode (recommended) — auto-loads ~/.batho/mcp-repos.json
batho mcp

# Legacy: specify root explicitly
batho mcp --root /path/to/my/project

# Use in MCP client config (Claude Desktop, Cursor, Windsurf)
# "args": ["mcp"]
```

## Multiple Sessions

Each `batho mcp` invocation starts an independent process. In registry mode, a single process serves all registered repos:

```bash
# One process, multiple repos via registry
batho mcp
```

Multiple agents can connect to the same or different server processes. Each process has its own memory-mapped reader cache.

## Artifact Requirements

The server requires pre-built artifacts. Run `batho build` before starting the server:

```bash
batho build --root /path/to/repo --verbose
batho mcp
```

After `batho patch`, the server automatically serves the new generation on the next tool call — no restart needed.

## See Also

- [MCP Setup Guide](/docs/mcp/setup) — Client configuration for Claude Desktop, Cursor, Windsurf
- [Single-Repo Guide](/docs/mcp/single-repo) — Complete walkthrough
- [Multi-Repo Guide](/docs/mcp/multi-repo) — Multiple repositories
- [Tools Reference](/docs/mcp/tools-reference) — All 22 harness tools documented
