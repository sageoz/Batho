"""ARCH-MCP-037: public reader/errors APIs and deduped file-path helper."""

from __future__ import annotations

import re
from pathlib import Path

from batho.mcp import errors as errors_mod
from batho.mcp import status as status_mod
from batho.mcp.merged import metadata as metadata_mod
from batho.modules.storage.arrow_bundle.reader import BathoBundleReader


def test_arch_mcp_037_reader_exposes_public_read_table(tmp_path: Path) -> None:
    reader = BathoBundleReader(tmp_path / ".batho" / "artifact")
    assert callable(reader.read_table)
    assert reader.read_table("agent_views").num_rows == 0
    assert not (tmp_path / ".batho").exists()


def test_arch_mcp_037_errors_public_helper() -> None:
    assert callable(errors_mod.err)
    assert not hasattr(errors_mod, "_err")
    result = errors_mod.err("boom", hint="try again")
    assert result.is_error is True
    assert result.structured_content["message"] == "boom"


def test_arch_mcp_037_no_private_reader_or_error_boundary_in_mcp() -> None:
    mcp_dir = Path(__file__).resolve().parents[2] / "batho" / "mcp"
    private_table_hits: list[str] = []
    private_err_hits: list[str] = []
    for path in sorted(mcp_dir.rglob("*.py")):
        if path.name == "errors.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "_get_table" in text:
            private_table_hits.append(path.relative_to(mcp_dir).as_posix())
        if re.search(r"\b_err\b", text) or re.search(
            r"from batho\.mcp\.errors import[^\n]*\b_err\b", text
        ):
            private_err_hits.append(path.relative_to(mcp_dir).as_posix())
    assert private_table_hits == []
    assert private_err_hits == []


def test_arch_mcp_037_file_path_helper_deduplicated() -> None:
    assert callable(status_mod.file_paths_by_id)
    assert not hasattr(status_mod, "_file_paths_by_id")
    assert not hasattr(metadata_mod, "_relative_file_paths")
