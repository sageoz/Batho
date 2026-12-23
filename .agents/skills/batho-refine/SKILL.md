---
name: batho-refine
description: >
  Multi-level refinement of a Batho graph artifact: close every gap in
  the refinement report with generated rule plugins, then refine
  communities (labels, merges, splits) — in that order. Workflow: PLAN →
  per candidate: write one plugin YAML, inline-validate, run
  `batho_refine_trial` (supervisor evaluates on a scratch generation) →
  read the typed outcome → refine communities on the settled state. You
  are the loop; budget and stall state live in the journal. Only
  writers: `batho_refine_trial` / `batho_refine_apply` — never edit
  `.batho` files directly. USE when the user asks to: "refine the
  graph", "fix the gaps", "calibrate the graph", "enrich the graph",
  "improve graph accuracy", "quarantine noise entities", "write custom
  rule plugins", "refine/improve/label communities", or after a
  `batho build` with quality complaints. DO NOT USE for engine-feature
  work (batho-specs / batho-execute), running tests, or editing
  rule-engine internals — those are engine PRs.
metadata:
  version: 3.0.0
---

# batho-refine — complete artifact refinement (merged MCP surface)

One loop, two levers, strict ordering — **the supervisor evaluates, you
propose**. Everything runs on the merged Batho MCP tools
(`batho_refine_plan` / `batho_refine_validate` / `batho_refine_trial` /
`batho_refine_apply` / `batho_communities` / `batho_metadata`); the only
CLI fallbacks are `batho build`/`batho patch` (creating the artifact the
MCP serves) and `batho plugins retire` (lifecycle migration — Phase 4).

```
PLAN → per candidate: [plugin YAML → batho_refine_validate → batho_refine_apply(dry_run=True)
     → batho_refine_trial] → … → [rule-fitness hygiene via trials]
     → [community refinement] → batho_refine_apply → FINAL VERIFY
```

- **The levers**: rule plugins (`.batho/agent/plugins/*.yaml` — the
  default `rules.custom_rules_dir`; deterministic
  compile-time enrichment) close metadata gaps; community decisions
  (`decisions.json`, LLM-adjudicated) refine the partition.
- **`batho_refine_trial` is the evaluator — run ONE trial per
  candidate.** It copies the artifact to a scratch generation, applies
  your candidate there with the full effective ruleset, scores it
  against the frozen `val_bpb` evaluator, and decides. Publication is
  explicit: `batho_refine_apply` auto-validates the plugin folder
  (fail-closed), applies the full effective ruleset (landing
  accepted-shadow candidates AND apply-only populations), then applies
  `decisions.json` when it exists. Read the typed outcome and act:
  `accepted`/`rejected` → next proposal; `no_proposal` → write the work
  item's plugin; `stalled`/`budget_exhausted`/`crashed` → STOP and
  report. **You are the loop** — there is no long-running process;
  budget and stall state live in the journal (read them via
  `batho_refine_plan(section="summary")`).
- **The ordering is an efficiency rule, not a correctness rule**:
  applying plugins rewrites entity metadata and rebuilds
  `communities.ipc` — but community refinements SURVIVE
  regeneration: the journal in `.batho/agent/` re-applies them
  automatically (see "Level-2 work across sessions" below). Refining
  communities after the final metadata state remains the efficient
  path — adjudicating twice is wasted work even when nothing is lost.
- **You never write `.batho` files** — and never write
  `.batho/agent/journal.jsonl` directly (the supervisor and the appliers
  are its only writers). The agent layer IS agent-writable: plugins
  under `.batho/agent/plugins/`, decision fragments under
  `.batho/agent/decisions/fragments/`, and `.batho/agent/residuals.json`.
  `batho_refine_apply` writes entity metadata AND community refinements.
  Both stages validate, both are idempotent, both regenerate the review
  artifacts.
- **Data-access ladder**: L1 — the bespoke merged tools
  (`batho_refine_plan`, `batho_communities`, `batho_metadata`; they
  return the engine's computed truth). L2 — `batho_table` (raw rows,
  allowlisted tables, projected + capped) for one-off dimensions the
  bespoke tools don't expose. L3 — file reads, only for plugin YAML you
  own, skill references, `.batho/agent/residuals.json`,
  `.batho/report/overview.md`, and `.batho/review/review.md`
  (engine-written human projections — a sanctioned fallback when a tool
  cannot express a need; prefer the tools, they carry the full
  populations). Never read artifact IPC files, and never read engine
  sources **to reverse-engineer evaluator/scorer/loop semantics** (that
  is `references/evaluator.md`). READING THE TARGET REPO'S OWN SOURCE
  FOR STRUCTURE IS SANCTIONED — domain taxonomy, module organization,
  and responsibility mapping are exactly what the target's source tree
  is evidence FOR.

**Tool mapping** (the merged surface is the ONLY surface — legacy tool
names `refine_report`/`get_communities`/`profile_entities` no longer
exist):

