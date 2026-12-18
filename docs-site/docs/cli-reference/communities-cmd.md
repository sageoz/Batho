---
title: "batho communities"
description: "Post-build community operations (list, apply)"
---

# `batho communities`

Post-build community operations on the existing artifact: hierarchy-aware listing and deterministic, agent-driven refinement application.

## Description

The `communities` command operates on `communities.ipc` written by the last build/patch. `list` renders communities with their labels and `parent_id`/`level` hierarchy; `apply` is the only writer of community refinements — validated renames/merges/splits from an agent-authored `decisions.json` file (schema `batho.community_decisions.v2`, v1 accepted legacy). There is no machine-driven labeling pass: agents read the review bundle cards and author the decisions; the engine only validates and applies.

## Usage

```bash
batho communities <subcommand> [options]
```

## Subcommands

### `list`

List communities with hierarchy + labels.

- `--tree` — Render the parent/level hierarchy as an indented tree.
- `--top N` — Max rows (default `30`).
- `--json` — Emit JSON result.

### `apply [decisions]`

Apply a `decisions.json` refinement file (labels/merges/splits) to `communities.ipc`. With no argument, the file defaults to the agent-layer home `.batho/agent/decisions/decisions.json`. Decisions are stale-hash protected — they must be authored against the current review bundle in `.batho/review/` (regenerated at every build/patch and summarized in `.batho/review/review.md` §Community Review). Under schema `batho.community_decisions.v2`, each entry anchors to a per-community `member_digest` copied from the bundle, so one drifted community skips only its own entries (re-applying is a per-entry no-op); v1 files are accepted legacy under the all-or-nothing hash gate. Applied decisions are journaled append-only to `.batho/agent/journal.jsonl` and replayed automatically after every later regeneration (see `community_detection.refinement_replay`). After a successful apply the review bundle and reports are regenerated immediately.

- `--dry-run` — Validate and report what *would* change (no writes).
- `--json` — Emit JSON result.
- `--source` / `--model` — Provenance stamped on applied labels (default `agent:cli`).

## Examples

```bash
batho communities list --tree          # domain → community → sub-community tree
batho communities apply                # apply .batho/agent/decisions/decisions.json (default path)
batho communities apply decisions.json # apply reviewed community refinements from an explicit file
```
