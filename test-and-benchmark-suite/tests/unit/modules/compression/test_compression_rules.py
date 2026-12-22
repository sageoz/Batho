"""tests/unit/modules/compression/test_compression_rules.py — behaviour-split from tests/unit/modules/compression/test_compression_rules.py."""

from __future__ import annotations

import threading

from pathlib import Path

from types import SimpleNamespace

import pytest

from batho_plugin.rule_engine import (
    MetadataCondition,
    RuleActions,
    RuleDefinition,
    RuleMatch,
    WhenClause,
    _apply_rule_actions,
    _detect_rule_conflicts,
    _get_plugin_validator,
    _is_safe_regex,
    apply_bsg_rules_to_entities,
    apply_rule_plugins,
    load_effective_rules,
)

from batho.core.schemas import Entity, EntityType, Relationship, RelationshipType

from batho.modules.graph.builder.codegraph import InMemoryGraph

def _entity(
    name: str,
    file: str = "/repo/src/mod.py",
    etype: EntityType = EntityType.FUNCTION,
    metadata: dict | None = None,
) -> Entity:
    return Entity(
        type=etype,
        name=name,
        file=file,
        start_line=1,
        end_line=5,
        metadata=metadata or {},
    )

def _rule(
    name: str = "test_rule",
    entity_types: tuple[str, ...] = (),
    name_patterns: tuple[str, ...] = (),
    file_patterns: tuple[str, ...] = (),
    metadata_out: dict | None = None,
    add_usn_tags: tuple[str, ...] = (),
    derive_scope_tier: bool = False,
    derive_service_tag: bool = False,
    detect_framework: dict | None = None,
    truncate_docstring: bool = False,
    max_docstring_length: int = 150,
    when: WhenClause | None = None,
    priority: int = 0,
) -> RuleDefinition:
    return RuleDefinition(
        rule_id=name,
        name=name,
        description="",
        severity="warning",
        priority=priority,
        enabled=True,
        plugin="test_plugin",
        match=RuleMatch(
            entity_types=entity_types,
            name_patterns=name_patterns,
            file_patterns=file_patterns,
        ),
        actions=RuleActions(
            metadata=metadata_out or {},
            add_usn_tags=add_usn_tags,
            derive_scope_tier=derive_scope_tier,
            derive_service_tag=derive_service_tag,
            detect_framework=detect_framework or {},
            truncate_docstring=truncate_docstring,
            max_docstring_length=max_docstring_length,
            when=when or WhenClause(),
        ),
    )

ROOT = Path("/repo")

