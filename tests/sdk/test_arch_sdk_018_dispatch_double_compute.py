"""ARCH-SDK-018 regression tests: classify-hook dispatch double-compute.

When the extraction inline path already stamped the final classification
metadata, the core classify hooks must only consume the transient hint and
record provenance — never re-run ``classify_marker`` / ``infer_access_type``.
Provenance marks and metadata outputs stay identical, and standalone hook
dispatch (metadata not pre-stamped) still classifies.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from batho_plugin import PluginContext
from batho_plugin.hooks.comment_classify import CommentClassifyHook
from batho_plugin.hooks.property_classify import PropertyClassifyHook


@dataclass
class _Ent:
    metadata: dict = field(default_factory=dict)


def test_arch_sdk_018_hooks_skip_duplicate_recompute_when_inline_stamped(
    monkeypatch,
) -> None:
    import batho_plugin.hooks.comment_classify as cc_mod
    import batho_plugin.hooks.property_classify as pc_mod

    calls = {"classify": 0, "infer": 0}

    def _classify(*args, **kwargs):
        calls["classify"] += 1
        raise AssertionError("classify_marker must not re-run on stamped metadata")

    def _infer(*args, **kwargs):
        calls["infer"] += 1
        raise AssertionError("infer_access_type must not re-run on stamped metadata")

    monkeypatch.setattr(cc_mod, "classify_marker", _classify)
    monkeypatch.setattr(pc_mod, "infer_access_type", _infer)

    comment = _Ent(
        metadata={
            "rationale_kind": "why",
            "marker_comment": True,
            "language": "python",
            "_marker_text": "WHY:",
        }
    )
    prop = _Ent(
        metadata={
            "access_type": "write",
            "_decl_node": object(),
            "_accessor_text": "set",
        }
    )
    ctx = PluginContext(
        file_path="a.py",
        root_path=Path("."),
        language="python",
        tree_root=object(),
        entities=[comment, prop],
    )

    result = CommentClassifyHook().on_comment_classify(ctx)
    assert result.detail["classified"] == 1
    assert calls["classify"] == 0
    assert "_marker_text" not in comment.metadata
    assert comment.metadata == {
        "rationale_kind": "why",
        "marker_comment": True,
        "language": "python",
    }

    prop_result = PropertyClassifyHook().on_property_classify(ctx)
    assert prop_result.detail["classified"] == 1
    assert calls["infer"] == 0
    assert "_decl_node" not in prop.metadata
    assert "_accessor_text" not in prop.metadata
    assert prop.metadata == {"access_type": "write"}

    assert ctx.hook_marks[id(comment)] == {
        CommentClassifyHook.plugin_id
    }
    assert ctx.hook_marks[id(prop)] == {PropertyClassifyHook.plugin_id}


def test_arch_sdk_018_hooks_still_classify_standalone_hints(monkeypatch) -> None:
    import batho_plugin.hooks.comment_classify as cc_mod
    import batho_plugin.hooks.property_classify as pc_mod

    calls = {"classify": 0, "infer": 0}
    real_classify = cc_mod.classify_marker
    real_infer = pc_mod.infer_access_type

    def _classify(*args, **kwargs):
        calls["classify"] += 1
        return real_classify(*args, **kwargs)

    def _infer(*args, **kwargs):
        calls["infer"] += 1
        return real_infer(*args, **kwargs)

    monkeypatch.setattr(cc_mod, "classify_marker", _classify)
    monkeypatch.setattr(pc_mod, "infer_access_type", _infer)

    class _FakeNode:
        parent = None
        type = "property"
        children: list = []

    comment = _Ent(metadata={"_marker_text": "TODO:"})
    prop = _Ent(metadata={"_decl_node": _FakeNode(), "_accessor_text": "set"})
    ctx = PluginContext(
        file_path="a.py",
        root_path=Path("."),
        language="typescript",
        tree_root=object(),
        entities=[comment, prop],
    )

    CommentClassifyHook().on_comment_classify(ctx)
    PropertyClassifyHook().on_property_classify(ctx)

    assert calls == {"classify": 1, "infer": 1}
    assert comment.metadata["rationale_kind"] == "todo"
    assert prop.metadata["access_type"] == "write"
    assert ctx.hook_marks[id(comment)] == {CommentClassifyHook.plugin_id}
    assert ctx.hook_marks[id(prop)] == {PropertyClassifyHook.plugin_id}


def test_arch_sdk_018_extractor_active_host_classifies_once(
    tmp_path: Path, monkeypatch
) -> None:
    """Integration probe against the real extractor + active core host:
    each comment/property classification runs once (inline), not twice."""
    import batho_plugin.hooks as hooks_pkg
    import batho_plugin.hooks.comment_classify as cc_mod
    import batho_plugin.hooks.property_classify as pc_mod
    from batho.core.config.loader import set_active_root
    from batho.modules.extraction.submodules.parser_factory._queries import (
        PYTHON_QUERY,
    )
    from batho.modules.extraction.submodules.parser_factory.factory import (
        create_extractor,
    )
    from batho_plugin import load_host
    from batho_plugin.runtime import set_active_plugin_host

    calls = {"classify": 0, "infer": 0}
    real_classify = cc_mod.classify_marker
    real_infer = pc_mod.infer_access_type

    def _count_classify(*args, **kwargs):
        calls["classify"] += 1
        return real_classify(*args, **kwargs)

    def _count_infer(*args, **kwargs):
        calls["infer"] += 1
        return real_infer(*args, **kwargs)

    monkeypatch.setattr(cc_mod, "classify_marker", _count_classify)
    monkeypatch.setattr(hooks_pkg, "classify_marker", _count_classify)
    monkeypatch.setattr(pc_mod, "infer_access_type", _count_infer)
    monkeypatch.setattr(hooks_pkg, "infer_access_type", _count_infer)

    source = (
        b"class A:\n"
        b"    # WHY: reason\n"
        b"    @property\n"
        b"    def x(self):\n"
        b"        return 1\n"
        b"    @x.setter\n"
        b"    def x(self, v):\n"
        b"        self._x = v\n"
    )
    host = load_host(config={"plugins": {}})
    set_active_root(tmp_path)
    set_active_plugin_host(host)
    try:
        extractor = create_extractor("python", PYTHON_QUERY)
        entities, _rels = extractor.parse_file("test.py", source)
    finally:
        set_active_plugin_host(None)
        set_active_root(None)

    assert calls == {"classify": 1, "infer": 2}, calls
    marks = extractor._last_hook_marks
    assert len(marks) == 3
    mark_values = sorted(tuple(sorted(value)) for value in marks.values())
    assert mark_values == sorted(
        [
            (CommentClassifyHook.plugin_id,),
            (PropertyClassifyHook.plugin_id,),
            (PropertyClassifyHook.plugin_id,),
        ]
    )
    comment_entities = [
        e for e in entities if (e.metadata or {}).get("marker_comment") is True
    ]
    assert len(comment_entities) == 1
    assert comment_entities[0].metadata.get("rationale_kind") == "why"
    prop_entities = [
        e for e in entities if "access_type" in (e.metadata or {})
    ]
    assert sorted(e.metadata["access_type"] for e in prop_entities) == [
        "read",
        "write",
    ]
    for prop_entity in prop_entities:
        assert "_decl_node" not in prop_entity.metadata
        assert "_accessor_text" not in prop_entity.metadata
    assert "_marker_text" not in comment_entities[0].metadata
