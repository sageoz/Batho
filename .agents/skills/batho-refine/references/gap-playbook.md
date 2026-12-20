# Gap playbook — the 5 canonical gaps

`build_gap_report` synthesizes at most 5 gap kinds. Each fires only when its
threshold trips; `refine_report(section="gaps")` lists whichever exist, with counts, samples,
breakdowns, and the suggested rule shape. This playbook maps each gap to its
hypothesis pattern, rule recipe, and pitfalls. Generate one plugin file per
gap: `.batho/agent/plugins/gen_<gap-slug>.yaml` (the default
`rules.custom_rules_dir`).

The gaps in plan order (hygiene first, structure last):

| order | gap kind | level | what it means |
|---|---|---|---|
| A1 | `noise_path_entities_not_quarantined` | hygiene | entities under noise paths lack quarantine flags |
| A2 | `generated_or_vendor_files_marked_source` | hygiene | generated/vendor files misclassified as SOURCE |
| A3 | `low_category_coverage` | hygiene | >50% of entities have no category |
| A4 | `unresolved_stub_density` | hygiene | unresolved reference stubs need disposition |
| B1 | `domain_taxonomy_missing` | structure | <50% domain coverage with ≥3 top-level dirs |

## Engine contract — what your rules can rely on

- **Build-time evaluation**: workers evaluate non-bidirectional rules
  per-file at extraction. A **completion pass** inside graph assembly
  (pre-compact, post-resolution — both build and patch) additionally
  evaluates: (a) synthesized entities (module entities minted after
  extraction — workers never see them), and (b) contextual stubs for rules
  referencing post-pass keys. So well-formed rules DO hit at build — you do
  not need `plugins apply` merely to make stamps appear; you need it to
  re-evaluate after CHANGING rules on an existing artifact.
- **Known coverage gap**: dependency-graph external symbols (EXTERNAL_SYMBOL
  entities without the `unresolved:` stub id prefix — minted in the
  dependency phase, `file=""`) are evaluated by NO build-time pass; rules
  targeting them hit only at `plugins apply`. Quarantining that population
  is usually wrong anyway (they are legitimate library symbols) — prefer
  stub-targeted rules.
- **Matcher key durability**: matchers/when-clauses may read `bsg.*` keys,
  the persisted extraction keys (`decorators`, `docstring`,
  `invocation_snippet`, `attributes`, `content_rollup`, `array_contents`,
  `value_type`), and — for stub entities — the post-pass keys
  (`stub_resolution_state`, `resolved_target_id`, `resolution_strategy`,
  `resolution_confidence`). Any other extraction-metadata key is dropped by
  the agent_views projection: rules using them match at build but can never
  re-match at apply, and apply's subtractive strip DELETES their stamps.
  `plugins apply` warns you verbatim when a loaded rule reads an
  unpersisted key — treat that warning as a must-fix.
- **Post-pass keys are final-state-only**: `stub_resolution_state` is
  `pending` at extraction; `resolved`/`pruned` exist only after the
  resolution pass. Rules keyed on final states hit in the completion pass
  and at apply — never in extraction workers. That is correct semantics,
  not a bug.
- `entity_types` + `file_patterns`/`name_patterns` are always durable —
  prefer them over metadata matchers whenever the shape allows.
- **Invalid YAML drops rules silently at load**: `metadata_conditions` is a
  list of `{key, operator, value}` under `matchers:` with stamps under
  `actions.metadata` — a rule written in any other shape (flat dict form,
  `equals` instead of `operator: eq`) fails schema validation and simply
  does not exist at evaluation time. No error surfaces at build. Always run
  `refine_apply(dry_run=True)` before applying, and after apply verify hit
  counts via `refine_report(section="fitness")` — a zero-hit rule you expected to fire usually means
  it never loaded. Operators: `exists`, `eq`, `neq`, `in`, `not_in`,
  `contains_any`, `contains_all`, `length_gt`, `length_lt`, `regex_match` —
  see `vocabulary.md`.

---

## A1 — noise_path_entities_not_quarantined

**Reading the gap**: `by_top_dir` tells you exactly which directories the
noise lives in (`dist/`, `vendor/`, lockfile dirs, tool output). `samples`
are concrete entity ids to sanity-check your matchers against.

**Hypothesis pattern**: "entities under `<dir>` are generated/vendored/tool
output — they pollute search, counts, and communities; quarantine them."

**Rule shape** (one rule per noise dir family — never one broad glob):

