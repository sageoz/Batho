"""batho_plugin/semantic_tags.py — inferred USN semantic tag overlay.

Infers semantic tags (ApiBoundary, AuthMiddleware, DatabaseExecution, ...)
from entity identity/signature/path/metadata tokens and applies them to the
graph with deterministic merge semantics.
"""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from batho_plugin.rule_match import _entity_usn_tags, _to_relative_posix

from batho.core.schemas import Entity, EntityType

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend


_RE_CAMEL_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")


_RE_NON_ALNUM = re.compile(r"[^a-zA-Z0-9]+")


_API_HINT_TOKENS = frozenset(
    {
        "api",
        "route",
        "routes",
        "controller",
        "controllers",
        "endpoint",
        "endpoints",
        "handler",
        "handlers",
        "request",
        "response",
        "graphql",
    }
)


_AUTH_HINT_TOKENS = frozenset(
    {
        "auth",
        "oauth",
        "jwt",
        "token",
        "session",
        "guard",
        "permission",
        "authorize",
        "authentication",
        "middleware",
        "security",
    }
)


_ORM_HINT_TOKENS = frozenset(
    {
        "orm",
        "model",
        "models",
        "entity",
        "entities",
        "schema",
        "table",
        "column",
        "migration",
    }
)


_DB_HINT_TOKENS = frozenset(
    {
        "db",
        "database",
        "query",
        "queries",
        "sql",
        "repo",
        "repository",
        "select",
        "insert",
        "update",
        "delete",
        "find",
        "fetch",
        "execute",
        "cursor",
    }
)


_ENV_HINT_TOKENS = frozenset(
    {
        "env",
        "environment",
        "config",
        "setting",
        "settings",
        "secret",
        "token",
        "apikey",
        "api",
        "key",
        "variable",
    }
)


_INFRA_PATH_HINT_TOKENS = frozenset(
    {
        "infra",
        "infrastructure",
        "terraform",
        "k8s",
        "kubernetes",
        "helm",
        "deploy",
        "deployment",
        "manifests",
        "docker",
        "iac",
    }
)


_INFRA_FILE_SUFFIXES = frozenset({".tf", ".tfvars", ".hcl"})


_LOOP_HINT_TOKENS = frozenset(
    {
        "loop",
        "iterate",
        "iterator",
        "batch",
        "foreach",
        "for",
        "while",
    }
)


_RESOURCE_HINT_TOKENS = frozenset(
    {
        "open",
        "connect",
        "connection",
        "client",
        "socket",
        "stream",
        "session",
        "resource",
        "acquire",
        "allocate",
        "create",
    }
)


_CLEANUP_HINT_TOKENS = frozenset(
    {
        "close",
        "disconnect",
        "release",
        "cleanup",
        "dispose",
        "teardown",
        "shutdown",
        "stop",
    }
)


_EXCEPTION_HINT_TOKENS = frozenset(
    {
        "except",
        "catch",
        "handler",
        "rescue",
        "error",
        "fallback",
        "ignore",
        "noop",
    }
)


_KEY_TOKEN_STOPWORDS = frozenset(
    {
        "env",
        "environment",
        "config",
        "configuration",
        "variable",
        "variables",
        "setting",
        "settings",
        "key",
        "keys",
        "secret",
        "token",
        "value",
    }
)


_REFERENCED_IN_GENERIC_TOKENS = frozenset(
    {
        "app",
        "service",
        "name",
        "env",
        "environment",
        "config",
        "setting",
        "settings",
        "key",
        "secret",
        "token",
        "url",
        "host",
        "port",
        "path",
    }
)


def _tokenize_identifier(value: str) -> set[str]:
    if not value:
        return set()
    # FIX 17: use module-level compiled patterns instead of string literals
    with_spaces = _RE_CAMEL_BOUNDARY.sub(r"\1 \2", value)
    return {token for token in _RE_NON_ALNUM.split(with_spaces.lower()) if token}


def _path_token_set(rel_file_path: str) -> set[str]:
    tokens: set[str] = set()
    # FAST PATH: String split instead of Path.parts
    parts = rel_file_path.replace("\\", "/").split("/")
    for part in parts:
        if part and part != ".":
            tokens.update(_tokenize_identifier(part))
    return tokens


def _path_has_hint_tokens(rel_file_path: str, hints: set[str] | frozenset[str]) -> bool:
    return bool(_path_token_set(rel_file_path).intersection(hints))


def _semantic_tokens_for_entity(entity: Entity, rel_file_path: str) -> set[str]:
    tokens = _tokenize_identifier(entity.name)
    if entity.signature:
        tokens.update(_tokenize_identifier(entity.signature))
    tokens.update(_path_token_set(rel_file_path))
    return tokens


def _semantic_key_tokens(value: str) -> set[str]:
    return {
        token
        for token in _tokenize_identifier(value)
        if len(token) > 2 and token not in _KEY_TOKEN_STOPWORDS
    }


