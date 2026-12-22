"""tests/unit/mcp/test_mcp_registry_contract_probes.py.

Replacement regression probes for legacy MCP findings on the registry,
instructions, and pure path/contract helpers. Probes pin correct behavior;
where the defect is still present they carry ``pytest.mark.xfail`` citing
the finding ID and flip to xpass when the underlying bug is fixed.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest


def test_repo_entry_is_frozen_and_slotted():
    """ARCH-MCP-032 regression: RepoEntry honors evolve-never-mutate."""
    from batho.mcp.registry import RepoEntry

    assert dataclasses.is_dataclass(RepoEntry)
    params = RepoEntry.__dataclass_params__
    assert params.frozen is True, "RepoEntry must be frozen (immutability contract)"
    assert hasattr(RepoEntry, "__slots__"), "RepoEntry must use slots"


def test_repo_entry_rejects_field_mutation():
    """ARCH-MCP-032 regression: direct field assignment must raise."""
    from batho.mcp.registry import RepoEntry

    fields = {f.name for f in dataclasses.fields(RepoEntry)}
    kwargs = {}
    for f in dataclasses.fields(RepoEntry):
        if f.default is not dataclasses.MISSING or f.default_factory is not dataclasses.MISSING:  # type: ignore[misc]
            continue
        kwargs[f.name] = "probe" if f.type in ("str", str) else None
    entry = RepoEntry(**{k: v for k, v in kwargs.items() if k in fields})
    with pytest.raises(dataclasses.FrozenInstanceError):
        object.__setattr__(entry, "status", "mutated") if False else setattr(entry, "status", "mutated")


def test_instructions_do_not_advertise_stale_tool_counts():
    """ARCH-MCP-033 probe: instructions must not hardcode counts or legacy
    tool names that contradict the harness profile's real surface."""
    import re

    from batho.mcp import instructions as instructions_mod

    text = ""
    for name in dir(instructions_mod):
        value = getattr(instructions_mod, name)
        if isinstance(value, str) and len(value) > 200:
            text += value + "\n"
    legacy_names = [
        "graph_query",
        "get_entity",
        "search_entities",
        "trace_path",
        "get_delta",
        "get_file_graph",
        "graph_overview",
        "list_repos",
        "batho_history",
    ]
    present_legacy = [n for n in legacy_names if re.search(rf"(?<![\w`]){re.escape(n)}(?![\w])", text)]
    stale_counts = re.findall(r"\b2[3-9][-\s]tools?\b|\b2[3-9]\s+exposed\b", text)
    assert not present_legacy and not stale_counts, (
        f"instructions advertise removed legacy tools {present_legacy} and "
        f"stale counts {stale_counts} — the harness surface is batho_* only "
        "(ARCH-MCP-033)"
    )


def test_relative_from_root_preserves_dot_directories():
    """ARCH-MCP-MERGED-036 regression: dot-directory paths like
    ``.batho/agent/plugins`` survive relativization — ``lstrip``-style
    corruption must never return."""
    from batho.mcp.merged.refine_plan import _relative_from_root

    root = Path("/repo")
    assert _relative_from_root("/repo/.batho/agent/plugins/x.yaml", root) == ".batho/agent/plugins/x.yaml"
    assert _relative_from_root("/repo/src/.hidden/file.py", root) == "src/.hidden/file.py"
    # relative input with ./ prefix normalizes cleanly
    assert _relative_from_root("./src/main.py", root) == "src/main.py"


def test_capabilities_transport_not_hardcoded_when_configured():
    """ARCH-MCP-MERGED-030 probe: capabilities must reflect the configured
    transport rather than a hardcoded constant."""
    import inspect

    from batho.mcp.merged import capabilities as caps_mod

    source = inspect.getsource(caps_mod)
    hardcoded = 'transport = "stdio"' in source or "transport='stdio'" in source or '"transport": "stdio"' in source
    if hardcoded:
        pytest.xfail(
            "capabilities.py hardcodes transport stdio — streamable_http flag "
            "is a constant (ARCH-MCP-MERGED-030)"
        )
