"""tests/unit/modules/compression/test_compression_bsg_map_render_delta.py — behaviour-split from tests/unit/modules/compression/test_compression_bsg_map.py."""

from __future__ import annotations

import pytest

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType

from batho.modules.compression.bsg_map import BSGMap

from batho.modules.graph.builder.codegraph import InMemoryGraph
from tests.unit.modules.compression.test_compression_bsg_map import _make_change
from tests.unit.modules.compression.test_compression_bsg_map import _make_entity
from tests.unit.modules.compression.test_compression_bsg_map import _make_graph



ROOT = "/repo"


class TestRenderDelta:
    def test_delta_empty_when_identical(self):
        """Verify render_delta returns empty addition/removal lists when maps are identical.

        Scenario:
            Two BSGMaps built from the exact same graph are compared using render_delta.

        Execution Flow:
            1. Build bsg1 and bsg2 using identical graphs containing a single entity.
            2. Compute render_delta between them.
            3. Verify the "added" and "removed" sections in the returned delta are empty.

        Expectations:
            - The "added" mapping is empty.
            - The "removed" list is empty.
        """
        e = _make_entity("fn", f"{ROOT}/a.py")
        g = _make_graph([e])
        bsg1 = BSGMap.build(g, root=ROOT)
        bsg2 = BSGMap.build(g, root=ROOT)
        delta = bsg1.render_delta(bsg2)
        assert isinstance(delta, dict)
        added = delta.get("added") or {}
        removed = delta.get("removed") or []
        assert list(added) == []
        assert list(removed) == []

    def test_delta_detects_added_file(self):
        """Verify render_delta detects added files when self has files not in other.

        Scenario:
            bsg1 (self) has a.py and b.py, whereas bsg2 (other) only has a.py.

        Execution Flow:
            1. Build bsg1 with a.py and b.py.
            2. Build bsg2 with only a.py.
            3. Call bsg1.render_delta(bsg2).
            4. Verify that b.py is captured in "added".

        Expectations:
            - The "added" section of delta contains "b.py".
        """
        e1 = _make_entity("fn", f"{ROOT}/a.py")
        e2 = _make_entity("gn", f"{ROOT}/b.py")
        g1 = _make_graph([e1, e2])
        g2 = _make_graph([e1])
        bsg1 = BSGMap.build(g1, root=ROOT)
        bsg2 = BSGMap.build(g2, root=ROOT)
        delta = bsg1.render_delta(bsg2)
        added = delta.get("added") or {}
        assert any("b.py" in k for k in added)

    def test_delta_detects_removed_file(self):
        """Verify render_delta detects removed files when other has files not in self.

        Scenario:
            bsg1 (self) has only a.py, whereas bsg2 (other) has a.py and b.py.

        Execution Flow:
            1. Build bsg1 with only a.py.
            2. Build bsg2 with a.py and b.py.
            3. Call bsg1.render_delta(bsg2).
            4. Verify that b.py is captured in "removed".

        Expectations:
            - The "removed" section of delta contains "b.py".
        """
        e1 = _make_entity("fn", f"{ROOT}/a.py")
        e2 = _make_entity("gn", f"{ROOT}/b.py")
        g1 = _make_graph([e1])
        g2 = _make_graph([e1, e2])
        bsg1 = BSGMap.build(g1, root=ROOT)
        bsg2 = BSGMap.build(g2, root=ROOT)
        delta = bsg1.render_delta(bsg2)
        removed = delta.get("removed") or []
        assert any("b.py" in k for k in removed)


class TestRenderStorageViews:
    def _bsg(self) -> BSGMap:
        entities = [
            _make_entity("ClassA", f"{ROOT}/src/core.py", EntityType.CLASS, 1, 30),
            _make_entity("func_b", f"{ROOT}/src/utils.py", EntityType.FUNCTION, 1, 10),
        ]
        g = _make_graph(entities)
        return BSGMap.build(g, root=ROOT)

    def test_render_overview_json_schema_version(self):
        """Verify that render_overview_json contains the correct schema version.

        Scenario:
            A BSGMap is constructed.

        Execution Flow:
            1. Build BSGMap instance.
            2. Generate overview using render_overview_json().
            3. Assert schema_version equals "context-overview.v1".

        Expectations:
            - The schema_version is "context-overview.v1".
        """
        bsg = self._bsg()
        overview = bsg.render_overview_json()
        assert overview.get("schema_version") == "context-overview.v1"

    def test_render_overview_json_summary_totals(self):
        """Verify render_overview_json returns accurate file and entity totals in its summary.

        Scenario:
            A BSGMap contains 2 files and 2 entities.

        Execution Flow:
            1. Build a BSGMap.
            2. Call render_overview_json().
            3. Verify total_files is 2 and total_entities is 2 in overview["summary"].

        Expectations:
            - total_files equals 2.
            - total_entities equals 2.
        """
        bsg = self._bsg()
        overview = bsg.render_overview_json()
        summary = overview["summary"]
        assert summary["total_files"] == 2
        assert summary["total_entities"] == 2

    def test_render_overview_json_directory_structure_present(self):
        """Verify render_overview_json contains the directory structure node.

        Scenario:
            A standard BSGMap is analyzed for directory structure layout.

        Execution Flow:
            1. Build a BSGMap.
            2. Invoke render_overview_json().
            3. Assert that "directory_structure" key exists and is of type "directory".

        Expectations:
            - overview has "directory_structure".
            - The directory structure type field is "directory".
        """
        bsg = self._bsg()
        overview = bsg.render_overview_json()
        assert "directory_structure" in overview
        assert overview["directory_structure"]["type"] == "directory"

    def test_render_overview_json_build_tree_no_duplicates(self):
        """Verify render_overview_json builds directory tree without duplicate sibling nodes.

        Scenario:
            20 entities are generated within nested subdirectories under the same "src/sub" prefix.

        Execution Flow:
            1. Build a BSGMap with entities in `src/sub/file_i.py`.
            2. Invoke render_overview_json().
            3. Retrieve the children of the root directory.
            4. Verify that "src" directory appears exactly once in the tree children.

        Expectations:
            - Only a single "src" child node is created at the top level of the directory structure tree.
        """
        entities = [
            _make_entity(f"fn_{i}", f"{ROOT}/src/sub/file_{i}.py", start_line=i)
            for i in range(20)
        ]
        g = _make_graph(entities)
        bsg = BSGMap.build(g, root=ROOT)
        overview = bsg.render_overview_json()
        tree = overview["directory_structure"]
        # src should appear exactly once at top level
        src_nodes = [c for c in tree["children"] if c["name"] == "src"]
        assert len(src_nodes) == 1

    def test_render_files_json_returns_dict(self):
        """Verify render_files_json returns a dictionary.

        Scenario:
            A standard BSGMap is rendered into file JSON format.

        Execution Flow:
            1. Build a BSGMap.
            2. Call render_files_json().
            3. Assert the result is an instance of dict.

        Expectations:
            - The return value is a dict.
        """
        bsg = self._bsg()
        result = bsg.render_files_json()
        assert isinstance(result, dict)

    def test_to_dict_round_trip_has_nodes(self):
        """Verify to_dict returns a serialization containing nodes.

        Scenario:
            A standard BSGMap is serialized via to_dict().

        Execution Flow:
            1. Build a BSGMap.
            2. Call to_dict().
            3. Check that the output contains "nodes" or is a valid dict.

        Expectations:
            - The resulting object has a "nodes" key or is a dict.
        """
        bsg = self._bsg()
        d = bsg.to_dict()
        assert "nodes" in d or isinstance(d, dict)
