"""ARCH-DEP-010 regression: dependency module structure conformance."""

from __future__ import annotations

import ast
from pathlib import Path

from batho.modules.dependency import manifest_parser as mp
from batho.modules.dependency.manifest_parser import ManifestParser

_DEP_DIR = Path(mp.__file__).resolve().parent
_MODULE_FILES = tuple(sorted(_DEP_DIR.glob("*.py")))


def test_arch_dep_010_module_headers_and_future_imports() -> None:
    assert len(_MODULE_FILES) == 7
    for path in _MODULE_FILES:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        docstring = ast.get_docstring(tree)
        assert docstring is not None, f"{path.name}: missing module docstring"
        assert docstring.startswith(f"batho/modules/dependency/{path.name} —"), docstring
        body = tree.body
        first_non_doc = body[1] if docstring else body[0]
        assert isinstance(first_non_doc, ast.ImportFrom)
        assert first_non_doc.module == "__future__"
        assert any(alias.name == "annotations" for alias in first_non_doc.names)


def test_arch_dep_010_init_facade_hygiene() -> None:
    import batho.modules.dependency as dep

    expected = {
        "DependencyIndexer",
        "DependencySpec",
        "ManifestParser",
        "build_dependency_index",
        "build_workspace_manifest_rows",
    }
    assert set(dep.__all__) == expected
    for name in expected:
        assert hasattr(dep, name)
    init_source = (_DEP_DIR / "__init__.py").read_text(encoding="utf-8")
    assert "from __future__ import annotations" in init_source
    assert ast.get_docstring(ast.parse(init_source)) is not None


def test_arch_dep_010_manifest_dispatch_is_table_driven() -> None:
    dispatch = mp._MANIFEST_DISPATCH
    assert len(dispatch) >= 23
    patterns = {pattern for pattern, _parser in dispatch}
    assert "package.json" in patterns
    assert "*.csproj" in patterns
    assert "*.agda-lib" in patterns
    for _pattern, parser_name in dispatch:
        assert hasattr(ManifestParser, parser_name), parser_name

    tree = ast.parse((_DEP_DIR / "manifest_parser.py").read_text(encoding="utf-8"))
    parse_fn = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "parse_manifests"
    )
    referenced = {
        node.id
        for node in ast.walk(parse_fn)
        if isinstance(node, ast.Name) and node.id == "_MANIFEST_DISPATCH"
    }
    assert referenced
    assert parse_fn.end_lineno - parse_fn.lineno < 60
