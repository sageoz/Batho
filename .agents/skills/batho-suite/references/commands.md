# Commands runbook

| purpose | command |
|---|---|
| suite inventory scan | `python -m test-and-benchmark-suite.tools.suite scan` |
| manifest stats | `python -m test-and-benchmark-suite.tools.suite manifest-stats` |
| manifest check / report | `python -m test-and-benchmark-suite.tools.suite manifest --check` · `python -m test-and-benchmark-suite.tools.suite manifest --report` |
| fast structure verify | `python -m test-and-benchmark-suite.tools.suite verify` |
| full test run | `BATHO_SUITE_RESULTS=reports/suite/pytest-results.json .venv/bin/python -m pytest test-and-benchmark-suite/tests test-and-benchmark-suite/benchmarks/tests -q -p no:cacheprovider -rf` |
| unit only | `pytest test-and-benchmark-suite/tests/unit -q` |
| integration only | `pytest test-and-benchmark-suite/tests/integration -q` |
| benchmark contract tests | `pytest test-and-benchmark-suite/benchmarks/tests -q` |
| dead-code scan | `uv run batho patch` then `python -m test-and-benchmark-suite.tools.suite deadcode` |
| analyze + validate | `python -m test-and-benchmark-suite.tools.suite analyze --check` |
| render report | `python -m test-and-benchmark-suite.tools.suite report` |
| list gaps | `python -m test-and-benchmark-suite.tools.suite gaps [--severity high] [--module mcp]` |
| benchmarks quick | `python -m test-and-benchmark-suite.benchmarks run --profile quick` |
| benchmarks ci gate | `python -m test-and-benchmark-suite.benchmarks run --profile ci --enforce` |

Timeouts: unit 5 s, integration 120 s, benchmark contract 30 s (hard caps,
auto-applied by `test-and-benchmark-suite/tests/support/pytest_plugin.py`; explicit `@pytest.mark.timeout`
on a test always wins).
