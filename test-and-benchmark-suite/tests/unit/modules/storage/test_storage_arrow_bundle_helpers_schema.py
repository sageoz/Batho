"""Unit coverage for arrow bundle payload minification and scratch rows."""

from __future__ import annotations

from batho.modules.storage.arrow_bundle import helpers as helpers_mod


def test_entity_minify_expand_roundtrip_and_extras() -> None:
    entity = {
        "id": "e1",
        "entity_type": "FUNCTION",
        "name": "fn",
        "file": "a.py",
        "start_line": 1,
        "end_line": 2,
        "signature": "def fn()",
        "parent_id": "p1",
        "content_hash": "hash",
        "ast_node_type": "function_definition",
        "start_byte": 0,
        "end_byte": 10,
        "raw_content": "def fn(): pass",
        "raw_bytes": b"raw",
        "children_order": ["c1"],
        "metadata": {"k": "v"},
        "syntax_glue": {"leading_whitespace": " ", "trailing_whitespace": "\n"},
        "extra": "kept",
    }
    mini = helpers_mod._minify_entity(entity)
    assert mini["ty"] == "FUNCTION"
    assert mini["sg"] == {"lw": " ", "tw": "\n"}
    expanded = helpers_mod._expand_entity(mini)
    assert expanded["entity_type"] == "FUNCTION"
    assert expanded["type"] == "FUNCTION"
    assert expanded["syntax_glue"] == {"leading_whitespace": " ", "trailing_whitespace": "\n"}
    assert expanded["leading_whitespace"] == " "
    assert expanded["trailing_whitespace"] == "\n"
    assert "extra" not in mini
    assert helpers_mod._expand_entity({"id": "e", "future": 1})["future"] == 1
    assert helpers_mod._expand_entity({}) == {}
    assert "syntax_glue" not in helpers_mod._expand_entity({"sg": {}})
    assert helpers_mod._expand_entity({"sg": {"lw": " ", "tw": ""}})["syntax_glue"] == {
        "leading_whitespace": " ",
        "trailing_whitespace": "",
    }


def test_relationship_minify_expand_variants() -> None:
    rel = {
        "relationship_id": "r1",
        "relationship_type": "CALLS",
        "source_id": "a",
        "target_id": "b",
        "roles": 8,
        "confidence": 0.9,
        "reference_start_byte": 1,
        "reference_end_byte": 2,
        "definition_start_byte": 3,
        "definition_end_byte": 4,
        "metadata": {"m": 1},
        "extra_rel": "kept",
    }
    mini = helpers_mod._minify_relationship(rel)
    assert mini["id"] == "r1"
    assert mini["rt"] == "CALLS"
    expanded = helpers_mod._expand_relationship(mini)
    assert expanded["id"] == "r1"
    assert expanded["relationship_id"] == "r1"
    assert expanded["type"] == "CALLS"
    assert expanded["relationship_type"] == "CALLS"
    assert "extra_rel" not in mini
    assert helpers_mod._expand_relationship({"id": "r", "future": 2})["future"] == 2
    assert helpers_mod._expand_relationship({}) == {}
    # explicit id + relationship_type take precedence in expansion
    assert helpers_mod._expand_relationship({"id": "x"})["relationship_id"] == "x"
    assert helpers_mod._minify_relationship({"relationship_id": "y"})["id"] == "y"


def test_graph_payload_roundtrip_and_empty() -> None:
    mini = helpers_mod._minify_graph_payload(
        {
            "entities": [{"id": "e", "type": "CLASS", "name": "C"}],
            "relationships": [{"id": "r", "type": "CALLS", "source_id": "e", "target_id": "e"}],
        }
    )
    expanded = helpers_mod.expand_graph_payload(mini)
    assert expanded["entities"][0]["entity_type"] == "CLASS"
    assert expanded["relationships"][0]["type"] == "CALLS"
    assert helpers_mod._minify_graph_payload({}) == {}
    assert helpers_mod.expand_graph_payload({}) == {
        "entities": [],
        "relationships": [],
    }


def test_extract_name_from_entity_id() -> None:
    assert helpers_mod._extract_name_from_entity_id("pkg/f.py#fn().") == "fn"
    assert helpers_mod._extract_name_from_entity_id("pkg/f.py#") == "f.py#"
    assert helpers_mod._extract_name_from_entity_id("pkg/f.py/name") == "name"
    assert helpers_mod._extract_name_from_entity_id("bare") == "bare"


class _RecorderStore:
    def __init__(self):
        self.entities = []
        self.relationships = []
        self.dangling = []
        self.keys = {
            "e1": 101,
            "stub-eid": 102,
            "external:mod": 103,
            "src": 201,
            "tgt": 202,
            "id:file:f.py": 301,
        }

    def bulk_get_or_create_entity_keys(self, ids):
        return {i: self.keys[i] for i in ids if i in self.keys}

    def append_entities(self, rows):
        self.entities.extend(rows)

    def append_relationships(self, rows):
        self.relationships.extend(rows)

    def append_dangling(self, rows):
        self.dangling.extend(rows)


def test_accumulate_scratch_rows_all_branches() -> None:
    store = _RecorderStore()
    delta = _RecorderStore()
    agent_view = {
        "entities": [
            {"id": "e1", "name": "fn", "type": "FUNCTION", "start_line": 2},
            {"id": "stub-eid", "name": "missing", "type": "unresolved"},
            {"id": "no-key", "name": "lost", "type": "FUNCTION"},
            {"name": "no-id", "type": "FUNCTION"},
            {"id": "e-type-missing", "name": "notype"},
        ]
    }
    relationships = [
        {"source_id": "e1", "target_id": "external:mod", "type": "IMPORTS", "metadata": {"k": 1}},
        {"source_id": "e1", "target_id": "stub-eid", "type": "CALLS"},
        {"source_id": "e1", "target_id": "not-in-batch/path/to/target.py#Sym().", "type": "READS"},
        {"source_id": "e1", "target_id": "tgt", "type": "CALLS"},
        {"source_id": "missing-source", "target_id": "tgt", "type": "CALLS"},
        {"source_id": "e1", "type": "CALLS"},
    ]
    helpers_mod.accumulate_scratch_rows(
        store=store,
        run_internal_id=7,
        file_path="a.py",
        agent_view_data=agent_view,
        relationships_data=relationships,
        entity_ids_in_batch={"e1", "tgt"},
        delta_store=delta,
    )
    assert len(store.entities) == len(delta.entities) == 2
    assert store.entities[0][0] == 101
    assert len(store.relationships) == len(delta.relationships) == 2
    assert store.relationships[0][2] == "IMPORTS"
    assert store.relationships[1][2] == "CALLS"
    assert len(store.dangling) == len(delta.dangling) == 2
    assert store.dangling[0][1] == "missing"
    assert store.dangling[1][1] == "Sym"

    # no rows appended when only invalid entries are passed
    empty_store = _RecorderStore()
    helpers_mod.accumulate_scratch_rows(
        store=empty_store,
        run_internal_id=1,
        file_path="a.py",
        agent_view_data={"entities": [{"name": "x"}]},
        relationships_data=[{"source_id": "src"}],
        entity_ids_in_batch=set(),
    )
    assert empty_store.entities == []
    assert empty_store.relationships == []
    assert empty_store.dangling == []
