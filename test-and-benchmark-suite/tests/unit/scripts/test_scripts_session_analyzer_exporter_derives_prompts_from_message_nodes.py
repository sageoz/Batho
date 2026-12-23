"""tests/unit/scripts/test_scripts_session_analyzer_exporter_derives_prompts_from_message_nodes.py — behaviour-split from tests/unit/scripts/test_scripts_session_analyzer.py."""

from __future__ import annotations

import hashlib

import importlib.util

import json

import sqlite3

from pathlib import Path

from tests.support.paths import REPO_ROOT

import pytest
from tests.unit.scripts.test_scripts_session_analyzer import _detector_kpis
from tests.unit.scripts.test_scripts_session_analyzer import _export_tool_row
from tests.unit.scripts.test_scripts_session_analyzer import _finding
from tests.unit.scripts.test_scripts_session_analyzer import _memory_db
from tests.unit.scripts.test_scripts_session_analyzer import _model
from tests.unit.scripts.test_scripts_session_analyzer import _msg_node
from tests.unit.scripts.test_scripts_session_analyzer import _tool

_SCRIPT_PATH = REPO_ROOT / "scripts" / "analyze_session.py"

_spec = importlib.util.spec_from_file_location("batho_analyze_session", _SCRIPT_PATH)

_an = importlib.util.module_from_spec(_spec)

_spec.loader.exec_module(_an)

_EXPORT_PATH = (
    REPO_ROOT / "scripts" / "export_devin_session.py"
)

_ex_spec = importlib.util.spec_from_file_location(
    "batho_export_devin_session", _EXPORT_PATH
)

_ex = importlib.util.module_from_spec(_ex_spec)

_ex_spec.loader.exec_module(_ex)








def test_exporter_derives_prompts_from_message_nodes():
    nodes = [
        _msg_node(
            "n1",
            "m1",
            "user",
            is_user_input=True,
            created_at=1_700_000_000_000,
            content=[
                {"type": "text", "text": "part one"},
                {"type": "text", "text": "part two"},
            ],
        ),
        _msg_node("n2", "m2", "assistant", num_tokens=10, created_at=1_700_000_001_000),
        _msg_node(
            "n3", "m1", "user", is_user_input=True, created_at=1_700_000_002_000
        ),  # duplicate message_id
        _msg_node(
            "n4",
            "m3",
            "user",
            created_at=1_700_000_003_000,
            content="not marked as user input",
        ),
    ]
    prompts = _ex.derive_prompts_from_nodes(nodes)
    # deduped by message_id (first kept), non-input user rows excluded,
    # list content joined from its text parts
    assert len(prompts) == 1
    p = prompts[0]
    assert p == {
        "timestamp": 1_700_000_000_000,
        "content": "part one\npart two",
        "is_shell": False,
        "derived": True,
    }


def test_exporter_derives_prompts_fallback_node_id():
    nodes = [
        _msg_node("n1", None, "user", is_user_input=True, content="a"),
        _msg_node("n1", None, "user", is_user_input=True, content="a"),  # same node_id
        _msg_node("n2", None, "user", is_user_input=True, content="b"),
    ]
    prompts = _ex.derive_prompts_from_nodes(nodes)
    assert [p["content"] for p in prompts] == ["a", "b"]


def test_fetch_session_derives_prompts_when_table_empty():
    nodes = [
        _msg_node(
            "n1",
            "m1",
            "user",
            is_user_input=True,
            created_at=1_700_000_000_000,
            content="first request",
        ),
        _msg_node("n2", "m2", "assistant", num_tokens=10, created_at=1_700_000_001_000),
        _msg_node(
            "n3", "m1", "user", is_user_input=True, created_at=1_700_000_002_000
        ),  # duplicate message_id
    ]
    conn = _memory_db(node_rows=nodes)
    data = _ex.fetch_session(conn, "sess-x")
    conn.close()
    assert data["prompts_derived"] is True
    assert len(data["prompt_history"]) == 1
    assert data["prompt_history"][0]["content"] == "first request"
    assert data["prompt_history"][0]["derived"] is True
    # markdown renderer notes the derivation
    md = _ex.to_markdown(data)
    assert "(derived from message nodes)" in md


