"""batho/modules/graph/builder/resolution/common.py — resolution constants and pure helpers.

Holds the strategy confidence table, entity-type sets, annotation/signature
parsers, and deterministic path keys shared by every resolution tier.
Pure functions only — no indexer state.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from batho.core.schemas import EntityType, RelationshipType
from batho.modules.extraction.scope_manager import ScopeManager

if TYPE_CHECKING:
    from batho.core.schemas import Entity


def merge_external_scope(target: ScopeManager, source: ScopeManager) -> None:
    """Bulk-merge all global symbols from source into target (write-once, no lock per symbol)."""
    target.merge_global_symbols_from(source)


# Common stdlib module names across supported languages (Python, Go, Rust, C++).
# Used by the stdlib-prefix fast-path in resolve_contextual_stubs to quickly
# resolve stubs that reference well-known standard library modules.
_STDLIB_MODULE_PREFIXES = frozenset(
    {
        # Python
        "std",
        "os",
        "re",
        "sys",
        "json",
        "math",
        "time",
        "fmt",
        "io",
        "net",
        "sync",
        "strings",
        "context",
        "collections",
        "pathlib",
        "datetime",
        "threading",
        "subprocess",
        "logging",
        "typing",
        "itertools",
        "functools",
        "abc",
        "copy",
        "hashlib",
        "pickle",
        "sqlite3",
        "csv",
        "xml",
        "html",
        "urllib",
        # Node.js / JavaScript / TypeScript
        "fs",
        "path",
        "http",
        "https",
        "crypto",
        "stream",
        "events",
        "util",
        "process",
        "console",
        "buffer",
        "url",
        "querystring",
        "tls",
        "dgram",
        "dns",
        "cluster",
        "readline",
        "repl",
        "vm",
        "zlib",
        "assert",
        "timers",
        "worker_threads",
        "child_process",
    }
)


# ---------------------------------------------------------------------------
# Phase 4: Confidence scoring — resolution strategy tiers
# ---------------------------------------------------------------------------

# Confidence scores for each resolution strategy (codebase-indexer-py pattern).
# Tagged on every resolved stub so downstream consumers (queries, visualizations,
# exports) can filter by confidence level.
_RESOLUTION_CONFIDENCE: dict[str, float] = {
    "exact_match": 0.95,  # Tier 1: Direct dotpath lookup
    "stdlib_method": 0.90,  # Tier 2: Stdlib method / module prefix match
    "package_alias": 0.85,  # Tier 3b: Derived import-namespace alignment (T11)
    "external_prefix": 0.55,  # Tier 3c: unverified external-prefix member synthesis
    "parent_chain": 0.75,  # Tier 4: Parent stub chain building
    "sibling_module": 0.75,  # Tier 4b: Sibling-stub module join (split attribute refs)
    "relative_path": 0.85,  # T12: importer-relative file specifier ('./', '../', '/');
    # T33: Python dotted-relative import ('.writer', '..models')
    "scope_qualified": 0.70,  # Tier 5: Caller-scope qualified path
    "receiver_param": 0.90,  # T1: receiver type from annotated parameter (`svc: GraphService`)
    "receiver_alias": 0.90,  # Receiver-typing layer: import alias from stub metadata (`pa = pyarrow`)
    "receiver_assignment": 0.75,  # T1: receiver type from assignment/DI-default flow (`svc = get_svc()`)
    "receiver_type": 0.65,  # Tier 6: Receiver-type inference (hints, self, static)
    "enclosing_class_method": 0.85,  # T34: intra-class `self.<name>` member on the
    # enclosing class (then its INHERITS chain)
    "module_attribute_bounded": 0.70,  # T34: module-bounded constant read — the dotted
    # chain resolves to a first-party module and the
    # trailing attribute has no symbol-level entity
    "ambiguous": 0.50,  # Tier 6.5: Multiple equally-plausible candidates
    "unresolved": 0.0,  # Tier 7: No match
}


# ---------------------------------------------------------------------------
# T1: Receiver-type inference helpers
# ---------------------------------------------------------------------------

# Entity types a receiver variable's type can resolve to for member lookup.
_TYPE_LIKE_ENTITY_TYPES = frozenset(
    {
        EntityType.CLASS,
        EntityType.STRUCT,
        EntityType.TRAIT,
        EntityType.INTERFACE,
        EntityType.ENUM,
        EntityType.TYPE_ALIAS,
    }
)
# Entity types that can be the target of a `var.method()` call.

_CALLABLE_MEMBER_TYPES = frozenset(
    {
        EntityType.FUNCTION,
        EntityType.METHOD,
        EntityType.CONSTRUCTOR,
        EntityType.PROPERTY,
    }
)

# T33: entity types a Python relative-import member (`from .writer import f`,
# `from ..models import RepairResult`) may resolve to — the importing symbol
# is a function, a type, or a class-level callable; module-level constants
# are never extracted (T34), so they are deliberately absent.
_RELATIVE_MEMBER_TYPES = _CALLABLE_MEMBER_TYPES | _TYPE_LIKE_ENTITY_TYPES

# T33: shape of a Python dotted-relative import target captured into
# stub.target_name — leading dots, then identifier segments (`..models.X`).
_PY_RELATIVE_IMPORT_RE = re.compile(r"\.+[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\Z")

# One identifier segment (module/attribute/member name).
_PY_IDENTIFIER_RE = re.compile(r"[A-Za-z_]\w*\Z")

# T34: cap on the INHERITS-chain (MRO) walk depth — pathological base chains
# (or cycles, which are separately guarded) must not turn resolution into an
# unbounded traversal.
_MRO_MAX_DEPTH = 8

# T34: relationship types eligible for module-bounded resolution — reads and
# imports only (a call or write to a module-constant chain is not a
# module-attribute read).
_BOUNDED_REL_TYPES = frozenset({RelationshipType.READS, RelationshipType.IMPORTS})

# Generic/container names in annotations. Three flavors:
# - _TYPE_CONTAINER_NAMES: the receiver IS the container — `users: list[User]`
#   runs list methods (`users.add` is a list op, never `User.add`), and
#   `opt.unwrap` is `Option.unwrap`. `_pick_type_ident` returns the wrapper.
# - _TYPE_WRAPPER_NAMES (transparent): the meaningful type is the inner
#   identifier — `Optional[GraphService]` → `GraphService`,
#   `type[Foo]` → `Foo`, `Box<User>` → `User` (auto-deref).
# - _TYPE_NON_TYPE_NAMES: annotation positions carrying no resolvable type
#   (`-> None`, primitives) — skipped so they yield nothing instead of a
#   bogus "None"/"int" receiver type.
_TYPE_CONTAINER_NAMES = frozenset(
    {
        "list",
        "dict",
        "set",
        "tuple",
        "frozenset",
        "List",
        "Dict",
        "Tuple",
        "Set",
        "FrozenSet",
        "Sequence",
        "Mapping",
        "MutableMapping",
        "Iterable",
        "Iterator",
        "Callable",
        "Awaitable",
        "Coroutine",
        "Promise",
        "Array",
        "ReadonlyArray",
        "Record",
        "Vec",
        "HashMap",
        "HashSet",
        "Option",
        "Result",
        "Maybe",
        "Literal",
    }
)

_TYPE_WRAPPER_NAMES = frozenset(
    {
        "Optional",
        "Union",
        "Annotated",
        "Type",
        "type",
        "Partial",
        "Required",
        "NotRequired",
        "ClassVar",
        "Final",
        "Box",
    }
)

_TYPE_NON_TYPE_NAMES = frozenset(
    {
        "None",
        "NoneType",
        "null",
        "undefined",
        "void",
        "Any",
        "unknown",
        "never",
        "Self",
        # primitives — `x: int`/`-> str` carry no project/std member type
        "int",
        "str",
        "float",
        "bool",
        "bytes",
        "complex",
        "string",
        "number",
        "boolean",
        "object",
        "symbol",
        "bigint",
        "char",
        "i8",
        "i16",
        "i32",
        "i64",
        "i128",
        "u8",
        "u16",
        "u32",
        "u64",
        "u128",
        "usize",
        "isize",
        "f16",
        "f32",
        "f64",
    }
)

_TYPE_IDENT_RE = re.compile(r"[A-Za-z_]\w*")
_MEMBER_NAME_SUFFIX_RE_TEMPLATE = r"(?:_\[[0-9a-fA-F]+\])?\Z"


def _pick_type_ident(text: str | None) -> str | None:
    """Most plausible type name inside an annotation/expression string.

    A container generic returns the container itself — ``list[User]`` types
    the receiver as ``list`` so ``users.add`` can't fabricate a
    ``User.add`` edge. Transparent wrappers unwrap — ``Optional[GraphService]``
    → ``GraphService``. Non-type names (``None``, primitives) yield nothing.
    Prefers the first candidate starting uppercase; falls back to the first.
    """
    if not text:
        return None
    idents = _TYPE_IDENT_RE.findall(text)
    candidates: list[str] = []
    for ident in idents:
        if ident in _TYPE_CONTAINER_NAMES:
            return ident
        if ident in _TYPE_WRAPPER_NAMES or ident in _TYPE_NON_TYPE_NAMES:
            continue
        candidates.append(ident)
    for ident in candidates:
        if ident[:1].isupper():
            return ident
    return candidates[0] if candidates else None


def _single_call_arg_ident(text: str, arg_start: int) -> str | None:
    """Inner ident of a wrapper call's sole call/ident argument.

    ``arg_start`` is the offset just past the outer call's ``(``. Returns the
    callee for ``Depends(get_svc())``, the bare ident for
    ``Depends(get_svc)``, and None for empty/multi-arg/non-ident argument
    lists — mirroring the extractor's ``assigned_inner`` capture (DI
    wrappers like ``Depends(f)`` where the inner reference is the real
    type producer).
    """
    depth = 1
    i = arg_start
    while i < len(text) and depth:
        c = text[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                break
        i += 1
    if depth:
        return None
    arg = text[arg_start:i].strip()
    m = re.match(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", arg)
    if not m:
        return None
    rest = arg[m.end() :].lstrip()
    if not rest:
        return m.group(0)
    if rest.startswith("("):
        # Sole argument is itself a call — accept any balanced arg list.
        d = 0
        for j, ch in enumerate(rest):
            if ch == "(":
                d += 1
            elif ch == ")":
                d -= 1
                if d == 0:
                    return m.group(0) if not rest[j + 1 :].strip() else None
        return None
    return None


def _signature_param_map(signature: str) -> dict[str, tuple[str | None, str | None]]:
    """Parse ``name: ann = default`` parameters out of a stored signature.

    Returns ``{param_name: (annotation_text, default_text)}``. Language-agnostic:
    works for Python/TS/Go-style ``(``…``)`` signatures; ignores ``self``/``cls``/
    ``this`` and non-identifier params (``*args`` handled via the ``\\*+`` prefix).
    """
    out: dict[str, tuple[str | None, str | None]] = {}
    if not signature:
        return out
    lpar = signature.find("(")
    if lpar < 0:
        return out
    depth = 0
    rpar = -1
    in_default = False
    for i in range(lpar, len(signature)):
        c = signature[i]
        if c in "([{" or (c == "<" and not in_default):
            depth += 1
        elif c in ")]}" or (c == ">" and not in_default):
            depth -= 1
            if depth == 0:
                rpar = i
                break
        elif c == "=" and depth == 1:
            # Entering a default value — `<`/`>` there are comparisons
            # (`x > y`), not generics; stop angle-bracket depth counting.
            in_default = True
        elif c == "," and depth == 1:
            in_default = False
    if rpar < 0:
        return out
    params_text = signature[lpar + 1 : rpar]

    # Split on top-level commas (respecting nested brackets). Same rule as
    # the rpar scan: `<`/`>` count only outside `= …` default regions.
    parts: list[str] = []
    depth = 0
    in_default = False
    cur: list[str] = []
    for c in params_text:
        if c in "([{" or (c == "<" and not in_default):
            depth += 1
        elif c in ")]}" or (c == ">" and not in_default):
            depth -= 1
        if c == "," and depth == 0:
            in_default = False
            parts.append("".join(cur))
            cur = []
        else:
            if c == "=" and depth == 0:
                in_default = True
            cur.append(c)
    if cur:
        parts.append("".join(cur))

    for raw in parts:
        p = raw.strip()
        if not p or p in ("self", "cls", "this"):
            continue
        m = re.match(r"^\*+\s*([A-Za-z_]\w*)\s*(.*)$", p, re.S) or re.match(
            r"^([A-Za-z_]\w*)\s*(.*)$", p, re.S
        )
        if not m:
            continue
        name, rest = m.group(1), m.group(2).strip()
        ann: str | None = None
        default: str | None = None
        if rest.startswith(":"):
            ann_buf = rest[1:]
            d = 0
            cut = len(ann_buf)
            for i, c in enumerate(ann_buf):
                if c in "([{<":
                    d += 1
                elif c in ")]}>":
                    d -= 1
                elif c == "=" and d == 0:
                    cut = i
                    break
            ann = ann_buf[:cut].strip() or None
            if cut < len(ann_buf):
                default = ann_buf[cut + 1 :].strip() or None
        elif rest.startswith("="):
            default = rest[1:].strip() or None
        out[name] = (ann, default)
    return out


def _return_type_name(signature: str | None) -> str | None:
    """Return-type name from a stored signature.

    Handles Python/C++ style ``-> T`` plus the TS/TSX builder's shape where
    the captured ``type_annotation`` node retains its colon: ``-> : T``.
    """
    if not signature:
        return None
    m = re.search(r"->\s*:?\s*([A-Za-z_][\w.\[\]|,<> ]*)", signature)
    if not m:
        m = re.search(r"\)\s*:\s*([A-Za-z_][\w.\[\]<>]*)", signature)
    if not m:
        return None
    return _pick_type_ident(m.group(1))


def _member_name_matches(entity_name: str, expected: str) -> bool:
    """``GraphService.get_entity_[800748]`` matches expected ``GraphService.get_entity``."""
    return (
        re.fullmatch(
            re.escape(expected) + _MEMBER_NAME_SUFFIX_RE_TEMPLATE,
            entity_name or "",
        )
        is not None
    )


def _external_qualified_name(entity_id: str) -> str | None:
    """Dotted qualified name inside a packaged-symbol entity id.

    ``batho pip fastapi >=0.141.1 fastapi/FastAPI().`` → ``fastapi.FastAPI``;
    module ids ``… fastapi/`` → ``fastapi``. Returns None for non-packaged
    ids (project entities, stdlib, unresolved stubs).
    """
    # The trailing path field can never contain a space, but the version
    # spec can (PEP 508 allows `>= 0.100, < 1.0`) — anchor the tail on the
    # LAST space and parse the head fields left-to-right so spaced specs
    # don't misalign the derived name.
    head, _, tail = entity_id.rpartition(" ")
    parts = head.split(" ")
    if len(parts) < 4 or parts[0] != "batho" or not tail:
        return None
    tail = tail.strip().rstrip(".#")
    if tail.endswith("()"):
        tail = tail[:-2]
    tail = tail.rstrip("/")
    return tail.replace("/", ".") or None


# targets per document, and docs larger than this are not read for mention
# tokens.
_DOC_LINK_MAX_TARGETS = 5
_DOC_LINK_MAX_BYTES = 1_000_000


# ---------------------------------------------------------------------------
# Phase 4: Conservative pruning — common stdlib method names
# ---------------------------------------------------------------------------

# Common method names that are safe to prune if receiver type is unknown.
# These are stdlib methods that appear on many types — resolving them to a
# specific type is not meaningful, and leaving them as unresolved stubs
# clutters the graph with false "gaps."
_PRUNABLE_METHOD_NAMES: frozenset[str] = frozenset(
    {
        # Rust — Option/Result/Iterator/Vec/String/convert methods
        "unwrap",
        "unwrap_or",
        "unwrap_or_else",
        "expect",
        "clone",
        "into",
        "as_ref",
        "as_mut",
        "to_owned",
        "to_string",
        "map",
        "map_err",
        "and_then",
        "or",
        "ok",
        "err",
        "is_some",
        "is_none",
        "is_ok",
        "is_err",
        "iter",
        "into_iter",
        "next",
        "collect",
        "filter",
        "fold",
        "for_each",
        "enumerate",
        "zip",
        "len",
        "is_empty",
        "get",
        "push",
        "pop",
        "insert",
        "remove",
        "contains",
        "clear",
        "extend",
        "copied",
        "cloned",
        "take",
        "skip",
        "rev",
        "chain",
        "flat_map",
        "filter_map",
        "any",
        "all",
        "count",
        "sum",
        "min",
        "max",
        "peekable",
        "dedup",
        # JavaScript — Array/String/Promise methods
        "then",
        "catch",
        "finally",
        "reduce",
        "forEach",
        "slice",
        "splice",
        "concat",
        "join",
        "split",
        "replace",
        "trim",
        "includes",
        "indexOf",
        "find",
        "findIndex",
        "some",
        "every",
        "flat",
        "flatMap",
        "sort",
        "reverse",
        "fill",
        "keys",
        "values",
        "entries",
        "charAt",
        "charCodeAt",
        "substring",
        "toLowerCase",
        "toUpperCase",
        "padStart",
        "padEnd",
        "repeat",
        "startsWith",
        "endsWith",
        "normalize",
        # Python — list/dict/set/str methods
        "append",
        "copy",
        "index",
        "items",
        "update",
        "setdefault",
        "popitem",
        "fromkeys",
        "add",
        "discard",
        "union",
        "intersection",
        "difference",
        "symmetric_difference",
        "issubset",
        "issuperset",
        "format",
        "encode",
        "decode",
        "strip",
        "lstrip",
        "rstrip",
        "partition",
        "rpartition",
        "rsplit",
        "splitlines",
        "swapcase",
        "title",
        "zfill",
        "isalpha",
        "isdigit",
        "isalnum",
        "isupper",
        "islower",
        "isspace",
    }
)


def _relative_path_key(file_path: Path, fallback: str, root_path: Path) -> str:
    try:
        return file_path.relative_to(root_path).as_posix()
    except ValueError:
        try:
            return file_path.resolve().relative_to(root_path).as_posix()
        except (ValueError, OSError):
            return fallback.replace("\\", "/")


# Public names for cross-package consumers (engine builder modules); the
# underscore names remain the in-package internal spellings.
STDLIB_MODULE_PREFIXES = _STDLIB_MODULE_PREFIXES
RESOLUTION_CONFIDENCE = _RESOLUTION_CONFIDENCE
TYPE_LIKE_ENTITY_TYPES = _TYPE_LIKE_ENTITY_TYPES
CALLABLE_MEMBER_TYPES = _CALLABLE_MEMBER_TYPES
RELATIVE_MEMBER_TYPES = _RELATIVE_MEMBER_TYPES
PY_RELATIVE_IMPORT_RE = _PY_RELATIVE_IMPORT_RE
PY_IDENTIFIER_RE = _PY_IDENTIFIER_RE
MRO_MAX_DEPTH = _MRO_MAX_DEPTH
BOUNDED_REL_TYPES = _BOUNDED_REL_TYPES
TYPE_CONTAINER_NAMES = _TYPE_CONTAINER_NAMES
TYPE_WRAPPER_NAMES = _TYPE_WRAPPER_NAMES
TYPE_NON_TYPE_NAMES = _TYPE_NON_TYPE_NAMES
TYPE_IDENT_RE = _TYPE_IDENT_RE
MEMBER_NAME_SUFFIX_RE_TEMPLATE = _MEMBER_NAME_SUFFIX_RE_TEMPLATE
DOC_LINK_MAX_TARGETS = _DOC_LINK_MAX_TARGETS
DOC_LINK_MAX_BYTES = _DOC_LINK_MAX_BYTES
PRUNABLE_METHOD_NAMES = _PRUNABLE_METHOD_NAMES
pick_type_ident = _pick_type_ident
single_call_arg_ident = _single_call_arg_ident
signature_param_map = _signature_param_map
return_type_name = _return_type_name
member_name_matches = _member_name_matches
external_qualified_name = _external_qualified_name
relative_path_key = _relative_path_key
