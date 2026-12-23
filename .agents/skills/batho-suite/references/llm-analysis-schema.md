# LLM analysis artifact schema — `batho.suite.llm_analysis.v1`

The single agent-authored artifact in the pipeline. Written to
`reports/suite/llm-analysis.json` during phase 2. Validated strictly by
`tools/suite/llm_analysis.py` before rendering; invalid artifacts never
break the report — they render a warning panel instead.

## Contract

```json
{
  "schema": "batho.suite.llm_analysis.v1",
  "generated_at": "<ISO-8601>",
  "agent": "devin-cli | devin-cloud | claude | …",
  "input_digest": "<data_digest copied from suite-data.json>",
  "executive_summary": "<markdown, 2–6 sentences>",
  "sections": [
    {
      "id": "<stable slug>",
      "title": "<display title>",
      "narrative": "<markdown>",
      "tone": "info | warning | critical | positive",
      "evidence_refs": ["GAP-COV-003", "cold_build", "modules.dependency", "…"]
    }
  ],
  "triage": [
    {"subject": "<test/benchmark id>", "verdict": "flake | real-regression | noise", "reasoning": "<markdown>"}
  ],
  "future_scope": [
    {"title": "…", "rationale": "…", "impact": "…", "effort": "S | M | L"}
  ],
  "deprecation_proposals": [
    {"target": "path::symbol", "evidence": "…", "risk": "…"}
  ]
}
```

## Validation rules (enforced)

- `schema` must be exactly `batho.suite.llm_analysis.v1` — unknown versions rejected.
- Required: `schema`, `generated_at`, `input_digest`, `executive_summary`.
- Optional blocks default to empty: `sections`, `triage`, `future_scope`,
  `deprecation_proposals`, `agent`.
- Unknown top-level keys are rejected — evolve the schema version instead.
- `tone` must be one of the four enum values; `effort` one of S/M/L;
  `verdict` one of the three enum values.
- `input_digest` is compared to the current `suite-data.json` digest:
  mismatch renders a **STALE** badge (not an error) — the analysis is still
  shown but visibly marked as referring to older inputs.

## Authoring rules (anti-hallucination)

1. Copy `input_digest` verbatim from `suite-data.json` — never invent it.
2. Every quantitative claim must trace to the digest inputs: a gap rule id,
   module id, benchmark id, file path, dead-code finding, or history entry.
   Put the keys in `evidence_refs`.
3. Narratives are markdown-lite: paragraphs, `- ` bullets, `1.` numbered,
   `**bold**`, `` `code` ``. Raw HTML is escaped — never rely on it.
4. Deprecation proposals must reference real findings from the deterministic
   dead-code queue (`GAP-DEAD-*` or `reports/suite/dead-code.json`) — the LLM
   layer prioritizes and contextualizes; it does not invent removal targets.
5. Triage verdicts require reasoning tied to evidence (history variance,
   machine fingerprint, matching code change) — bare verdicts are noise.

## Minimal valid example

```json
{
  "schema": "batho.suite.llm_analysis.v1",
  "generated_at": "2026-12-22T21:00:00+00:00",
  "agent": "devin-cli",
  "input_digest": "abc123…",
  "executive_summary": "Suite is green at 100% pass rate with 84% line coverage. One high-severity gap remains in dependency introspection.",
  "sections": [
    {
      "id": "coverage-outlook",
      "title": "Coverage outlook",
      "narrative": "The weakest area is `modules.dependency` driven by **GAP-COV-002**.",
      "tone": "warning",
      "evidence_refs": ["GAP-COV-002", "modules.dependency"]
    }
  ]
}
```
