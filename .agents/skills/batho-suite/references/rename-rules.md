# Rename rules

- File: `test_<module>_<subject>.py` — subject is the behavior under test.
- Class: `Test<Behavior>`; function: `test_<behavior>_<expectation>`.
- Forbidden tokens anywhere in test names: `arch_*_NNN` (any case), `phase`,
  `review_round`, `wave`, `spec`, `t0N` task ids. Exception: finding tokens
  inside string literals/docstrings are fine — only names are linted.
- Provenance migration: `provenance.finding_ids` in the manifest entry for
  the file; multi-ID files list all IDs.
- Catch-all files (old `test_review_round*_fixes.py` style) must not be
  renamed as-is into the new tree: split or register a split_task.
