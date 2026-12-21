"""Test helper factories for community decision fixtures."""

from __future__ import annotations

from typing import Any

from batho.modules.graph.community_decisions import compute_member_digest


def community_digest_map(
    community_rows: list[dict[str, Any]],
) -> dict[int, str]:
    """Map each current community id to its member digest anchor."""
    digests: dict[int, str] = {}
    for row in community_rows:
        community_id = row.get("community_id")
        if community_id is None:
            continue
        digests[int(community_id)] = compute_member_digest(
            row.get("member_entity_ids") or []
        )
    return digests
