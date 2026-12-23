# Benchmark calibration baselines

Reference runs recorded on a single developer machine for the benchmarks
owned by the previously unmapped modules (`mcp`, `modules.storage`,
`orchestrator`, `modules.extraction`, `modules.compression`).

Environment fingerprint: Python 3.12.12, Darwin arm64, 10 CPUs.

Method: each workload was run three times directly with
`.venv/bin/python test-and-benchmark-suite/benchmarks/workloads/<id>.py`; the reported metric was
parsed from the final stdout JSON line. Upper-bound budgets use
`<= 1.25x` the median; lower-bound budgets use `>= 0.8x` the median
(per TEST-BENCH-SUITE-01 §7.3). `calibrated_at` and the environment
fingerprint are stored on every entry in `test-and-benchmark-suite/benchmarks/budgets.yaml`.

| benchmark | module | metric | samples | baseline (median) | budget | enforce |
|---|---|---|---|---:|---:|---|
| `artifact_size` | `modules.compression` | `artifact_bytes` | 1678264, 1678264, 1678264 | 1678264 bytes | <= 2097830 bytes | false |
| `cold_build` | `orchestrator` | `engine_seconds` | 52.0 s (single gate run) | 52.0 s | <= 60.0 s | true |
| `cold_build_memory` | `orchestrator` | `peak_rss_mb` | 199.9, 200.1, 199.3 | 199.9 MB | <= 249.8 MB | false |
| `extraction_throughput` | `modules.extraction` | `entities_per_s` | 20472.1, 24884.0, 25166.2 | 24884.0 eps | >= 19908.0 eps | false |
| `mcp_query_latency` | `mcp` | `p95_ms` | 10.62, 10.40, 10.50 (warmup + 5 timed) | 10.50 ms | <= 13.1 ms | false |
| `patch_fixed_cost` | `orchestrator` | `fixed_cost_ms` | 2180.6 ms max row (single gate run) | 2180.6 ms | <= 3000.0 ms | true |
| `storage_roundtrip` | `modules.storage` | `write_mb_s` | 124.9, 130.5, 129.3 | 129.3 MB/s | >= 103.5 MB/s | false |

Notes:

- `artifact_size`, `storage_roundtrip`, `extraction_throughput` and
  `cold_build_memory` are `full`-profile workloads; they stay
  `enforce: false` until a dedicated full-profile gate exists, per the
  report-only rule for provisional budgets.
- `mcp_query_latency` is in the `ci` profile but stays `enforce: false`
  pending a reference run on the CI runner; the local budget is recorded
  so the first CI calibration can compare against it.
- `cold_build` and `patch_fixed_cost` are already enforced by the
  performance-gates workflow. `cold_build` retains the 60 s gate budget
  (1.15x local baseline). `patch_fixed_cost` was tightened from 4000 ms to
  3000 ms (1.25x the documented 2.0-2.4 s reference range, 1.38x the local
  max fixed-cost row) so the budget stays within the calibration rule while
  keeping headroom for shared CI runners.
- `extraction_throughput` uses the deterministic 300-file five-language
  corpus (`test-and-benchmark-suite/benchmarks/lib/corpus.py:make_polyglot_repo`, seed 42);
  `storage_roundtrip` writes and reads 50k entity rows + 50k relationship
  rows through the Arrow bundle writer/reader; `mcp_query_latency` measures
  the five query-family tools (`batho_overview`, `batho_query`,
  `batho_entity`, `batho_path`, `batho_table`).
