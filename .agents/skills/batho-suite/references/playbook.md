# Remediation playbook

- GAP-COV-001/002: list the first uncovered files from coverage data; write
  unit tests for core symbols first (public API, then error paths).
- GAP-TYPE-001: create `test-and-benchmark-suite/tests/unit/<module>/test_<module>_<subject>.py`;
  reuse `test-and-benchmark-suite/tests/support/` fixtures; keep under 5 s.
- GAP-TYPE-003: the module only has slow integration coverage — extract the
  fast pure-logic cases into unit files.
- GAP-BENCH-001: follow batho-benchmark authoring (corpus + workload +
  budget + contract test).
- GAP-TIME-001: profile the test; usual fixes are smaller fixtures, fewer
  rebuilds, or moving the case to integration where the budget is honest.
- GAP-DUP-001/002: keep the strongest version, merge unique assertions,
  parametrise input matrices.
- GAP-STRUCT-001: split by behaviour along the file's existing section
  comments; register large files needing splits as manifest split_tasks.
- GAP-FLAKE-001: replace `time.sleep` with event/poll helpers
  (`test-and-benchmark-suite/tests/support/` polling utilities).
- GAP-FIND-001: write a regression test carrying the finding ID in the
  manifest provenance, or retire the finding with a reason in
  `retired_findings`.
