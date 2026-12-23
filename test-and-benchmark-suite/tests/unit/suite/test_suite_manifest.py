"""tests/unit/suite/test_suite_manifest.py — manifest schema and integrity."""

from __future__ import annotations

import json
import re
from pathlib import Path

from tests.support.paths import REPO_ROOT

MANIFEST = REPO_ROOT / "test-and-benchmark-suite" / "tests" / "suite_manifest.json"
FORBIDDEN_NAME_RE = re.compile(
    r"arch_[a-z]+_[0-9]{3}|phase[0-9]|review_round|wave[0-9]|spec[0-9]|t0[0-9]",
    re.IGNORECASE,
)


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def test_manifest_schema_keys():
    manifest = _manifest()
    assert "files" in manifest
    assert "modules" in manifest
    for path, meta in list(manifest["files"].items())[:50]:
        assert meta["type"] in ("unit", "integration", "benchmark"), path
        assert "module" in meta, path
        assert "provenance" in meta, path


def test_manifest_paths_exist():
    manifest = _manifest()
    missing = [path for path in manifest["files"] if not (REPO_ROOT / path).exists()]
    assert not missing, f"manifest entries with missing files: {missing[:5]}"


def test_manifest_filenames_carry_no_provenance_tokens():
    manifest = _manifest()
    violations = []
    for path in manifest["files"]:
        stem = Path(path).stem
        if FORBIDDEN_NAME_RE.search(stem):
            violations.append(path)
    assert not violations, f"provenance tokens in filenames: {violations[:5]}"


def test_manifest_types_match_directory():
    manifest = _manifest()
    mismatches = []
    for path, meta in manifest["files"].items():
        parts = Path(path).parts
        expected = None
        if len(parts) > 2 and parts[:2] == ("test-and-benchmark-suite", "tests") and parts[2] in ("unit", "integration"):
            expected = parts[2]
        elif len(parts) > 2 and parts[:3] == ("test-and-benchmark-suite", "benchmarks", "tests"):
            expected = "benchmark"
        if expected is not None and meta["type"] != expected:
            mismatches.append((path, meta["type"], expected))
    assert not mismatches, f"type/dir mismatches: {mismatches[:5]}"


def test_finding_ids_are_canonical():
    manifest = _manifest()
    canonical = re.compile(r"^ARCH(?:-[A-Z0-9]+)+-\d{3}$")
    bad = []
    for path, meta in manifest["files"].items():
        for fid in meta.get("provenance", {}).get("finding_ids", []):
            if not canonical.match(fid):
                bad.append((path, fid))
    assert not bad, f"non-canonical finding ids: {bad[:5]}"


def test_known_failures_reference_real_tests():
    manifest = _manifest()
    for nodeid in manifest.get("known_failures", {}):
        file_part = nodeid.split("::")[0]
        assert (REPO_ROOT / file_part).exists(), f"known failure references missing file: {file_part}"
