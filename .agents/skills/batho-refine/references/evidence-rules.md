# Evidence rules — what counts, and the consistency protocol

The deterministic pass is the floor. An LLM decision may only IMPROVE on it,
never downgrade it. These rules exist because unconstrained LLM refinement
alters correct assignments without sufficient evidence (ASNER, arXiv
2610.36894) and LLM consolidation over a broken base can destroy cluster
quality (Seerly, silhouette 0.107).

## What counts as evidence

Every merge/split must cite at least one traceable fact from the cards:

- **Shared symbols**: "both contain `_extract_elements_` implementations"
- **Shared files/dirs**: "all members live in `src/auth/`"
- **Responsibility statements**: "both handle token verification"
- **Structural facts**: "A's top member calls B's top member (weight 6)"

NOT evidence: vibes, name similarity alone without shared members, "they
seem related", model self-confidence.

## A/B-swap double vote (borderline pairs)

For any merge you rate below `high` confidence: re-ask with the pair order
swapped. Merge only if both orderings produce APPROVE. This kills
position-bias inconsistency (GraphRAG-SDK's resolution protocol).

## Union-find family constraint

Track approved merges in a union-find keyed by community id. Before
approving a merge, check the union's file-path set stays coherent: a chain
of individually-approved unions must not join structurally incompatible
groups (test-file family into source family, vendored code into
first-party). If the union crosses families → `MANUAL_REVIEW`.

## Asymmetric outcomes

- `APPROVE` → applied (after deterministic validation).
- `REJECT` → the deterministic result STANDS. Never demote.
- `MANUAL_REVIEW` → surfaced in the apply report, not applied.

## Budget

At most 50 LLM calls per run. Order work by candidate value (grey-band
pairs first, then labels, then splits). Budget exhausted ⇒ apply what
passed validation, report the rest as `MANUAL_REVIEW` — graceful
degradation, never a half-written artifact.
