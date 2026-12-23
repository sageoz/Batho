# Decision schema — `batho.community_decisions.v2`

The ONLY file the agent produces. v2 entries carry membership anchors
copied from the review bundle, so validation is **per-entry**: live
entries apply, drifted entries skip with reasons — one changed community
never kills the rest. (v1 files are still accepted under the legacy
all-or-nothing hash gate; prefer v2 always.)

```json
{
  "schema": "batho.community_decisions.v2",
  "labels": [
    {"community_id": 12, "name": "Scope Manager",
     "summary": "one-line responsibility", "confidence": "high",
     "member_digest": "a1b2c3d4e5f6a7b8"}
  ],
  "merges": [
    {"into": 31, "members": [77, 92],
     "evidence": ["shared symbol _extract_elements_",
                  "same extractor family, 3 files"],
     "verdict": "APPROVE",
     "member_digests": ["aaaa1111bbbb2222", "cccc3333dddd4444", "eeee5555ffff6666"]}
  ],
  "splits": [
    {"community_id": 0,
     "sub_groups": [["id1", "id2"], ["id3"]],
     "evidence": ["config plumbing vs business logic"],
     "names": ["Config Plumbing", "Business Logic"],
     "member_digest": "9999ffff0000eeee"}
  ]
}
```

## Where the anchors come from

Every card in `.batho/review/communities.jsonl` carries `member_digest` —
the digest of that community's member entity ids. **Copy it verbatim;
never compute digests yourself.**

| Entry | Anchor | Value |
|---|---|---|
| `labels[]` | `member_digest` | the target community's `member_digest` from its card |
| `merges[]` | `member_digests` | one digest per participating community — `into` first, then `members` in order — each copied from that community's card |
| `splits[]` | `member_digest` | the parent community's `member_digest` from its card |

## Field rules

| Field | Rule |
|---|---|
| `schema` | `batho.community_decisions.v2` (preferred) or legacy `v1` |
| `based_on_label_input_hash` | **optional in v2** — the `bundle_hash` from `stats.json`. Include it when some entry lacks anchors (it is the only staleness evidence for such entries); omit it when every entry is anchored. Unlike v1, a mismatch is NOT file-fatal: unanchored entries go individually stale |
| `labels[].community_id` | must exist in the bundle; no duplicates |
| `labels[].name` | 1–80 chars, grounded in the card (member names, dirs, metadata) |
| `labels[].member_digest` | copied from the card — anchor validated per-entry |
| `labels[].confidence` | `high` \| `medium` \| `low` |
| `merges[].into` / `.members` | community ids that exist; `members` ≠ `into`; no duplicates; no overlap across merge entries; no conflict with splits |
| `merges[].member_digests` | per-participant digests, copied — validated as a set against current rows |
| `merges[].evidence` | ≥1 non-empty string citing traceable code evidence |
| `merges[].verdict` | `APPROVE` applies · `REJECT` keeps the deterministic result · `MANUAL_REVIEW` surfaces only (non-APPROVE verdicts are audit content — they pass through regardless of anchors) |
| `splits[].sub_groups` | entity-id groups that partition the community's member set EXACTLY (no overlap, no missing, none empty, ≥2 groups) |
| `splits[].member_digest` | parent community's digest, copied from its card |
| `splits[].names` | optional; length must equal `sub_groups`; children get these names |
| `splits[].evidence` | ≥1 non-empty string |

## Per-entry outcomes

The apply prints one outcome per entry:

| outcome | meaning |
|---|---|
| applied | anchor matched current membership — entry is live and applied |
| already_applied | idempotency probe — the entry is a no-op (nothing to do) |
| STALE: membership-drifted | the community still exists but its members changed — re-read the bundle, re-decide this entry only |
| STALE: community-gone | a referenced community id no longer exists — re-read the bundle |
| STALE: unanchored-entry-stale-hash | entry has no anchor and the global hash mismatched — add anchors or re-key |

Structural violations (bad evidence, disconnected merges, partition
errors on LIVE entries) still reject the file — staleness skips entries,
brokenness rejects files.

## Merge admission (deterministic)

A merge is admitted only if the merged member set is:

1. **Internally connected** over whitelist edges (CALLS, IMPORTS, CONTAINS,
   INHERITS, IMPLEMENTS, READS, WRITES with confidence > 0), OR
2. **File/dir affine**: every member entity shares one file, or one parent
   directory.

## Cross-run survival (journal + replay)

Every successful apply appends to `.batho/agent/journal.jsonl`. After any
regeneration (`build` / `patch` / `plugins apply`), the engine replays
the journal onto fresh communities by membership matching — merges
re-staple, labels re-stamp, splits re-partition. Read the replay report
in the apply's per-entry outcome report BEFORE re-adjudicating: only `dead`
entries need re-deciding. Consequences:

- Re-applying this file after a rebuild is **valid and cheap** — replayed
  entries report `already_applied`, drifted entries report per-entry
  staleness. The v1 `stale_decisions` total-rejection failure mode is gone.
- Replay matching is exact for merges/splits always; labels may
  fuzzy-match when `community_detection.refinement_replay.overlap_threshold`
  < 1.0 in `batho.yaml`.
- Dead entries stay in the journal (structure may oscillate; death may be
  temporary) — pruning is manual, never automatic.

## Idempotency

Re-applying an already-applied file is a **no-op** (labels are equal-value
sets, merges are unions, splits detect their own children).

## v1 legacy notes

`batho.community_decisions.v1` files are still accepted: `based_on_label_input_hash`
is required and a mismatch rejects the whole file (`stale_decisions`). v1
ids reference the detection run they were authored against — after any
community-changing regeneration they are hypothesis references only.
Migrate by re-authoring as v2: same decisions, plus anchors copied from
the current bundle.
