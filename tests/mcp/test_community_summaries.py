"""Unit tests for format_communities_for_overview (mcp/community_summaries.py).

Pins the graph_overview community section: leaf-partition semantics
(interior rows excluded from the listing AND the aggregate tail — their
entity_count includes descendants, so flattening all levels would
double-count), the changeset-new absorbed_into filter, aggregate tail sums
over remaining leaves only, and singleton hiding. Restores coverage lost
with tests/cli/test_communities_label.py (finding 6fbb19aff409).
"""

from __future__ import annotations

from batho.mcp.community_summaries import format_communities_for_overview


def _row(
    cid: int,
    count: int,
    parent: int | None = None,
    level: int = 0,
    singleton: bool = False,
    absorbed: int | None = None,
) -> dict:
    return {
        "community_id": cid,
        "name": f"comm-{cid}",
        "entity_count": count,
        "file_count": 1,
        "top_entities": [],
        "description": "",
        "file_paths": [],
        "is_singleton": singleton,
        "absorbed_into": absorbed,
        "parent_id": parent,
        "level": level,
    }


class TestLeafPartition:
    def test_interior_rows_excluded_from_overview(self):
        """Interior (parent) rows are hidden; leaf rows form a disjoint
        partition of covered entities."""
        rows = [
            _row(1, 5),                      # parent of 2+3
            _row(2, 3, parent=1, level=1),
            _row(3, 2, parent=1, level=1),
            _row(4, 4),                      # independent leaf
        ]
        out = format_communities_for_overview(rows)
        ids = {c["id"] for c in out}
        assert 1 not in ids  # interior row hidden
        assert ids == {2, 3, 4}
        # partition: counts sum to covered entities, not parent+children
        assert sum(c["entity_count"] for c in out) == 9

    def test_multi_level_partition_sums_deepest_leaves(self):
        """A level-1 row that is itself a parent is also interior; only the
        deepest leaves are listed and summed."""
        rows = [
            _row(0, 10),                     # root, parent of 1+2
            _row(1, 6, parent=0, level=1),   # interior: parent of 3
            _row(2, 4, parent=0, level=1),   # leaf
            _row(3, 6, parent=1, level=2),   # leaf
        ]
        out = format_communities_for_overview(rows)
        ids = {c["id"] for c in out}
        assert ids == {2, 3}
        assert sum(c["entity_count"] for c in out) == 10
        # parent_id links remain for drill-down
        by_id = {c["id"]: c for c in out}
        assert by_id[2]["parent_id"] == 0
        assert by_id[3]["parent_id"] == 1

    def test_visible_sorted_by_count_then_id(self):
        rows = [
            _row(3, 2),
            _row(1, 7),
            _row(2, 7),
        ]
        out = format_communities_for_overview(rows)
        assert [c["id"] for c in out] == [1, 2, 3]


class TestAggregateTail:
    def test_aggregate_sums_leaf_counts_only(self):
        """15 leaf rows under one interior parent → top_n=2 shows 2 leaves;
        the aggregate tail sums only remaining leaves (not the parent's
        descendant-inclusive count again)."""
        rows = [_row(99, 45)]
        rows += [
            _row(i, 3, parent=99, level=1) for i in range(1, 16)
        ]
        out = format_communities_for_overview(rows, top_n=2)
        aggregate = [c for c in out if c.get("is_aggregate")]
        assert len(aggregate) == 1
        assert aggregate[0]["entity_count"] == 13 * 3
        assert aggregate[0]["name"] == "… 13 smaller communities"
        assert aggregate[0]["id"] == -1

    def test_interior_rows_excluded_from_aggregate_tail(self):
        """The interior parent must not leak into the tail sum either."""
        rows = [_row(99, 100)]
        rows += [
            _row(i, 5, parent=99, level=1) for i in range(1, 5)
        ]
        out = format_communities_for_overview(rows, top_n=1)
        aggregate = [c for c in out if c.get("is_aggregate")]
        assert len(aggregate) == 1
        # 3 remaining leaves × 5 — never 100 + 15
        assert aggregate[0]["entity_count"] == 15

    def test_no_aggregate_when_all_fit(self):
        rows = [_row(1, 3), _row(2, 2)]
        out = format_communities_for_overview(rows, top_n=5)
        assert not any(c.get("is_aggregate") for c in out)
        assert {c["id"] for c in out} == {1, 2}


class TestExclusions:
    def test_absorbed_rows_excluded(self):
        """Regression pin for the absorbed_into clause: an absorbed row
        whose members live in the absorber's subtree must not double-count
        in the listing or the tail."""
        rows = [
            _row(1, 3),                       # absorber leaf
            _row(2, 3, absorbed=1),           # absorbed tombstone
            _row(3, 2),                       # independent leaf
        ]
        out = format_communities_for_overview(rows)
        ids = {c["id"] for c in out}
        assert ids == {1, 3}
        assert sum(c["entity_count"] for c in out) == 5

    def test_absorbed_row_excluded_from_aggregate_tail(self):
        rows = [
            _row(1, 3),
            _row(2, 3, absorbed=1),
            _row(3, 2),
            _row(4, 2),
        ]
        out = format_communities_for_overview(rows, top_n=1)
        aggregate = [c for c in out if c.get("is_aggregate")]
        assert len(aggregate) == 1
        # remaining leaves 3+4 → 4, never +3 from the absorbed tombstone
        assert aggregate[0]["entity_count"] == 4

    def test_singletons_hidden(self):
        """Singleton communities stay in storage but are hidden from the
        overview — both the is_singleton flag and the <2-member floor."""
        rows = [
            _row(1, 5),
            _row(2, 4, singleton=True),       # flagged small community
            _row(3, 1),                       # below the >=2 floor
        ]
        out = format_communities_for_overview(rows)
        assert [c["id"] for c in out] == [1]
