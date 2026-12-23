"""tests/support/provenance.py — finding-ID provenance registry.

Finding IDs live in ``tests/suite_manifest.json`` (per-file provenance and
``retired_findings``) plus ``@pytest.mark.finding`` markers — never in
file/class/function names (spec section 5.4).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

CANONICAL_FINDING_RE = re.compile(r"^ARCH-[A-Z]+(?:-[A-Z]+)?-\d{3}$")

MANIFEST_PATH = Path(__file__).resolve().parents[1] / "suite_manifest.json"
FINDINGS_JSON_PATH = Path(__file__).resolve().parents[3] / "docs-local" / "ARCHITECTURE_FINDINGS.json"


def load_manifest(path: Path | None = None) -> dict:
    manifest_path = path or MANIFEST_PATH
    if not manifest_path.exists():
        return {"files": {}, "retired_findings": {}}
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def collect_finding_registry(manifest: dict | None = None) -> dict[str, list[str]]:
    """Return ``{finding_id: [sorted test file paths]}`` from the manifest."""
    data = manifest if manifest is not None else load_manifest()
    registry: dict[str, set[str]] = {}
    for file_path, entry in data.get("files", {}).items():
        for fid in entry.get("provenance", {}).get("finding_ids", []):
            registry.setdefault(fid, set()).add(file_path)
    return {fid: sorted(paths) for fid, paths in sorted(registry.items())}


def retired_findings(manifest: dict | None = None) -> dict[str, str]:
    data = manifest if manifest is not None else load_manifest()
    return dict(sorted(data.get("retired_findings", {}).items()))


def known_finding_ids() -> set[str]:
    """All finding IDs declared in ``docs-local/ARCHITECTURE_FINDINGS.json``."""
    if not FINDINGS_JSON_PATH.exists():
        return set()
    payload = json.loads(FINDINGS_JSON_PATH.read_text(encoding="utf-8"))
    findings = payload.get("findings", payload) if isinstance(payload, dict) else payload
    if isinstance(findings, list):
        return {f.get("final_id", f.get("id", "")) for f in findings if isinstance(f, dict)}
    return set(findings)
