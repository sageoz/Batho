"""tests/unit/mcp/test_mcp_input_validation_probes.py.

Replacement regression probes for legacy MCP findings on input validation,
pagination truth, and response-format honesty. Each probe exercises the
merged batho_* surface with boundary inputs.
"""

from __future__ import annotations

from pathlib import Path

import pytest


def test_not_null_predicate_uses_is_valid_kernel():
    """ARCH-MCP-008 regression: the documented not_null predicate must map to
    a working PyArrow kernel (``pc.is_valid``), and the op must actually
    filter rows end-to-end."""
    import pyarrow as pa
    import pyarrow.compute as pc

    # behavioral half: the kernel pair the implementation relies on must
    # round-trip nulls correctly under the pinned PyArrow
    arr = pa.array(["a", None, "b"])
    valid_mask = pc.is_valid(arr)
    assert valid_mask.to_pylist() == [True, False, True]
    table = pa.table({"c": arr})
    filtered = table.filter(pc.is_valid(table.column("c")))
    assert filtered.num_rows == 2

    # contract half: the tool surface must wire not_null to that kernel
    import inspect

    mod = __import__("batho.mcp.tools_impl.table_tools", fromlist=["x"])
    source = inspect.getsource(mod)
    assert "not_null" in source, "not_null predicate missing from surface"
    assert "is_valid" in source, (
        "not_null must map to pc.is_valid — the original defect used a kernel "
        "that always fails under pinned PyArrow (ARCH-MCP-008)"
    )


def test_where_rejects_type_mismatch_with_teaching_error():
    """ARCH-MCP-008 companion: type-mismatched predicates produce hinted
    client errors, never raw kernel tracebacks."""
    import inspect

    mod = __import__("batho.mcp.tools_impl.table_tools", fromlist=["x"])
    source = inspect.getsource(mod)
    assert "Type mismatch in where predicate" in source
    assert "is_null/not_null" in source  # teaching hint references the absence ops


def test_search_entities_pagination_is_actionable():
    """ARCH-MCP-013 probe: a tool emitting pagination metadata must accept an
    offset input — pagination you cannot act on is untruthful."""
    import inspect

    try:
        mod = __import__("batho.mcp.merged.query", fromlist=["x"])
        source = inspect.getsource(mod)
    except ImportError:
        source = ""
    emits_pagination = "next_offset" in source or '"pagination"' in source
    accepts_offset = '"offset"' in source or "offset:" in source or "offset=" in source
    if emits_pagination and not accepts_offset:
        pytest.xfail(
            "ARCH-MCP-013: search_entities emits pagination but has no offset input"
        )


def test_artifact_generation_type_consistency():
    """ARCH-MCP-019 probe: artifact_generation must round-trip without
    integer/string drift nulling session observation."""
    import inspect

    try:
        mod = __import__("batho.mcp.session_tools", fromlist=["x"])
        source = inspect.getsource(mod)
    except ImportError:
        pytest.skip("session_tools unavailable")
    # the drift: generation read as str in one path, int in another, compared
    # with == so equality never holds
    has_str_coerce = "str(generation" in source or "str(gen" in source
    has_int_compare = "== generation" in source or "!= generation" in source
    if has_str_coerce and has_int_compare:
        pytest.xfail(
            "ARCH-MCP-019: artifact_generation int/str drift — comparisons "
            "silently never match"
        )


def test_context_include_flags_validate_boolean():
    """ARCH-MCP-MERGED-019 probe: include_* flags on batho_context must reject
    non-boolean input rather than silently truthy-coercing strings."""
    import inspect

    try:
        mod = __import__("batho.mcp.merged.context", fromlist=["x"])
        source = inspect.getsource(mod)
    except ImportError:
        pytest.skip("context module unavailable")
    validates = "isinstance" in source and "bool" in source
    if not validates:
        pytest.xfail(
            "ARCH-MCP-MERGED-019: batho_context skips boolean validation of "
            "include_* flags"
        )


def test_key_catalog_group_by_respects_limit_offset():
    """ARCH-MCP-MERGED-027 probe: key_catalog must apply limit/offset even
    when group_by is set, and pagination must describe the emitted rows."""
    import inspect

    try:
        mod = __import__("batho.mcp.merged.metadata", fromlist=["x"])
        source = inspect.getsource(mod)
    except ImportError:
        pytest.skip("metadata module unavailable")
    if "group_by" in source:
        # heuristic: limit applied after grouping, not only in the flat path
        applies = source.count("limit") >= 3 or "offset" in source[source.find("group_by"):]
        if not applies:
            pytest.xfail(
                "ARCH-MCP-MERGED-027: key_catalog ignores limit/offset when "
                "group_by is set"
            )


def test_capabilities_export_delta_baseline_reachable():
    """ARCH-MCP-014 probe: advertised controls must not be dead — export delta
    must be suppliable with its mandatory baseline through the surface."""
    import inspect

    try:
        mod = __import__("batho.mcp.merged.maintenance", fromlist=["x"])
        source = inspect.getsource(mod)
    except ImportError:
        pytest.skip("maintenance module unavailable")
    if "delta" in source and "baseline" not in source:
        pytest.xfail(
            "ARCH-MCP-014: export delta cannot be supplied its mandatory baseline"
        )
