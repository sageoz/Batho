# Gold plugin examples (bsg-plugin.v2)

Three canonical shapes to imitate. All are real (shipped or representative);
each maps to a common gap-profile finding.

## 1. Quarantine plugin — generated noise/ghost suppression

Use when the profile shows lockfiles, `dist/`, `vendor/`, generated code, or
unresolvable externals polluting search/communities. Quarantine ≠ delete:
entities stay in storage but leave agent-facing views.

```yaml
schema_version: bsg-plugin.v2
plugin_id: gen_quarantine_noise
name: Generated Quarantine — noise + ghosts
version: 1.0.0
enabled: true
description: Quarantines generated/vendor artifacts and unresolvable externals
  so search, overview counts, and communities stay clean.
rules:
  - rule_id: quarantine-generated-dirs
    name: Quarantine generated/vendored dirs
    description: Lockfiles, dist, vendor, generated outputs are never agent-relevant entities.
    severity: info
    priority: 100
    enabled: true
    matchers:
      file_patterns:
        - '**/dist/**'
        - '**/vendor/**'
        - '**/generated/**'
        - '**/*.lock'
        - '**/package-lock.json'
        - '**/yarn.lock'
        - '**/Pipfile.lock'
    actions:
      metadata:
        bsg.generated: true
        bsg.gen.reason: "generated/vendor dirs pollute entity views"
        bsg.noise: true

  - rule_id: quarantine-unresolvable-externals
    name: Quarantine unresolvable external namespaces
    description: Pending stub targets in foreign namespaces that can never resolve.
    severity: info
    priority: 90
    enabled: true
    matchers:
      entity_types:
        - external_symbol
      metadata_conditions:
        # scopes the rule to unresolved stubs — bare external_symbol also
        # covers legitimate dependency-graph symbols, never quarantine those
        - key: stub_resolution_state
          operator: eq
          value: pending
      name_patterns:
        # explicit foreign namespaces, one per top-target family — names are
        # the bare target (no unresolved: prefix — that lives in ids only).
        # Enumerate, don't broad-match: a wide dotted-regex would catch
        # your own first-party namespaces too
        - 'org.slf4j.*'
        - 'com.google.*'
    actions:
      metadata:
        bsg.generated: true
        bsg.gen.reason: "externals that cannot resolve → quarantine"
        bsg.quarantined: true
```

## 2. File categorization — real shipped foundation plugin

Use when files land in the wrong category (fixtures/fixtures-as-code detected as
SOURCE, config parsed as code). Pattern: `file_patterns` → `assign_category`.

```yaml
schema_version: bsg-plugin.v2
plugin_id: bsg_file_categorization
name: BSG File Categorization
version: 1.0.0
enabled: true
description: Categorize files into TEST, DOC, CONFIG, SOURCE based on path patterns and extensions.
rules:
  - rule_id: category-test-path
    name: Test Files by Path
    description: Detect test files by path patterns (tests/, test/, __tests__, spec/, specs/)
    severity: info
    priority: 400
    enabled: true
    matchers:
      file_patterns:
        - '**/tests/**'
        - '**/test/**'
        - '**/__tests__/**'
        - '**/spec/**'
        - '**/specs/**'
        - '**/.pytest_cache/**'
        - '**/__pycache__/**'
    actions:
      assign_category:
        category: TEST

  - rule_id: category-test-prefix
    name: Test Files by Prefix
    description: Detect test files by the test_ filename prefix.
    severity: info
    priority: 390
    enabled: true
    matchers:
      file_patterns:
        - '**/test_*'
    actions:
      assign_category:
        category: TEST
```

## 3. Structural interceptor — edge-context rule (real shipped)

Use when a pattern needs RELATIONSHIP context (call inside loop, handler inside
middleware chain). `ast_edges` + `usn_tags_any` chain to tags emitted by earlier
rules — this is layered enrichment, not regex.

```yaml
schema_version: bsg-plugin.v2
plugin_id: bsg_nplus1_query_catcher
name: N+1 Query Catcher
version: 1.0.0
enabled: true
description: Flag database execution patterns likely occurring inside loop structures.
rules:
  - rule_id: nplus1-query-risk
    name: nplus1-query-risk
    description: Detect database execution nodes contained within loops.
    severity: warning
    priority: 310
    enabled: true
    matchers:
      usn_tags_any:
        - databaseexecution
      ast_edges:
        all:
          - edge: CONTAINS
            direction: inbound
            target_usn_tags_any:
              - loopstatement
            min_count: 1
    actions:
      metadata:
        bsg.intercept.category: PERFORMANCE
        bsg.intercept.message: Database execution appears inside a loop; evaluate batching or join-based rewrite.
      add_usn_tags:
        - PerformanceSensitive
```

## Domain taxonomy

When the profile shows uncategorized entities hurting community quality, emit
`bsg.domain` assignments — feeds the L0 domain tier:

```yaml
  - rule_id: domain-billing
    name: Billing domain tag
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
