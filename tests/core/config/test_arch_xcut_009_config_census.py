"""tests/core/config/test_arch_xcut_009_config_census.py — ARCH-XCUT-009.

Config-leaf consumption census and docs/config example parity gates.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from batho.core.config.loader import get_config_with_root
from batho.core.config.models import Config

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CONFIG_MODULE = Path("batho/core/config")


def _nested_model(annotation: Any) -> type[BaseModel] | None:
    import typing

    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in typing.get_args(annotation):
        if isinstance(arg, type) and issubclass(arg, BaseModel):
            return arg
    return None


def _leaf_fields(
    model: type[BaseModel], path: tuple[str, ...] = ()
) -> list[tuple[tuple[str, ...], Any]]:
    out: list[tuple[tuple[str, ...], Any]] = []
    for name, field in model.model_fields.items():
        current = path + (name,)
        nested = _nested_model(field.annotation)
        if nested is not None:
            out.extend(_leaf_fields(nested, current))
        else:
            out.append((current, field))
    return out


def _is_reserved(field: Any) -> bool:
    extra = field.json_schema_extra
    if isinstance(extra, dict) and extra.get("reserved") is True:
        return True
    description = field.description or ""
    return description.startswith("Reserved")


def _iter_consumer_sources() -> list[tuple[Path, str]]:
    sources: list[tuple[Path, str]] = []
    for base in (_REPO_ROOT / "batho", _REPO_ROOT / "sdk"):
        for path in sorted(base.rglob("*.py")):
            rel = path.relative_to(_REPO_ROOT).as_posix()
            if rel.startswith(_CONFIG_MODULE.as_posix() + "/"):
                continue
            sources.append((path, rel))
    cli = _REPO_ROOT / "batho_cli.py"
    if cli.is_file():
        sources.append((cli, "batho_cli.py"))
    return sources


def _consumer_tokens() -> dict[str, str]:
    tokens: dict[str, str] = {}
    for path, rel in _iter_consumer_sources():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for match in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*", text):
            token = match.group(0)
            if token not in tokens:
                tokens[token] = rel
    return tokens


def _is_consumed(leaf: str, tokens: dict[str, str]) -> bool:
    return leaf in tokens


def _walk_yaml(doc: Any, path: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    if not isinstance(doc, dict):
        return [path] if path else []
    out: list[tuple[str, ...]] = []
    for key, value in doc.items():
        current = path + (str(key),)
        if isinstance(value, dict) and value:
            out.extend(_walk_yaml(value, current))
        else:
            out.append(current)
    return out


def _resolve_model_path(path: tuple[str, ...]) -> tuple[bool, Any]:
    model: Any = Config
    field: Any = None
    for key in path:
        if not isinstance(model, type) or not issubclass(model, BaseModel):
            return False, None
        if key not in model.model_fields:
            return False, None
        field = model.model_fields[key]
        nested = _nested_model(field.annotation)
        if nested is not None:
            model = nested
        else:
            model = None
    return True, field


def test_arch_xcut_009_every_config_leaf_has_consumer_or_reserved() -> None:
    tokens = _consumer_tokens()
    unconsumed: list[str] = []
    reserved: list[str] = []
    for path, field in _leaf_fields(Config):
        leaf = path[-1]
        if _is_reserved(field):
            reserved.append(".".join(path))
            continue
        if not _is_consumed(leaf, tokens):
            unconsumed.append(".".join(path))
    assert unconsumed == [], f"config leaves without a runtime consumer: {unconsumed}"
    assert reserved == ["graph.backend.arrow_recompact_delta_ratio"]


def test_arch_xcut_009_env_table_paths_resolve_to_model_leaves() -> None:
    from batho.core.config.loader import ALL_ENV_OVERRIDES

    leaf_paths = {path for path, _ in _leaf_fields(Config)}
    for override in ALL_ENV_OVERRIDES:
        for path in override.paths:
            assert path in leaf_paths, (
                f"{override.env_name} targets unknown config leaf {'.'.join(path)}"
            )


def test_arch_xcut_009_example_uses_only_live_model_keys() -> None:
    doc = yaml.safe_load(
        (_REPO_ROOT / "batho.yaml.example").read_text(encoding="utf-8")
    )
    paths = _walk_yaml(doc)
    assert paths
    for path in paths:
        ok, _ = _resolve_model_path(path)
        assert ok, f"batho.yaml.example documents unknown key {'.'.join(path)}"


def test_arch_xcut_009_example_loads_as_valid_repo_config(tmp_path: Path) -> None:
    (tmp_path / "batho.yaml").write_text(
        (_REPO_ROOT / "batho.yaml.example").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    cfg = get_config_with_root(tmp_path)
    assert cfg["schema_version"] == "batho-config.v1"


def test_arch_xcut_009_example_keys_match_backed_model_fields() -> None:
    doc = yaml.safe_load(
        (_REPO_ROOT / "batho.yaml.example").read_text(encoding="utf-8")
    )
    for path in _walk_yaml(doc):
        ok, field = _resolve_model_path(path)
        assert ok and field is not None
    assert "schema_version" in doc
    for dead in ("cache_ttl", "dispatch_order", "ci_require",
                 "adjudication_call_budget", "venv_auto_detect",
                 "max_deps_per_manifest"):
        assert dead not in (_REPO_ROOT / "batho.yaml.example").read_text(
            encoding="utf-8"
        )
