#!/usr/bin/env python3
"""Export a Devin CLI session from sessions.db to Markdown or JSON.

Full-fidelity export: every session-linked table in the database is
discovered via the schema (not hardcoded), so tool calls, terminal use,
subagents, window tools, and timing rows all survive into the JSON that
scripts/analyze_session.py consumes.

Usage:
  python3 scripts/export_devin_session.py --list                 # pick a session
  python3 scripts/export_devin_session.py --latest -o session.json
  python3 scripts/export_devin_session.py --session-id ID --format json -o s.json
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

LOGGER = logging.getLogger("export_devin_session")

# Tables whose JSON-string columns need parsing after the raw row fetch.
_JSON_COLUMNS = {
    "sessions": ("metadata", "cogs_json"),
    "message_nodes": ("chat_message", "metadata"),
    "tool_call_state": ("tool_call_json", "tool_call_update_json"),
    "session_window_tools": ("window_tools_json",),
}

# Deterministic ordering per table (falls back to rowid).
_TABLE_ORDER = {
    "prompt_history": "timestamp",
    "message_nodes": "created_at",
    "rendered_commits": "created_at",
    "tool_call_state": "tool_call_id",
    "subagent_heads": "updated_at",
    "live_row_times": "started_at",
}


def parse_ts(ts: int | None) -> str:
    if ts is None:
        return "N/A"
    ts = int(ts)
    if ts > 1_000_000_000_000:
        ts = ts / 1000
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def maybe_json(value):
    """Parse a JSON string if it looks like JSON; otherwise return as-is."""
    if not isinstance(value, str):
        return value
    s = value.strip()
    if not s or not (s.startswith("{") or s.startswith("[")):
        return value
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return value


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _table_names(conn) -> set[str]:
    return {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _table_columns(conn, table: str) -> list[str]:
    return [
        r[1] for r in conn.execute(
            f"PRAGMA table_info({_quote_ident(table)})"
        )
    ]


def _require_schema(conn) -> list[str]:
    """Validate the external sessions.db boundary; fail with a clear message."""
    try:
        tables = _table_names(conn)
    except sqlite3.Error as exc:
        raise SystemExit(f"cannot read sessions.db schema: {exc}") from exc
    if "sessions" not in tables:
        raise SystemExit(
            "not a Devin sessions database: missing 'sessions' table"
        )
    cols = _table_columns(conn, "sessions")
    if "id" not in cols:
        raise SystemExit(
            "not a Devin sessions database: 'sessions' table has no 'id' column"
        )
    return cols


def session_linked_tables(conn) -> list[str]:
    """Every table carrying a session_id column — schema-driven, so new
    tables are captured without touching this script."""
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")]
    linked = []
    for name in sorted(names):
        if name.startswith("sqlite_"):
            continue
        cols = _table_columns(conn, name)
        if "session_id" in cols:
            linked.append(name)
    return linked


def list_sessions(conn, limit: int = 20) -> list[dict]:
    session_cols = set(_require_schema(conn))
    tables = _table_names(conn)

    def _col(name: str) -> str:
        if name in session_cols:
            return f"s.{_quote_ident(name)} AS {_quote_ident(name)}"
        return f"NULL AS {_quote_ident(name)}"

    def _count_sub(table: str) -> str:
        if table in tables and "session_id" in _table_columns(conn, table):
            return (
                f"(SELECT COUNT(*) FROM {_quote_ident(table)} t "
                "WHERE t.session_id = s.id)"
            )
        return "0"

    order_col = (
        "last_activity_at" if "last_activity_at" in session_cols else "id"
    )
    cur = conn.execute(
        f"SELECT {_col('id')}, {_col('title')}, {_col('created_at')}, "
        f"{_col('last_activity_at')}, {_col('working_directory')}, "
        f"{_count_sub('message_nodes')} AS messages, "
        f"{_count_sub('tool_call_state')} AS tool_calls "
        f"FROM sessions s ORDER BY s.{_quote_ident(order_col)} DESC LIMIT ?",
        (limit,),
    )
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def pretty_json(obj) -> str:
    try:
        if isinstance(obj, str):
            return json.dumps(json.loads(obj), indent=2, ensure_ascii=False)
        return json.dumps(obj, indent=2, ensure_ascii=False)
    except Exception:
        return str(obj)


def render_content(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return json.dumps(content, indent=2, ensure_ascii=False)
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text":
                    parts.append(part.get("text", ""))
                elif part.get("type") == "image_url":
                    url = part.get("image_url", {}).get("url", "")
                    parts.append(f"![image]({url})")
                else:
                    parts.append(str(part))
            else:
                parts.append(str(part))
        return "\n".join(parts)
    return str(content)


def render_chat(chat_message) -> tuple[str, str]:
    """Return (rendered markdown, metrics_json_or_empty)."""
    metrics = ""
    if isinstance(chat_message, dict):
        lines = [f"**Role:** `{chat_message.get('role', '?')}`"]
        if chat_message.get("message_id"):
            lines.append(f"**Message ID:** `{chat_message['message_id']}`")
        lines.append(render_content(chat_message.get("content")))
        meta = chat_message.get("metadata") or {}
        if not isinstance(meta, dict):
            meta = {}
        if meta.get("metrics"):
            metrics = pretty_json(meta["metrics"])
        if meta.get("num_tokens") is not None:
            lines.append(f"**num_tokens:** {meta['num_tokens']}")
        return "\n\n".join(lines), metrics
    return render_content(chat_message), ""


def derive_prompts_from_nodes(nodes: list[dict]) -> list[dict]:
    """Prompts fallback (task 29 F1): when the prompt_history table is empty,
    reconstruct user prompts from message_nodes — role=user with
    chat_message.metadata.is_user_input truthy, deduped by
    chat_message.message_id (fallback node_id), first occurrence kept,
    order preserved (the task-23 dedupe rule)."""
    prompts: list[dict] = []
    seen: set = set()
    for node in nodes:
        chat = node.get("chat_message") if isinstance(node, dict) else None
        if not isinstance(chat, dict) or chat.get("role") != "user":
            continue
        meta = chat.get("metadata") or {}
        if not isinstance(meta, dict) or not meta.get("is_user_input"):
            continue
        key = chat.get("message_id") or node.get("node_id")
        if key:
            if key in seen:
                continue
            seen.add(key)
        prompts.append({
            "timestamp": node.get("created_at"),
            "content": render_content(chat.get("content")),
            "is_shell": False,
            "derived": True,
        })
    return prompts


def update_content_persisted(update) -> bool:
    """True when tool_call_update_json carries non-empty result content —
    a list with at least one block carrying text (task 29 F3.2). Mirrors
    analyze_session._content_text_len so the exporter flag and the
    analyzer's result-size KPIs agree on which rows carry content."""
    if not isinstance(update, dict):
        return False
    content = update.get("content")
    if not isinstance(content, list):
        return False
    for block in content:
        if not isinstance(block, dict):
            continue
        inner = block.get("content")
        if isinstance(inner, dict):
            text = inner.get("text")
            if isinstance(text, str) and text:
                return True
            resource = inner.get("resource")
            if isinstance(resource, dict) and isinstance(resource.get("text"), str) \
                    and resource["text"]:
                return True
    return False


