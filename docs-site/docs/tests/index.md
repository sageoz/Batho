---
title: Tests Overview
sidebar_label: Overview
---

# Tests & Code Coverage

Batho uses a type-scoped pytest suite with benchmark contract tests, static
suite inventory, provenance tracking, coverage analysis, and a generated HTML
report.

:::info Test Suite Summary
- **Collected tests:** 3,590
- **Test files tracked by the manifest:** 446 (312 unit, 124 integration, 10 benchmark-contract)
- **Primary tooling:** `pytest` + `uv`
- **Minimum target coverage:** >60% line coverage across active modules
:::

## Suite layout

All suite-owned files live under `test-and-benchmark-suite/`:

```text
test-and-benchmark-suite/
├── tests/
│   ├── unit/             # fast, isolated unit tests (5 s default cap)
│   ├── integration/      # CLI/build/MCP end-to-end tests (120 s default cap)
│   ├── fixtures/         # fixture repositories, golden files, plugin fixtures
│   ├── support/          # shared pytest plugin, path constants, helpers
│   └── suite_manifest.json
├── benchmarks/
│   ├── workloads/        # measured benchmark workloads
│   ├── lib/              # deterministic corpora, runner/result helpers
│   ├── tests/            # fast benchmark contract tests (30 s default cap)
│   └── budgets.yaml      # benchmark catalog, budgets, timeouts, profiles
└── tools/suite/          # inventory, manifest, analyzer, gaps, HTML report
```

`test-and-benchmark-suite/tests/suite_manifest.json` is the provenance and classification source of
truth: file type, owning module, finding IDs, dedupe/split records, and known
failures. Finding IDs live in the manifest, not in test names.

## Running tests

```bash
# Full correctness suite (unit + integration + benchmark contracts)
uv run pytest

# Focused layers
uv run pytest test-and-benchmark-suite/tests/unit -q
uv run pytest test-and-benchmark-suite/tests/integration -q
uv run pytest test-and-benchmark-suite/benchmarks/tests -q

# With coverage
uv run pytest --cov=batho --cov=batho_cli --cov-report=term-missing
```

Type markers (`unit`, `integration`, `benchmark`) and default hard timeouts
are applied automatically from the test path by
`test-and-benchmark-suite/tests/support/pytest_plugin.py`.

## Benchmarks

Benchmark contract tests are fast correctness/fidelity checks. The measured
workloads run through the unified benchmark runner:

```bash
uv run python -m test-and-benchmark-suite.benchmarks list
uv run python -m test-and-benchmark-suite.benchmarks run --profile quick
uv run python -m test-and-benchmark-suite.benchmarks run --profile ci --enforce
```

## Suite analysis and report

```bash
BATHO_SUITE_RESULTS=reports/suite/pytest-results.json \
  uv run pytest test-and-benchmark-suite/tests test-and-benchmark-suite/benchmarks/tests \
  -q --tb=no -p no:cacheprovider -rf

uv run python -m test-and-benchmark-suite.tools.suite analyze --check
uv run python -m test-and-benchmark-suite.tools.suite report
```

The generated report is written to `reports/test-suite-report.html` and the
machine-readable analyzer output to `reports/suite/suite-data.json`.

## Testing philosophy

1. **Isolation and determinism:** tests use temporary directories, fixed
   seeds, stable ordering, and byte-identical golden outputs for deterministic
   pipelines.
2. **Behavioral integrity:** tests prioritize user-visible behavior, error
   boundaries, security constraints, and concurrency/lock contention over
   coverage for its own sake.
3. **Type separation:** unit tests stay fast and in-process; filesystem,
   subprocess, CLI, build, and MCP workflows belong in integration tests;
   benchmark timing logic is pinned by lightweight contract tests rather than
   slow measured runs.
4. **Measured performance:** workload budgets, finite timeouts, and profile
   membership live in `test-and-benchmark-suite/benchmarks/budgets.yaml`.