```yaml
- rule_id: quarantine-dist-output
  name: Quarantine dist build output
  severity: info
  priority: 100
  enabled: true
  matchers:
    file_patterns: ['**/dist/**']
  actions:
    metadata:
      bsg.generated: true
      bsg.gen.reason: "build output dir pollutes entity views"
      bsg.noise: true
      bsg.quarantined: true
```

**Pitfalls**:
- Write BOTH `bsg.noise` and `bsg.quarantined` — either one quarantines, but
  both together document intent and match builtin conventions.
- Selectivity cap: if `dist/` holds >10% of sampled entities, split per
  subdir (`dist/gen/**`, `dist/bundle/**`) instead of raising the cap —
  same coverage, cleaner `rule_stats` attribution.
- NEVER use `bsg.exclude_from_search` / `bsg.exclude_from_community` —
  inert keys; the engine never reads them.
- Quarantine hides; it never deletes. Reversible by removing the plugin.

## A2 — generated_or_vendor_files_marked_source

**Reading the gap**: `samples` are files miscategorized as SOURCE. Look for
the path tells: `generated/`, `vendor/`, `third_party/`, `*.pb.go`,
`*_pb2.py`, `node_modules` inclusions, minified assets.

**Hypothesis pattern**: "files under `<pattern>` are machine-generated or
vendored, not first-party source — recategorize so coverage stats and
community weighting stop treating them as code."

**Rule shape**:

```yaml
- rule_id: recat-generated-protobuf
  name: Protobuf output is GENERATED not SOURCE
  severity: info
  priority: 150
  enabled: true
  matchers:
    file_patterns: ['**/*_pb2.py', '**/*.pb.go']
  actions:
    metadata:
      bsg.generated: true
      bsg.gen.reason: "protobuf output miscategorized as SOURCE"
    assign_category:
      category: GENERATED
```

**Pitfalls**:
- Priority matters: categorization builtins run at 300–400 — generated
  overrides must still land. Test with the fixture gate; if the builtin
  wins, raise priority toward 400, not above it (don't shadow test/config
  detection).
- Often co-fires with A1: quarantine AND recategorize can both be right
  (quarantine for agent views, category for honest accounting) — put them
  in the same file only if they serve the same gap sample set.

## A3 — low_category_coverage

**Reading the gap**: fires when >50% of entities lack a category. Check
`.batho/report/overview.md` §Coverage first — which categories ARE present?
The missing mass is usually one dominant file class (docs-as-code, config
trees, fixture dirs) the builtins don't know about in this repo.

**Hypothesis pattern**: "the uncategorized mass is `<class>` files under
`<dirs>` — classify by path, biggest bucket first."

**Rule shape**: one rule per bucket, ordered by bucket size:

```yaml
- rule_id: category-fixtures
  name: Fixture trees are TEST support
  severity: info
  priority: 200
  enabled: true
  matchers:
    file_patterns: ['**/fixtures/**', '**/testdata/**']
  actions:
    metadata:
      bsg.generated: true
      bsg.gen.reason: "low category coverage — fixtures unclassified"
    assign_category:
      category: TEST
```

**Pitfalls**:
- Don't chase 100% — the gap closes when coverage crosses 50%. Cover the
  big buckets; long-tail stragglers are noise.
- `assign_category` writes `bsg.category` — the same key coverage counts
  read. Verify with the fixture gate hit counts before applying.

## A4 — unresolved_stub_density

**Reading the gap**: `top_targets` is the decision input — the most-common
unresolved names, counted. `quarantined_stubs` tells you how much is already
disposed. `samples` show the id shape (`unresolved:<target>`). Sort the
targets into two classes:

1. **Permanently unresolvable** — external library namespaces, stdlib
   ghosts, dynamic-import targets (`org.slf4j.*`, `com.google.*`, pip
   wrapper artifacts). → quarantine + tag.
2. **Possibly resolvable** — first-party names that may resolve in a later
   build (forward references, generated-then-checked-in code). → LEAVE
   THEM. Never fabricate resolutions.

**Hypothesis pattern**: "the top N unresolved targets are external-lib
calls — quarantine the class; first-party pending stubs stay pending."

**Rule shape**:

```yaml
- rule_id: quarantine-external-ghosts
  name: Quarantine unresolvable external namespaces
  severity: info
  priority: 90
  enabled: true
  matchers:
    entity_types: [external_symbol]
    name_patterns:
      - 'unresolved:org.slf4j.*'
      - 'unresolved:com.google.*'
  actions:
    metadata:
      bsg.generated: true
      bsg.gen.reason: "external lib calls can never resolve"
      bsg.quarantined: true
    add_usn_tags: [ExternalGhost]
```

