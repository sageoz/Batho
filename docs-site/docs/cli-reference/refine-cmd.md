---
title: "batho refine"
description: "Supervised refinement trial — evaluate one candidate plugin proposal against the frozen val_bpb evaluator"
---

# `batho refine`

```bash
batho refine [--root ROOT] [--mode {shadow,apply}] [--budget-minutes N]
             [--keep-scratch] [--json] [--verbose]
```

One supervised trial per invocation. The calling agent is the loop: run one
trial per proposal and read the typed outcome
(`accepted` / `rejected` / `no_proposal` / `stalled` / `budget_exhausted` /
`crashed`).

## Description

`batho refine` runs the refinement-loop trial pipeline:

1. **Budget gate** — journal-derived cumulative wall-clock budget
   (`refinement_loop.budget_minutes`, default 45).
2. **Baseline eval** — the frozen `val_bpb` evaluator on the current
   artifact.
3. **Candidate detection** — plugin-dir hash diff vs the last attempt
   (candidates live in the agent-layer plugins home,
   `.batho/agent/plugins/` by default).
4. **Isolated-generation evaluation** — the candidate is evaluated on a
   scratch generation; the live artifact is never touched in shadow mode.
5. **Acceptance predicate** — deterministic accept/reject from the
   evaluator delta.
6. **Decision + journal record** — one attempt record appended to
   `.batho/agent/journal.jsonl`.

## Options

| Flag | Default | Description |
|------|---------|-------------|
| `--root ROOT` | `.` | Repository root directory. |
| `--mode {shadow,apply}` | `refinement_loop.mode` (itself `shadow`) | `apply` publishes accepted candidates and requires `refinement_loop.unattended_enabled`. |
| `--budget-minutes N` | `refinement_loop.budget_minutes` (45) | Wall-clock budget override for this trial's gate; cumulative over the journal. Raising the config value is the durable reset. |
| `--keep-scratch` | off | Keep the scratch evaluation generation for debugging. |
| `--json` | off | Emit a machine-readable JSON result. |
| `--verbose` | off | Enable verbose debug logging. |

## Examples

```bash
# Shadow trial of the current plugin-dir candidate
batho refine

# Machine-readable outcome for the agent loop
batho refine --json

# Publish accepted candidates (requires unattended_enabled)
batho refine --mode apply
```

## See Also

- [`batho plugins apply`](/docs/cli-reference/plugins-cmd) — direct plugin application
- [`batho communities apply`](/docs/cli-reference/communities-cmd) — community decision application
- `.batho/review/review.md` — the review bundle the loop reads
