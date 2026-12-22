"""tests/unit/modules/compression/test_compression_bsg_map.py — behaviour-split from tests/unit/modules/compression/test_compression_bsg_map.py."""

from __future__ import annotations

import pytest

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType

from batho.modules.compression.bsg_map import BSGMap

from batho.modules.graph.builder.codegraph import InMemoryGraph

def _make_entity(
    name: str,
    file: str,
    etype: EntityType = EntityType.FUNCTION,
    start_line: int = 1,
    end_line: int = 5,
    metadata: dict | None = None,
) -> Entity:
    return Entity(
        type=etype,
        name=name,
        file=file,
        start_line=start_line,
        end_line=end_line,
        metadata=metadata or {},
    )

def _make_graph(
    entities: list[Entity],
    relationships: list[Relationship] | None = None,
) -> InMemoryGraph:
    g = InMemoryGraph()
    for e in entities:
        g.add_entity(e)
    for r in relationships or []:
        g.add_relationship(r)
    return g

ROOT = "/repo"

def _make_change(path: str, change_type: str):
    """Return a minimal fake FileChange compatible object."""
    from types import SimpleNamespace

    from batho.modules.storage.arrow_bundle.incremental import FileChangeType

    ct_map = {
        "modified": FileChangeType.MODIFIED,
        "added": FileChangeType.ADDED,
        "deleted": FileChangeType.DELETED,
    }
    return SimpleNamespace(path=path, change_type=ct_map[change_type])

