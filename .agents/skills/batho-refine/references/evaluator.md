# Evaluator contract — the val_bpb refinement loop (reference card)

Grounded in `batho/modules/enrich/scoring.py`, `batho/orchestrator/refine_loop.py`,
and `docs-local/val_bpb.md`. This card exists so the refinement agent NEVER
reads engine sources — the semantics live here.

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
table says (the 3rd-run agent hit exactly this apparent conflict — the
table is not wrong, it is just not the final word).

| gap | prescribed shape | axis it moves | publishable via trial? (structural) |
|---|---|---|---|
| A1 `noise_path_entities_not_quarantined` | quarantine | `noise` | yes — structurally; tiny populations are arithmetically infeasible (check `feasible` first) |
| A2 `generated_or_vendor_files_marked_source` | recategorize | `miscat` | yes — same `feasible` check |
| A3 `low_category_coverage` | categorize | `taxonomy` | yes — same `feasible` check |
| A4 `unresolved_stub_density` | quarantine | `stub` (diagnostic only) | **trial-ineligible, apply-publishable** — skip the trial, publish via `refine_apply` with evidence, record the diagnostic residual |
| B1 `domain_taxonomy_missing` | domain tags | `taxonomy` | yes — same `feasible` check |
| ratchet (no gap firing) | honest coverage/domain stamps | `taxonomy` | yes when headroom ≥ 5× min_delta |

### The feasibility field (lands with task 18)

Each `refine_report(section="gaps")` entry carries:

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
  ∧ safety_invariants_pass       # schema validation, selectivity cap (<10%),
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
- Classification is id-prefix/dependency-token based
  (`gap_report._stub_target_is_external`); there is no resolution action —
  a plugin cannot create edges or set `stub_resolution_state`.

## RB-1 — the rejected-candidate flip

A rejected candidate's changed plugin files are flipped to
`state: discarded` (written into the YAML) and **leave the effective
ruleset** — the applier's subtractive re-derive removes their stamps at
the next apply. Consequences:

- **Never edit a plugin file with live hits** (frozen-file rule R2) — a
  rejection flips the WHOLE file, stripping its existing stamps at the
  next apply. Author changes as NEW files.
- `refine_trial` surfaces the flip via `flipped_files[]`.
- Do not un-flip by hand; a substantive edit is a new candidate.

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
| `accepted` | next proposal, or `refine_apply` to publish |
| `rejected` | read `reason`; sharpen ONCE or drop → residual |
| `no_proposal` | write the emitted work item's plugin; re-run |
| `stalled` / `budget_exhausted` / `crashed` | STOP and report |

## Termination (WF-4)

`Converged` (no proposal improves a target axis without regressing a
protected one) · `CompletedWithResiduals` (gaps carry evidence + ownership
tag: `NeedsEngineChange` / `NeedsData` / `ManualReview`) ·
`BudgetExhausted` · `Stalled` · `Failed` (integrity pinned — halt).
