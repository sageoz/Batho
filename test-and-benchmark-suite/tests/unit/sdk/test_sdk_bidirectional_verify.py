"""ARCH-SDK-005 regression tests: verification actions are genuine checks.

verify_coverage / verify_integrity validate real byte/hash evidence and never
write a positive stamp on mismatch; built-in bidirectional rules carry no
unconditional certification metadata.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from tests.support.paths import FIXTURES_ROOT

from batho_plugin.rule_engine import apply_rule_plugins

from batho.core.schemas import Entity, EntityType
from batho.modules.graph.builder.codegraph import InMemoryGraph


def _cfg() -> dict:
    return {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": ["bidirectional_foundation"],
        "custom_rules_dir": "",
    }


def _apply_builtins(tmp_path: Path, entities: list[Entity]):
    graph = InMemoryGraph(entities={e.id: e for e in entities})
    stats = apply_rule_plugins(graph, tmp_path, _cfg())
    return graph, stats


def test_verify_coverage_rejects_malformed_gap_entity(tmp_path: Path) -> None:
    gap = Entity(
        type=EntityType.SYNTAX_GLUE,
        name="gap_bad",
        file=str(tmp_path / "test.py"),
        start_line=1,
        end_line=1,
        start_byte=10,
        end_byte=20,
        raw_content="ab",  # span says 10 bytes, payload is 2
        id_override="gap-bad",
    )
    graph, _stats = _apply_builtins(tmp_path, [gap])
    md = graph.get_entity("gap-bad").metadata or {}
    assert md.get("bsg.verify_coverage") is not True, md
    assert md.get("bsg.bidirectional.coverage_validated") is not True, md


def test_verify_coverage_accepts_valid_coveraging_entity(tmp_path: Path) -> None:
    gap = Entity(
        type=EntityType.SYNTAX_GLUE,
        name="gap_ok",
        file=str(tmp_path / "test.py"),
        start_line=1,
        end_line=1,
        start_byte=0,
        end_byte=10,
        raw_content="# Comment\n",  # exactly 10 bytes
        id_override="gap-ok",
    )
    graph, _stats = _apply_builtins(tmp_path, [gap])
    md = graph.get_entity("gap-ok").metadata or {}
    assert md.get("bsg.verify_coverage") is True, md
    assert md.get("bsg.bidirectional.coverage_validated") is not True, md


def test_verify_coverage_rejects_file_level_gap_in_group(tmp_path: Path) -> None:
    head = Entity(
        type=EntityType.FUNCTION,
        name="fn",
        file=str(tmp_path / "test.py"),
        start_line=1,
        end_line=1,
        start_byte=0,
        end_byte=10,
        raw_content="0123456789",
        id_override="head",
    )
    gap = Entity(
        type=EntityType.SYNTAX_GLUE,
        name="trailing_gap",
        file=str(tmp_path / "test.py"),
        start_line=10,
        end_line=10,
        start_byte=15,  # gap 10..15 uncovered; own len matches span
        end_byte=20,
        raw_content="01234",
        id_override="gap-trailing",
    )
    graph, _stats = _apply_builtins(tmp_path, [head, gap])
    md = graph.get_entity("gap-trailing").metadata or {}
    assert md.get("bsg.verify_coverage") is not True, md


def test_verify_integrity_rejects_hash_mismatch_and_short_hash(tmp_path: Path) -> None:
    content = "def foo():\n    pass\n"
    bad_hash = "0" * 64
    assert bad_hash != hashlib.sha256(content.encode("utf-8")).hexdigest()
    entity = Entity(
        type=EntityType.FUNCTION,
        name="foo",
        file=str(tmp_path / "test.py"),
        start_line=1,
        end_line=3,
        start_byte=0,
        end_byte=len(content.encode("utf-8")),
        raw_content=content,
        content_hash=bad_hash,
        id_override="bad-hash",
    )
    graph, _stats = _apply_builtins(tmp_path, [entity])
    md = graph.get_entity("bad-hash").metadata or {}
    assert md.get("bsg.verify_integrity") is not True, md
    assert md.get("bsg.verify_integrity") is False, md
    assert md.get("bsg.verify_integrity_error"), md
    assert md.get("bsg.bidirectional.integrity_verified") is not True, md

    short = Entity(
        type=EntityType.FUNCTION,
        name="foo",
        file=str(tmp_path / "short.py"),
        start_line=1,
        end_line=3,
        start_byte=0,
        end_byte=len(content.encode("utf-8")),
        raw_content=content,
        content_hash="abc123",
        id_override="short-hash",
    )
    graph_short, _ = _apply_builtins(tmp_path, [short])
    short_md = graph_short.get_entity("short-hash").metadata or {}
    assert short_md.get("bsg.verify_integrity") is False, short_md
    assert short_md.get("bsg.verify_integrity_error") == "hash_mismatch", short_md
    assert short_md.get("bsg.bidirectional.integrity_verified") is not True, short_md


def test_verify_integrity_accepts_matching_sha256(tmp_path: Path) -> None:
    content = "def foo():\n    pass\n"
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    entity = Entity(
        type=EntityType.FUNCTION,
        name="foo",
        file=str(tmp_path / "test.py"),
        start_line=1,
        end_line=3,
        start_byte=0,
        end_byte=len(content.encode("utf-8")),
        raw_content=content,
        content_hash=content_hash,
        id_override="good-hash",
    )
    graph, _stats = _apply_builtins(tmp_path, [entity])
    md = graph.get_entity("good-hash").metadata or {}
    assert md.get("bsg.verify_integrity") is True, md
    assert md.get("bsg.bidirectional.integrity_verified") is not True, md


def test_builtin_bidirectional_yaml_has_no_unconditional_certification() -> None:
    from batho_plugin.core import __file__ as core_init

    core_dir = Path(core_init).resolve().parent
    foundation = (
        core_dir / "bidirectional" / "bidirectional_foundation.yaml"
    ).read_text(encoding="utf-8")
    assert "bsg.bidirectional.coverage_validated" not in foundation
    assert "bsg.bidirectional.integrity_verified" not in foundation
    assert "GapCoverageValidated" not in foundation
    assert "IntegrityVerified" not in foundation

    external = (
        core_dir.parent / "external" / "interceptors" / "reconstruction.yaml"
    ).read_text(encoding="utf-8")
    assert "verify_integrity: true" in external


def test_external_reconstruction_integrity_action_verifies(tmp_path: Path) -> None:
    content = "def f():\n    return 1\n"
    bad = Entity(
        type=EntityType.FUNCTION,
        name="f",
        file=str(tmp_path / "rec.py"),
        start_line=1,
        end_line=2,
        start_byte=0,
        end_byte=len(content.encode("utf-8")),
        raw_content=content,
        content_hash="f" * 64,
        id_override="rec-bad",
    )
    cfg = {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": [
            "graph_foundation",
            "bidirectional_foundation",
            "reconstruction",
        ],
        "custom_rules_dir": "",
        "plugins_external": {"enabled": True, "select": ["reconstruction"]},
    }
    graph = InMemoryGraph(entities={bad.id: bad})
    apply_rule_plugins(graph, tmp_path, cfg)
    md = graph.get_entity("rec-bad").metadata or {}
    assert md.get("bsg.verify_integrity") is not True, md
    assert md.get("bsg.verify_integrity") is False, md
    assert "ReconstructionVerified" not in (md.get("bsg.usn") or [])


def _fixture_entities(given: dict):
    from batho.core.schemas import Entity, EntityType

    out = []
    for index, raw in enumerate(given.get("entities") or []):
        entity_type = getattr(EntityType, str(raw["type"]), EntityType.FUNCTION)
        kwargs = dict(
            type=entity_type,
            name=str(raw["name"]),
            file=str(raw.get("file") or "test.py"),
            start_line=int(raw.get("start_line") or 1),
            end_line=int(raw.get("end_line") or 1),
            start_byte=int(raw.get("byte_start") or 0),
            end_byte=int(raw.get("byte_end") or 0),
            id_override=f"fixture-{index}-{raw['name']}",
        )
        if raw.get("raw_content") is not None:
            kwargs["raw_content"] = raw.get("raw_content")
        if raw.get("content_hash") is not None:
            kwargs["content_hash"] = raw.get("content_hash")
        out.append(Entity(**kwargs))
    return out


def test_bidirectional_golden_fixtures_from_moved_fixture_docs(tmp_path: Path) -> None:
    """The three fixture documents moved out of core/ keep their given/expect
    golden intent without ever being discovered as production rules."""
    import yaml

    fixtures_dir = FIXTURES_ROOT / "bidirectional"
    assert fixtures_dir.is_dir()
    cfg = {
        "enabled": True,
        "auto_load_all_plugins": False,
        "builtin_plugins": ["graph_foundation", "bidirectional_foundation"],
        "custom_rules_dir": "",
    }
    for name in ("gap_coverage.yaml", "integrity.yaml", "reconstruction.yaml"):
        doc = yaml.safe_load((fixtures_dir / name).read_text(encoding="utf-8"))
        entities = _fixture_entities(doc["given"])
        graph = InMemoryGraph(entities={e.id: e for e in entities})
        stats = apply_rule_plugins(graph, tmp_path, cfg)
        for expected_match in doc["expect"]["matches"]:
            rule_id = expected_match["rule_id"]
            assert (
                stats["rule_hits"].get(rule_id, 0) == expected_match["entity_count"]
            ), (
                name,
                rule_id,
                stats["rule_hits"],
            )
        expected_metadata = doc["expect"].get("metadata") or {}
        observed = [e.metadata or {} for e in graph.entities.values()]
        for key, value in expected_metadata.items():
            assert any(md.get(key) == value for md in observed), (
                name,
                key,
                value,
                observed,
            )


def test_verify_coverage_detects_trailing_file_gap_when_file_exists(
    tmp_path: Path,
) -> None:
    source = tmp_path / "test.py"
    source.write_text("# header\n0123456789", encoding="utf-8")  # 19 bytes
    gap = Entity(
        type=EntityType.SYNTAX_GLUE,
        name="head_only",
        file=str(source),
        start_line=1,
        end_line=1,
        start_byte=0,
        end_byte=9,
        raw_content="# header\n",  # 9 bytes; file has 10 more bytes uncovered
        id_override="head-only",
    )
    graph, _stats = _apply_builtins(tmp_path, [gap])
    md = graph.get_entity("head-only").metadata or {}
    assert md.get("bsg.verify_coverage") is False, md
    assert md.get("bsg.verify_coverage_error") == "coverage_gap", md
