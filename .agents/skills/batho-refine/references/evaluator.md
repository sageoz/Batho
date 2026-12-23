# Evaluator contract — the val_bpb refinement loop (reference card)

This card is the complete semantic contract of the refinement evaluator.
It exists so the refinement agent NEVER reads engine sources — everything
the loop can measure, enforce, and decide is documented here.

## The score

```
val_bpb = round(100 × Σ_i  w_i · p_i , 2)    # 0.00 = clean · 100.00 = pinned
```

Lower is better — but **the score alone never decides acceptance** (EC-2
below). Components (weights renormalize over the ACTIVE set):

| component | pressure | weight | loop role |
|---|---|---|---|
| `stub` | actionable unresolved stubs / entities | 0.30 | **diagnostic** — reported, never the optimization target (plugins cannot resolve; quarantine moves internal stubs to `hidden`) |
| `hidden` | quarantined-but-INTERNAL stubs / entities | 0.10 | **protected** — anti-gaming axis, zero-regression tolerance |
| `noise` | unquarantined noise-path entities / entities | 0.15 | **target** (quarantine rules) |
| `miscat` | generated/vendor-marked-SOURCE / entities | 0.10 | **target** (`assign_category` rules) |
| `taxonomy` | `(1 − category_pct/100)·0.5 + (1 − domain_pct/100)·0.5` | 0.15 | **target** (`bsg.domain` / category rules) |
| `fitness` | `(regenerate + disable + stale) / authored_rules_scored` — **authored (`custom_dir:`) rules only** | 0.10 | **target** — INACTIVE while `insufficient_history` (< 2 non-patch runs) or zero authored plugins ⇒ can never be a first trial's declared target. Built-in pack verdicts are engine QA, never pressure; a zero-hit-forever built-in is `inactive` (correctly-negative on absent ecosystems — healthy, not a dead rule). The zero-hit regenerate/disable ladder applies to authored rules only — a never-firing authored rule IS broken |
| `community` | candidates / max(communities, 1) | 0.10 | **Level-D only** — moves via merges/splits, outside the metadata loop |

## The gap→axis table (R1 — decide publishability at PLAN time)

The last column is **structural eligibility only** — it says which axis a
trial CAN credit in principle. The per-artifact `feasible` field (next
subsection) is the ARITHMETIC verdict and **overrides this column at PLAN
time**: a gap with `feasible: false` is a residual regardless of what this
table says — the table is not wrong, it is just not the final word.

| gap | prescribed shape | axis it moves | publishable via trial? (structural) |
|---|---|---|---|
| A1 `noise_path_entities_not_quarantined` | quarantine | `noise` | yes — structurally; tiny populations are arithmetically infeasible (check `feasible` first) |
| A2 `generated_or_vendor_files_marked_source` | recategorize | `miscat` | yes — same `feasible` check |
| A3 `low_category_coverage` | categorize | `taxonomy` | yes — same `feasible` check |
| A4 `unresolved_stub_density` | quarantine | `stub` (diagnostic only) | **trial-ineligible, apply-publishable** — skip the trial, publish via `batho_refine_apply` with evidence, record the diagnostic residual |
| B1 `domain_taxonomy_missing` | domain tags | `taxonomy` | yes — same `feasible` check |
| ratchet (no gap firing) | honest coverage/domain stamps | `taxonomy` | yes when headroom ≥ 5× min_delta |

### The feasibility field

Each `batho_refine_plan(section="gaps")` entry carries:

- `feasible` (bool) — `true` means the gap CAN pass with a good
  candidate (an optimistic upper bound, not a promise); `false` means
  even the upper bound cannot reach `min_delta` ⇒ residual, never
  author.
- `max_delta` — the upper bound: the full suggested population fixed —
  `count/total` for the `noise` and `miscat` pressures, `0.5 ×
  count/total` for the taxonomy half a domain/category rule moves.
- `min_delta` — from `refinement_loop.min_delta` (default 0.005).
- `feasibility_note` — deterministic prose naming both numbers.

A4 entries always carry `feasible: false` with the diagnostic-axis
reason (apply-publishable, not trial-creditable).

## Acceptance predicate (EC-2 — the loop's only accept rule)

```
accept(candidate) =
    inputs_comparable            # denominators + component vector match
  ∧ safety_invariants_pass       # schema validation, selectivity cap (<10%
                                 # default; a file may declare its own
                                 # `selectivity_pct` permit, hard max 50),
                                 # namespace discipline, fixture gate on the
                                 # FULL effective ruleset
  ∧ protected_do_not_regress     # hidden, noise, integrity — tolerance 0
  ∧ target_improves              # declared target axis Δ ≥ min_delta (0.005)
```

