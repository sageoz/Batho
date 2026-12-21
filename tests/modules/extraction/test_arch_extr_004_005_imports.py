"""ARCH-EXTR-004 / ARCH-EXTR-005 regression tests.

Module-level static imports must emit IMPORTS edges from a real module source
identity (never dropped, never attributed to an unrelated first entity), and
dynamic/re-export target variants must collapse to one edge/stub with
``import_target_variants`` metadata instead of triplicated parallel stubs.
"""

from __future__ import annotations

from pathlib import Path

from batho.core.config import set_active_root
from batho.core.schemas import EntityType, RelationshipType
from batho.modules.extraction.extractor import (
    _expand_import_target_groups,
    _module_source_identity,
)
from batho.modules.extraction.submodules.parser_factory.registry import (
    get_extractor_for_language,
)
from batho.modules.graph.builder.codegraph import CodeGraphIndexer


def _parse(language: str, source: str, filepath: str):
    extractor = get_extractor_for_language(language)
    assert extractor is not None
    return extractor.parse_file(filepath, source.encode("utf-8"))


def test_arch_extr_004_module_level_static_imports_emit_imports_edges() -> None:
    entities, relationships = _parse(
        "python",
        "import os\n"
        "from pathlib import Path\n"
        "def f():\n"
        "    import sys\n"
        "    return sys.argv\n",
        "/tmp/arch_extr_004_static.py",
    )
    imports = [r for r in relationships if r.type == RelationshipType.IMPORTS]
    module_id, _, _ = _module_source_identity(
        "/tmp/arch_extr_004_static.py", None
    )
    f_entity = next(e for e in entities if e.type == EntityType.FUNCTION and e.name == "f")
    module_targets = {
        r.target_id for r in imports if r.source_id == module_id
    }
    function_targets = {
        r.target_id for r in imports if r.source_id == f_entity.id
    }
    assert any("os" in target for target in module_targets)
    assert any("pathlib" in target for target in module_targets)
    assert any("sys" in target for target in function_targets)
    assert all(
        r.source_id in (module_id, f_entity.id) for r in imports
    )
    assert any(e.type == EntityType.FUNCTION and e.name == "f" for e in entities)


def test_arch_extr_004_module_identity_matches_graph_module_entity() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        set_active_root(root)
        (root / "pkg").mkdir()
        (root / "pkg" / "__init__.py").write_text("")
        (root / "pkg" / "mod.py").write_text("import os\ndef f():\n    return 1\n")
        (root / "pyproject.toml").write_text(
            '[project]\nname = "demo"\nversion = "0.1.0"\n'
        )
        extractor = get_extractor_for_language("python")
        assert extractor is not None
        from batho.modules.extraction.package_roots import (
            reset_caches as reset_package_roots,
        )
        from batho.modules.dependency.manifest_parser import ManifestParser

        reset_package_roots()
        package = ManifestParser.detect_project_metadata(root)
        entities, relationships = extractor.parse_file(
            str(root / "pkg" / "mod.py"),
            (root / "pkg" / "mod.py").read_bytes(),
            package=package,
        )
        imports = [r for r in relationships if r.type == RelationshipType.IMPORTS]
        assert imports
        module_id = imports[0].source_id
        assert module_id.endswith("pkg/mod/")

        indexer = CodeGraphIndexer(
            cache_path=str(root / ".batho"),
            root=str(root),
            ast_cache_dir=str(root / ".ast"),
        )
        graph = indexer.build_graph(
            root=str(root),
            max_workers=1,
            ast_cache_enabled=False,
            graph_backend="in-memory",
        )
        try:
            module_entity = graph.get_entity(module_id)
            assert module_entity is not None
            assert module_entity.type == EntityType.MODULE
            graph_imports = [
                r for r in graph.relationships if r.type == RelationshipType.IMPORTS
            ]
            assert any(r.source_id == module_id for r in graph_imports)
        finally:
            graph.close()
            indexer.close()


def test_arch_extr_005_reexport_attributes_to_module_not_first_entity() -> None:
    import tempfile

    source = (
        'export { first } from "./utils";\n'
        "export function first() { return 1; }\n"
    )
    entities, relationships = _parse("typescript", source, "/tmp/arch_extr_005.ts")
    module_id, _, _ = _module_source_identity("/tmp/arch_extr_005.ts", None)
    first_entity = next(e for e in entities if e.name == "first")
    imports = [r for r in relationships if r.type == RelationshipType.IMPORTS]
    assert imports
    assert all(r.source_id == module_id for r in imports)
    assert all(r.source_id != first_entity.id for r in imports)
    assert len(imports) == 1
    assert imports[0].metadata.get("re_export") is True
    assert imports[0].metadata.get("import_target_variants") == ["utils", "/utils"]
    stubs = [
        e for e in entities if e.is_contextual_stub and "utils" in e.name
    ]
    assert len(stubs) == 1
    assert stubs[0].metadata.get("import_target_variants") == ["utils", "/utils"]

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        set_active_root(root)
        (root / "utils.ts").write_text("export function first() { return 1; }\n")
        (root / "barrel.ts").write_text(source)
        indexer = CodeGraphIndexer(
            cache_path=str(root / ".batho"),
            root=str(root),
            ast_cache_dir=str(root / ".ast"),
        )
        graph = indexer.build_graph(
            root=str(root),
            max_workers=1,
            ast_cache_enabled=False,
            graph_backend="in-memory",
        )
        try:
            barrel_module = next(
                e
                for e in graph.entities.values()
                if e.type == EntityType.MODULE
                and e.file.endswith("barrel.ts")
            )
            first_entity_graph = next(
                e for e in graph.entities.values() if e.name == "first"
            )
            imports_graph = [
                r for r in graph.relationships if r.type == RelationshipType.IMPORTS
            ]
            reexport_edges = [
                r for r in imports_graph if r.metadata.get("re_export") is True
            ]
            assert len(reexport_edges) == 1
            assert reexport_edges[0].source_id == barrel_module.id
            assert reexport_edges[0].source_id != first_entity_graph.id
        finally:
            graph.close()
            indexer.close()


def test_arch_extr_005_import_target_groups_preserve_variants() -> None:
    groups = _expand_import_target_groups("./utils")
    assert groups == [("./utils", ("utils", "/utils"))]
    grouped = _expand_import_target_groups("std::io::{Read, Write}")
    assert grouped == [("std.io.Read", ()), ("std.io.Write", ())]
    assert _expand_import_target_groups("os") == [("os", ())]