def fetch_session(conn, session_id: str) -> dict:
    _require_schema(conn)
    cur = conn.cursor()
    session = cur.execute(
        'SELECT * FROM "sessions" WHERE "id" = ?', (session_id,)
    ).fetchone()
    if not session:
        raise SystemExit(f"Session {session_id} not found.")

    cols = [d[0] for d in cur.description]
    result = dict(zip(cols, session))

    # Parse JSON columns for the session itself
    result["metadata"] = maybe_json(result.get("metadata"))
    result["cogs_json"] = maybe_json(result.get("cogs_json"))

    # Schema-driven: export EVERY session-linked table so nothing is lost.
    exported = []
    for table in session_linked_tables(conn):
        table_cols = set(_table_columns(conn, table))
        order = _TABLE_ORDER.get(table)
        sql = f"SELECT * FROM {_quote_ident(table)} WHERE session_id = ?"
        if order and order in table_cols:
            sql += f" ORDER BY {_quote_ident(order)} ASC"
        elif table != "sessions":
            sql += " ORDER BY rowid ASC"
        cur.execute(sql, (session_id,))
        rows = [dict(zip([d[0] for d in cur.description], row)) for row in cur.fetchall()]
        json_cols = _JSON_COLUMNS.get(table, ())
        fallback_json = [c for c in (rows[0].keys() if rows else ())
                         if c.endswith("_json") and c not in json_cols]
        for r in rows:
            for col in tuple(json_cols) + tuple(fallback_json):
                if col in r:
                    r[col] = maybe_json(r.get(col))
        result[table] = rows
        exported.append({"table": table, "rows": len(rows)})

    # Task 29 F3.2: explicit per-row content persistence — the harness
    # persists result content for only some tool kinds; make the absence
    # explicit instead of silently empty.
    for row in result.get("tool_call_state") or []:
        row["content_persisted"] = update_content_persisted(
            row.get("tool_call_update_json"))

    # Task 29 F1: prompts fallback — when the prompt_history table is
    # empty, reconstruct user prompts from message_nodes so the Prompts
    # section and downstream analysis survive.
    if result.get("prompt_history"):
        result["prompts_derived"] = False
    else:
        result["prompt_history"] = derive_prompts_from_nodes(
            result.get("message_nodes") or [])
        result["prompts_derived"] = True

    result["app_state"] = {}
    try:
        cur.execute("SELECT key, value FROM app_state")
        result["app_state"] = {k: v for k, v in cur.fetchall()}
    except sqlite3.OperationalError as exc:
        LOGGER.debug("app_state table unavailable: %s", exc)

    result["schema_inventory"] = exported
    result["aggregated_metrics"] = compute_aggregated_metrics(result)
    return result


