"""tests/architecture/test_finding_id_convention.py — finding-ID convention gate.

Mechanical checks for the regression-test convention documented in
``FINDING_ID_CONVENTION.md``: lowercase finding tokens convert to canonical
``ARCH-*`` IDs, xfail probes cite a finding ID they also name, and the helper
registry maps test node IDs back to finding IDs.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.architecture.finding_registry import (
    TESTS_ROOT,
    canonical_finding_id,
    canonical_ids_in_text,
    collect_finding_registry,
    finding_token,
    finding_tokens_in_text,
    xfail_finding_tokens_in_file,
)


def test_finding_token_canonical_roundtrip() -> None:
    cases = {
        "ARCH-CORE-001": "arch_core_001",
        "ARCH-MCP-MERGED-009": "arch_mcp_merged_009",
        "ARCH-EXTR-003": "arch_extr_003",
        "ARCH-GRAPH-010": "arch_graph_010",
        "ARCH-SDK-007": "arch_sdk_007",
    }
    for canonical, token in cases.items():
        assert finding_token(canonical) == token
        assert canonical_finding_id(token) == canonical
    assert finding_tokens_in_text("test_arch_mcp_merged_009_foo") == [
        "arch_mcp_merged_009"
    ]
    assert canonical_ids_in_text(
        "ARCH-GRAPH-015/ARCH-XCUT-001: ordering"
    ) == ["ARCH-GRAPH-015", "ARCH-XCUT-001"]
    with pytest.raises(ValueError):
        canonical_finding_id("not_a_finding")
    with pytest.raises(ValueError):
        finding_token("ARCH-BAD")


def test_every_arch_xfail_probe_names_its_finding_token() -> None:
    checked = 0
    problems: list[str] = []
    for path in sorted(TESTS_ROOT.rglob("test_*.py")):
        rel = path.relative_to(TESTS_ROOT).as_posix()
        for node_name, reason, tokens in xfail_finding_tokens_in_file(path):
            checked += 1
            name_tokens = set(finding_tokens_in_text(path.stem.lower()))
            name_tokens.update(finding_tokens_in_text(node_name.lower()))
            missing = [token for token in tokens if token not in name_tokens]
            if missing:
                problems.append(
                    f"{rel}::{node_name} reason cites {reason!r} but test/module "
                    f"name lacks tokens {missing}"
                )
    assert checked >= 1, "expected remaining strict-xfail probes to be discovered"
    assert not problems, "finding-ID naming convention violations:\n" + "\n".join(problems)


def test_finding_registry_maps_probe_tests_to_finding_ids() -> None:
    registry = collect_finding_registry()
    expected = {
        "ARCH-EXTR-003": "determinism/test_arch_extr_003_hash_seed_matrix.py",
        "ARCH-GRAPH-010": "determinism/test_arch_graph_010_duplicate_symbols.py",
        "ARCH-GRAPH-015": "determinism/test_arch_graph_015_extraction_order.py",
        "ARCH-XCUT-001": "determinism/test_arch_graph_015_extraction_order.py",
        "ARCH-SDK-007": "determinism/test_arch_sdk_007_plugin_discovery.py",
    }
    for finding_id, expected_prefix in expected.items():
        nodes = registry.get(finding_id, [])
        assert nodes, f"registry has no tests for {finding_id}"
        assert any(
            node.startswith(expected_prefix) for node in nodes
        ), f"{finding_id} registry nodes lack {expected_prefix}: {nodes}"

    # Every registered ID must normalize back cleanly and have unique nodes.
    for finding_id, nodes in registry.items():
        assert canonical_finding_id(finding_token(finding_id)) == finding_id
        assert len(nodes) == len(set(nodes))

    for path in sorted(TESTS_ROOT.rglob("test_*.py")):
        rel = path.relative_to(TESTS_ROOT).as_posix()
        for node_name, reason, tokens in xfail_finding_tokens_in_file(path):
            for token in tokens:
                finding_id = canonical_finding_id(token)
                registered = registry.get(finding_id, [])
                assert any(
                    node.startswith(f"{rel}::") and node.endswith(node_name)
                    for node in registered
                ), (
                    f"xfail probe {rel}::{node_name} ({reason}) not registered "
                    f"under {finding_id}: {registered}"
                )


def test_finding_tokens_in_test_names_are_canonicalizable() -> None:
    for path in sorted(TESTS_ROOT.rglob("test_*.py")):
        for token in finding_tokens_in_text(path.stem.lower()):
            assert canonical_finding_id(token).startswith("ARCH-")
