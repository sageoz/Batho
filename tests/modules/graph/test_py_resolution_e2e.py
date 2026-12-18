"""T33/T34 end-to-end: real builds resolve Python relative imports,
intra-class ``self.<name>`` methods through the inheritance chain, and
module-bounded constant reads — and repeated builds of the same tree
produce identical artifact distributions (byte-stable pipeline invariant).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from batho.orchestrator.build import run_build, BuildOptions
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
from tests.golden.harness import (
    capture_distribution,
    capture_relationship_counts,
)


def _write_repo(root: Path) -> None:
    (root / "svc" / "mcp").mkdir(parents=True)
    (root / "svc" / "extractors").mkdir(parents=True)
    (root / "svc" / "__init__.py").write_text("", encoding="utf-8")
    (root / "svc" / "mcp" / "__init__.py").write_text("", encoding="utf-8")
    (root / "svc" / "mcp" / "errors.py").write_text(
        'CLIENT_ERROR = "client-error"\n',
        encoding="utf-8",
    )
    (root / "svc" / "shared.py").write_text(
        "class RepairResult:\n"
        "    ok: bool = True\n",
        encoding="utf-8",
    )
    (root / "svc" / "extractors" / "__init__.py").write_text("", encoding="utf-8")
    (root / "svc" / "extractors" / "base.py").write_text(
        "class BaseExtractor:\n"
        "    def _create_entity(self, spec: str) -> dict:\n"
        "        return {\"spec\": spec}\n",
        encoding="utf-8",
    )
    (root / "svc" / "extractors" / "css.py").write_text(
        "from .base import BaseExtractor\n"
        "\n"
        "\n"
        "class CSSExtractor(BaseExtractor):\n"
        "    def _extract_elements(self, spec: str) -> dict:\n"
        "        return self._create_entity(spec)\n",
        encoding="utf-8",
    )
    (root / "svc" / "extractors" / "checks.py").write_text(
        "from ..shared import RepairResult\n"
        "from svc.mcp.errors import CLIENT_ERROR\n"
        "\n"
        "\n"
        "def check() -> bool:\n"
        "    ok = CLIENT_ERROR == \"client-error\"\n"
        "    return ok and RepairResult.ok\n",
        encoding="utf-8",
    )


@pytest.fixture
def repo_dir(tmp_path: Path) -> Path:
    repo = tmp_path / "svc_repo"
    _write_repo(repo)
    run_build(BuildOptions(root=repo))
    return repo


@pytest.fixture
def reader(repo_dir: Path) -> BathoBundleReader:
    return BathoBundleReader(repo_dir / ".batho" / "artifact")


def _rels(reader: BathoBundleReader, rel_type: str) -> list[dict]:
    return [
        r for r in reader._get_table("rels_views").to_pylist()
        if r.get("relation_type") == rel_type
    ]


def _strategy(rel: dict) -> str | None:
    meta = rel.get("metadata_json")
    if not meta:
        return None
    return json.loads(meta).get("resolution_strategy")


def _meta(rel: dict) -> dict:
    meta = rel.get("metadata_json")
    return json.loads(meta) if meta else {}


def test_relative_imports_resolve(reader: BathoBundleReader):
    """`from .base import BaseExtractor` / `from ..shared import RepairResult`
    resolve to the real class entities at the relative_path tier (0.85)."""
    reads = _rels(reader, "READS")
    base_hits = [
        r for r in reads if r["target_id"].endswith("/extractors/base/BaseExtractor#")
    ]
    assert base_hits, (
        "no READS edge resolved to BaseExtractor — targets: "
        f"{[r['target_id'] for r in reads]}"
    )
    for hit in base_hits:
        assert _strategy(hit) == "relative_path", _meta(hit)
        assert hit["confidence"] == pytest.approx(0.85, abs=1e-3)
    shared_hits = [
        r for r in reads if r["target_id"].endswith("/shared/RepairResult#")
    ]
    assert shared_hits, (
        "no READS edge resolved to RepairResult — targets: "
        f"{[r['target_id'] for r in reads]}"
    )
    for hit in shared_hits:
        assert _strategy(hit) == "relative_path", _meta(hit)


def test_inherited_self_method_resolves_via_mro(reader: BathoBundleReader):
    """self._create_entity() inside CSSExtractor (defined on the base class)
    resolves to BaseExtractor#_create_entity via the INHERITS chain."""
    calls = _rels(reader, "CALLS")
    hits = [
        r for r in calls
        if "/extractors/base/BaseExtractor#_create_entity_" in r["target_id"]
    ]
    assert hits, (
        "no CALLS edge resolved to BaseExtractor#_create_entity — targets: "
        f"{[r['target_id'] for r in calls]}"
    )
    for hit in hits:
        assert "css" in hit["source_id"], hit["source_id"]
        assert _strategy(hit) == "enclosing_class_method", _meta(hit)
        assert hit["confidence"] == pytest.approx(0.85, abs=1e-3)


def test_module_bounded_constant_read(reader: BathoBundleReader):
    """svc.mcp.errors.CLIENT_ERROR — the constant is never extracted, so the
    read resolves to the module entity with bounded_attribute provenance."""
    reads = _rels(reader, "READS")
    hits = [r for r in reads if r["target_id"].endswith("/mcp/errors/")]
    assert hits, (
        "no READS edge resolved to the errors module — targets: "
        f"{[r['target_id'] for r in reads]}"
    )
    for hit in hits:
        assert _strategy(hit) == "module_attribute_bounded", _meta(hit)
        assert hit["confidence"] == pytest.approx(0.70, abs=1e-3)
        assert _meta(hit).get("bounded_attribute") == "CLIENT_ERROR"


def test_repeated_builds_identical(tmp_path: Path):
    """Two identical trees build to identical artifact distributions
    (deterministic-pipeline invariant, T33/T34 test 6)."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    _write_repo(repo_a)
    _write_repo(repo_b)
    run_build(BuildOptions(root=repo_a, force_full=True))
    run_build(BuildOptions(root=repo_b, force_full=True))
    assert capture_distribution(repo_a) == capture_distribution(repo_b)
    assert (
        capture_relationship_counts(repo_a) == capture_relationship_counts(repo_b)
    )