def compute_aggregated_metrics(data: dict) -> dict:
    totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_tokens": 0,
        "cache_read_tokens": 0,
        "num_tokens": 0,
        "tokens_per_sec_sum": 0.0,
        "tokens_per_sec_count": 0,
    }

    for node in data.get("message_nodes", []):
        chat = node.get("chat_message") or {}
        if not isinstance(chat, dict):
            continue
        meta = chat.get("metadata") or {}
        if not isinstance(meta, dict):
            continue
        metrics = meta.get("metrics") or {}
        if not isinstance(metrics, dict):
            metrics = {}
        for key in [
            "input_tokens",
            "output_tokens",
            "cache_creation_tokens",
            "cache_read_tokens",
        ]:
            val = metrics.get(key)
            if isinstance(val, (int, float)):
                totals[key] += int(val)
        if isinstance(meta.get("num_tokens"), (int, float)):
            totals["num_tokens"] += int(meta["num_tokens"])
        tps = metrics.get("tokens_per_sec")
        if isinstance(tps, (int, float)):
            totals["tokens_per_sec_sum"] += float(tps)
            totals["tokens_per_sec_count"] += 1

    # Surface billing totals from session metadata if present
    session_meta = data.get("metadata") or {}
    totals["total_credit_cost"] = session_meta.get("total_credit_cost")
    totals["total_acu_cost"] = session_meta.get("total_acu_cost")

    if totals["tokens_per_sec_count"]:
        totals["avg_tokens_per_sec"] = round(
            totals["tokens_per_sec_sum"] / totals["tokens_per_sec_count"], 2
        )
    else:
        totals["avg_tokens_per_sec"] = None

    totals["total_messages"] = len(data.get("message_nodes", []))
    totals["total_tool_calls"] = len(data.get("tool_call_state", []))
    return totals


def metrics_table(metrics: dict) -> str:
    rows = [
        ["Total credit cost", metrics.get("total_credit_cost")],
        ["Total ACU cost", metrics.get("total_acu_cost")],
        ["Input tokens", metrics.get("input_tokens")],
        ["Output tokens", metrics.get("output_tokens")],
        ["Cache creation tokens", metrics.get("cache_creation_tokens")],
        ["Cache read tokens", metrics.get("cache_read_tokens")],
        ["Total num_tokens", metrics.get("num_tokens")],
        ["Avg tokens/sec", metrics.get("avg_tokens_per_sec")],
        ["Messages", metrics.get("total_messages")],
        ["Tool calls", metrics.get("total_tool_calls")],
    ]
    lines = ["| Metric | Value |", "|---|---|"]
    for label, value in rows:
        lines.append(f"| {label} | {value if value is not None else '-'} |")
    return "\n".join(lines)


