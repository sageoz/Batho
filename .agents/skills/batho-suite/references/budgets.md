# budgets.yaml contract

Per benchmark:
- `module` — engine module the benchmark belongs to (drives module coverage)
- `metric` — the JSON key the runner evaluates
- `unit` — display unit (ms, s, mb, ratio…)
- `budget` — `op` in `<=`, `>=`, `==` plus `value`
- `timeout_s` — finite subprocess cap
- `profiles` — quick/ci/full membership
- `repeats` — sample count for latency-style workloads
- `enforce` — when true, violations fail the run with exit 1
- `implemented` — false keeps the catalog row but skips execution

Result statuses: pass, fail (budget violated or nonzero exit), timeout,
error (no metric extracted), skip (not implemented/missing).