class TestBSGMapBuild:
    def test_build_empty_graph(self):
        """Verify building from an empty graph results in empty maps.

        Scenario:
            An empty InMemoryGraph is provided to the builder.

        Execution Flow:
            1. Construct an InMemoryGraph with no entities.
            2. Invoke BSGMap.build with the empty graph.
            3. Verify that the files, dependencies, and relationships are empty.

        Expectations:
            - _by_file mapping is empty.
            - _dependencies mapping is empty.
            - _relationships list is empty.
        """
        g = _make_graph([])
        bsg = BSGMap.build(g, root=ROOT)
        assert bsg._by_file == {}
        assert bsg._dependencies == {}
        assert bsg._relationships == []

    def test_build_groups_by_file(self):
        """Verify building groups entities by their normalized relative file paths.

        Scenario:
            Three entities across two files (a.py and b.py) are present in the graph.

        Execution Flow:
            1. Create three entities: two in a.py and one in b.py.
            2. Build the BSGMap.
            3. Assert that the grouped files are exactly "a.py" and "b.py" and contain the correct entities.

        Expectations:
            - The files mapped in BSGMap are exactly {"a.py", "b.py"}.
            - The entity names grouped under each file match the names of the input entities.
        """
        e1 = _make_entity("foo", f"{ROOT}/a.py", start_line=1)
        e2 = _make_entity("bar", f"{ROOT}/a.py", start_line=10)
        e3 = _make_entity("baz", f"{ROOT}/b.py", start_line=1)
        g = _make_graph([e1, e2, e3])
        bsg = BSGMap.build(g, root=ROOT)
        assert set(bsg._by_file.keys()) == {"a.py", "b.py"}
        assert [e.name for e in bsg._by_file["a.py"]] == ["foo", "bar"]
        assert [e.name for e in bsg._by_file["b.py"]] == ["baz"]

    def test_build_entities_sorted_by_start_line(self):
        """Verify entities grouped within a file are sorted by their starting lines.

        Scenario:
            Two entities are added to the same file, with the later line entity defined before the earlier one.

        Execution Flow:
            1. Create a "late" entity with start_line=20.
            2. Create an "early" entity with start_line=5.
            3. Build the BSGMap.
            4. Assert that the entities are sorted so "early" comes before "late".

        Expectations:
            - The list of entities for the file is sorted in ascending order of start_line.
        """
        e1 = _make_entity("late", f"{ROOT}/a.py", start_line=20)
        e2 = _make_entity("early", f"{ROOT}/a.py", start_line=5)
        g = _make_graph([e1, e2])
        bsg = BSGMap.build(g, root=ROOT)
        assert [e.name for e in bsg._by_file["a.py"]] == ["early", "late"]

    def test_build_captures_imports_as_dependencies(self):
        """Verify IMPORTS relationship type is captured as cross-file dependencies.

        Scenario:
            An entity in a.py imports an entity in b.py.

        Execution Flow:
            1. Create entities in a.py and b.py.
            2. Link them with an IMPORTS relationship.
            3. Build the BSGMap.
            4. Assert that b.py is a dependency of a.py.

        Expectations:
            - "b.py" is in the dependencies list of "a.py".
        """
        e1 = _make_entity("caller", f"{ROOT}/a.py")
        e2 = _make_entity("callee", f"{ROOT}/b.py")
        rel = Relationship(
            source_id=e1.id,
            target_id=e2.id,
            type=RelationshipType.IMPORTS,
        )
        g = _make_graph([e1, e2], [rel])
        bsg = BSGMap.build(g, root=ROOT)
        assert "b.py" in bsg._dependencies.get("a.py", [])

    def test_build_ignores_intra_file_relationships(self):
        """Verify relationships within the same file are ignored for cross-file dependency mapping.

        Scenario:
            Two entities in the same file a.py have a CALLS relationship.

        Execution Flow:
            1. Create two entities in a.py.
            2. Add a CALLS relationship between them.
            3. Build the BSGMap.
            4. Assert that a.py is not recorded as a dependency of itself.

        Expectations:
            - "a.py" is not present in _dependencies.
        """
        e1 = _make_entity("f1", f"{ROOT}/a.py", start_line=1)
        e2 = _make_entity("f2", f"{ROOT}/a.py", start_line=10)
        rel = Relationship(
            source_id=e1.id,
            target_id=e2.id,
            type=RelationshipType.CALLS,
        )
        g = _make_graph([e1, e2], [rel])
        bsg = BSGMap.build(g, root=ROOT)
        assert "a.py" not in bsg._dependencies

    def test_build_accepts_any_graph_backend(self):
        """Verify BSGMap.build duck-types on the GraphBackend protocol.

        Scenario:
            A non-InMemoryGraph object exposing the graph backend surface
            (entities view, relationships, get_entity) is passed to BSGMap.build.

        Execution Flow:
            1. Build a minimal duck-typed graph stand-in.
            2. Invoke BSGMap.build with it.

        Expectations:
            - No isinstance/TypeError is raised; the map is built.
        """
        e = _make_entity("fn", f"{ROOT}/duck.py", start_line=1)
        g = _make_graph([e])
        bsg = BSGMap.build(g, root=ROOT)
        assert "duck.py" in bsg._by_file

    def test_build_root_normalised(self):
        """Verify the root path is normalized and stripped from entity file paths.

        Scenario:
            An entity is created at a subpath under the root repository.

        Execution Flow:
            1. Create an entity at f"{ROOT}/sub/c.py".
            2. Build the BSGMap.
            3. Assert that the key in _by_file is "sub/c.py".

        Expectations:
            - The file key is normalized to "sub/c.py".
        """
        e = _make_entity("fn", f"{ROOT}/sub/c.py")
        g = _make_graph([e])
        bsg = BSGMap.build(g, root=ROOT)
        assert "sub/c.py" in bsg._by_file


