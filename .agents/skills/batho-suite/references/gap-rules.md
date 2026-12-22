# Gap rule catalog

| rule | condition | severity | effort |
|---|---|---|---|
| GAP-COV-001 | module line coverage = 0% | critical | L |
| GAP-COV-002 | coverage < floor | high (>15pp) else medium | M |
| GAP-COV-003 | file >= 100 statements and coverage < 40% | medium | M |
| GAP-TYPE-001 | source but 0 unit tests | high | M |
| GAP-TYPE-002 | I/O/CLI/orchestrator surface, 0 integration tests | medium | M |
| GAP-TYPE-003 | tests exist but no unit tests | medium | S |
| GAP-BENCH-001 | benchmark required but none | medium | M |
| GAP-BENCH-002 | missing budget/timeout | high | S |
| GAP-BENCH-003 | benchmark failed/budget violated | high | M |
| GAP-BENCH-004 | no contract test | low | S |
| GAP-TIME-001 | duration > soft budget | medium | M |
| GAP-TIME-002 | test timed out | high | M |
| GAP-TIME-003 | suite/type duration > budget | high | L |
| GAP-DUP-001 | identical AST bodies across files | medium | S |
| GAP-DUP-002 | normalised duplicate names | low | S |
| GAP-DUP-003 | identical helper bodies | low | S |
| GAP-DEAD-001 | zero-caller non-public symbol, high confidence | medium | S |
| GAP-DEAD-002 | deprecated symbol still referenced | medium | M |
| GAP-DEAD-003 | production symbol used only from tests | low | M |
| GAP-DEAD-004 | permanent xfail/skip pin | low | S |
| GAP-STRUCT-001 | > 600 lines or > 40 tests | low | M |
| GAP-NAMING-001 | naming/provenance token violation | low | S |
| GAP-MARK-001 | missing/conflicting type marker | low | S |
| GAP-PROV-001 | manifest finding maps to no test | high | S |
| GAP-QUAR-001 | quarantine past expiry | medium | S |
| GAP-FLAKE-001 | sleep in unit test / sleep > 50ms | medium | S |
| GAP-FIND-001 | finding has no test and is not retired | medium | M |
| GAP-SCRIPT-001 | scripts/packaging module with 0 tests | low | S |
