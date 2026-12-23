# Deprecation & dead-code removal playbook

Dead-code detection is dogfooded: `tools/suite/deadcode.py` reads Batho's
own artifact graph (`.batho/artifact`) and classifies zero-caller symbols by
who references them. It is a REVIEW QUEUE — the graph is evidence, not proof.
Dynamic dispatch, entry points, plugin hooks, and cross-repo consumers can
all hide real usage. Never bulk-delete.

## Detector tiers (what the findings mean)

| kind | meaning | confidence policy |
|---|---|---|
| `zero_caller_nonpublic` | `_private`/internal symbol, zero production callers | high unless framework-decorated or entry-point (then low) |
| `zero_caller_public` | public symbol, zero callers in this repo | always low — public API may be consumed externally |
| `test_only_symbol` | production symbol referenced only from tests | medium — inline into tests or delete, case by case |

Suppression already applied by the detector: dunders, console-script entry
points (`pyproject [project.scripts]`), framework-decorated symbols
(pydantic validators, pytest hooks, MCP tool registrations), textual
references in other files (string dispatch), argparse `set_defaults` wiring.
Ghost entities (in the artifact but deleted from source) are excluded, and
artifact staleness is surfaced in the report — never hidden.

## Removal workflow — one symbol at a time

1. Pick a GAP-DEAD-001 finding (high-confidence, non-public).
2. Independently confirm zero callers: `grep` the exact name across `batho/`,
   `sdk/`, `test-and-benchmark-suite/` — the graph can miss dynamic usage
   (`getattr`, string dispatch, plugin YAML references).
3. Check for external-contract surface: is it re-exported in `__all__`,
   named in docs, part of the plugin/SDK contract? If yes, stop — it is
   public API regardless of the underscore.
4. Delete the symbol (and its tests if they only exercised the dead path).
5. Verify: `pytest` on the owning module's tests, then
   `uv run python -m test-and-benchmark-suite.tools.suite analyze --check` —
   coverage must not regress and the GAP-DEAD-001 count must drop.
6. Batch removals in small commits — never mix dead-code removal with
   behavior changes.

## GAP-DEAD-003 — test-only symbols

A production symbol used only by tests is either (a) genuinely dead
production code kept alive by its own test — delete both, or (b) a legitimate
test support utility living in the wrong place — move it into
`test-and-benchmark-suite/tests/support/`. Decide per symbol; the rule never
auto-resolves.

## GAP-DEAD-004 — permanent test pins

Unconditional `xfail`/`skip` pins are disabled tests. For each: either the
underlying defect is fixed (unpin — most probes from the remediation era are
already stale), or it is genuinely impossible (delete the test), or it is a
conditional environment pin (convert to `skipif` with a real condition —
those are legitimate and not flagged).

## Deprecation markers

`deprecations` in `reports/suite/dead-code.json` inventories explicit
`Deprecated`/`DEPRECATED` markers in production source. A deprecated symbol
still referenced in production is migration debt; one with zero references
is a removal candidate for the next major version. The LLM analysis layer
may propose prioritization (`deprecation_proposals`) but removal follows
this same deterministic playbook.
