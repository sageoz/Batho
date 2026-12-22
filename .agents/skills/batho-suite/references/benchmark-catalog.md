# Benchmark catalog (generated from budgets.yaml)

```
artifact_size            module=compression    metric=artifact_bytes       impl=yes profiles=full
cli_startup              module=cli            metric=p95_ms               impl=yes profiles=ci,full,quick
cold_build               module=orchestrator   metric=engine_seconds       impl=yes profiles=ci,full
cold_build_memory        module=orchestrator   metric=peak_rss_mb          impl=yes profiles=full
community_detection      module=graph          metric=duration_ms          impl=yes profiles=full,quick
extraction_throughput    module=extraction     metric=entities_per_s       impl=yes profiles=full
graph_resolution         module=graph          metric=resolution_rate      impl=yes profiles=full
mcp_query_latency        module=mcp            metric=p95_ms               impl=yes profiles=ci,full
patch_fixed_cost         module=orchestrator   metric=fixed_cost_ms        impl=yes profiles=ci,full
stdlib_resolution        module=dependency     metric=i1_resolution_rate   impl=yes profiles=ci,full,quick
storage_roundtrip        module=storage        metric=write_mb_s           impl=yes profiles=full
```

Profiles: quick (fast smoke), ci (gate profile), full (everything).
Each workload prints one JSON object on stdout's last line; the runner
extracts the budget metric key, evaluates the budget op, and records the
result row (id, module, metric, value, unit, budget, status, timeout_s,
duration_ms, repeats, detail).
