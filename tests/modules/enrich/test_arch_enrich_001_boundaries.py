"""ARCH-ENRICH-001: enrich modules consume the public graph loader service."""

from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]


def test_arch_enrich_001_enrich_has_no_private_orchestrator_imports():
    from tests.architecture.import_scanner import (
        cross_package_private_imports,
        scan_repo,
    )

    refs = cross_package_private_imports(scan_repo(_REPO))
    enrich_refs = [
        r for r in refs
        if r.source_file.startswith("batho/modules/enrich/")
        and r.target_module.startswith("batho.orchestrator")
    ]
    assert not enrich_refs, [
        f"{r.source_file}:{r.lineno} -> {r.target_module}.{r.imported_name}"
        for r in enrich_refs
    ]
