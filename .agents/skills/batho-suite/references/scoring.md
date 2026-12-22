# Risk scoring (spec 9.3)

coverage_deficit = clamp((floor - line_pct)/floor, 0, 1)
type_deficit     = 0.5 if unit_tests==0 else 0  +  0.25 if integration required and none
bench_deficit    = 1 if benchmark required and none
time_penalty     = min(1, timeout_violations/total_tests) * 0.5
gap_penalty      = min(1, weighted_gap_count/10)
criticality_w    = high 1.0 / medium 0.7 / low 0.4

risk = 100 * criticality_w * (0.40*coverage + 0.25*type + 0.15*bench + 0.10*time + 0.10*gap)

Weights live in test-and-benchmark-suite/tools/suite/scoring.py (tested). Gap ordering: severity
(critical → low), then risk desc, then module asc, then rule asc.