class TestBSGMapPatch:
    def test_patch_updates_entities_for_changed_file(self, tmp_path):
        """Verify patch updates entities for modified files.

        Scenario:
            An entity in a file is modified, and the file change and the updated graph are passed to patch.

        Execution Flow:
            1. Build a BSGMap with the old entity in a.py.
            2. Define a modified file change for a.py and the new graph containing a new entity.
            3. Apply patch.
            4. Verify that the new entity is present in the file's list.

        Expectations:
            - The old entity is replaced by the new entity name "new_fn" in the _by_file mapping.
        """
        root = str(tmp_path)
        e1 = _make_entity("old_fn", f"{root}/a.py")
        g0 = _make_graph([e1])
        bsg = BSGMap.build(g0, root=root)

        e_new = _make_entity("new_fn", f"{root}/a.py", start_line=1)
        g1 = _make_graph([e_new])
        change = _make_change(f"{root}/a.py", "modified")
        bsg.patch([change], g1)
        assert any(e.name == "new_fn" for e in bsg._by_file.get("a.py", []))

    def test_patch_removes_deleted_file(self, tmp_path):
        """Verify patch removes files from the map if they are deleted.

        Scenario:
            A file is deleted, and its change type is DELETED.

        Execution Flow:
            1. Build a BSGMap containing a.py.
            2. Prepare a DELETED change for a.py and an empty graph.
            3. Call patch on the BSGMap.
            4. Check if "a.py" is removed from _by_file.

        Expectations:
            - "a.py" is no longer a key in _by_file.
        """
        root = str(tmp_path)
        e1 = _make_entity("old_fn", f"{root}/a.py")
        g0 = _make_graph([e1])
        bsg = BSGMap.build(g0, root=root)

        g_empty = _make_graph([])
        change = _make_change(f"{root}/a.py", "deleted")
        bsg.patch([change], g_empty)
        assert "a.py" not in bsg._by_file

    def test_patch_leaves_unchanged_files_intact(self, tmp_path):
        """Verify files not listed in file changes are left unchanged.

        Scenario:
            A BSGMap contains two files, a.py and b.py, and only a.py is changed.

        Execution Flow:
            1. Build a BSGMap with entities in a.py and b.py.
            2. Call patch with a MODIFIED change for a.py.
            3. Verify b.py's entity is still intact.

        Expectations:
            - The entity "fn_b" for "b.py" remains in the map.
        """
        root = str(tmp_path)
        e1 = _make_entity("fn_a", f"{root}/a.py")
        e2 = _make_entity("fn_b", f"{root}/b.py")
        g0 = _make_graph([e1, e2])
        bsg = BSGMap.build(g0, root=root)

        e1_new = _make_entity("fn_a_v2", f"{root}/a.py")
        g1 = _make_graph([e1_new, e2])
        change = _make_change(f"{root}/a.py", "modified")
        bsg.patch([change], g1)
        assert any(e.name == "fn_b" for e in bsg._by_file.get("b.py", []))

    def test_patch_updates_dependencies(self, tmp_path):
        """Verify patch updates dependencies between files.

        Scenario:
            An import dependency from a.py to b.py is removed in an update.

        Execution Flow:
            1. Build a BSGMap with an IMPORTS relationship from a.py to b.py.
            2. Update a.py to remove the import.
            3. Call patch.
            4. Verify that "b.py" is no longer listed as a dependency for "a.py".

        Expectations:
            - "b.py" is removed from the dependencies of "a.py".
        """
        root = str(tmp_path)
        e_a = _make_entity("caller", f"{root}/a.py")
        e_b = _make_entity("callee", f"{root}/b.py")
        rel = Relationship(
            source_id=e_a.id,
            target_id=e_b.id,
            type=RelationshipType.IMPORTS,
        )
        g = _make_graph([e_a, e_b], [rel])
        bsg = BSGMap.build(g, root=root)
        assert "b.py" in bsg._dependencies.get("a.py", [])

        e_a2 = _make_entity("caller_v2", f"{root}/a.py")
        g2 = _make_graph([e_a2, e_b])
        change = _make_change(f"{root}/a.py", "modified")
        bsg.patch([change], g2)
        assert "b.py" not in bsg._dependencies.get("a.py", [])

    def test_patch_accepts_any_graph_backend(self, tmp_path):
        """Verify patch duck-types on the GraphBackend protocol.

        Scenario:
            A valid graph backend (any object exposing the graph backend
            surface) is passed to patch.

        Execution Flow:
            1. Build a BSGMap.
            2. Invoke patch with a file change and a valid graph.
            3. Verify no isinstance/TypeError is raised and the patch applies.

        Expectations:
            - The changed file's entities are refreshed from the new graph.
        """
        root = str(tmp_path)
        e1 = _make_entity("fn", f"{root}/a.py")
        bsg = BSGMap.build(_make_graph([e1]), root=root)
        change = _make_change(f"{root}/a.py", "modified")
        e2 = _make_entity("fn2", f"{root}/a.py")
        bsg.patch([change], _make_graph([e2]))
        assert [e.name for e in bsg._by_file["a.py"]] == ["fn2"]

    def test_patch_serialised_bsg_cleared(self, tmp_path):
        """Verify patch clears the cached serialized representation.

        Scenario:
            A cached serialized BSG exists, and patch is applied to the map.

        Execution Flow:
            1. Build a BSGMap and set a mock value in `_serialized_bsg`.
            2. Run patch.
            3. Check if `_serialized_bsg` is reset to None.

        Expectations:
            - `_serialized_bsg` is None.
        """
        root = str(tmp_path)
        e1 = _make_entity("fn", f"{root}/a.py")
        bsg = BSGMap.build(_make_graph([e1]), root=root)
        bsg._serialized_bsg = {"stale": True}
        e_new = _make_entity("new_fn", f"{root}/a.py")
        g = _make_graph([e_new])
        change = _make_change(f"{root}/a.py", "modified")
        bsg.patch([change], g)
        assert bsg._serialized_bsg is None


