"""ARCH-DEP-006 regression: event-style logging and component binding."""

from __future__ import annotations

import ast
from pathlib import Path

import structlog.testing

from batho.modules.dependency import manifest_parser as mp
from batho.modules.dependency.manifest_parser import ManifestParser

_DEP_DIR = Path(mp.__file__).resolve().parent
_LOG_LEVELS = frozenset({"debug", "info", "warning", "error", "exception"})


def test_arch_dep_006_no_fstring_log_calls_or_componentless_loggers() -> None:
    problems: list[str] = []
    saw_logger = 0
    for path in sorted(_DEP_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "logger"
                and func.attr in _LOG_LEVELS
            ):
                if not node.args:
                    problems.append(f"{path.name}:{node.lineno}: log call missing event name")
                    continue
                first = node.args[0]
                if isinstance(first, ast.JoinedStr):
                    problems.append(
                        f"{path.name}:{node.lineno}: f-string log argument"
                    )
                if len(node.args) > 1:
                    problems.append(
                        f"{path.name}:{node.lineno}: non-keyword log interpolation"
                    )
            is_get_logger = (
                isinstance(func, ast.Name) and func.id == "get_logger"
            ) or (
                isinstance(func, ast.Attribute) and func.attr == "get_logger"
            )
            if is_get_logger:
                if (
                    isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "structlog"
                ):
                    problems.append(
                        f"{path.name}:{node.lineno}: raw structlog.get_logger"
                    )
                    continue
                saw_logger += 1
                component = None
                for kw in node.keywords:
                    if kw.arg == "component" and isinstance(kw.value, ast.Constant):
                        component = kw.value.value
                if component != "dependency":
                    problems.append(
                        f"{path.name}:{node.lineno}: get_logger missing "
                        f'component="dependency" (got {component!r})'
                    )
    assert saw_logger == 5, f"expected five module loggers, saw {saw_logger}"
    assert not problems, "\n".join(problems)


def test_arch_dep_006_manifest_failure_logs_event_fields(
    tmp_path: Path,
) -> None:
    (tmp_path / "package.json").write_text("{not-json", encoding="utf-8")
    with structlog.testing.capture_logs() as logs:
        deps = ManifestParser(workspace_config={}).parse_manifests(
            tmp_path, config={}
        )
    assert deps == []
    failures = [entry for entry in logs if entry.get("event") == "manifest_parse_failed"]
    assert failures, logs
    entry = failures[0]
    assert entry.get("component") == "dependency"
    assert str(entry.get("path", "")).endswith("package.json")
    assert entry.get("error")