class TestApplyRuleActions:
    def test_sets_metadata_key(self):
        """Verify _apply_rule_actions sets metadata key as specified by rule definition.

        Scenario:
            An entity lacks a metadata key, and a rule defines a metadata output for it.

        Execution Flow:
            1. Create a rule that outputs {"bsg.category": "SOURCE"}.
            2. Call _apply_rule_actions on an entity with empty metadata.
            3. Verify the returned flag changed is True.
            4. Verify the metadata now has "bsg.category" equal to "SOURCE".

        Expectations:
            - The returned changed boolean is True.
            - The metadata dictionary contains {"bsg.category": "SOURCE"}.
        """
        rule = _rule(metadata_out={"bsg.category": "SOURCE"})
        e = _entity("fn")
        meta: dict = {}
        cache: dict = {}
        changed, _ = _apply_rule_actions(rule, e, "src/mod.py", meta, cache)
        assert changed
        assert meta["bsg.category"] == "SOURCE"

    def test_no_change_when_value_already_set(self):
        """Verify _apply_rule_actions does not report a change when metadata already matches.

        Scenario:
            An entity already contains the metadata key and value matching the rule action.

        Execution Flow:
            1. Create a rule outputting {"bsg.category": "SOURCE"}.
            2. Set the entity's metadata to already contain {"bsg.category": "SOURCE"}.
            3. Invoke _apply_rule_actions.
            4. Assert that the changed boolean returned is False.

        Expectations:
            - The changed boolean returned is False.
        """
        rule = _rule(metadata_out={"bsg.category": "SOURCE"})
        e = _entity("fn")
        meta = {"bsg.category": "SOURCE"}
        cache: dict = {}
        changed, _ = _apply_rule_actions(rule, e, "src/mod.py", meta, cache)
        assert not changed

    def test_add_usn_tags_merges(self):
        """Verify add_usn_tags merges new tags into existing bsg.usn tags.

        Scenario:
            An entity has an existing list of bsg.usn tags, and a rule specifies adding a new tag.

        Execution Flow:
            1. Construct a rule specifying add_usn_tags=("ApiBoundary",).
            2. Initialize an entity with existing tag ["AuthMiddleware"].
            3. Invoke _apply_rule_actions.
            4. Verify both tags exist in metadata["bsg.usn"] and "apiboundary" is returned in tags list.

        Expectations:
            - Changed is True.
            - Both "ApiBoundary" and "AuthMiddleware" are inside the updated metadata list.
            - The returned tag list contains "apiboundary".
        """
        rule = _rule(add_usn_tags=("ApiBoundary",))
        e = _entity("fn", metadata={"bsg.usn": ["AuthMiddleware"]})
        meta = dict(e.metadata)
        cache: dict = {}
        changed, tags = _apply_rule_actions(rule, e, "src/mod.py", meta, cache)
        assert changed
        assert "ApiBoundary" in meta["bsg.usn"]
        assert "AuthMiddleware" in meta["bsg.usn"]
        assert "apiboundary" in tags

    def test_add_usn_tags_idempotent(self):
        """Verify add_usn_tags is idempotent and reports no change if tag is already present.

        Scenario:
            The entity's metadata already has the tag that the rule wants to add.

        Execution Flow:
            1. Construct a rule adding "ApiBoundary".
            2. Pass an entity already containing "ApiBoundary" in its "bsg.usn" metadata.
            3. Call _apply_rule_actions.
            4. Verify the changed flag is False.

        Expectations:
            - The changed boolean returned is False.
        """
        rule = _rule(add_usn_tags=("ApiBoundary",))
        e = _entity("fn", metadata={"bsg.usn": ["ApiBoundary"]})
        meta = dict(e.metadata)
        cache: dict = {}
        changed, _ = _apply_rule_actions(rule, e, "src/mod.py", meta, cache)
        assert not changed

    def test_truncate_docstring(self):
        """Verify docstrings are truncated if truncate_docstring is enabled.

        Scenario:
            An entity has a long docstring, and the rule specifies truncating to 10 characters.

        Execution Flow:
            1. Construct a rule with truncate_docstring=True and max_docstring_length=10.
            2. Construct an entity with a docstring of length 50.
            3. Call _apply_rule_actions.
            4. Verify the resulting docstring is truncated and appended with "...".

        Expectations:
            - Changed is True.
            - The length of the modified docstring is exactly 13 characters.
        """
        rule = _rule(truncate_docstring=True, max_docstring_length=10)
        e = _entity("fn", metadata={"docstring": "A" * 50})
        meta = dict(e.metadata)
        cache: dict = {}
        changed, _ = _apply_rule_actions(rule, e, "src/mod.py", meta, cache)
        assert changed
        assert len(meta["docstring"]) == 13  # 10 chars + "..."

    def test_truncate_docstring_no_op_when_short(self):
        """Verify docstring is not truncated if its length is below the maximum limit.

        Scenario:
            An entity has a short docstring, and the rule specifies a larger max_docstring_length.

        Execution Flow:
            1. Construct a rule with truncate_docstring=True and max_docstring_length=100.
            2. Construct an entity with a short docstring "Short.".
            3. Call _apply_rule_actions.
            4. Verify changed flag is False.

        Expectations:
            - Changed is False.
        """
        rule = _rule(truncate_docstring=True, max_docstring_length=100)
        e = _entity("fn", metadata={"docstring": "Short."})
        meta = dict(e.metadata)
        cache: dict = {}
        changed, _ = _apply_rule_actions(rule, e, "src/mod.py", meta, cache)
        assert not changed

    def test_detect_framework_sets_framework(self):
        """Verify detect_framework adds new frameworks and languages to metadata.

        Scenario:
            An entity is matched by a rule containing detect_framework configuration.

        Execution Flow:
            1. Create a rule with detect_framework setting Django framework and python language.
            2. Invoke _apply_rule_actions on an entity.
            3. Assert that framework list contains "Django" and language is set to "python".

        Expectations:
            - Changed is True.
            - "Django" in metadata["bsg.frameworks"].
            - "python" in metadata["bsg.language"].
        """
        rule = _rule(detect_framework={"framework": "Django", "language": "python"})
        e = _entity("fn")
        meta: dict = {}
        cache: dict = {}
        changed, _ = _apply_rule_actions(rule, e, "src/mod.py", meta, cache)
        assert changed
        assert "Django" in meta.get("bsg.frameworks", [])
        assert meta.get("bsg.language") == "python"

    def test_detect_framework_language_not_updated_when_framework_already_present(self):
        """Verify language is not updated when the framework is already present in metadata.

        Scenario:
            The entity's metadata already has the framework "Django" listed.

        Execution Flow:
            1. Create a rule configuring "Django" framework.
            2. Provide metadata already containing "Django".
            3. Call _apply_rule_actions.
            4. Verify changed is False.

        Expectations:
            - Changed is False.
        """
        rule = _rule(detect_framework={"framework": "Django", "language": "python"})
        e = _entity("fn")
        meta = {"bsg.frameworks": ["Django"], "bsg.language": "python"}
        cache: dict = {}
        changed, _ = _apply_rule_actions(rule, e, "src/mod.py", meta, cache)
        assert not changed

    def test_derive_scope_tier_function(self):
        """Verify derive_scope_tier determines scope tier for functions.

        Scenario:
            A rule specifies derive_scope_tier=True for a standard function.

        Execution Flow:
            1. Create a rule with derive_scope_tier=True.
            2. Call _apply_rule_actions.
            3. Check if "bsg.scope_tier" key is added to metadata.

        Expectations:
            - The "bsg.scope_tier" key is present in the updated metadata dictionary.
        """
        rule = _rule(derive_scope_tier=True)
        e = _entity("fn")
        meta: dict = {}
        cache: dict = {}
        _apply_rule_actions(rule, e, "src/mod.py", meta, cache)
        assert "bsg.scope_tier" in meta

    def test_derive_service_tag_services_path(self):
        """Verify derive_service_tag extracts service name from services directory structure path.

        Scenario:
            An entity is located inside "/repo/services/auth/handler.py".

        Execution Flow:
            1. Construct a rule with derive_service_tag=True.
            2. Invoke _apply_rule_actions with file path "services/auth/handler.py".
            3. Verify the extracted service tag.

        Expectations:
            - The metadata field "bsg.service_tag" is set to "auth".
        """
        rule = _rule(derive_service_tag=True)
        e = _entity("fn", file="/repo/services/auth/handler.py")
        meta: dict = {}
        cache: dict = {}
        _apply_rule_actions(rule, e, "services/auth/handler.py", meta, cache)
        assert meta.get("bsg.service_tag") == "auth"


