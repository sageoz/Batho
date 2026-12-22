---
title: Performance Benchmarks
sidebar_label: Benchmarks
---

# Performance Benchmarks

Batho ships a unified benchmark runner
(`python -m test-and-benchmark-suite.benchmarks`) and a benchmark gate harness
(`test-and-benchmark-suite/benchmarks/gate_harness.py`). The CI profile runs
regression gates on every push/PR to `main` (the `performance-gates` GitHub
workflow). A gate failure blocks the build, so the
numbers below are enforced budgets, not aspirations.

## Gate Results (v2.1.0)

| Gate | Budget | Current (reference repo) | Status |
|------|--------|--------------------------|--------|
| Cold build | ≤60 s | ~50 s (546-file repo) | PASS |
| Patch fixed cost | ≤3,000 ms | ~2.0–2.4 s (500/1000-file repos, change-sets 1/10) | PASS |
| Stdlib artifact-mode resolution | exit 0 | I1 99.7% (355/356) | PASS |

### Cold Build

```bash
uv run python test-and-benchmark-suite/benchmarks/gate_harness.py --root . --gates cold --cold-budget 60
```

Measures a full `batho build` on a scratch copy of the repository with a
fresh `.batho/` — wall clock plus per-phase timers (`deps`, `extract`,
`graph`, `bsg`, `persist`). The ≤60 s budget was introduced after the 2.1.0
remediation root-caused a 2× regression (module-suffix index cache
invalidated once per stub → ~1,386 full global-table rescans, ~52 s of
redundant work); invalidation is now scoped to first-party `MODULE` defines.

### Patch Fixed Cost

```bash
uv run python test-and-benchmark-suite/benchmarks/gate_harness.py --root . --gates patch \
  --patch-fixed-budget-ms 3000 --patch-files 500 --patch-files2 1000 \
  --change-sets 1,10 --repeats 2
```

Measures the fixed overhead of an incremental patch (detection + artifact
rewrite) independent of the number of changed files, across repo sizes and
change-set sizes. Fixed cost dropped 20–29% vs v2.0.0 (~2.5 s → ~2.0–2.4 s).

### Stdlib Resolution

```bash
uv run python test-and-benchmark-suite/benchmarks/gate_harness.py --root . --gates stdlib
```

Runs `test-and-benchmark-suite/benchmarks/workloads/stdlib_resolution.py` in artifact mode: builds an
artifact, then checks I1 (share of stdlib references resolved to a stdlib
symbol) and I9 (per-language resolution rates) across the 27-language
stdlib tables.

## Reference Numbers

| Metric | Value | Notes |
|--------|-------|-------|
| Indexing throughput | ~1,000 files/sec | 8 workers, cached AST |
| Full build (100K files) | ~3 minutes | Cold start, Python repository |
| Incremental patch (50 files) | ~1.5 s | Content-hash based patch |
| AST cache hit rate | >95% | Typical pull-request-sized change |
| Community detection (73K entities) | ~3.4 s | Atom coarsening + seeded Leiden |
| Plugin application (212 rules) | ~1.7 s | Semantic overlay + hooks |

## Reproducing

All benchmarks run locally against a scratch copy of the repo (never the
live checkout) and write machine-readable JSON (`--json` on the individual
`test-and-benchmark-suite/benchmarks/workloads/*.py` scripts). The gate harness exits non-zero when any
budget is exceeded, which fails the CI job.