def _infer_semantic_tags(entity: Entity, rel_file_path: str) -> set[str]:
    tokens = _semantic_tokens_for_entity(entity, rel_file_path)

    # FAST PATH: String slicing instead of Path.suffix
    idx = rel_file_path.rfind(".")
    suffix = rel_file_path[idx:].lower() if idx != -1 else ""

    tags: set[str] = set()

    if entity.type in {
        EntityType.FUNCTION,
        EntityType.METHOD,
        EntityType.CLASS,
        EntityType.STRUCT,
        EntityType.INTERFACE,
        EntityType.ENTRY_POINT,
    } and (
        tokens.intersection(_API_HINT_TOKENS)
        or _path_has_hint_tokens(rel_file_path, _API_HINT_TOKENS)
    ):
        tags.add("ApiBoundary")

    # Decorator-based ApiBoundary detection: check entity metadata for
    # decorators that indicate an externally exposed API route, regardless
    # of the function name. This catches functions like `admin_action` that
    # are decorated with `@app.route` / `@router.get` / `@GetMapping`.
    if (
        entity.type
        in {
            EntityType.FUNCTION,
            EntityType.METHOD,
            EntityType.CLASS,
            EntityType.ENTRY_POINT,
        }
        and "ApiBoundary" not in tags
    ):
        metadata = entity.metadata if isinstance(entity.metadata, dict) else {}
        decorators = metadata.get("decorators")
        if isinstance(decorators, list):
            for dec in decorators:
                dec_str = str(dec).lower()
                if any(token in dec_str for token in _API_HINT_TOKENS):
                    tags.add("ApiBoundary")
                    break
                # Route decorator patterns not covered by _API_HINT_TOKENS
                if any(
                    pat in dec_str
                    for pat in (
                        "@app.route",
                        "@router.",
                        "@api_view",
                        "mapping",
                        "endpoint",
                    )
                ):
                    tags.add("ApiBoundary")
                    break

    if tokens.intersection(_AUTH_HINT_TOKENS) or _path_has_hint_tokens(
        rel_file_path,
        _AUTH_HINT_TOKENS,
    ):
        tags.add("AuthMiddleware")

    if entity.type in {
        EntityType.CLASS,
        EntityType.STRUCT,
        EntityType.INTERFACE,
        EntityType.FIELD,
        EntityType.CONSTANT,
    } and tokens.intersection(_ORM_HINT_TOKENS):
        tags.add("Orm_Model")

    if entity.type in {
        EntityType.CLASS,
        EntityType.STRUCT,
        EntityType.INTERFACE,
        EntityType.SECTION,
        EntityType.SETTING,
        EntityType.CONSTANT,
        EntityType.VARIABLE,
    } and tokens.intersection(_ORM_HINT_TOKENS):
        tags.add("DatabaseSchema")

    if entity.type in {
        EntityType.VARIABLE,
        EntityType.CONSTANT,
        EntityType.SETTING,
        EntityType.FIELD,
        EntityType.PROPERTY,
        EntityType.SECTION,
    } and (
        tokens.intersection(_ENV_HINT_TOKENS)
        or (entity.name.isupper() and "_" in entity.name)
    ):
        tags.add("EnvironmentVariable")

    if suffix in _INFRA_FILE_SUFFIXES or _path_has_hint_tokens(
        rel_file_path,
        _INFRA_PATH_HINT_TOKENS,
    ):
        tags.add("InfrastructureConfig")

    if entity.type in {
        EntityType.FUNCTION,
        EntityType.METHOD,
        EntityType.VARIABLE,
        EntityType.CONSTANT,
        EntityType.FIELD,
        EntityType.PROPERTY,
    } and tokens.intersection(_DB_HINT_TOKENS):
        tags.add("DatabaseExecution")

    if entity.type in {EntityType.FUNCTION, EntityType.METHOD} and tokens.intersection(
        _LOOP_HINT_TOKENS
    ):
        tags.add("LoopStatement")

    if entity.type in {
        EntityType.FUNCTION,
        EntityType.METHOD,
        EntityType.VARIABLE,
        EntityType.CONSTANT,
        EntityType.FIELD,
        EntityType.CLASS,
        EntityType.STRUCT,
    } and tokens.intersection(_RESOURCE_HINT_TOKENS):
        tags.add("ResourceAllocation")

    if entity.type in {EntityType.FUNCTION, EntityType.METHOD} and tokens.intersection(
        _EXCEPTION_HINT_TOKENS
    ):
        tags.add("ExceptionHandler")
        tags.add("CatchClause")

    return tags


def _apply_semantic_usn_tags(graph: "GraphBackend", root_path: Path) -> int:
    updated = 0

    for entity_id in sorted(graph.entities):
        entity = graph.entities[entity_id]
        rel_file_path = _to_relative_posix(entity.file, root_path)
        inferred = _infer_semantic_tags(entity, rel_file_path)
        if not inferred:
            continue

        metadata = dict(entity.metadata or {})
        existing_raw = metadata.get("bsg.usn")
        existing = (
            {str(item) for item in existing_raw}
            if isinstance(existing_raw, list)
            else set()
        )
        merged = sorted(existing | inferred)

        new_type = entity.type
        merged_lower = [t.lower() for t in merged]
        if "infrastructureconfig" in merged_lower:
            new_type = EntityType.INFRASTRUCTURE_CONFIG
        elif "environmentvariable" in merged_lower:
            new_type = EntityType.ENVIRONMENT_VARIABLE

        if (
            isinstance(existing_raw, list)
            and sorted({str(item) for item in existing_raw}) == merged
            and new_type == entity.type
        ):
            continue

        metadata["bsg.usn"] = merged
        updated_entity = entity.model_copy(
            update={"metadata": metadata, "type": new_type}
        )
        # update_entity keeps the graph's secondary indexes (_by_type/_by_file)
        # in sync on both backends.
        graph.update_entity(entity_id, updated_entity)

        updated += 1

    return updated
