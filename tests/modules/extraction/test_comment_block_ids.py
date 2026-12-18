"""T03/F1 (63f145f817d4): COMMENT_BLOCK ids are repo-relative and
machine-independent.

Docstring COMMENT_BLOCKs mint from the parent decl's hierarchical id +
``::docstring``; marker comments from the enclosing module's hierarchical
descriptor + line ordinal. Neither may embed the absolute checkout path —
member digests, v2 decision anchors, and journal replay all key off these
ids, so they must be byte-identical across checkout locations.
"""

from __future__ import annotations

from pathlib import Path

from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from batho.orchestrator.build import BuildOptions, run_build

_FIXTURE_FILES: dict[str, str] = {
    "pkg/svc.py": (
        '"""Service module docstring."""\n'
        "\n"
        "def compute():\n"
        '    """Compute the answer."""\n'
        "    # WHY: result must stay deterministic for replay\n"
        "    return 42\n"
    ),
}


def _build(root: Path) -> BathoBundleReader:
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in _FIXTURE_FILES.items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    result = run_build(BuildOptions(root=root))
    assert result.success, result.warnings
    return BathoBundleReader(root / ".batho" / "artifact")


def _comment_block_ids(reader: BathoBundleReader) -> list[str]:
    rows = reader._get_table("agent_views").to_pylist()
    return sorted(
        str(r["entity_id"])
        for r in rows
        if r.get("entity_type") == "COMMENT_BLOCK"
    )


def test_comment_block_ids_have_no_absolute_path(tmp_path: Path):
    root = tmp_path / "checkout"
    reader = _build(root)
    ids = _comment_block_ids(reader)
    assert ids, "fixture must produce COMMENT_BLOCK entities"
    assert any(i.endswith("::docstring") for i in ids)
    assert any("::comment@" in i for i in ids)
    for eid in ids:
        assert not eid.startswith("ent|"), eid
        assert str(root) not in eid
        assert not eid.split(" ", 1)[0].startswith("/"), eid
        # `/` may only appear inside the repo-relative hierarchical
        # descriptor grammar — never as a leading absolute-path marker.
        assert not eid.startswith("/"), eid


def test_comment_block_ids_identical_across_checkout_roots(tmp_path: Path):
    """Same source under two different checkout roots ⇒ byte-identical
    COMMENT_BLOCK ids (symlink-free two-build variant of the
    machine-independence invariant)."""
    ids_a = _comment_block_ids(_build(tmp_path / "root_a"))
    ids_b = _comment_block_ids(_build(tmp_path / "root_b"))
    assert ids_a
    assert ids_a == ids_b