class TestApplyBsgRulesToEntities:
    def test_applies_rule_to_matching_entity(self):
        """Verify rules are applied to entities that match the target entity type.

        Scenario:
            An entity of type function is checked against a rule matching "function" type.

        Execution Flow:
            1. Create a rule matching "function" entity type and setting a metadata tag.
            2. Define a function entity.
            3. Apply rules to the entity using apply_bsg_rules_to_entities.
            4. Verify the metadata tag is set on the returned entity.

        Expectations:
            - The entity is updated with "bsg.tagged" set to "yes".
        """
        rule = _rule(
            entity_types=("function",),
            metadata_out={"bsg.tagged": "yes"},
        )
        e = _entity("my_fn")
        updated, _ = apply_bsg_rules_to_entities(
            entities=[e],
            relationships=[],
            rules=[rule],
            root_path=str(ROOT),
            file_path=e.file,
        )
        assert updated[0].metadata.get("bsg.tagged") == "yes"

    def test_does_not_apply_rule_to_non_matching_type(self):
        """Verify rules are not applied if entity type does not match rule matches.

        Scenario:
            A rule matching "class" is evaluated against a "function" entity type.

        Execution Flow:
            1. Define a rule matching only "class" entity types.
            2. Initialize an entity with type FUNCTION.
            3. Run apply_bsg_rules_to_entities.
            4. Verify the metadata tag is not set.

        Expectations:
            - The entity's metadata for "bsg.tagged" is None.
        """
        rule = _rule(entity_types=("class",), metadata_out={"bsg.tagged": "yes"})
        e = _entity("fn", etype=EntityType.FUNCTION)
        updated, _ = apply_bsg_rules_to_entities(
            entities=[e],
            relationships=[],
            rules=[rule],
            root_path=str(ROOT),
            file_path=e.file,
        )
        assert updated[0].metadata.get("bsg.tagged") is None

    def test_skips_bidirectional_rules(self):
        """Verify bidirectional rules are skipped during single-file local rules evaluation.

        Scenario:
            A rule is defined with bidirectional=True.

        Execution Flow:
            1. Construct a bidirectional rule.
            2. Run apply_bsg_rules_to_entities.
            3. Check if the metadata action has not been applied.

        Expectations:
            - The bidirectional rule actions are not applied; metadata contains no update.
        """
        rule = RuleDefinition(
            rule_id="bidir_rule",
            name="bidir_rule",
            description="",
            severity="warning",
            priority=0,
            enabled=True,
            plugin="test",
            bidirectional=True,
            match=RuleMatch(),
            actions=RuleActions(metadata={"bsg.should_not": "appear"}),
        )
        e = _entity("fn")
        updated, _ = apply_bsg_rules_to_entities(
            entities=[e],
            relationships=[],
            rules=[rule],
            root_path=str(ROOT),
            file_path=e.file,
        )
        assert updated[0].metadata.get("bsg.should_not") is None

    def test_detect_framework_bug(self):
        """Verify language is not overwritten if the framework already existed in metadata.

        Scenario:
            An entity already possesses both the target framework and language metadata.

        Execution Flow:
            1. Initialize an entity with framework "FastAPI" and language "python".
            2. Apply a rule that detects framework "FastAPI".
            3. Check that the framework list and language value remain unmodified.

        Expectations:
            - Language is "python".
            - Frameworks list is ["FastAPI"].
        """
        rule = _rule(detect_framework={"framework": "FastAPI", "language": "python"})
        e = _entity(
            "fn", metadata={"bsg.frameworks": ["FastAPI"], "bsg.language": "python"}
        )
        updated, _ = apply_bsg_rules_to_entities(
            entities=[e],
            relationships=[],
            rules=[rule],
            root_path=str(ROOT),
            file_path=e.file,
        )
        result_meta = updated[0].metadata
        assert result_meta.get("bsg.language") == "python"
        assert result_meta.get("bsg.frameworks") == ["FastAPI"]

    def test_empty_inputs_return_empty(self):
        """Verify apply_bsg_rules_to_entities returns empty lists/dicts on empty inputs.

        Scenario:
            Empty entities and rules lists are provided.

        Execution Flow:
            1. Call apply_bsg_rules_to_entities with empty lists.
            2. Verify both output values are empty.

        Expectations:
            - The returned updated entities list is empty.
            - The returned audit dict is empty.
        """
        result, audit = apply_bsg_rules_to_entities(
            entities=[],
            relationships=[],
            rules=[],
            root_path=str(ROOT),
            file_path="/repo/x.py",
        )
        assert result == []
        assert audit == {}

    def test_when_clause_gates_action(self):
        """Verify when clause gates rule actions based on matching metadata condition.

        Scenario:
            A rule has a when clause requiring "bsg.approved" to exist. Two entities are checked, only one having the key.

        Execution Flow:
            1. Create a rule containing a "when" clause requiring "bsg.approved" to exist.
            2. Create two entities: one without the metadata key, one with.
            3. Apply rules to both entities.
            4. Assert that the rule action was only applied to the second entity.

        Expectations:
            - The entity without the metadata key is unmodified.
            - The entity with the metadata key is modified.
        """
        when = WhenClause(
            all_=(MetadataCondition(key="bsg.approved", operator="exists"),),
        )
        rule = _rule(metadata_out={"bsg.category": "SOURCE"}, when=when)
        e_no_key = _entity("fn_without")
        e_with_key = _entity("fn_with", metadata={"bsg.approved": True})

        updated, _ = apply_bsg_rules_to_entities(
            entities=[e_no_key, e_with_key],
            relationships=[],
            rules=[rule],
            root_path=str(ROOT),
            file_path="/repo/src/mod.py",
        )
        assert updated[0].metadata.get("bsg.category") is None
        assert updated[1].metadata.get("bsg.category") == "SOURCE"