- The declared target = argmax improvement over TARGET_AXES
  (`{noise, miscat, taxonomy, fitness}`) — computed by the engine, not
  declared by the agent.
- `min_delta` default **0.005 absolute pressure** (= 0.5 points of val_bpb
  contribution). Config: `refinement_loop.min_delta`.
- A candidate that improves its target while regressing a protected metric
  is rejected — this is what makes blanket assignment fail (EC-3
  negative controls).

## Anti-gaming: quarantine ≠ resolution (`hidden`, VB-4)

- External quarantine relieves `stub` fully and never touches `hidden` —
  legitimate closure for genuinely dead targets.
- Internal quarantine moves pressure `stub → hidden` (net −0.20/N) — the
  protected axis catches blanket quarantine-floods.
- Classification is target-shape based: receiver/relative references
  and targets rooted in the repo's own package namespaces (derived from
  its file layout per report) are INTERNAL; dotted foreign namespaces
  and package-manager-shaped bare names are EXTERNAL; bare simple names
  are ambiguous and count internal (the conservative direction — VB-4
  under-credits rather than over-credits quarantine). There is no
  resolution action — a plugin cannot create edges or set
  `stub_resolution_state`.

## RB-1 — the rejected-candidate flip

A rejected candidate's changed plugin files are flipped to
`state: discarded` (written into the YAML) and **leave the effective
ruleset** — the applier's subtractive re-derive removes their stamps at
the next apply. Consequences:

- **Never edit a plugin file with live hits** (frozen-file rule R2) — a
  rejection flips the WHOLE file, stripping its existing stamps at the
  next apply. Author changes as NEW files.
- `batho_refine_trial` surfaces the flip via `flipped_files[]`.
- Do not un-flip by hand; a substantive edit is a new candidate.

## The retired state — escaping a frozen MIXED file

When a repo restructure kills SOME rules in a file whose other rules
still carry live hits, the frozen-file rule deadlocks: editing is
forbidden, deleting strips the live stamps. The escape is migration
through `state: retired`:

1. Copy the file's LIVE rules VERBATIM (same `rule_id`s — rule identity
   and stamp continuity live in the rule_id, not the file) into a new
   plugin file; leave the dead rules behind.
2. Validate the new file (`batho plugins validate` — per-file, so the
   overlap-window duplicate ids are intra-plugin-clean).
3. `batho plugins retire <old-file> --reason "..."` — flips the state
   text-level (author comments survive). Retired files never load,
   never shadow, never validate as Stage-0 targets, and never re-enter
   trial candidate detection — they stay on disk as the audit trail.
4. Publish via `batho_refine_apply` — the subtractive re-derive unloads the
   retired file and re-finds the SAME rule_ids in the replacement:
   byte-identical stamp state, zero entity churn. Verify
   `entities_updated` is 0 or near-0.

`discarded` vs `retired`: discarded = a REJECTED proposal (RB-1, loop-
written); retired = a SUPERSEDED document (migration, human-written).
Both are tombstones inert to every pipeline; the distinction is the
audit trail.

## Baseline & budget & stall

- Baseline = the latest run's persisted state; the loop computes it fresh
  per trial. `fitness` is inactive <2 non-patch runs ⇒ absent from the
  `before` components ⇒ can never be the declared target of an early
  trial.
- Budget: `refinement_loop.budget_minutes` (default 45), cumulative over
  journal attempts' `cost.elapsed_min`; 10% recovery reserve held back.
  Gate runs BEFORE each trial. Raising the config value is the human reset.
- Stall: K (default 3) consecutive rejected/crashed attempts with nothing
  pending ⇒ `stalled` stop. An acceptance resets the streak; a NEW
  candidate (plugin-dir hash diff vs the last attempt) always gets its
  trial.
- WF-1 baseline-first: the first trial on a fresh journal anchors the
  baseline (iteration 0) and returns `no_proposal` with the emitted work
  item — write the candidate AFTER that call.

## Outcome → action map (WF-1 step 6)

| outcome | action |
|---|---|
| `accepted` | next proposal, or `batho_refine_apply` to publish |
| `rejected` | read `reason`; sharpen ONCE or drop → residual |
| `no_proposal` | write the emitted work item's plugin; re-run |
| `stalled` / `budget_exhausted` / `crashed` | STOP and report |

## Termination (WF-4)

`Converged` (no proposal improves a target axis without regressing a
protected one) · `CompletedWithResiduals` (gaps carry evidence + ownership
tag: `NeedsEngineChange` / `NeedsData` / `ManualReview`) ·
`BudgetExhausted` · `Stalled` · `Failed` (integrity pinned — halt).
