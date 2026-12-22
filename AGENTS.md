# Contributor Contract — Batho

Every rule below is derived from patterns already present in the codebase
 Applies to `batho/` (engine), `sdk/batho_plugin/`
(including `core/` and `external/` packs), and user-facing tooling.

## Module structure

- Header docstring: path-style title + em-dash purpose; invariants and fix
  references (`T03:`, `FIX 10:`, `ENR-05`) live in design notes, not inline
  comments.
- `from __future__ import annotations` in every module, first.
- Import order: stdlib → third-party → `batho.*`. No wildcard imports.
- Lazy imports inside functions for heavy/optional deps.

## Typing

- Modern syntax only: `str | None`, `list[str]`, `dict[str, Any]` — never
  `Optional[]`/`List[]`.
- `TYPE_CHECKING` guards for protocol/circular imports.

## Data modeling — immutability is the law

- Pydantic domain models: `frozen` + `slots`; updates **evolve, never
  mutate** (`_evolve()` / `model_copy(update=...)`).
- Frozen dataclasses for value objects.
- Config objects are pydantic `BaseModel`; `.model_dump()` before dict
  access.

## Constants

- Module-level `UPPER_SNAKE_CASE`, declared once, annotated; prefer
  `frozenset`/`tuple` over `set`/`list`.
- Compile regexes once at module load; pre-lower/pre-normalize matcher data
  at construction, never per-call.

## Logging

- One logger per module: `get_logger(__name__, component="<area>")`.
- Event-style calls — never f-strings in log arguments; snake_case
  past-tense/state event names.
- `debug` for per-entity tracing; `warning` for recoverable degradation;
  `error` only for run-fatal.

## Error handling

- Per-unit isolation: one bad file never aborts the scan; one bad rule never
  aborts the apply.
- Catch specific exceptions; wrap-and-log with context, then continue. No
  bare `except:`; no silent `pass` without a log.
- Validate at boundaries (ReDoS guard on user regexes, path sanitization,
  plugin YAML schema validation).
- Fail fast on contract violations; degrade gracefully on environmental
  issues.

## Determinism & performance

- Sorted everything that feeds output; deterministic tie-breaks (priority
  desc, then id asc). Same input ⇒ byte-identical output — a testable
  invariant.
- Hot paths use O(1) set/dict lookups, never linear scans; memoize
  per-directory/per-file, not per-entity; batch per file, not per entity;
  thread-local expensive parsers; lazy-decode source bytes.

## Contracts & boundaries

- Protocols for backends — depend on the interface.
- Metadata namespace discipline: engine writes bare keys; plugins write
  `bsg.*`; ownership classes E1/E2/E3 determine strip/re-derive behavior.
  Never write a `bsg.*` key from engine code (sole grandfathered exception:
  `bsg.index_id`).
- Plugins are additive; the engine is subtractive-capable. Only the engine
  may prune/create/resolve entities.
- Serialization: msgpack (internal caches), orjson (JSON I/O), Arrow IPC
  (artifacts), zstd (compression) — one library per job.

## Testing

- pytest; the suite is type-scoped under `test-and-benchmark-suite/`:
  `test-and-benchmark-suite/tests/unit/` (fast, no I/O, 5 s hard
  cap), `test-and-benchmark-suite/tests/integration/` (builds/CLI/MCP
  end-to-end, 120 s cap), and
  `test-and-benchmark-suite/benchmarks/tests/` (benchmark contract tests,
  30 s cap). Type markers are
  auto-applied by path via
  `test-and-benchmark-suite/tests/support/pytest_plugin.py` — never mix
  types in one file (split instead).
- Filenames are behaviour-scoped (`test_<module>_<subject>.py`); finding
  IDs live in `test-and-benchmark-suite/tests/suite_manifest.json`
  provenance, never in names.
- fixtures under `test-and-benchmark-suite/tests/fixtures/`; golden-output
  files for deterministic pipelines; shared helpers in
  `test-and-benchmark-suite/tests/support/`.
- Every deterministic pipeline gets a byte-identical golden test.
- Per-file exception isolation gets a dedicated "one poisoned file" test.
- Plugin fixtures:
  `test-and-benchmark-suite/tests/fixtures/plugins/{golden,bad}_plugin.yaml`.
- Benchmarks: unified runner
  `python -m test-and-benchmark-suite.benchmarks run --profile quick|ci|full`;
  workloads/budgets in `test-and-benchmark-suite/benchmarks/`.
- Suite metrics/report:
  `python -m test-and-benchmark-suite.tools.suite analyze --check` then
  `python -m test-and-benchmark-suite.tools.suite report` →
  `reports/test-suite-report.html`.
  Agent skill: `.agents/skills/batho-suite` (unified — deterministic
  pipeline plus the optional non-deterministic LLM analysis phase).

> If a rule of thumb conflicts with performance, measure first — the
> codebase's fix IDs document every such decision.

## Artifact refinement (gaps + communities)

- To close report gaps or refine community names/merges/splits, run the
  `batho-refine` skill (`.agents/skills/batho-refine/`): it plans the full
  refinement as a multi-level task list — one task per firing gap (noise
  quarantine, miscategorized files, category coverage, unresolved stubs,
  domain taxonomy), then rule-fitness hygiene, then community refinement
  last (an efficiency ordering — refinement survives regeneration via
  journal replay, but re-adjudicating is wasted budget). The review bundle
  `.batho/review/` (including `review.md`) regenerates automatically at
  every build/patch/apply — read it, never write it. `.batho/report/`
  contains `overview.md` only.
- NEVER hand-edit `communities.ipc` or any `.batho` file — `batho plugins
  apply` is the only writer of entity enrichment and `batho communities
  apply` the only writer of community refinements. Sole exception:
  `.batho/agent/` is the agent layer — decisions, journal, and
  agent-scoped plugins live there by design (see below).
- Decisions schema: `batho.community_decisions.v2` preferred (per-entry
  `member_digest` anchors copied from the review bundle — one drifted
  community skips its own entries, never the rest); v1 accepted legacy
  under the all-or-nothing hash gate.

## The agent layer (`.batho/agent/`)

- `.batho/agent/` is the canonical home for agent-produced state:
  `decisions/decisions.json` (the default path `batho communities apply`
  reads), `journal.jsonl` (append-only refinement journal written by the
  applier), and `plugins/` — the DEFAULT home for repo-specific generated
  rule plugins (`rules.custom_rules_dir` defaults to
  `.batho/agent/plugins`). When that directory is absent the engine falls
  back through the historical homes (`batho-plugins/`, then legacy
  `.batho/plugins/`); a separate agent-scoped scan applies only when the
  configured custom dir differs from the agent home (rule-id precedence:
  on a collision the agent home wins with a `rule_shadowed` warning per
  id). It is NEVER deleted by rebuilds — a regression-guard test enforces
  the contract — and may be committed to version control (the `.batho/`
  gitignore carves it out).
- After every regeneration (build/patch/plugins apply), the engine replays
  the journal onto fresh communities by membership matching — merges
  re-staple, labels re-stamp, splits re-partition. Outcomes surface in
  `.batho/review/review.md` §Community Review (replayed / fuzzy /
  conflict / dead with per-entry detail). Config:
  `community_detection.refinement_replay` (`enabled`, `overlap_threshold` —
  fuzzy applies to labels only;
  merges/splits always require exact membership).
- Engine code must treat the journal as append-only: entries are never
  auto-pruned (structural death may be temporary — pruning is a manual,
  explicit act).
