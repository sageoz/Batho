# Verification checklist per batch

1. `pytest --collect-only -q 2>&1 | tail -2` — count + zero errors
2. `pytest <touched files> -q` — green
3. naming scan: `grep -riE "arch_[a-z]+_[0-9]{3}|phase[0-9]|review_round|wave[0-9]|t0[0-9]" <touched files>` — only in string literals/docstrings
4. type markers: plugin UsageError on conflict means misclassified test —
   split, don't strip markers
5. `python -m test-and-benchmark-suite.tools.suite analyze --check` — digest stable
6. Full suite before declaring done: pass/fail profile matches baseline
   modulo the manifest `known_failures` list.
