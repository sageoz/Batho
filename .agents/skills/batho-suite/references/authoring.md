# Authoring notes

- Determinism contract: same machine + same code ⇒ same metric within noise
  tolerance. Use fixed seeds; sort everything; never embed timestamps or
  random UUIDs in generated corpora.
- Latency workloads: warmup + N repeats, report p50/p95; budget on p95.
- Throughput/size workloads: single measurement is fine if deterministic.
- In-process builds: prefer `run_build(BuildOptions(..., no_plugins=True,
  no_progress=True))` on the small synthetic corpus — seconds, not minutes.
- The runner extracts floats from the last-line JSON automatically for
  generic workloads; legacy parsers exist for cold_build/patch/stdlib.
- Keep subprocess isolation: workloads run as `sys.executable` subprocesses
  so hangs die with the timeout instead of freezing the gate.
