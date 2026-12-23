# bsg-plugin.v2 vocabulary card

The complete `bsg-plugin.v2` schema as the validator enforces it.
Do not invent keys — unknown keys fail strict validation.

## Plugin document (top level)

```yaml
schema_version: bsg-plugin.v2     # required
plugin_id: gen_my_gap             # required — unique across builtin + custom
name: My Gap Plugin               # required
version: 1.0.0                    # required
enabled: true                     # required (false = file present but inert)
description: What gap this fixes
bidirectional: false              # optional — true = also runs flow/cross-file passes
depends_on: []                    # optional — other plugin_ids that must load first
rules: []                         # required — list of rules below
```

## Rule fields

Required: `rule_id`, `name`, `description`, `severity`, `priority`, `enabled`,
`matchers`, `actions`. Optional: `score`, `tags`, `bidirectional`.

| Field | Type | Notes |
|---|---|---|
| `rule_id` | str | Unique **within the plugin**; warn on dup. Prefixed convention: `<gap>-<what>` |
| `severity` | enum | `info` \| `warning` \| `block` — generated rules stay ≤ `warning` |
| `priority` | int | Higher = applied first; built-in detectors use 300–400 |
| `score` | int | Optional confidence score recorded on matches |
| `tags` | list[str] | Free-form labels on the rule itself |
| `bidirectional` | bool | Rule participates in cross-file flow pass |

## Matchers (AND-ed: all present keys must match)

| Key | Type | Meaning |
|---|---|---|
| `entity_types` | list[str] | `function`, `method`, `class`, `entry_point`, `file`, `import`, `call`, `external_symbol`, `type`, `variable`, `namespace` (lowercase) |
| `name_patterns` | list[str] | Glob on entity name (`*`, `?`) — e.g. `test_*`, `*.generated` |
| `file_patterns` | list[str] | Glob on repo-relative file path — `**/dist/**`, `**/*.lock`, `vendor/**` |
| `content_patterns` | list[str] | Substring/regex in file content (slowest — narrow with file_patterns first) |
| `regex_patterns` | list[obj] | `{pattern, target, case_insensitive?, metadata_key?}` — target: `name`/`file_path`/`signature`/`metadata` |
| `usn_tags_any` | list[str] | Entity already carries one of these USN tags (from earlier rules) — chains enrichment |
| `metadata_conditions` | list[obj] | `{key, operator, value}` — see operators below |
| `ast_edges` | obj | `{all: [...], any: [...]}` edge-matcher sets — see edge section |
| `has_coverage_gap` | bool | Entity flagged with a coverage gap |
| `has_raw_content` | bool | Entity has raw source text |
| `byte_range_start` / `byte_range_end` | int | Byte-offset window match |
| `content_hash_pattern` | str | Glob on file content hash |
| `gap_entity_types` | list[str] | Match entities that are *missing* expected kinds (gap detection) |

### `metadata_conditions` operators

`eq`, `neq`, `exists`, `in`, `not_in`, `contains_any`, `contains_all`,
`length_gt`, `length_lt`, `regex_match`. Unknown operators evaluate `False`
(fail-safe). `value` is required except for `exists`.

### `ast_edges` / edge_matcher

```yaml
ast_edges:
  all:            # every listed edge condition must hold
    - edge: CONTAINS              # edge type (CALLS, USES, CONTAINS, IMPORTS, …)
      direction: inbound          # inbound | outbound | either
      target_usn_tags_any: [loopstatement]
      min_count: 1
      # optional: target_name_patterns, target_entity_types, target_metadata_equals
  any: []         # at least one must hold
```

## Actions (applied in order when matchers hit)

| Key | Type | Effect |
|---|---|---|
| `metadata` | map | Write arbitrary `key: value` into entity metadata (use `bsg.*` keys for enrichment) |
| `set_metadata` | map | Alias-style explicit metadata set |
| `add_usn_tags` | list[str] | Append USN tags (drives `usn_tags_any` matchers + tag-based queries) |
| `assign_category` | map | `{category: TEST\|DOC\|CONFIG\|SOURCE\|GENERATED\|VENDOR}` → `bsg.category` |
| `detect_language` | map | `{language: python}` → `bsg.language` |
| `detect_framework` | map | `{framework, language?}` → appends `bsg.frameworks` |
| `detect_package_manager` | map | `{package_manager: pip\|npm\|cargo…}` → `bsg.package_manager` |
| `detect_infra` | map | `{infra_type}` → appends `bsg.infra` |
| `derive_scope_tier` | bool | Derive scope-tier metadata |
| `derive_service_tag` | bool | Derive `bsg.service_tag` from context |
| `truncate_docstring` | bool | Trim stored docstring |
| `max_docstring_length` | int | Cap for the above (default 150) |
| `normalize_entry_point` | bool | Normalize `__main__`-style entry points |
| `apply_token_budget` | int | Token cap applied to the entity's payload |
| `verify_coverage` / `verify_integrity` | bool | Set `bsg.verify_*` flags |
| `add_reconstruction_metadata` | map | `{key: value}` → `bsg.reconstruction.<key>` |
| `flag_for_reconstruction` | bool | `bsg.flag_for_reconstruction: true` |
| `when` | obj | Gate: `{all: [metadata_conditions…], any: […]}` — actions skipped unless matched |

### Capture-group templating (`metadata` values)

When a rule declares `regex_patterns`, `actions.metadata` **string values**
may reference the captures of the FIRST matching pattern (declared order —
AND semantics makes that the first pattern overall):

- `{1}`, `{2}`, … — positional groups (numbering starts at 1; the whole
  match is not addressable)
- `{name}` — named groups (`(?P<name>…)`)
- `{{` / `}}` — literal-brace escapes (write literal `{`/`}` as these)