def test_fetch_session_real_prompt_history_no_derivation():
    conn = _memory_db(
        prompt_rows=[(1_700_000_000_000, "real user prompt")],
        node_rows=[
            _msg_node(
                "n1", "m1", "user", is_user_input=True, content="would-be derived row"
            )
        ],
    )
    data = _ex.fetch_session(conn, "sess-x")
    conn.close()
    assert data["prompts_derived"] is False
    assert [p["content"] for p in data["prompt_history"]] == ["real user prompt"]
    assert all("derived" not in p for p in data["prompt_history"])
    assert "(derived from message nodes)" not in _ex.to_markdown(data)


def test_update_content_persisted_shapes():
    f = _ex.update_content_persisted
    assert f({"content": [{"content": {"type": "text", "text": "hi"}}]}) is True
    assert f({"content": [{"content": {"resource": {"text": "hi"}}}]}) is True
    assert f({"content": [{"content": {"text": ""}}]}) is False
    assert f({"content": [{"type": "diff", "oldText": "a", "newText": "b"}]}) is False
    assert f({"content": []}) is False
    assert f({"status": "succeeded"}) is False
    assert f(None) is False
    assert f("unparsed json string") is False


def test_fetch_session_stamps_content_persisted():
    tool_rows = [
        {
            "tool_call_id": "t1",
            "tool_call_json": {
                "toolCallId": "t1",
                "_meta": {"cognition.ai/inferenceToolName": "exec"},
            },
            "tool_call_update_json": {
                "status": "succeeded",
                "content": [{"content": {"text": "out"}}],
            },
        },
        {
            "tool_call_id": "t2",
            "tool_call_json": {
                "toolCallId": "t2",
                "_meta": {"cognition.ai/inferenceToolName": "edit"},
            },
            "tool_call_update_json": {
                "status": "succeeded",
                "content": [{"type": "diff", "oldText": "a"}],
            },
        },
        {
            "tool_call_id": "t3",
            "tool_call_json": {"toolCallId": "t3"},
            "tool_call_update_json": {"status": "succeeded"},
        },
    ]
    conn = _memory_db(tool_rows=tool_rows)
    data = _ex.fetch_session(conn, "sess-x")
    conn.close()
    assert [r["content_persisted"] for r in data["tool_call_state"]] == [
        True,
        False,
        False,
    ]


def test_analyzer_prompts_derived_flag():
    data = {
        "id": "sess-derived",
        "prompts_derived": True,
        "prompt_history": [
            {
                "timestamp": 1_700_000_000_000,
                "content": "fix the login bug",
                "is_shell": False,
                "derived": True,
            }
        ],
        "message_nodes": [
            _msg_node("n1", "m1", "user", is_user_input=True),
            _msg_node("n2", "m2", "assistant", num_tokens=10),
        ],
        "tool_call_state": [],
    }
    model = _an.normalize_json_session(data, Path("sess-derived.json"))
    flags = model["data_quality_flags"]
    assert any(
        "prompts derived from message nodes (prompt_history table empty)" in f
        for f in flags
    )
    assert not any(f == "prompt_history empty in export" for f in flags)


def test_analyzer_real_prompt_history_no_flag():
    data = {
        "id": "sess-real",
        "prompt_history": [
            {
                "timestamp": 1_700_000_000_000,
                "content": "do the thing",
                "is_shell": False,
            }
        ],
        "message_nodes": [
            _msg_node("n1", "m1", "user", is_user_input=True),
            _msg_node("n2", "m2", "assistant", num_tokens=10),
        ],
        "tool_call_state": [],
    }
    model = _an.normalize_json_session(data, Path("sess-real.json"))
    assert not any("prompt" in f for f in model["data_quality_flags"])


