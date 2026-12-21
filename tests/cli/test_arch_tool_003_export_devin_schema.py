"""ARCH-TOOL-003: export_devin_session validates the foreign sessions.db
schema and fails gracefully instead of crashing on missing tables/columns."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

_SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "export_devin_session.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("export_devin_t003", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _minimal_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE sessions ("
        "id TEXT PRIMARY KEY, title TEXT, created_at INTEGER, "
        "last_activity_at INTEGER, working_directory TEXT)"
    )
    conn.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?)",
        ("s1", "Minimal", 1700000000000, 1700000001000, "/work"),
    )
    conn.commit()
    return conn


def test_arch_tool_003_missing_db_fails_without_creating_file(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    mod = _load()
    missing = tmp_path / "does-not-exist.db"
    monkeypatch.setattr(
        sys, "argv",
        ["export_devin_session.py", "--db", str(missing), "--list"],
    )

    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert "not found" in str(exc.value).lower()
    assert not missing.exists(), "sqlite3.connect created the missing DB file"


def test_arch_tool_003_missing_sessions_table_fails_gracefully(
    tmp_path: Path, monkeypatch
) -> None:
    mod = _load()
    db = tmp_path / "foreign.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE unrelated (x TEXT)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(
        sys, "argv",
        ["export_devin_session.py", "--db", str(db), "--list"],
    )

    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert "sessions" in str(exc.value).lower()


def test_arch_tool_003_sessions_table_without_id_column_fails_gracefully(
    tmp_path: Path, monkeypatch
) -> None:
    mod = _load()
    db = tmp_path / "no-id.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (title TEXT)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(
        sys, "argv",
        ["export_devin_session.py", "--db", str(db), "--list"],
    )

    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert "id" in str(exc.value).lower() or "sessions" in str(exc.value).lower()


def test_arch_tool_003_non_sqlite_file_fails_gracefully(
    tmp_path: Path, monkeypatch
) -> None:
    mod = _load()
    db = tmp_path / "not-a-db.sqlite"
    db.write_text("this is not a sqlite database", encoding="utf-8")
    monkeypatch.setattr(
        sys, "argv",
        ["export_devin_session.py", "--db", str(db), "--list"],
    )

    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert "sessions.db" in str(exc.value).lower() or "schema" in str(exc.value).lower()


def test_arch_tool_003_sessions_only_db_exports_without_crashing(tmp_path: Path) -> None:
    mod = _load()
    db = tmp_path / "sessions-only.db"
    conn = _minimal_db(db)
    try:
        # A schema-derived linked table with a space in its name must be quoted.
        conn.execute('CREATE TABLE "odd table" (session_id TEXT, payload TEXT)')
        conn.execute('INSERT INTO "odd table" VALUES (?, ?)', ("s1", "v"))
        conn.commit()

        data = mod.fetch_session(conn, "s1")
        assert data["id"] == "s1"
        assert data["app_state"] == {}
        assert data["odd table"] == [{"session_id": "s1", "payload": "v"}]

        md = mod.to_markdown(data)
        assert "Session: Minimal" in md

        rows = mod.list_sessions(conn)
        assert rows and rows[0]["id"] == "s1"
        assert rows[0]["messages"] == 0
        assert rows[0]["tool_calls"] == 0
    finally:
        conn.close()


def test_arch_tool_003_list_on_optional_tables_absent(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    mod = _load()
    db = tmp_path / "sessions-only.db"
    _minimal_db(db).close()
    monkeypatch.setattr(
        sys, "argv",
        ["export_devin_session.py", "--db", str(db), "--list"],
    )
    mod.main()
    out = capsys.readouterr().out
    assert "s1" in out and "Minimal" in out