**Pitfalls**:
- `name_patterns` matches the entity NAME — unresolved stubs need
  `entity_types: [external_symbol]` plus the `unresolved:` prefix patterns.
- One `name_patterns` entry per top-target namespace, not one giant regex —
  attribution stays readable in rule fitness.
- This gap almost never closes to zero — pending first-party stubs are
  healthy. Success = the density drops and remaining stubs are the
  resolvable class. Record the residual, don't chase it.

## B1 — domain_taxonomy_missing

**Reading the gap**: `top_level_dirs` is your taxonomy input — the report
lists up to 20. This is the highest-leverage gap for community quality:
`bsg.domain` feeds the L0 tier of hierarchical communities, so closing it
reshapes the entire partition. That is exactly why it runs LAST among the
gap tasks.

**Hypothesis pattern**: "top-level dirs map to bounded domains — `<dir>` →
`<domain>`; entities without a dir signal stay untagged."

**Rule shape** — one rule per dir, small files preferred over one big one
if the taxonomy is large:

```yaml
- rule_id: domain-billing
  name: Billing domain
  severity: info
  priority: 100
  enabled: true
  matchers:
    file_patterns: ['**/billing/**', '**/payments/**']
  actions:
    metadata:
      bsg.generated: true
      bsg.gen.reason: "L0 domain-tier community feed"
      bsg.domain: billing
```

**Pitfalls**:
- Name domains after RESPONSIBILITIES (`billing`, `auth`, `ingestion`), not
  directory literals (`src`, `main`) — the dir is evidence, not the domain.
- Skip junk dirs (`tests`, `docs` already categorize; `vendor` should be
  quarantined, not domained). Domain only first-party source mass.
- Check `community_detection.domain_grouping` is enabled in config — the
  tags only feed communities when the domain tier is on. If it's off and
  the user wants domain-tier communities, say so — that's a config change,
  not a plugin.
- Expect the biggest community-partition reshuffle here. This is fine —
  Phase 5 refines communities AFTER this lands.

**Starter kit** (the local-cymbal final design, generalized — adapt per
repo; one rule per logical domain, exact patterns first, `**` for
subtrees):

- `batho/modules/<area>/**` → `<area>`
- `batho/cli/**` → `cli`
- `batho/mcp/**` → `mcp_interface`
- `sdk/batho_plugin/**` → `plugin_sdk`
- `tests/modules/<area>/**` → `<area>_tests` (or one `test_verification`
  rule if the selectivity cap binds)
- `docs-site/docs/**` → `documentation`
- `docs-site/*.md|*.ts|*.json` → `documentation_site`
- `cicd/**` → `cicd`
- `benchmarks/**` → `benchmarks`
- `assets/**` → `project_assets`
- root metadata files (`README.md`, `LICENSE`, `pyproject.toml`,
  `AGENTS.md`) → `project_metadata`
- `.github/**` → `automation`

Check per-rule selectivity BEFORE validating — the `domain_coverage`
preset returns per-dir counts sized for this. External symbols without
file paths cannot be domain-stamped by file rules — they count against
coverage; say so in the residual note rather than stretching patterns.

**Tier granularity (the run-3 lesson — prefer FEWER domains):** mirrored
per-area test domains (`mcp_tests`, `graph_tests`, …) DOUBLE the L0 tier
and split code from its tests — the 3rd run's 38-domain tier doubled the
Level-D label load. Prefer merging tests into their source domain
(`tests/modules/mcp/**` → `mcp_interface`) unless the selectivity cap
forces a split; one `test_verification` domain beats fifteen mirrored
ones. Also: edge-less domains (metadata files, CI YAML — no CALLS or
IMPORTS between members) now collapse to ONE community each by the
detector, so stamping them is cheap — but keep them COARSE (one
`project_metadata`, one `cicd`) rather than per-file.

---

## Closing criteria

| gap | closed when |
|---|---|
| A1 | noise-path entities all carry quarantine flags (gap absent from `refine_report(section="gaps")`) |
| A2 | samples recategorized (gap absent) |
| A3 | category coverage >50% (gap absent) |
| A4 | density reduced; residual is resolvable-class stubs — record it |
| B1 | domain coverage crosses threshold (gap absent) |

A gap that persists after one iteration is a residual — write down WHY and
move on. The refinement loop values honest residuals over forced closure.