```yaml
matchers:
  entity_types: [external_symbol]
  regex_patterns:
    - pattern: '^([a-zA-Z_]\w*)\.'
      target: name
actions:
  metadata:
    bsg.generated: true          # static values pass through unchanged
    bsg.domain: 'ext_{1}'        # → e.g. "ext_pyarrow"
    bsg.note: 'literal {{1}}'    # → "literal {1}"
```

Contract:

- **Validated at load, fail fast.** A brace reference with no
  `regex_patterns`, `{0}`, a positional beyond the first pattern's group
  count, an unknown named group, or malformed braces is a validation error
  (`validate_plugin_file` reports it with `valid: false`); the rule never
  loads, so substitution never silently misses.
- **Zero-capture special case.** Values without brace references (and
  non-string values) are byte-identical to untemplated rules — no
  per-entity substitution work.
- **Apply-time.** Substitution reuses the first pattern's match object (no
  re-compilation, no re-scan); a group that did not participate in the
  match substitutes as empty string.

## Enrichment-layer keys (the `bsg.*` namespace)

Everything `actions.metadata` writes starting with `bsg.` persists into
`agent_views.metadata_json` and is visible to MCP consumers. Known consumers:

| Key | Consumer |
|---|---|
| `bsg.rules` | `run_artifacts.rule_stats` telemetry (stamped automatically) |
| `bsg.noise`, `bsg.quarantined` | Excluded from `search_entities`, `graph_overview`, `graph_query`, communities (`include_quarantined` to opt in) — the ONLY keys the quarantine check (`QUARANTINE_METADATA_KEYS`, `schemas.py`) reads |
| `bsg.exclude_from_search`, `bsg.exclude_from_community` | **INERT — do not write.** No engine code consumes these keys; they persist as dead metadata. Quarantine behavior comes from `bsg.noise`/`bsg.quarantined` alone |
| `bsg.usn` | `usn_tags_any` matcher + tag queries |
| `bsg.category` | File/entity category (TEST/DOC/CONFIG/SOURCE/…) |
| `bsg.domain`, `bsg.service_tag` | L0 domain tier of hierarchical communities |
| `bsg.language`, `bsg.frameworks`, `bsg.package_manager`, `bsg.infra` | Detection metadata |
| `bsg.generated`, `bsg.gen.reason` | REQUIRED provenance for generated rules |

## Rule semantics — priority, globs, selectivity, apply-only

**Priority**: rules apply in priority order (desc, then `rule_id` asc);
a higher-priority rule's stamp on a metadata key wins, and a
lower-priority rule does NOT overwrite an already-set key from the same
apply pass. Design rules to be mutually exclusive on `file_patterns`
where possible — priority is a tiebreak, not a merge strategy.

**Globs and selectivity**: `dir/**` matches direct children AND deeper
paths; `dir/*` matches direct children only; `*` never crosses `/`.
Hidden dotfiles (`.github/**`) match `**` patterns but not `*`
patterns. The selectivity cap fails a rule whose sampled hits exceed
10% of entities — split broad `file_patterns` into narrower rules. For
a legitimately-indivisible broad population (e.g. all vendored
externals — one class, cannot be split without making the rule
meaningless), declare the permit IN the document:
`selectivity_pct: 25` (top-level key, hard max 50) — the cap a file
needs travels with it, so `batho_refine_apply` accepts the file at every
later publication WITHOUT a session-level override. Use sparingly and
document why in the plugin description; the default 10% cap exists
because a rogue broad rule is how you destroy a graph.

**regex_patterns (lookarounds supported)**: list of
`{pattern, target, case_insensitive}` — `target` is `name` (entity
name) or `file_path` (repo-relative path). The engine's regex flavor
supports lookarounds; the canonical first-party exclusion guard for
quarantine rules is ONE negative-lookahead alternation on `target: name`
built from the target repo's OWN derived namespaces —
`^(?!self\.|this\.|super\.|<seg1>\.|<seg2>\.|\.).*$` — replacing
per-class exclusion lists (receiver shapes are always first-party; the
`<segN>` entries come from the repo's `first_party_segments`, never
from memory). The validator's ReDoS guard applies — prefer anchored
patterns with a bounded body.

**apply-only (plugin)**: a plugin file intended to publish via
`batho_refine_apply` WITHOUT ever being a trial candidate. There is no
marker — the property is TEMPORAL: a file that is present and unchanged
at the supervisor's comparison baseline is not a candidate. Publish
apply-only files either (a) before the first `batho_refine_trial` baseline
anchor, or (b) after all trials complete.
`batho_refine_apply` journals `apply_published` and the trial excludes
published files automatically — the temporal rule remains
defense-in-depth. Rejected/discarded files stay on disk as inert
tombstones (the `state: discarded` flip keeps them out of every
pipeline) — never delete, never hand-edit state stamps.

## Gotchas

- `name_patterns` matches the entity **name** — for stub entities that is
  the bare target (`org.slf4j.LoggerFactory`); the `unresolved:` prefix
  exists only in entity ids, which matchers never see. A pattern carrying
  the prefix is a silent no-op. Scope stub rules with
  `entity_types: [external_symbol]` plus a `stub_resolution_state`
  metadata condition.
- `content_patterns` read whole files — always pair with `file_patterns`.
- Rule ordering within a plugin: same-name rules shadow later ones; keep
  `rule_id` distinct and rely on `priority`.
- `bidirectional: true` rules run in the cross-file pass — generated plugins
  should stay `false` unless the gap genuinely needs relationship context.
- Actions are idempotent: re-writing the same `bsg.*` value is a no-op (this
  is what makes `batho_refine_apply` safe to re-run).
