"""tests/integration/modules/extraction/test_extraction_rationale_layer_doc_module_suffix_map_still_links.py — behaviour-split from tests/integration/modules/extraction/test_extraction_rationale_layer.py."""

from __future__ import annotations

from pathlib import Path

import pytest

from batho.modules.storage.arrow_bundle.reader import BathoBundleReader

from batho.orchestrator.build import BuildOptions, run_build
from tests.integration.modules.extraction.test_extraction_rationale_layer import _build
from tests.integration.modules.extraction.test_extraction_rationale_layer import _comment_entities
from tests.integration.modules.extraction.test_extraction_rationale_layer import _name_map
from tests.integration.modules.extraction.test_extraction_rationale_layer import _rels
from tests.integration.modules.extraction.test_extraction_rationale_layer import _targets






def test_doc_module_suffix_map_still_links(tmp_path: Path):
    """Unique-suffix doc tokens still link through the precomputed suffix
    map (same semantics as the old per-token scan)."""
    from batho.core.schemas import (
        Entity,
        EntityType,
        RelationshipType,
    )
    from batho.modules.graph.builder.codegraph import (
        CodeGraphIndexer,
        InMemoryGraph,
    )

    root = tmp_path / "r17"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "arch.md").write_text(
        "The store lives in pkg/store.py.\n", encoding="utf-8"
    )
    indexer = CodeGraphIndexer(cache_path=str(tmp_path / "c2"), root=str(root))
    graph = InMemoryGraph()
    graph.add_entity(
        Entity(
            type=EntityType.DOCUMENT,
            name="arch",
            file="docs/arch.md",
            start_line=1,
            end_line=1,
            metadata={"language": "markdown"},
            id_override="doc1",
        )
    )
    graph.add_entity(
        Entity(
            type=EntityType.MODULE,
            name="store",
            file="backend/pkg/store.py",
            start_line=1,
            end_line=1,
            metadata={"module_path": "backend.pkg.store"},
            id_override="mod1",
        )
    )

    added = indexer._derive_rationale_doc_links(graph)
    assert added == 1
    rel = next(
        r for r in graph.relationships if r.type == RelationshipType.RATIONALE_FOR
    )
    assert rel.source_id == "doc1" and rel.target_id == "mod1"
    indexer.close()


def test_multiline_block_marker_spans_whole_comment(tmp_path: Path):
    """A /* */ marker must end at the comment node end — not end-of-line —
    so a following def on the next line has a pure-whitespace gap."""
    reader = _build(
        tmp_path / "r_ml",
        {
            "b.ts": (
                "/* WHY: multi-line rationale\n"
                "   more detail */\n"
                "export function blocky(): number {\n    return 1\n}\n"
            )
        },
    )
    comments = [e for e in _comment_entities(reader) if "::comment@" in e["name"]]
    assert len(comments) == 1
    assert comments[0]["end_line"] > comments[0]["start_line"]
    assert any("blocky" in t for t in _targets(reader))


def test_same_line_def_after_block_comment(tmp_path: Path):
    """`/* WHY: x */ export function f() {}` — the def starts before EOL;
    the truncated end_byte used to swallow it (overlapping span + no edge)."""
    reader = _build(
        tmp_path / "r_sl",
        {
            "b.ts": (
                "/* WHY: same-line def */\n"
                "/* WHY: inline */ export function inl() { return 1 }\n"
            )
        },
    )
    assert any("inl" in t for t in _targets(reader))
    names = _name_map(reader)
    contains = [
        r
        for r in reader._get_table("rels_views").to_pylist()
        if r.get("relation_type") == "CONTAINS"
        and "::comment@" in names.get(r["source_id"], "")
    ]
    assert not any("inl" in names.get(r["target_id"], "") for r in contains)


def test_block_continuation_marker(tmp_path: Path):
    """`* WHY:` on a continuation line inside /* */ has no opener on the
    line — accepted only because the byte sits inside the comment node."""
    reader = _build(
        tmp_path / "r_cont",
        {
            "b.ts": (
                "/**\n * WHY: documented body marker\n */\n"
                "export function jsdocy(): number { return 2 }\n"
            )
        },
    )
    comments = [e for e in _comment_entities(reader) if "::comment@" in e["name"]]
    assert len(comments) == 1
    assert any("jsdocy" in t for t in _targets(reader))


def test_skip_comments_suppresses_marker_entities(tmp_path: Path):
    """EXT-03: `bsg.parsing.skip_comments: true` must suppress marker
    COMMENT_BLOCK entities — they're comments, not exempt signals."""
    root = tmp_path / "r_skip"
    root.mkdir(parents=True)
    (root / "batho.yaml").write_text(
        "bsg:\n  parsing:\n    skip_comments: true\n", encoding="utf-8"
    )
    reader = _build(
        root,
        {"c.ts": "// WHY: hidden\nexport function g() { return 1 }\n"},
    )
    assert not any("::comment@" in e["name"] for e in _comment_entities(reader))


def test_rationale_for_edges_carry_annotation_contract(tmp_path: Path):
    """Every RATIONALE_FOR edge must carry metadata.edge_class='annotation'
    and INFERRED-grade confidence (< 1.0) — the contract in
    schemas.ANNOTATION_RELATIONS that G4/G6 filters key on."""
    import json

    reader = _build(
        tmp_path / "ext05",
        {
            "svc.py": (
                "def compute():\n"
                "    # WHY: result must stay deterministic for replay\n"
                "    return 42\n"
            )
        },
    )
    edges = _rels(reader)
    assert edges, "no RATIONALE_FOR edges emitted"
    for e in edges:
        meta = json.loads(e.get("metadata_json") or "{}")
        assert meta.get("edge_class") == "annotation", meta
        assert meta.get("semantic") is True
        conf = e.get("confidence")
        assert conf is not None and conf < 1.0, conf


def test_doc_module_rationale_edges_carry_annotation_contract(tmp_path: Path):
    """The second emitter (_derive_rationale_doc_links) must follow the same
    contract — DOCUMENT → MODULE edges derived from path mentions."""
    import json

    reader = _build(
        tmp_path / "ext05doc",
        {
            "pkg/util.py": "def helper():\n    return 1\n",
            "notes.md": "See pkg/util.py for the helper implementation.\n",
        },
    )
    edges = _rels(reader)
    assert edges, "no doc→module RATIONALE_FOR edges emitted"
    for e in edges:
        meta = json.loads(e.get("metadata_json") or "{}")
        assert meta.get("edge_class") == "annotation", meta
        conf = e.get("confidence")
        assert conf is not None and conf < 1.0, conf