def to_markdown(data: dict) -> str:
    s = data
    message_nodes = s.get("message_nodes") or []
    tool_call_state = s.get("tool_call_state") or []
    rendered_commits = s.get("rendered_commits") or []
    app_state = s.get("app_state") or {}
    lines = [
        f"# Session: {s.get('title') or s.get('id')}",
        f"",
        f"- **ID:** `{s.get('id')}`",
        f"- **Working directory:** `{s.get('working_directory')}`",
        f"- **Backend:** `{s.get('backend_type')}`",
        f"- **Model:** `{s.get('model')}`",
        f"- **Agent mode:** `{s.get('agent_mode')}`",
        f"- **Created:** {parse_ts(s.get('created_at'))}",
        f"- **Last activity:** {parse_ts(s.get('last_activity_at'))}",
        f"",
        "## Aggregated metrics",
        "",
        metrics_table(data.get("aggregated_metrics", {})),
        "",
        "## Session metadata",
        "",
        "```json",
        pretty_json(s.get("metadata")),
        "```",
        "",
        "## cogs_json",
        "",
        "```json",
        pretty_json(s.get("cogs_json")),
        "```",
        "",
    ]

    prompts = data.get("prompt_history") or []
    if prompts:
        lines.extend(["## Prompts", ""])
        if data.get("prompts_derived"):
            lines.append("*(derived from message nodes)*")
            lines.append("")
        for p in prompts:
            lines.append(f"### {parse_ts(p.get('timestamp'))}  (`is_shell={p.get('is_shell')}`)")
            lines.append(p.get("content", ""))
            lines.append("")

    if message_nodes:
        lines.extend(["## Messages", ""])
        for m in message_nodes:
            lines.append(f"### node {m.get('node_id')} @ {parse_ts(m.get('created_at'))}")
            if m.get("parent_node_id") is not None:
                lines.append(f"- parent: {m['parent_node_id']}")
            rendered, metrics_json = render_chat(m.get("chat_message"))
            lines.append(rendered)
            if metrics_json:
                lines.append("")
                lines.append("**Message metrics:**")
                lines.append("```json")
                lines.append(metrics_json)
                lines.append("```")
            if m.get("metadata"):
                lines.append("")
                lines.append("**Node metadata:**")
                lines.append("```json")
                lines.append(pretty_json(m["metadata"]))
                lines.append("```")
            lines.append("")

    if tool_call_state:
        lines.extend(["## Tool calls", ""])
        for t in tool_call_state:
            lines.append(f"### `{t.get('tool_call_id')}`")
            lines.append("")
            lines.append("**Request:**")
            lines.append("```json")
            lines.append(pretty_json(t.get("tool_call_json")))
            lines.append("```")
            lines.append("")
            lines.append("**Response / update:**")
            lines.append("```json")
            lines.append(pretty_json(t.get("tool_call_update_json")))
            lines.append("```")
            lines.append("")

    if rendered_commits:
        lines.extend(["## Rendered commits", ""])
        for r in rendered_commits:
            lines.append(f"### seq {r.get('sequence_number')} @ {parse_ts(r.get('created_at'))}")
            lines.append("```html")
            lines.append(r.get("rendered_html") or "")
            lines.append("```")
            lines.append("")

    if app_state:
        lines.extend(["## App state", ""])
        lines.append("```json")
        lines.append(json.dumps(app_state, indent=2, ensure_ascii=False))
        lines.append("```")

    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Export a Devin CLI session from sessions.db")
    parser.add_argument("--db", default="~/.local/share/devin/cli/sessions.db", help="Path to sessions.db")
    parser.add_argument("--session-id", help="Session ID to export")
    parser.add_argument("--latest", action="store_true",
                        help="Export the most recently active session (ignores --session-id)")
    parser.add_argument("--list", action="store_true",
                        help="List recent sessions (id, title, activity, counts) and exit")
    parser.add_argument("--limit", type=int, default=20, help="Rows for --list (default 20)")
    parser.add_argument("--format", choices=["markdown", "json"], default="markdown", help="Output format")
    parser.add_argument("-o", "--output", help="Output file (default: stdout)")
    args = parser.parse_args()

    db_path = Path(args.db).expanduser()
    if not db_path.exists():
        raise SystemExit(f"sessions.db not found: {db_path}")
    try:
        conn = sqlite3.connect(str(db_path))
    except sqlite3.Error as exc:
        raise SystemExit(f"cannot open sessions.db {db_path}: {exc}") from exc
    conn.row_factory = sqlite3.Row
    try:
        if args.list:
            for s in list_sessions(conn, args.limit):
                print(f"{s['id']}  {parse_ts(s['last_activity_at'])}  "
                      f"msgs={s['messages']:<5} tools={s['tool_calls']:<5} "
                      f"{(s['title'] or '-')[:60]}")
            return

        session_id = args.session_id
        if args.latest:
            rows = list_sessions(conn, 1)
            if not rows:
                raise SystemExit("No sessions in the database.")
            session_id = rows[0]["id"]
            print(f"Latest session: {session_id} ({(rows[0]['title'] or '-')[:60]})")
        if not session_id:
            parser.error("one of --session-id, --latest, or --list is required")
        data = fetch_session(conn, session_id)
    finally:
        conn.close()

    if args.format == "json":
        output = json.dumps(data, indent=2, ensure_ascii=False, default=str)
    else:
        output = to_markdown(data)

    if args.output:
        Path(args.output).write_text(output, encoding="utf-8")
        print(f"Saved to {args.output}")
    else:
        print(output)


if __name__ == "__main__":
    main()
