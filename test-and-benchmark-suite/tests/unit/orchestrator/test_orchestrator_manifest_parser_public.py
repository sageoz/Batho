"""ARCH-DEP-005 (caller side): orchestrator uses ManifestParser public API."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.support.paths import REPO_ROOT

_ORCH = REPO_ROOT / "batho" / "orchestrator"


def test_orchestrator_does_not_reference_private_find_manifests() -> None:
    violations: list[str] = []
    for path in sorted(_ORCH.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "_find_manifests":
                violations.append(
                    f"{path.name}:{node.lineno}: attribute _find_manifests"
                )
            elif isinstance(node, ast.Constant) and node.value == "_find_manifests":
                violations.append(
                    f"{path.name}:{getattr(node, 'lineno', 0)}: string _find_manifests"
                )
    assert not violations, violations


def test_manifest_hash_discovery_uses_public_find_manifests(
    tmp_path: Path, monkeypatch
) -> None:
    from batho.modules.dependency.manifest_parser import ManifestParser
    from batho.orchestrator.patch import _compute_manifests_hash

    nested = tmp_path / "sub" / "pyproject.toml"
    nested.parent.mkdir(parents=True, exist_ok=True)
    nested.write_text("[project]\nname = 'x'\n", encoding="utf-8")

    called_patterns: list[str] = []

    def _fake_find(root, pattern):
        called_patterns.append(pattern)
        if pattern == "pyproject.toml":
            return [nested]
        return []

    monkeypatch.setattr(
        ManifestParser,
        "find_manifests",
        staticmethod(_fake_find),
        raising=False,
    )
    hash_before = _compute_manifests_hash(tmp_path)
    nested.write_text("[project]\nname = 'y'\n", encoding="utf-8")
    hash_after = _compute_manifests_hash(tmp_path)

    assert (
        "pyproject.toml" in called_patterns
    ), "orchestrator did not call ManifestParser.find_manifests"
    assert hash_before != hash_after