def test_analyzer_content_persisted_per_kind_breakdown():
    rows = [
        _export_tool_row("e1", inference="exec", text="out1"),
        _export_tool_row("e2", inference="exec", text="out2"),
        _export_tool_row("e3", inference="exec"),  # no content
        _export_tool_row("b1", mcp=("batho", "graph_query")),  # no content
        _export_tool_row("b2", mcp=("batho", "search_entities"), text="ents"),
        _export_tool_row("r1", inference="read"),  # no content
        _export_tool_row("w1", mcp=("other", "tool_x"), text="x"),
    ]
    data = {"id": "sess-content", "message_nodes": [], "tool_call_state": rows}
    model = _an.normalize_json_session(data, Path("sess-content.json"))
    flag = next(
        f
        for f in model["data_quality_flags"]
        if f.startswith("tool result content persisted:")
    )
    assert flag == (
        "tool result content persisted: "
        "2/3 exec, 1/2 mcp:batho:*, 1/1 mcp:other:*, 0/1 read "
        "(result-size KPIs computed on persisted rows)"
    )
    # determinism: same input → byte-identical flag
    again = _an.normalize_json_session(data, Path("sess-content.json"))
    assert (
        next(
            f
            for f in again["data_quality_flags"]
            if f.startswith("tool result content persisted:")
        )
        == flag
    )


def test_analyzer_content_persisted_fallback_without_exporter_flag():
    # older exports carry no content_persisted field — the analyzer falls
    # back to the result_chars proxy
    with_text = _export_tool_row("x1", inference="exec", text="out")
    without = _export_tool_row("x2", inference="exec")
    for row in (with_text, without):
        row.pop("content_persisted")
    data = {
        "id": "sess-fallback",
        "message_nodes": [],
        "tool_call_state": [with_text, without],
    }
    model = _an.normalize_json_session(data, Path("x.json"))
    by_id = {t["tool_call_id"]: t for t in model["tool_calls"]}
    assert by_id["x1"]["content_persisted"] is True
    assert by_id["x2"]["content_persisted"] is False


def test_analyzer_no_content_flag_when_all_persisted():
    rows = [
        _export_tool_row("p1", inference="exec", text="a"),
        _export_tool_row("p2", mcp=("batho", "graph_query"), text="b"),
    ]
    data = {"id": "sess-all", "message_nodes": [], "tool_call_state": rows}
    model = _an.normalize_json_session(data, Path("x.json"))
    assert not any(
        f.startswith("tool result content persisted:")
        for f in model["data_quality_flags"]
    )


def test_full_pipeline_derived_prompts_and_content_breakdown(tmp_path):
    nodes = [
        _msg_node(
            "n1",
            "m1",
            "user",
            is_user_input=True,
            created_at=1_700_000_000_000,
            content="run the build",
        ),
        _msg_node("n2", "m2", "assistant", num_tokens=10, created_at=1_700_000_001_000),
        _msg_node("n3", "m1", "user", is_user_input=True, created_at=1_700_000_002_000),
    ]
    tool_rows = [
        {
            "tool_call_id": "t1",
            "tool_call_json": {
                "toolCallId": "t1",
                "_meta": {"cognition.ai/inferenceToolName": "exec"},
            },
            "tool_call_update_json": {"status": "succeeded"},
        },
        {
            "tool_call_id": "t2",
            "tool_call_json": {
                "toolCallId": "t2",
                "_meta": {"cognition.ai/toolName": "mcp__batho__graph_query"},
            },
            "tool_call_update_json": {
                "status": "succeeded",
                "content": [{"content": {"text": "g"}}],
            },
        },
    ]
    conn = _memory_db(node_rows=nodes, tool_rows=tool_rows)
    data = _ex.fetch_session(conn, "sess-x")
    conn.close()
    path = tmp_path / "sess-x.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    analysis = _an.analyze_file(path, tmp_path, save=False)
    flags = analysis["data_quality_flags"]
    assert any(
        "prompts derived from message nodes (prompt_history table empty)" in f
        for f in flags
    )
    assert any(
        f == "tool result content persisted: 0/1 exec, 1/1 mcp:batho:* "
        "(result-size KPIs computed on persisted rows)"
        for f in flags
    )
    assert analysis["kpis"]["k1_task_speed"]["user_requests"] == 1