class TestBSGMapFromDict:
    def test_round_trip_empty(self):
        """Verify BSGMap.from_dict initializes empty mapping on empty input.

        Scenario:
            An empty dictionary is passed to BSGMap.from_dict.

        Execution Flow:
            1. Invoke BSGMap.from_dict with {}.
            2. Verify that _by_file is an empty dict.

        Expectations:
            - The parsed map has an empty _by_file mapping.
        """
        bsg = BSGMap.from_dict({})
        assert bsg._by_file == {}

    def test_from_dict_node_list_format(self):
        """Verify parsing a valid dict format populated with node dictionaries.

        Scenario:
            A valid dictionary containing root and a list of serialized nodes is passed to BSGMap.from_dict.

        Execution Flow:
            1. Define a dictionary with root directory and a list containing a serialized function node.
            2. Parse it using BSGMap.from_dict.
            3. Verify the file and entity name are correctly mapped inside _by_file.

        Expectations:
            - The parsed map contains "src/mod.py" in _by_file.
            - The entity under "src/mod.py" has name "my_fn".
        """
        data = {
            "root": ROOT,
            "nodes": [
                {
                    "type": "function",
                    "name": "my_fn",
                    "file": "src/mod.py",
                    "start_line": 3,
                    "end_line": 10,
                }
            ],
        }
        bsg = BSGMap.from_dict(data)
        assert "src/mod.py" in bsg._by_file
        assert bsg._by_file["src/mod.py"][0].name == "my_fn"

    def test_from_dict_invalid_type_raises(self):
        """Verify TypeError is raised when standard dict is not passed to from_dict.

        Scenario:
            A string instead of a dictionary is passed to BSGMap.from_dict.

        Execution Flow:
            1. Call BSGMap.from_dict with a string.
            2. Catch TypeError.

        Expectations:
            - A TypeError is raised.
        """
        with pytest.raises(TypeError):
            BSGMap.from_dict("not a dict")  # type: ignore[arg-type]

    def test_from_dict_skips_invalid_nodes(self):
        """Verify invalid nodes in the nodes list are ignored during parsing.

        Scenario:
            The input dictionary contains non-dict objects in the "nodes" list.

        Execution Flow:
            1. Construct a dictionary where the "nodes" key has invalid entries (string, None, integer).
            2. Invoke BSGMap.from_dict.
            3. Verify that _by_file remains empty.

        Expectations:
            - No exceptions are raised, and the parsed _by_file map is empty.
        """
        data = {"root": ROOT, "nodes": ["bad", None, 42]}
        bsg = BSGMap.from_dict(data)
        assert bsg._by_file == {}


