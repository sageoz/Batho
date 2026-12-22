"""tests/architecture/test_import_direction.py — AST import-direction gates.

Enforces:
  * MCP modules never import the CLI layer (shrinking allowlist).
  * Cross-package underscore-name imports stay on the explicit shrinking
    allowlist, with every entry citing a finding ID; stale entries fail so
    fixed findings clear their allowlist rows mechanically.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from tests.support.paths import TESTS_ROOT

from tests.support.architecture.finding_registry import CANONICAL_FINDING_RE
from tests.support.architecture.import_scanner import (
    ImportRef,
    cross_package_private_imports,
    mcp_cli_imports,
    scan_repo,
)

_ARCH_DIR = TESTS_ROOT / "support" / "architecture"
PRIVATE_ALLOWLIST = _ARCH_DIR / "private_import_allowlist.txt"
MCP_CLI_ALLOWLIST = _ARCH_DIR / "mcp_cli_import_allowlist.txt"
_FINDING_LIST_RE = re.compile(
    r"^ARCH(?:-[A-Z0-9]+)+-\d{3}(?:\s*,\s*ARCH(?:-[A-Z0-9]+)+-\d{3})*$"
)


@dataclass(frozen=True, slots=True)
class AllowEntry:
    source_file: str
    target_module: str
    imported_name: str
    finding_ids: tuple[str, ...]


def _load_allowlist(path: Path) -> dict[tuple[str, str, str], AllowEntry]:
    entries: dict[tuple[str, str, str], AllowEntry] = {}
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 4:
            raise AssertionError(
                f"{path.name}:{lineno}: expected 4 '|' columns: {raw_line!r}"
            )
        source_file, target_module, names_text, findings_text = parts
        if not source_file or not target_module or not names_text:
            raise AssertionError(f"{path.name}:{lineno}: empty required column")
        if not _FINDING_LIST_RE.fullmatch(findings_text):
            raise AssertionError(
                f"{path.name}:{lineno}: findings column must be ARCH-* IDs: {findings_text!r}"
            )
        finding_ids = tuple(
            fid.strip() for fid in findings_text.split(",") if fid.strip()
        )
        for finding_id in finding_ids:
            if not CANONICAL_FINDING_RE.fullmatch(finding_id):
                raise AssertionError(
                    f"{path.name}:{lineno}: invalid finding id {finding_id!r}"
                )
        names = [name.strip() for name in names_text.split(",") if name.strip()]
        if not names:
            raise AssertionError(f"{path.name}:{lineno}: no imported names")
        for name in names:
            key = (source_file, target_module, name)
            if key in entries:
                raise AssertionError(f"{path.name}:{lineno}: duplicate entry {key!r}")
            entries[key] = AllowEntry(
                source_file=source_file,
                target_module=target_module,
                imported_name=name,
                finding_ids=finding_ids,
            )
    return entries


def _format_import(ref: ImportRef) -> str:
    return (
        f"{ref.source_file}:{ref.lineno}: from {ref.target_module} "
        f"import {ref.imported_name}"
    )


def test_no_mcp_imports_cli() -> None:
    """ARCH-XCUT-003 regression: the service-ownership inversion — MCP must
    never depend on the CLI layer; the shrinking allowlist mechanically
    retires rows as inversion edges are removed."""
    violations = mcp_cli_imports(scan_repo())
    allowlist = _load_allowlist(MCP_CLI_ALLOWLIST)
    observed = {
        (ref.source_file, ref.target_module, ref.imported_name): ref
        for ref in violations
    }
    unexpected = sorted(set(observed) - set(allowlist))
    stale = sorted(set(allowlist) - set(observed))

    assert (
        not unexpected
    ), "MCP imports CLI modules (forbidden direction):\n" + "\n".join(
        _format_import(observed[key]) for key in unexpected
    )
    assert not stale, "stale MCP->CLI allowlist entries (remove them):\n" + "\n".join(
        f"{key[0]} -> {key[1]}.{key[2]} ({allowlist[key].finding_ids})" for key in stale
    )


def test_no_cross_package_private_imports_outside_allowlist() -> None:
    violations = cross_package_private_imports(scan_repo())
    allowlist = _load_allowlist(PRIVATE_ALLOWLIST)
    observed = {
        (ref.source_file, ref.target_module, ref.imported_name): ref
        for ref in violations
    }
    unexpected = sorted(set(observed) - set(allowlist))
    stale = sorted(set(allowlist) - set(observed))

    assert not unexpected, (
        "new cross-package underscore-name imports (add to allowlist only with "
        "a finding ID):\n"
        + "\n".join(_format_import(observed[key]) for key in unexpected)
    )
    assert (
        not stale
    ), "stale private-import allowlist entries (remove them):\n" + "\n".join(
        f"{key[0]} -> {key[1]}.{key[2]} ({allowlist[key].finding_ids})" for key in stale
    )


def test_adapter_to_adapter_private_imports_are_tracked() -> None:
    """batho.mcp.merged -> batho.mcp.* privates must be allowlisted, never silent."""
    violations = cross_package_private_imports(scan_repo())
    adapter_private = [
        ref
        for ref in violations
        if ref.source_file.startswith("batho/mcp/merged/")
        and ref.target_module.startswith("batho.mcp.")
    ]
    allowlist = _load_allowlist(PRIVATE_ALLOWLIST)
    missing = sorted(
        (ref.source_file, ref.target_module, ref.imported_name)
        for ref in adapter_private
        if (ref.source_file, ref.target_module, ref.imported_name) not in allowlist
    )
    assert not missing, "unallowlisted merged adapter private imports: " + str(
        missing[:10]
    )


def test_scanner_flags_new_private_and_mcp_cli_violations(tmp_path: Path) -> None:
    merged = tmp_path / "batho" / "mcp" / "merged"
    cli = tmp_path / "batho" / "cli"
    merged.mkdir(parents=True)
    cli.mkdir(parents=True)
    (merged / "bad.py").write_text(
        "from batho.mcp.tools import _secret_helper\n",
        encoding="utf-8",
    )
    (cli / "commands.py").write_text(
        "def run():\n    return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "batho" / "mcp" / "bad_cli.py").write_text(
        "from batho.cli.commands import run\n"
        "import batho.cli.commands\n"
        "from batho import cli\n",
        encoding="utf-8",
    )

    refs = scan_repo(tmp_path)
    private_keys = {
        (ref.source_file, ref.target_module, ref.imported_name)
        for ref in cross_package_private_imports(refs)
    }
    assert (
        "batho/mcp/merged/bad.py",
        "batho.mcp.tools",
        "_secret_helper",
    ) in private_keys

    cli_keys = {
        (ref.source_file, ref.target_module, ref.imported_name)
        for ref in mcp_cli_imports(refs)
    }
    assert (
        "batho/mcp/bad_cli.py",
        "batho.cli.commands",
        "run",
    ) in cli_keys
