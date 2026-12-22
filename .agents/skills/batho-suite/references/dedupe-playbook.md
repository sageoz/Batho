# Dedupe playbook

- DUP-001 (identical bodies): keep the version with the strongest assertions
  and clearest fixture use; merge unique assertions; delete the other file;
  record both legacy paths in the surviving manifest entry.
- DUP-002 (same normalized name): usually coincidental — audit; if truly the
  same behavior, parametrise the input matrix into one file.
- Helper duplication: exact-copy helpers go to `test-and-benchmark-suite/tests/support/`; divergent
  copies stay local (do not force-merge semantics).
- Always verify with targeted runs of both donor files before deleting, and
  rerun the merged file after.
