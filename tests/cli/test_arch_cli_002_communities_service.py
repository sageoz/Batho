"""ARCH-CLI-002: community application logic lives in the orchestrator service."""

from __future__ import annotations

from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]


def test_arch_cli_002_service_owns_communities_apply():
    from batho.orchestrator import communities_apply as service
    from batho.cli import communities as cli

    assert hasattr(service, "CommunitiesApplyOptions")
    assert callable(service.run_communities_apply)
    assert not hasattr(cli, "run_communities_apply"), (
        "CLI adapter must not own the apply application service"
    )


def test_arch_cli_002_cli_has_no_private_lower_layer_imports():
    from tests.architecture.import_scanner import (
        cross_package_private_imports,
        scan_repo,
    )

    refs = cross_package_private_imports(scan_repo(_REPO))
    cli_refs = [r for r in refs if r.source_file.startswith("batho/cli/")]
    assert not cli_refs, [
        f"{r.source_file}:{r.lineno} -> {r.target_module}.{r.imported_name}"
        for r in cli_refs
    ]
