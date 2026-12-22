---
name: batho-suite
description: Operate the Batho test-and-benchmark suite end to end — run tests and benchmarks, analyze gaps and dead code, render the enterprise HTML report (phase 1, deterministic), then produce the AI intelligence layer — executive narrative, triage verdicts, future scope, deprecation proposals (phase 2, non-deterministic). USE when the user asks to "run tests", "run benchmarks", "suite status", "test report", "coverage gaps", "benchmark regression", "add benchmark", "restructure tests", "dead code", "deprecate", or "analyze the suite". Replaces batho-test-suite, batho-benchmark, batho-test-gaps, batho-test-restructure. DO NOT USE for engine feature work (batho-specs/batho-execute), artifact refinement (batho-refine), or one-off feature-test authoring (write tests directly).
metadata:
  version: 2.0.0
---

# batho-suite

One skill for the whole suite pipeline. Two strictly separated phases:

- **Phase 1 — deterministic operations.** Commands, artifacts, gates. Every
  output is machine-generated, byte-reproducible, and safe for CI enforcement.
- **Phase 2 — non-deterministic LLM analysis.** Exactly one artifact
  (`reports/suite/llm-analysis.json`), validated before rendering, always
  badged as AI-generated in the report, never on any gate path.

## Guardrails (both phases)

- The analyzer outputs are the ONLY source of metrics. Never count tests or
  estimate coverage by hand; never invent numbers.
- Never hand-edit anything under `reports/` — rerun the commands. Sole
  exception: `reports/suite/llm-analysis.json`, which the agent writes in
  phase 2 and the validator then checks.
- Test edits follow naming/classification rules; deviations go into
  `test-and-benchmark-suite/tests/suite_manifest.json` exceptions with a reason.
- Phase 2 NEVER blocks, gates, or mutates phase 1 outputs. If the LLM
  artifact fails validation, the report still renders — with a warning panel.
- Dead-code findings are a REVIEW QUEUE. Never bulk-delete; each removal is
  verified individually (see `references/deprecation-playbook.md`).

## Intent routing

| user intent | workflow |
|---|---|
| run tests / suite status / report | phase 1 core loop below |
| run benchmarks / regression triage / budgets | `references/benchmark-catalog.md` + `references/budgets.md` |
| add a benchmark workload | `references/authoring.md` |
| test gaps / coverage gaps / improve module | gap workflow below |
| restructure / rename / dedupe / migrate tests | `references/rename-rules.md` + `references/dedupe-playbook.md` + `references/verification.md` |
| dead code / deprecated code / unused tests | dead-code workflow below |
| full analysis with AI insights | phase 1, then phase 2 |

## Phase 1 — deterministic core loop

1. Run the suite with the results plugin:

   ```bash
   BATHO_SUITE_RESULTS=reports/suite/pytest-results.json \
     uv run pytest test-and-benchmark-suite/tests test-and-benchmark-suite/benchmarks/tests \
     -q --tb=no -p no:cacheprovider -rf -n auto --dist loadscope
   ```

   Slices: `tests/unit` (~fast), `tests/integration`, `benchmarks/tests`.

2. Run benchmarks when performance data is wanted:

   ```bash
   uv run python -m test-and-benchmark-suite.benchmarks run --profile ci --enforce \
     --out reports/suite/benchmarks.json
   ```

3. Refresh dead-code analysis (dogfooded graph reachability — needs a fresh
   `.batho` artifact; run `uv run batho patch` first if the tree changed):

   ```bash
   uv run python -m test-and-benchmark-suite.tools.suite deadcode
   ```

4. Analyze and validate:

   ```bash
   uv run python -m test-and-benchmark-suite.tools.suite analyze --check
   ```

5. Render the report:

   ```bash
   uv run python -m test-and-benchmark-suite.tools.suite report
   ```

6. Summarize: pass/fail counts, benchmark gate status, top gaps by severity,
   dead-code queue size. Point at `reports/test-suite-report.html`.

Full command table: `references/commands.md`. Report data schema:
`references/report-schema.md`.

## Gap-analysis workflow

1. Ensure fresh inputs (steps 1–4 above).
2. Select gaps: `uv run python -m test-and-benchmark-suite.tools.suite gaps --severity high`.
3. Confirm each gap is real against the module source — beware indirect
   coverage counted elsewhere.
4. Ordered plan: rule → module → concrete test/benchmark → files → effort →
   verification command. Write to `docs-local/test-gaps/<date>-<module>.md`.
   Rule catalog: `references/gap-rules.md`; risk formula: `references/scoring.md`;
   per-rule fixes: `references/playbook.md`.
5. After implementation, re-run analyze and confirm the gap clears.

## Dead-code workflow

1. `uv run batho patch` (or `build`) — the detector reads Batho's own artifact
   graph; staleness is surfaced in the report, never hidden.
2. `uv run python -m test-and-benchmark-suite.tools.suite deadcode` then `analyze --check`.
3. GAP-DEAD-001 (zero-caller non-public, high confidence) is the removal
   queue; GAP-DEAD-003 test-only symbols are inline-or-delete decisions;
   GAP-DEAD-004 permanent xfail/skip pins are retirement candidates.
4. Follow `references/deprecation-playbook.md` — one symbol at a time,
   suite green + no coverage regression after each removal.

## Phase 2 — non-deterministic LLM analysis

Produce the intelligence layer only AFTER phase 1 artifacts are fresh.

1. Read `reports/suite/suite-data.json` and record its `data_digest` — this
   anchors the analysis to exact inputs. Optionally read
   `reports/suite/benchmarks-history.jsonl` for trend context.
2. Analyze as an expert: executive summary, per-section narratives, triage
   verdicts for failing/flaky tests or regressed benchmarks, future-scope
   proposals, deprecation/removal proposals ranked by confidence × blast
   radius.
3. **Anti-hallucination rule: every claim must cite a deterministic key**
   (gap rule id, module id, benchmark id, file path, or dead-code finding)
   in `evidence_refs`. If a number cannot be traced to the digest inputs,
   do not state it.
4. Write `reports/suite/llm-analysis.json` conforming exactly to
   `references/llm-analysis-schema.md` — schema `batho.suite.llm_analysis.v1`,
   `input_digest` set to the recorded digest.
5. Re-render: `uv run python -m test-and-benchmark-suite.tools.suite report`.
   Validation failures surface as a warning panel — fix the artifact, never
   the validator, unless the schema itself is being evolved deliberately.
6. Present the executive summary to the user and note the staleness contract:
   the report badges the analysis STALE once inputs change.

## Outputs

| artifact | writer | plane |
|---|---|---|
| `reports/suite/pytest-results.json` | pytest plugin | deterministic |
| `reports/suite/benchmarks.json` + `benchmarks-history.jsonl` | benchmark runner | deterministic |
| `reports/suite/dead-code.json` | `suite deadcode` | deterministic |
| `reports/suite/suite-data.json` | `suite analyze` | deterministic |
| `reports/test-suite-report.html` | `suite report` | deterministic frame + badged AI panels |
| `reports/suite/llm-analysis.json` | **the agent (phase 2)** | non-deterministic, validated |