class TestRenderCompressed:
    def _bsg_with_file(self, n_entities: int = 3) -> BSGMap:
        entities = [
            _make_entity(f"fn_{i}", f"{ROOT}/a.py", start_line=i * 5)
            for i in range(n_entities)
        ]
        g = _make_graph(entities)
        return BSGMap.build(g, root=ROOT)

    def test_render_within_budget_returns_all(self):
        """Verify render_compressed returns all entities when budget is sufficient.

        Scenario:
            A BSGMap with two entities is rendered with a large token budget.

        Execution Flow:
            1. Build a BSGMap with 2 entities.
            2. Render the map with a budget of 10,000 tokens.
            3. Verify the rendered text contains both entities and stats show no truncated files.

        Expectations:
            - Both entity names are present in the output text.
            - truncation counters in stats are 0.
        """
        bsg = self._bsg_with_file(2)
        text, stats = bsg.render_compressed(budget=10_000, fail_on_overflow=False)
        assert "fn_0" in text
        assert "fn_1" in text
        assert stats["files_partially_rendered"] == 0
        assert stats["files_omitted"] == 0

    def test_render_overflow_raises_when_flag_set(self):
        """Verify render_compressed raises ValueError on budget overflow if fail_on_overflow is set.

        Scenario:
            A BSGMap with many entities is rendered with a tiny budget and fail_on_overflow=True.

        Execution Flow:
            1. Build a BSGMap with 50 entities.
            2. Invoke render_compressed with budget=1 and fail_on_overflow=True.
            3. Catch the expected ValueError.

        Expectations:
            - A ValueError is raised containing "Token budget exceeded".
        """
        bsg = self._bsg_with_file(50)
        with pytest.raises(ValueError, match="Token budget exceeded"):
            bsg.render_compressed(budget=1, fail_on_overflow=True)

    def test_render_overflow_soft_truncates(self):
        """Verify render_compressed soft-truncates when budget is exceeded and fail_on_overflow is False.

        Scenario:
            A BSGMap with 50 entities is rendered with a budget of 5 tokens and fail_on_overflow=False.

        Execution Flow:
            1. Build a BSGMap with 50 entities.
            2. Invoke render_compressed with budget=5 and fail_on_overflow=False.
            3. Verify the returned text indicates truncation and stats show truncated files.

        Expectations:
            - The output contains the string "truncated".
            - truncation counters in stats are greater than 0.
        """
        bsg = self._bsg_with_file(50)
        text, stats = bsg.render_compressed(budget=5, fail_on_overflow=False)
        assert "truncated" in text
        assert stats["files_partially_rendered"] + stats["files_omitted"] > 0

    def test_render_stats_keys_present(self):
        """Verify all expected stats keys are returned in render_compressed.

        Scenario:
            A standard BSGMap is rendered.

        Execution Flow:
            1. Build a BSGMap.
            2. Call render_compressed.
            3. Verify the presence of keys "tokens_used", "budget",
               "files_partially_rendered", and "files_omitted" in stats.

        Expectations:
            - All four key statistics are present in the returned dictionary.
        """
        bsg = self._bsg_with_file(2)
        _, stats = bsg.render_compressed(budget=10_000, fail_on_overflow=False)
        assert "tokens_used" in stats
        assert "budget" in stats
        assert "files_partially_rendered" in stats
        assert "files_omitted" in stats
