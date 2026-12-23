# budgets.yaml contract

Per benchmark:
- `module` — engine module the benchmark belongs to (drives module coverage)
- `metric` — the JSON key the runner evaluates
- `unit` — display unit (ms, s, mb, ratio…); **the unit also drives machine scaling** (see below)
- `budget` — `op` in `<=`, `>=`, `==` plus `value` — the NOMINAL value, calibrated for the fast reference machine class
- `timeout_s` — finite subprocess cap
- `profiles` — quick/ci/full membership
- `repeats` — sample count for latency-style workloads
- `enforce` — when true, violations fail the run with exit 1
- `implemented` — false keeps the catalog row but skips execution
- `machine_scaled` — optional override of the unit-inferred scaling mode

Result statuses: pass, fail (budget violated or nonzero exit), timeout,
error (no metric extracted), skip (not implemented/missing).

## Machine-relative budgeting (`machine_scaling` section)

CI runner pools are heterogeneous: identical code measures up to ~1.5x
slower on one machine class than another, so no absolute time budget can
be both tight enough to catch regressions and loose enough to survive the
slow class. Before any workload runs, the harness measures the machine
itself with a probe (`benchmarks/lib/machine.py`) — fixed pure-Python CPU
work plus a fixed disk pattern that **never imports batho code**, so an
engine regression cannot inflate the factor and normalize itself away.
This invariant is pinned by a contract test.

`factor = probe_cpu_ms / reference_cpu_ms`, clamped to
`[clamp_min, clamp_max]`. Budgets scale before evaluation:

| unit class | examples | scaling |
|---|---|---|
| time (`ms`, `s`) with `<=` | cold_build, patch_fixed_cost, mcp_query_latency | budget × factor |
| throughput (`eps`, `mbps`) with `>=` | extraction_throughput, storage_roundtrip | floor ÷ factor |
| invariant (`percent`, `bytes`, `mb`) | stdlib_resolution, artifact_size, cold_build_memory | never scales |

Consequences for authors:
- Calibrate budget values against the FAST reference machine class; the
  scaling machinery handles slow machines. Do not pad budgets for machine
  variance — that is what the factor is for.
- Scaling is proportional, so relative regression sensitivity is uniform
  across machine classes — a +30% regression trips the gate on any runner.
- On machines faster than reference the factor drops below 1.0 and budgets
  TIGHTEN. This is correct: uniform relative sensitivity, not a bug.
- Pick the right `unit` — it is semantic, not cosmetic. A latency metric
  declared with a non-time unit will not scale; a machine-independent
  ratio declared as `ms` will scale wrongly. Override with
  `machine_scaled: true|false` only when the unit inference is wrong for
  the metric's semantics.
- The failure direction of probe noise is SAFE: a transient spike inflates
  the factor, which loosens budgets for that run (reduced sensitivity) —
  never a false failure.
- Transparency: every result row carries `budget_effective` and
  `scaling_mode`; the bundle's top-level `machine` block records probe
  times, raw vs clamped factor. Check these first when triaging a gate
  failure.
- `reference_cpu_ms` calibration: probe time on the fast x64 CI machine
  class. If CI evidence shows fast-band factors drifting systematically
  from ~1.0, recalibrate the reference — one yaml line — rather than
  touching individual budgets.