| refinement concept | merged call |
|---|---|
| report sections (summary/gaps/fitness/journal) | `batho_refine_plan(section=...)` or `sections=[...]` |
| community worklist/cards/members | `batho_communities(detail=...)` |
| entity profiling (presets + raw filters) | `batho_metadata(preset=...)` / raw filter params |
| inline content validation (no writes) | `batho_refine_validate(files=[...])` |
| folder validation before trial | `batho_refine_apply(dry_run=True)` |
| trial / publication | `batho_refine_trial` / `batho_refine_apply` |
| raw table escape hatch | `batho_table` |
| repo registry + pinning | `batho_repos(action="list"|"set_default", name=...)` |
| infra health | `batho_status` |

**Phases**: 0 Preflight & fast-path · 1 Survey & plan (gaps → feasibility →
axis gate) · 2 Author & validate · 3 Trial (serial) · 4 Rule fitness ·
5 Communities (Level D — fan-out) · 6 Verify & residuals · Hard rules
(R1–R13) · References (load lazily)

## Phase 0 — preflight (fast-path gate)

1. `.batho/` must exist. Absent ⇒ run `batho build` first (the one
   sanctioned CLI fallback — it creates the artifact the MCP serves).
2. **State check FIRST — ONE call**: call
   `batho_refine_plan(section="summary")` before anything else — it
   resolves the repo through the ladder (sticky default → sole artifact
   repo → most recently built) and returns `resolved_via`. Only if
   `resolved_via` is NOT your target repo do you need
   `batho_repos(action="list")` +
   `batho_repos(action="set_default", name="<name>")` — the pin persists
   in the registry across sessions and restarts; re-pinning every
   session is waste. Passing `repo="<name>"` explicitly on every call is
   optional defense-in-depth. The summary returns val_bpb + components,
   gaps firing, budget spent/remaining, stall streak, journal head,
   plugin-dir hashes, bundle hash, best-so-far.
3. **Fast-path gate**: if the journal head, plugin-dir hashes, and
   bundle hash are ALL unchanged since the last session AND
   `.batho/agent/residuals.json` still holds your prior plan ⇒ skip
   re-planning entirely and resume from the residuals. Only a changed
   state triggers a fresh plan.
4. `batho_status` is for INFRA health only (artifact freshness, watcher,
   dangling edges) — the loop state lives in `batho_refine_plan`.
5. Read `.batho/agent/residuals.json` when present (the prior session's
   residuals: gap residuals with reasons, apply-only rules awaiting
   publication, dead-but-kept rules, not-split-worthy communities).
   Resume them; do not re-derive.

**The parallelism contract.** Parallel-safe (independent reads):
`batho_refine_plan` sections, `batho_metadata` presets/raw calls,
`batho_status`, `batho_communities`. Strictly serial — the journal and
acceptance baseline are shared state: `batho_refine_trial` calls,
`batho_refine_apply` publications, and any write → validate → trial
chain. Never run two `batho_refine_trial` calls concurrently, never
`batho_refine_apply` between a baseline anchor and its trial, and never
"optimize" trials into concurrency.

## Phase 1 — PLAN (produce the multi-level task list, then execute it)

