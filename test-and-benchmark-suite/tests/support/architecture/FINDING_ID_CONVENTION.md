# Finding-ID regression-test convention

Canonical finding IDs come from `docs-local/ARCHITECTURE_FINDINGS.json`
(`ARCH-<MODULE>-<NNN>`). Regression tests map to them mechanically.

## Naming tokens

- Convert a finding ID to its lowercase token by replacing `-` with `_`:
  `ARCH-EXTR-003` -> `arch_extr_003`,
  `ARCH-MCP-MERGED-009` -> `arch_mcp_merged_009`.
- Put the token in the test module filename and/or the test function/class
  name (for example
  `tests/determinism/test_arch_extr_003_hash_seed_matrix.py::test_arch_extr_003_...`).
- `tests/architecture/finding_registry.py` provides `finding_token()`,
  `canonical_finding_id()`, and `collect_finding_registry()`; the registry
  walks test ASTs and maps canonical finding IDs to sorted test node IDs.
  `tests/architecture/test_finding_id_convention.py` enforces the convention.

## Baseline-broken probes use strict xfail

When a gate probe reproduces a known finding that is still present:

```python
@pytest.mark.xfail(
    strict=True,
    reason="ARCH-EXTR-003: contextual-stub metadata embeds wall-clock created_at",
)
def test_arch_extr_003_...():
    ...
```

- The probe must be a real assertion that genuinely fails on baseline. Verify
  the failure reason with `pytest <file> --runxfail`.
- `strict=True` keeps the default suite green while the finding is open, and
  makes an unexpected pass (XPASS) a failure: **closing a finding clears the
  marker automatically** — once the fix lands, remove the `xfail` marker and
  keep the probe as a normal green regression test.
- The xfail `reason` must cite the canonical finding ID; the convention test
  requires the matching lowercase token in the module or test name.

## Shrinking allowlists

`tests/architecture/*_allowlist.txt` entries must cite the finding ID(s) that
own the violation. The import-direction tests fail on both new violations and
stale rows, so fixing a finding requires deleting its allowlist entries.