class TestDetectRuleConflicts:
    def test_no_conflict_disjoint_entity_types(self):
        """Verify no conflicts are reported for rules targeting disjoint entity types.

        Scenario:
            Two rules write to the same metadata key, but one targets "function" and the other targets "class".

        Execution Flow:
            1. Define rule 1 for entity_types=("function",) setting key "k".
            2. Define rule 2 for entity_types=("class",) setting key "k".
            3. Detect conflicts using _detect_rule_conflicts.
            4. Verify no conflicts are reported.

        Expectations:
            - The returned conflicts list is empty.
        """
        r1 = _rule("r1", entity_types=("function",), metadata_out={"k": "v1"})
        r2 = _rule("r2", entity_types=("class",), metadata_out={"k": "v2"})
        conflicts = _detect_rule_conflicts([r1, r2])
        assert conflicts == []

    def test_conflict_detected_same_metadata_key(self):
        """Verify a conflict is detected when multiple rules match the same entity/name and write different values to the same metadata key.

        Scenario:
            Two rules match "function" and "get_*" name patterns, but specify different metadata output values for "bsg.category".

        Execution Flow:
            1. Define r1 for function + "get_*" setting "bsg.category" to "A".
            2. Define r2 for function + "get_*" setting "bsg.category" to "B".
            3. Detect conflicts using _detect_rule_conflicts.
            4. Verify that a conflict is reported with "bsg.category" overlapping.

        Expectations:
            - The conflicts list contains at least one conflict item.
            - The conflict overlap contains the conflicting metadata key "bsg.category".
        """
        r1 = _rule(
            "r1",
            entity_types=("function",),
            name_patterns=("get_*",),
            metadata_out={"bsg.category": "A"},
        )
        r2 = _rule(
            "r2",
            entity_types=("function",),
            name_patterns=("get_*",),
            metadata_out={"bsg.category": "B"},
        )
        conflicts = _detect_rule_conflicts([r1, r2])
        assert len(conflicts) >= 1
        assert any("bsg.category" in c["overlap"] for c in conflicts)

    def test_no_conflict_same_value(self):
        """Verify no conflict is reported when overlapping rules set identical values.

        Scenario:
            Two rules overlap on "auth_*" pattern and set "bsg.category" to the same value "SOURCE".

        Execution Flow:
            1. Define r1 setting "bsg.category" to "SOURCE".
            2. Define r2 setting "bsg.category" to "SOURCE".
            3. Run _detect_rule_conflicts.
            4. Verify no conflict is detected.

        Expectations:
            - The returned conflicts list is empty.
        """
        r1 = _rule(
            "r1", name_patterns=("auth_*",), metadata_out={"bsg.category": "SOURCE"}
        )
        r2 = _rule(
            "r2", name_patterns=("auth_*",), metadata_out={"bsg.category": "SOURCE"}
        )
        conflicts = _detect_rule_conflicts([r1, r2])
        assert conflicts == []
