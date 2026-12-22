"""Regenerate the golden metadata fixture (run from repo root):
uv run python -m tests.support.golden.regenerate
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from tests.support.golden.harness import build_fixture, capture_distribution, save_golden
from tests.support.paths import FIXTURES_ROOT, GOLDEN_ROOT

if __name__ == "__main__":
    src = FIXTURES_ROOT / "language_packs"
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "fixture"
        shutil.copytree(src, root)
        ok = build_fixture(root)
        print("build:", ok)
        dist = capture_distribution(root)
        save_golden(dist, GOLDEN_ROOT / "metadata" / "metadata_golden.json")
        print("entities:", dist["entity_count"], "keys:", len(dist["metadata_keys"]))
        print("cats:", dist["bsg.category"])