Survey via `batho_refine_plan(section="gaps")` (full populations —
complete `top_targets` and `samples`, not review.md's top-15 truncation)
and `batho_refine_plan(section="fitness")`. Materialize the refinement
plan as a tracked, multi-level task list in your harness. One task per
gap that actually fires — never invent tasks for absent gaps.

**The sparse-output trust rule.** If a `batho_refine_plan` section comes
back empty or thinner than expected, the reason is IN the output
(empty-by-design notes) — re-check the section argument before falling
back to files; a genuinely missing section is a bug to report, not to
work around.

```
Level A — hygiene gaps (shrink/clean the entity set)
  A1  noise_path_entities_not_quarantined      → quarantine plugin
  A2  generated_or_vendor_files_marked_source  → recategorize plugin
  A3  low_category_coverage                    → categorization plugin
  A4  unresolved_stub_density                  → stub-disposition plugin
Level B — structure gap (reshapes communities — last of the gaps)
  B1  domain_taxonomy_missing                  → domain-taxonomy plugin
Level C — rule-fitness hygiene
  C1  custom plugins with regenerate/disable verdicts → tighten or delete
Level D — community refinement (last, for efficiency — replay makes
         ordering non-fatal, but re-adjudication is wasted budget)
  D1  labels (every community touched)  D2  grey-band merges  D3  oversized splits
```

**Reading gap evidence honestly (the stratification rule).** Gap samples
are STRATIFIED-proportional across population classes, not first-k —
`samples_method` names the stratum key and `sample_strata` (on
`unresolved_stub_density`) gives the true per-class population counts.
**Read `sample_strata` before drawing ANY conclusion from samples** — it
is the honest distribution. First-party-shaped strata are: receiver
shapes (`self.*`, `this.*`, `super.*`), relative-import shapes, and
classes matching the target repo's own package namespaces — use the
`first_party_segments` the report derives from the repo's file layout
(visible in the `stub_disposition` preset's collision section), never a
memorized list. If strata are dominated by first-party-shaped classes,
the population is engine resolver workload — a `NeedsEngineChange`
residual, never quarantinable — no matter what any individual sample
looks like. (The trap this exists for: first-k sampling once surfaced
8/8 exotic npm-package samples against a 98%-first-party population and
misdirected an entire session toward an 11-stub tail.)

**The gap→axis gate (R1 — decide the publication path at PLAN time).**
Map each firing gap to the axis its prescribed rule shape moves (see
`references/evaluator.md`):

**The tiny-gap residual rule (R1a).** A gap entry carrying
`feasible: false` (max achievable pressure delta vs `min_delta`) goes
straight to the residual registry with the feasibility numbers as the
reason — never author, never trial a gap the evaluator cannot credit.

- **Target-axis gaps (A1/A2/A3/B1)** move `noise`/`miscat`/`taxonomy` ⇒
  full loop: author → `batho_refine_trial` → (accepted) → publish.
  **B1 caveat (domain_grouping)**: check
  `community_detection.domain_grouping` in the repo's batho.yaml (via
  `batho_refine_plan(section="all")` config echo or the file). If OFF,
  domain tags still improve the `taxonomy` target axis and persist as
  honest metadata — but they do NOT feed the L0 community tier (the gate
  is read at detection time). Author the tags anyway (forward-compatible:
  a later config flip picks them up on the next build with zero re-work),
  and REPORT the limitation in Phase 6. Enabling domain_grouping is a
  one-line config change — surface it to the user as an option; never
  flip batho.yaml autonomously.
- **Diagnostic-axis gaps (A4)** move only the diagnostic `stub` axis ⇒
  **trial-ineligible, NOT unpublishable**: the evaluator structurally
  cannot credit them, so skip the trial — author the quarantine plugin
  WITH evidence (the cookbook's collision-check and resolved-state raw
  calls), publish it directly with `batho_refine_apply` (Stage-0
  validation + the selectivity cap protect against floods), and record
  the residual for the diagnostic axis (the density number stays until
  engine-side resolution lands). The frozen-file rule (R2) still
  applies — never edit the live stub-disposition file; author a NEW one.
  Never quarantine first-party-looking targets — receiver shapes
  (`self.*`, `this.*`, `super.*`), relative imports, and anything rooted
  in the target repo's own package namespaces. They are pending
  resolution workload, not noise. Build the exclusion guard in
  `regex_patterns` from the repo's ACTUAL first-party segments (the
  `stub_disposition` preset's `first_party_collision_check` section
  lists them — the engine derives them from the repo's file layout): a
  single negative-lookahead alternation on `target: name` of the form
  `^(?!self\.|this\.|super\.|<seg1>\.|<seg2>\.|\.).*$` — instead of
  hand-enumerating exclusions per rule — and still verify chosen names
  against the collision table before publishing.

**The ratchet check (R4 — after gap tasks settle).** For each targetable
axis with pressure > 0, profile the honest headroom via `batho_metadata`
(the profiling cookbook below). If ONE evidence-based candidate moves an
axis by ≥ 5× min_delta (0.025) with zero protected-regression risk by
construction, propose it without asking — the loop's purpose is
ratcheting target axes (WF-4.1 `Converged` = "no proposal improves a
target axis"). The honesty gate: the assigned metadata must match the
population's semantics (dependency externals → VENDOR; generated →
GENERATED) — if the only way to move the axis is a semantically wrong
stamp, don't propose it. At most one ratchet proposal per axis per
session; gap tasks always precede it.

**The honest-fallback rule**: zero firing gaps + no ratchet headroom ≥
5× min_delta ⇒ declare `Converged`, go straight to Level D (or stop) —
never invent work.

**The profiling cookbook** (`batho_metadata` — presets first, raw calls
only when the presets cannot answer):

Four decision presets — ONE call each returns the standard decision
tables (`preset` is mutually exclusive with `group_by`/
`metadata_filters`):

- `preset="stub_disposition"` — pending unresolved stubs by
  `name_last_segment`, by `dir`, and by `stub_resolution_state`; the
  quarantined-vs-pending split; the first-party collision table —
  pending stubs matching the repo's OWN namespaces, which the engine
  derives from its file layout (`first_party_segments` on the section)
  plus receiver/relative shapes. A4's decision input.
- `preset="domain_coverage"` — entities missing `bsg.domain` by
  top-level AND second-level dir; per-dir counts for pattern sizing;
  the tests/docs/external split. B1's decision input.
- `preset="noise_paths"` — noise-path entities by dir + the
  resolved-state split + already-quarantined overlap. A1's decision
  input.
- `preset="category_coverage"` — entities missing `bsg.category` by
  dir and entity_type. A3's decision input.

Four canonical raw calls (copy-paste argument blocks):

```jsonc
// Raw 1 — first-party collision check before quarantining bare names;
// the globs come from THIS repo's derived namespaces (the preset's
// collision section already computes exactly this table — prefer it;
// this raw shape is for custom slices). In the rule itself use a
// lookahead exclusion guard in regex_patterns built from the same
// segments — ^(?!self\.|<seg1>\.|<seg2>\.|\.).*$ on target: name —
// instead of hand-enumerating exclusions per rule:
{"repo": "<pinned>", "entity_types": ["EXTERNAL_SYMBOL"],
 "metadata_filters": [{"key": "stub_resolution_state", "op": "eq", "value": "pending"}],
 "name_globs": ["self.*", "<seg1>.*", "<seg2>.*"],
 "group_by": "name", "top_n": 30}
// Raw 2 — resolved-state verification (post-pass keys are
// final-state-only — confirm the split before keying a rule on it):
{"repo": "<pinned>", "entity_types": ["EXTERNAL_SYMBOL"],
 "metadata_filters": [{"key": "stub_resolution_state", "op": "exists"}],
 "group_by": "metadata:stub_resolution_state", "top_n": 10}
// Raw 3 — name-pattern sizing (hits per suffix for a name_patterns matcher):
{"repo": "<pinned>", "entity_types": ["EXTERNAL_SYMBOL"],
 "group_by": "name_last_segment", "top_n": 40}
// Raw 4 — dir distribution (where a population lives — sizing for
// file_patterns; include_quarantined so already-hidden entities count):
{"repo": "<pinned>",
 "metadata_filters": [{"key": "bsg.category", "op": "missing"}],
 "group_by": "dir", "top_n": 20, "include_quarantined": true}
```

**The cookbook rule**: reach for a preset first; invent a raw query
only when the presets cannot answer it — and if an invented query
generalizes, propose it as a preset.

Present the plan before executing when the user is in the loop; in
autonomous runs proceed directly. Ordering rationale: quarantine decides
what EXISTS, categories decide what things ARE, domains decide how they
GROUP, communities are refined on the settled result. Within a level,
order by count descending — biggest win first.

## Phase 2 — EXECUTE gap tasks (Level A then B, one task per gap)

**2A. Fan out authoring — parallel when your runtime has sub-agents,
step-by-step otherwise.**

If the host agent can dispatch sub-agents (task/agent tools with write
access), dispatch ONE sub-agent per gap task **in a single message** so
they run concurrently. Each sub-agent owns exactly one gap and exactly
one file, so there is no shared write surface and no ordering hazard:

  Sub-agent contract (per gap task):
  - **Input**: the gap slug + its `batho_refine_plan(section="gaps")`
    entry (count, samples, `sample_strata`, `top_targets`, suggested rule
    shape) and the absolute paths of `references/vocabulary.md`,
    `references/gap-playbook.md`, `references/examples.md`.
  - **Steps**: hypothesize in one line (e.g. "the 320 unresolved
    `org.slf4j.*` targets are external-lib calls — quarantine + tag,
    don't resolve"; a gap you cannot hypothesize about is a
    `MANUAL_REVIEW` item, not a plugin) → write ONE `bsg-plugin.v2` YAML
    to `.batho/agent/plugins/gen_<gap-slug>.yaml` — one file per gap,
    never bundled; **read `references/vocabulary.md` before writing any
    YAML**, follow the per-gap recipe in `references/gap-playbook.md`,
    imitate `references/examples.md`; every rule carries
    `bsg.generated: true` + `bsg.gen.reason`, severity capped at
    `warning` → report back: `{gap, file, hypothesis, hit_summary}`.
    Validation is the orchestrator's job (below) — the sub-agent never
    validates or applies.
  - **A sub-agent NEVER runs `batho_refine_trial` or
    `batho_refine_apply`, never touches the journal, and writes nothing
    outside its own plugin file.** Trials belong to the orchestrator
    (Phase 3).
  - Use **write-capable** sub-agents (general-purpose), not read-only
    ones — a read-only agent cannot write the plugin file and the work
    silently vanishes. If a chunk's file is missing on disk, re-run that
    gap with a write-capable agent; do not silently skip.

Without sub-agent support, execute the same contract yourself, one gap
at a time in plan order — the guarantees are identical, only the
wall-clock differs.

Independent gaps (e.g. A4 + B1) may fan out to authoring sub-agents —
each writes only its own plugin file; trials stay strictly serial.

**2B. Orchestrate — two-stage validation.** Collect the reports, then:

1. **Inline-validate each candidate** with
   `batho_refine_validate(files=[{"path": "gen_<gap-slug>.yaml",
   "kind": "plugin", "content": "<yaml>"}])` — schema + the inline
   fixture-gate batch (sibling conflicts, shared sample, selectivity
   cap) against the current artifact WITHOUT anything being published.
   Fix errors before touching the folder stage.
2. **Folder-validate** with `batho_refine_apply(dry_run=True)` — Stage 0
   schema-validates every ACTIVE plugin file and runs the fixture gate,
   aborting with the per-file report on any error. One bad sibling
   fails the folder. Zero hits is a WARNING, not a failure — strided
   sampling can miss sparse rules whose few targets cluster off-stride;
   confirm with `batho_metadata` before rewriting a rule you believe is
   correct.

Stage-0 truths you can rely on (post-overhaul behavior):

- **Files byte-identical to their published journal state are exempt**
  from gate re-litigation (schema still checked) — an already-published
  file can never block an unrelated publication. Only NEW or CHANGED
  files face the full gate.
- **Tombstones (`state: discarded`/`retired`) are not validated at all**
  — they are inert audit trail, not candidates.
- **Selectivity gotcha**: intentionally-broad rules breach the default
  10% cap. Prefer splitting into narrower per-subdir/per-state rules
  (better attribution, same coverage). For a legitimately-indivisible
  broad population, declare the permit IN the document —
  `selectivity_pct: 25` (top-level key, hard max 50) — so the exception
  travels with the file and no session-level override is ever needed
  again. Document why in the plugin description.

Order the validated candidates by (count × closability) — biggest win
first. Mark each task complete only after `batho_refine_apply(dry_run=True)`
passes. Do NOT publish mid-loop — validated candidates go to the
supervisor as trials (Phase 3).

## Phase 3 — TRIAL each candidate (`batho_refine_trial`), verify gaps closed

Trials are **strictly one-at-a-time, even when Phase 2 authored
candidates in parallel**: the journal is append-only and the acceptance
predicate compares against the live artifact's baseline, so concurrent
trials would race. Parallel authoring + serial trials is the intended
shape — and one candidate per trial, always, so a rejection attributes
cleanly to one file.

**Temporal publish discipline**: files published via
`batho_refine_apply` are excluded from trial candidate detection
automatically (the journal's `apply_published` op), but keep the
temporal discipline anyway: publish apply-only files BEFORE the first
`batho_refine_trial` baseline or AFTER all trials complete — never in
between.

1. For each validated candidate (ONE at a time): call
   `batho_refine_trial(repo="<pinned>")`. The supervisor evaluates it on
   an isolated artifact generation — your live artifact is never touched
   during evaluation — and returns a typed outcome:
   - `accepted` — the candidate improved a target axis without
     regressing a protected metric; the ledger records it. Publication
     is explicit: `batho_refine_apply` (Phase 5 / end of session).
   - `rejected` — read `reason`: `insufficient_delta` (too weak —
     sharpen the matchers or drop the idea), `protected_regression:<m>`
     (it games a protected axis — rewrite or drop; never retry the same
     shape), `stale_comparison` (the artifact changed mid-trial — just
     re-run). Rejected files are flipped to `state: discarded`
     automatically — the result's `flipped_files[]` names them; do not
     un-flip them by hand.
   - `no_proposal` — nothing pending; write the emitted work item's
     plugin and re-run. (On a fresh journal the FIRST call anchors the
     baseline — iteration 0 — and returns `no_proposal`; the candidate
     must be written after that baseline call for the hash-diff
     detection to fire.)
   - `stalled` / `budget_exhausted` / `crashed` — STOP the loop and
     report. Only the human raises `refinement_loop.budget_minutes` or
     rewrites the approach; the stall detector fires after K
     consecutive non-accepted attempts.
2. Re-check `batho_refine_plan(section="gaps")` after accepted trials.
   For each planned gap: closed ⇒ task done. Still open ⇒ ONE sharpened
   re-proposal (new trial). Still open after that ⇒ record as a residual
   in `.batho/agent/residuals.json` with the reason (e.g. "pending stubs
   may resolve in a later build", or `NeedsEngineChange` — plugins
   cannot resolve stubs, only quarantine or tag them) — do not
   brute-force a third rewrite; the stall detector will stop you anyway.

## Phase 4 — EXECUTE rule-fitness hygiene (Level C)

Read `batho_refine_plan(section="fitness")` — per-rule verdicts plus the
plugin file states (`active`/`discarded`/`retired`). Verdict identity is
rule_id-canonical (post-overhaul): a rule's hits aggregate across runs
regardless of display-name drift, so `regenerate` verdicts are honest
signal — trust them. Only your own `gen_*`/`custom_dir:*` plugins are in
scope — builtin verdicts are engine business, not yours.

- `regenerate`/`disable` on a generated rule ⇒ tighten matchers (narrower
  `file_patterns`, add `entity_types`) or delete the rule/file if the
  gap is genuinely gone. **Frozen-file rule (R2): never edit a plugin
  file with live hits** — author the tightening as a NEW file
  (`gen_<gap-slug>_<variant>.yaml`); editing a live-stamped file risks
  the RB-1 discarded-flip stripping its stamps at the next apply.
  Re-validate; each tightened plugin goes through a `batho_refine_trial`
  like any other candidate.
- **Mixed dead+live files (repo restructures)**: when some rules in a
  live file are dead but others carry hits, neither edit nor delete —
  migrate: copy the LIVE rules verbatim (same `rule_id`s) into a new
  file, `batho plugins retire <old-file> --reason "..."`, then publish.
  Rule identity lives in `rule_id`, so the subtractive re-derive
  re-finds the same rules in the replacement and the migration is
  byte-identical — verify `entities_updated` is 0 or near-0. Retired
  files never load, never shadow, never validate, never re-enter trial
  candidacy. (Full procedure: `references/evaluator.md` — "The retired
  state".)
- `shadow` with insufficient history ⇒ leave it; verdicts ripen over
  runs.
- `inactive` appears only on builtin zero-hit-forever rules — terminal
  and healthy (correctly-negative absent-ecosystem detection), never
  your work. Authored rules never receive it: a never-firing generated
  rule is broken and takes the regenerate/disable ladder instead.
- Healthy rules (`promote`) may drop `bsg.generated` provenance —
  optional.

## Phase 5 — EXECUTE community refinement (Level D)

The review bundle is now final. Author **v2** decisions
(`batho.community_decisions.v2`): every entry carries membership anchors
copied straight from the bundle, so entries validate individually — one
drifted community skips its own entries and never kills the rest.

**Level D fan-out (use it).** Estimate the adjudication load first:
`ceil(merge_pairs/30) + ceil(split_worthy/8) + ceil(survivors/40)`
batches (the R7 arithmetic). When the total exceeds ~2 batches of work,
fan out parallel sub-agents — one batch each:

- **label batches**: ≈40 communities per sub-agent; each returns label
  decision fragments (evidence-cited, `batho.community_decisions.v2`
  shape).
- **merge batches**: ≈30 grey-band pairs per sub-agent; each returns
  merge/skip fragments with union-find admission already checked.
- **split batches**: ≈8 oversized communities per sub-agent; each
  returns exact-partition split fragments (membership digests copied
  from the community bundle — never computed).

**Sub-agent contract**: sub-agents return decision fragments ONLY. They
never call `batho_refine_apply`, never write `decisions.json`, never
touch `.batho/` outside their own fragment — the coordinator (you)
validates every fragment against the decision schema, assembles the
final document from the batch fragments, and is the sole applier. A
fragment that fails validation is dropped and re-done locally, never
silently skipped.

**Fragment medium**: sub-agents adjudicating Level-D
batches run on a WRITE-capable profile and write their fragment directly
to `.batho/agent/decisions/fragments/<batch>.json`; the coordinator then
validates and publishes once with `batho_refine_apply`. If only a
read-only profile is available, the coordinator transcribes the returned
fragments into fragment files itself and SAYS SO in the Phase-6 report
("fragments coordinator-transcribed — read-only sub-agent profile").
Never exchange batches through scratch files outside `.batho/agent/`
that the coordinator re-reads — fragments are write-once,
validate-once artifacts, not conversation.

**Sequential fallback (named mode)**: if the harness exposes no
sub-agent tool, execute the SAME batches sequentially and state in the
Phase-6 report: "Level D executed sequentially (no sub-agent tool
available) — N batches." A planned sequential mode is correct; an
accidental one is a defect.

**Fragments, not a mega-file.** Write each adjudication batch as a
fragment file (`.batho/agent/decisions/fragments/<batch>.json`, same
entry schema as `decisions.json`), then publish once with
`batho_refine_apply` — it validates and merges canonical + fragments
fail-closed. Never assemble the full document in memory and never drive
the server with a hand-rolled client.

1. **Review** — `batho_communities(detail="candidates")` is the worklist
   (`tiny_community`, `name_affinity_pair`, `oversized_community`);
   `batho_communities(detail="cards")` has the evidence cards (top
   members, dominant dirs, edge profile) AND the `member_digest` anchor
   you will copy. Digest parity is guaranteed: the tool computes anchors
   with the engine's own `compute_member_digest`.
2. **Label** — every community you intend to touch, bulk pass first:
   `{community_id, name (2-5 words), summary, confidence,
   member_digest}` — `member_digest` copied verbatim from the
   community's card. Grounded in the card — no invented terms.
   Cheap/fast model is fine. **Parallelizable**: with sub-agent support,
   fan out one labelling sub-agent per batch of community cards (each
   returns label entries only — it never writes `decisions.json`, never
   runs any tool); you assemble the file. Without sub-agents, label
   sequentially — same output either way.
3. **Merge** — adjudicate grey-band pairs per
   `references/evidence-rules.md`: evidence required, A/B-swap double
   vote below high confidence, union-find family constraint. Verdicts:
   `APPROVE` / `REJECT` / `MANUAL_REVIEW`. Anchors: `member_digests` is
   the list of EACH participating community's `member_digest` (`into`
   first, then members) — copied, never computed.
4. **Split** — oversized blobs only: sub-groups partition the member set
   EXACTLY (no overlap, no leftovers), each with evidence; anchor is the
   parent community's `member_digest` from its card. Full member ids
   come from `batho_communities(detail="members", community_ids=[...])`.
5. **Validate + apply** — with the batch fragments written (or a small
   canonical `.batho/agent/decisions/decisions.json` assembled per
   `references/decision-schema.md`), inline-validate their content with
   `batho_refine_validate(files=[{"path": "<batch>.json",
   "kind": "community_decisions", "content": "<json>"}])` — drift
   anchors are reported per entry, nothing touches the artifact — then
   call `batho_refine_apply(repo="<pinned>", dry_run=True)` (preview)
   and then live. Read the per-entry outcome report: `applied` entries
   are live, `stale` entries skipped with reasons (re-read the bundle
   and re-author those only). Confirm with
   `batho_communities(detail="summary")`. The applier regenerates the
   bundle and reports itself — the loop ends here.

## Level-2 work across sessions (journal + replay)

Every successful apply appends to `.batho/agent/journal.jsonl` — the
membership snapshot of what you decided. After ANY regeneration
(`build`, `patch`, `plugins apply`), the engine replays the journal
onto the fresh communities by membership matching: merges re-staple,
labels re-stamp, splits re-partition — automatically, before you read
anything.

**What this means for you:**

- **After any rebuild, re-apply your decisions via
  `batho_refine_apply`** — the engine replays the journal onto the fresh
  communities automatically, so replayed entries report
  `already_applied` (no-ops) and only drifted entries report per-entry
  staleness. Do NOT re-adjudicate what replayed — that work is already
  done. Only `dead` entries need you, and the replay report names them
  with reasons.
- **Re-applying your v2 decisions file is valid and cheap** — entries
  that replayed are no-ops (`already_applied`); drifted entries report
  per-entry staleness instead of rejecting the whole file.
- **Merges and splits never fuzzy-match** — structural changes require
  exact membership. Labels can fuzzy-match when
  `community_detection.refinement_replay.overlap_threshold` < 1.0 in
  `batho.yaml` (default 1.0 = exact only).
- **v1 decisions files are hypothesis references only** — their ids
  reference dead detection runs. Mine them for reasoning, never re-apply.
- **`.batho/agent/` is yours** — decisions, journal, and plugins in
  `.batho/agent/plugins/` (rule-id precedence: same-id repo-root rules
  are shadowed with a `rule_shadowed` warning) survive every rebuild by
  contract, and may be committed to version control. Everything else
  under `.batho/` is engine-owned.

## Phase 6 — FINAL VERIFY + report

Call `batho_refine_plan(section="all")` once and
`batho_communities(detail="summary")`, then report:

- **Gaps**: closed / residual-with-reason per planned task.
- **Rule fitness**: verdict movement on custom plugins.
- **Communities**: labels/merges/splits applied vs `MANUAL_REVIEW` items.
- **Leftovers**: anything needing a human (boundary cases,
  `MANUAL_REVIEW`).

Then **write the residual registry** — `.batho/agent/residuals.json`
(agent-layer home, agent-written):

```json
{"updated_at": "<iso>", "session": "<id>",
 "residuals": [{"kind": "gap|apply-only-rule|dead-rule|not-split-worthy",
                "ref": "<gap slug / plugin file / community id>",
                "reason": "<one line>", "ownership": "NeedsEngineChange|NeedsData|ManualReview",
                "session": "<id>"}]}
```

Phase 0's fast-path gate reads this file; future sessions resume from it
instead of re-deriving.

## Hard rules

1. **Never write `.batho` files directly** —
   `batho_refine_trial`/`batho_refine_apply` are the only writers of
   entity metadata and community refinements (and of the journal). The
   agent-layer exceptions (`plugins/`, `decisions/fragments/`,
   `residuals.json`) are yours.
2. **Every generated rule carries provenance**: `bsg.generated: true` +
   `bsg.gen.reason: "<one-line gap>"` in `actions.metadata`; `severity`
   capped at `warning` (`block` is for hand-reviewed plugins only).
3. **One plugin file = one gap**; `plugin_id` unique across builtin +
   custom (`gen_<gap-slug>` convention); no empty `matchers: {}`.
4. **Validate after every write** — `batho_refine_validate` for inline
   content, `batho_refine_apply(dry_run=True)` for the folder; one bad
   sibling fails the folder (fail-closed).
5. **Never invent entity or community ids** — only ids present in the
   bundle/artifact. Never fabricate resolutions for unresolvable stubs —
   quarantine + tag, don't invent.
6. **The deterministic result is the floor** — APPROVE improves it with
   evidence, REJECT keeps it; community decisions never demote.
7. **Budget**: at most 50 LLM calls for the semantic phases (labels,
   merge adjudication). Arithmetic gate (R7): estimated batches =
   ceil(pairs/30) + ceil(split_worthy/8) + ceil(survivors/40) + 3
   reserve; if total ≤ 50 − calls used ⇒ run Full without asking. Over
   budget ⇒ drop in this order: labels for untouched communities,
   not-split-worthy splits, lowest-evidence merge batches — never merge
   adjudication entirely. Budget exhausted ⇒ apply what passed, report
   the rest as `MANUAL_REVIEW` — graceful degradation, never
   half-written.
8. **Quarantine = hide, never delete** — and only `bsg.noise` /
   `bsg.quarantined` quarantine; `bsg.exclude_from_search` /
   `bsg.exclude_from_community` are inert keys the engine never reads.
9. **Publication is explicit and supervised**: `batho_refine_trial`
   evaluates on a scratch generation (the live artifact is never touched
   during evaluation); `batho_refine_apply` publishes — auto-validating
   first, then applying the full effective ruleset (landing
   accepted-shadow candidates and apply-only populations) and the
   community decisions when they exist. Rejected candidates are excluded
   automatically (RB-1 flip). The CLI `batho build`/`batho patch` remain
   sanctioned ONLY for creating/refreshing the artifact itself;
   `batho plugins retire` is the sanctioned lifecycle-migration command
   (rule 12).
10. **Parallel authoring, serial trials.** Sub-agents (when the host
    supports them) may author plugin YAMLs and gather evidence
    concurrently — each writing ONLY its own `gen_<gap-slug>.yaml` (or
    returning label/merge entries) — but trials always run ONE at a time
    from the orchestrator: the journal is append-only and the predicate
    compares against the live baseline. A sub-agent never runs
    `batho_refine_trial`, `batho_refine_apply`, or `batho_refine_plan`,
    and never writes the journal or `decisions.json`.
11. **Fan out only what is order-independent.** Safe to parallelize:
    per-gap plugin authoring, per-file validation, per-community
    labelling, per-pair merge evidence gathering. Never parallelize:
    trials, `batho_refine_apply`, or anything that writes shared state.
    If sub-agents are unavailable, do the same units sequentially — the
    outcome is identical, only slower.
12. **Frozen-file rule (R2)**: never edit a plugin file with live hits —
    author changes as a NEW file (`gen_<gap-slug>_<variant>.yaml`).
    Editing a live-stamped file risks the RB-1 discarded-flip stripping
    its stamps at the next apply. When a restructure kills SOME rules in
    a live file, the escape is migration: copy the live rules verbatim
    (same rule_ids) into a new file, `batho plugins retire` the old one,
    publish — zero stamp churn (see evaluator.md "The retired state").
13. **Split-worthiness test (R9)**: a community is split-worthy iff its
    files span ≥2 distinct responsibility families AND a file-coherent
    partition exists. Single-artifact granularity blobs (one CSS/YAML/MD
    file) and coherent single-domain families are NOT split-worthy →
    residual note, never a forced partition.

## References

Read references ON DEMAND, when the phase that needs them begins —
`evaluator.md` + `gap-playbook.md` at Phase 1 (planning),
`vocabulary.md` at first plugin authoring (Phase 2), `decision-schema.md`
+ `evidence-rules.md` at Phase 5 (communities). SKILL.md alone is
sufficient to reach Phase 1.

- `references/evaluator.md` — the val_bpb evaluator contract:
  TARGET_AXES, acceptance predicate, protected metrics, the gap→axis
  table, RB-1, the retired-state migration procedure, budget/stall
  semantics. **Read at Phase 1 (planning).**
- `references/gap-playbook.md` — per-gap-type hypothesis patterns, rule
  shapes, and pitfalls for all 5 gap kinds. **Read at Phase 1
  (planning), for your gap before generating.**
- `references/vocabulary.md` — complete `bsg-plugin.v2` matcher/action
  schema, including the `selectivity_pct` document permit. **Read at
  first plugin authoring (Phase 2)** — unknown keys fail validation.
- `references/examples.md` — gold plugin examples to imitate (Phase 2).
- `references/decision-schema.md` — `batho.community_decisions.v2`
  schema (v1 accepted legacy). **Read at Phase 5 (communities).**
- `references/evidence-rules.md` — what counts as merge/split evidence.
  **Read at Phase 5 (communities).**
- `.batho/agent/residuals.json` — the cross-session residual registry
  (agent-written; Phase 0 reads it, Phase 6 writes it).
- `.batho/review/review.md` — the human projection of the same numbers
  `batho_refine_plan` returns (gaps + rule fitness + refinement score +
  community summary).
- `.batho/report/overview.md` — structural overview (the only markdown
  report in `.batho/report/`).
