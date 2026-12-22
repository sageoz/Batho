# suite-data.json schema (batho.suite.data.v1)

- `schema`, `generated_at`, `data_digest` — digest excludes volatile fields;
  identical inputs yield identical digests.
- `summary` — tests_total/passed/failed/skipped/pass_rate, type_counts,
  type_durations_ms, coverage_line_pct, test_files, gap_counts,
  benchmark_summary, findings {total,mapped,retired,unmapped}.
- `modules` — keyed by module id: criticality, coverage_floor, tests{unit,
  integration,benchmark,total}, line_pct, statements, covered, missing_lines,
  max/p95 durations, timeout_violations, benchmarks, benchmark_status,
  risk_score, gap_ids.
- `gaps` — sorted list: rule, module, severity, message, file, node, effort,
  recommendation. Order: severity then risk desc then module then rule.
- `files` — sorted inventory: file, module, type, loc, tests, finding_ids,
  signals.
- `benchmarks` — per-workload result rows.
- `split_tasks` — deferred split tasks from the manifest.
- `known_failures` — pre-existing failures with reason/since/owner; these are
  baseline-red, not regressions.

- `deadcode` — dead-code analysis mirror: artifact {available,fresh,generation},
  summary counts, findings (kind/confidence/file/line/detail), deprecations,
  test_pins.

## Report rendering (dashboard v2)

- `python -m test-and-benchmark-suite.tools.suite report [--llm reports/suite/llm-analysis.json] [--history reports/suite/benchmarks-history.jsonl]`
- Dark-first enterprise dashboard; sidebar groups: Executive / Quality /
  Performance / Analysis / Meta. Light theme toggle persisted in localStorage.
- Executive section is the print-optimized 1-pager: health pills, benchmark
  report + gaps, test-type coverage, coverage-floor deficits, benchmark
  coverage, dead-code removal queue, optional AI executive summary.
- LLM panels render only when the artifact validates against
  `batho.suite.llm_analysis.v1`; they are always badged AI-generated and
  visually distinct (violet accent). Digest mismatch → STALE badge.
- Trend sparklines in the benchmark table come from benchmarks-history.jsonl
  (last 12 values per workload) — deterministic input, never network.
