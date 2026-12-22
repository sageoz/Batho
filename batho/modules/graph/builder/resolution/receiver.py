"""batho/modules/graph/builder/resolution/receiver.py — receiver-type inference and method resolution.

Infers receiver variable types from annotations, assignment flow, aliases,
and static/module access, then resolves member calls against project symbols
or the stdlib method table (T1 confidence tiers).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from batho.core.config import get_active_root
from batho.core.schemas import Entity, EntityType
from batho.modules.extraction.package_roots import (
    alias_candidates,
    build_module_suffix_index,
    manifest_roots_and_aliases,
)
from batho.modules.extraction.scope_manager import ScopeManager, SymbolInfo
from batho.modules.graph.builder.resolution.common import (
    _CALLABLE_MEMBER_TYPES,
    _TYPE_LIKE_ENTITY_TYPES,
    _external_qualified_name,
    _member_name_matches,
    _pick_type_ident,
    _return_type_name,
    _signature_param_map,
    _single_call_arg_ident,
)
from batho.modules.graph.builder.resolution.external import (
    _register_synthesized_external,
)

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend


class ReceiverResolutionMixin:
    """Receiver-typing resolution tiers (T1/T34)."""

    logger: Any
    _root: Path | None

    # Mapping from common type names to stdlib module paths, used by
    # _check_stdlib_method to verify that a method exists on a known type.
    _TYPE_TO_STDLIB_MODULE: dict[str, str] = {
        # Rust prelude types
        "Option": "std::option::Option",
        "Result": "std::result::Result",
        "Iterator": "std::iter::Iterator",
        "Vec": "std::vec::Vec",
        "String": "std::string::String",
        "HashMap": "std::collections",
        "HashSet": "std::collections",
        "VecDeque": "std::collections",
        "BTreeMap": "std::collections",
        "BTreeSet": "std::collections",
        # JavaScript/TypeScript built-ins
        "Array": "Array.prototype",
        "Promise": "Promise",
    }

    @staticmethod
    def _lang_hint_for_stub(stub: Entity) -> str | None:
        """Language of the stub's importing file (T5 namespaced resolution).

        Derived from the file extension via the parser registry — the same
        table extraction used, so the hint matches registration keys.
        """
        stub_file = getattr(stub, "file", "") or ""
        if not stub_file:
            return None
        from batho.modules.extraction.submodules.parser_factory.registry import (
            get_language_for_extension,
        )

        return get_language_for_extension(Path(stub_file).suffix.lower())

    def _resolve_method_call(
        self,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
        _file_param_type_cache: "dict[str, dict[str, str]] | None" = None,
        _assigned_by_scope_var: "dict[tuple[str, str], list[tuple[int | None, str, str | None]]] | None" = None,
    ) -> Any | None:
        """Resolve a method call by inferring the receiver type.

        Implements rust-analyzer's two-phase method resolution:
        1. Infer the receiver variable's type from scope/declarations
        2. Look up the method on that type (inherent methods, then stdlib)

        Returns just the resolved SymbolInfo; the resolution pipeline uses
        ``_resolve_method_call_with_tier`` so per-source confidence tiers
        (annotated param vs assignment flow vs hints) reach the edge metadata.
        """
        res = self._resolve_method_call_with_tier(
            stub,
            graph,
            scope_manager,
            lang_hint,
            _file_param_type_cache,
            _assigned_by_scope_var,
        )
        return res[0] if res else None

    def _resolve_method_call_with_tier(
        self,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
        _file_param_type_cache: "dict[str, dict[str, str]] | None" = None,
        _assigned_by_scope_var: "dict[tuple[str, str], list[tuple[int | None, str, str | None]]] | None" = None,
    ) -> "tuple[Any, str] | None":
        """Like ``_resolve_method_call`` but returns ``(info, strategy_key)``
        where the strategy key reflects the inference source that produced
        the receiver type (``receiver_param`` 0.90, ``receiver_assignment``
        0.75, ``receiver_type`` 0.65 — T1 confidence tiers)."""
        target_name = stub.metadata.get("target_name", "")
        receiver_var = stub.metadata.get("receiver_var")
        if "." in target_name:
            parts = target_name.split(".")
            # For receiver-qualified refs (`svc.get_entity`) the stub key
            # itself encodes the receiver. Everything before the method
            # segment is the receiver chain — derive it from target_name
            # unconditionally: extraction stores only the FIRST segment in
            # receiver_var (`self.db.execute` → `self`), so trusting the
            # metadata would type the call by the enclosing class and
            # fabricate `Enclosing.execute` edges.
            receiver_var = ".".join(parts[:-1])
            method_name = parts[-1]
        else:
            method_name = target_name
        if not receiver_var or not method_name or receiver_var == method_name:
            return None

        # Deep receivers (`a.b.method`, `self.db.execute`) — the base var's
        # type does NOT type the call: `self.db.execute` is a call on the
        # attribute's type, not the enclosing class. Only infer when the
        # full attribute chain resolves to a symbol with a known type;
        # otherwise leave the stub unresolved rather than fabricate
        # `Enclosing.execute`-style edges.
        if "." in receiver_var:
            attr_type = self._resolve_receiver_attr_type(
                receiver_var,
                stub,
                graph,
                scope_manager,
                lang_hint,
                _file_param_type_cache,
                _assigned_by_scope_var,
            )
            if not attr_type:
                return None
            inferred = (attr_type, "receiver_type")
        else:
            # 1. Infer the receiver variable's declared type
            inferred = self._infer_variable_type_with_source(
                receiver_var,
                stub,
                graph,
                scope_manager,
                lang_hint,
                _file_param_type_cache,
                _assigned_by_scope_var,
            )
            if not inferred:
                return None
        var_type, tier = inferred

        # 2. Look up method on the type: try "Type.method_name"
        qualified = f"{var_type}.{method_name}"
        result = scope_manager.resolve_symbol_dotpath(qualified, lang_hint)
        if result:
            if getattr(result, "is_ambiguous", False):
                return None
            if result.is_external:
                # Synthesized external members aren't verified export hits;
                # route them through the shared registration+materialization
                # helper so endpoint/provenance invariants stay identical.
                _register_synthesized_external(graph, scope_manager, result, qualified)
            return result, tier

        # 2b. Member scan — method entity names carry `_[paramhash]` suffixes
        # that dotpath cannot match. Resolve the inferred type to its entity
        # and scan its file for `<Type>.<method>[_hash]` members; for module
        # receivers (`graph_service.get_entity()`), scan for top-level
        # `<method>[_hash]` callables.
        type_info = scope_manager.resolve_symbol_strict(var_type, lang_hint)
        if type_info is not None and not type_info.is_external:
            type_ent = graph.get_entity(type_info.symbol_id)
            if type_ent is not None:
                if type_ent.type in _TYPE_LIKE_ENTITY_TYPES:
                    prefix = f"{type_ent.name}.{method_name}"
                    match = self._find_member_callable(graph, type_ent.file, prefix)
                    if match is not None:
                        return (
                            SymbolInfo(
                                symbol_id=match.id,
                                symbol_type=match.type.name,
                                scope_path=match.file,
                                is_external=False,
                            ),
                            tier,
                        )
                elif type_ent.type in (EntityType.MODULE, EntityType.NAMESPACE):
                    match = self._find_member_callable(
                        graph, type_ent.file, method_name
                    )
                    if match is not None:
                        return (
                            SymbolInfo(
                                symbol_id=match.id,
                                symbol_type=match.type.name,
                                scope_path=match.file,
                                is_external=False,
                            ),
                            tier,
                        )

        # 3. Check stdlib method table for the inferred type. The hit came
        # from the stdlib lookup, not receiver-type inference — stamp
        # `stdlib_method` (0.90 tier) so provenance and confidence survive
        # instead of flattening to the weakest `receiver_type` tier.
        stdlib = self._check_stdlib_method(
            var_type, method_name, scope_manager, lang_hint
        )
        return (stdlib, "stdlib_method") if stdlib is not None else None

    @staticmethod
    def _find_member_callable(
        graph: "GraphBackend", file_path: str, expected_name: str
    ) -> "Entity | None":
        """Find a callable entity in ``file_path`` whose name is
        ``expected_name`` optionally suffixed by the ``_[paramhash]``
        disambiguator (``get_entity`` matches ``get_entity_[800748]``).
        """
        # entities_by_file iterates a set — order is PYTHONHASHSEED-salted.
        # Collect all matches, prefer an exact-name hit over a paramhash
        # suffix, tie-break by entity id so the pick is deterministic.
        matches = [
            ent
            for ent in graph.entities_by_file(file_path)
            if ent.type in _CALLABLE_MEMBER_TYPES
            and _member_name_matches(ent.name, expected_name)
        ]
        if not matches:
            return None
        matches.sort(key=lambda e: (e.name != expected_name, e.id))
        return matches[0]

    def _infer_variable_type(
        self,
        var_name: str,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
        _file_param_type_cache: "dict[str, dict[str, str]] | None" = None,
        _assigned_by_scope_var: "dict[tuple[str, str], list[tuple[int | None, str, str | None]]] | None" = None,
    ) -> str | None:
        """Infer the type of a variable from multiple sources.

        Back-compat wrapper around ``_infer_variable_type_with_source`` that
        discards the confidence-tier key (used by on-demand resolution paths
        and tests that only need the type name).
        """
        res = self._infer_variable_type_with_source(
            var_name,
            stub,
            graph,
            scope_manager,
            lang_hint,
            _file_param_type_cache,
            _assigned_by_scope_var,
        )
        return res[0] if res else None

    def _infer_variable_type_with_source(
        self,
        var_name: str,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
        _file_param_type_cache: "dict[str, dict[str, str]] | None" = None,
        _assigned_by_scope_var: "dict[tuple[str, str], list[tuple[int | None, str, str | None]]] | None" = None,
    ) -> "tuple[str, str] | None":
        """Infer ``(type_name, strategy_key)`` for a variable.

        The strategy key carries the T1 confidence tier of the winning
        source: ``receiver_param`` (0.90) for annotated parameters,
        ``receiver_assignment`` (0.75) for assignment/DI-default flow,
        ``receiver_type`` (0.65) for hints/self/static/fallback sources.

        Type inference sources (from Pyright and rust-analyzer research):
        1. self/this -> enclosing class type (from caller_scope)
        (former sources 2 receiver_type-hint and 3 declared_type scan were
        removed: nothing in extraction ever wrote those metadata keys)
        4. Parameter annotation in the enclosing callable's signature
           (``graph_svc: GraphService = Depends(...)``) — works without
           ``extract_parameters`` since signatures are always stored.
        5. Assignment binding — ``svc = get_graph_service()`` — callee's
           return annotation or class name (captured via ``assigned_to``
           edge metadata at extraction time).
        6. The receiver name itself resolves to a type-like entity
           (``GraphService.get_entity()`` static/class access).
        """
        caller_scope = stub.metadata.get("caller_scope", "") or ""

        # Source 1: self/this -> enclosing class type
        if var_name in ("self", "this", "cls"):
            # caller_scope format: "batho <pm> <pkg> <ver> <path/to/Class/method>"
            parts = caller_scope.split()
            if len(parts) >= 5:
                scope_path = parts[4]
            else:
                scope_path = caller_scope
            # Walk the scope path segments from innermost outward looking for a class
            segments = scope_path.split("/")
            for seg in reversed(segments):
                seg = seg.split("#")[0].split("(")[0]
                if not seg or seg == var_name:
                    continue
                result = scope_manager.resolve_symbol_strict(seg)
                if result and result.symbol_type in (
                    "CLASS",
                    "STRUCT",
                    "TRAIT",
                    "INTERFACE",
                ):
                    return seg, "receiver_type"
            # 1b: enclosing class via the caller entity's parent chain —
            # the scope path embeds `ClassName#method` for methods.
            caller_ent = graph.get_entity(caller_scope) if caller_scope else None
            while caller_ent is not None:
                if caller_ent.type in _TYPE_LIKE_ENTITY_TYPES:
                    return caller_ent.name, "receiver_type"
                parent_id = getattr(caller_ent, "parent_id", None)
                caller_ent = graph.get_entity(parent_id) if parent_id else None
            return None

        # Sources 2/3 removed: `stub.metadata["receiver_type"]` and
        # `entity.metadata["declared_type"]` were read here but nothing in
        # extraction ever wrote those keys — dead inference sources.
        stub_file = getattr(stub, "file", "")

        # Source 4: parameter annotation of the enclosing callable.
        # `caller_scope` IS the enclosing entity's id — its signature holds
        # `graph_svc: GraphService = Depends(get_graph_service)` even when
        # extract_parameters is off (signatures are always captured).
        caller_ent = graph.get_entity(caller_scope) if caller_scope else None
        if caller_ent is not None:
            sig = getattr(caller_ent, "signature", None)
            if sig:
                ann, default = _signature_param_map(sig).get(var_name, (None, None))
                if ann:
                    picked = _pick_type_ident(ann)
                    if picked:
                        return picked, "receiver_param"
                if default:
                    picked = self._default_expr_type(
                        default, graph, scope_manager, lang_hint
                    )
                    if picked:
                        return picked, "receiver_assignment"

        # Source 5: assignment binding — `svc = get_graph_service()` records
        # `assigned_to: "svc"` on the callee's edge at extraction time.
        # Bindings carry the assignment's line (edge ``line_number``): only
        # assignments at or before the call site (``stub.start_line``) are
        # eligible and the latest wins, so a reassignment
        # (``svc = a(); svc.x(); svc = b(); svc.y()``) infers ``y`` from ``b``,
        # not ``a``. A call that precedes every assignment gets no type from
        # this source — a later assignment cannot have influenced it. Edges
        # without positions (legacy artifacts) fall back to first-match order.
        if caller_scope and _assigned_by_scope_var is not None:
            bindings = _assigned_by_scope_var.get((caller_scope, var_name), ())
            positioned = [b for b in bindings if b[0] is not None]
            stub_line = getattr(stub, "start_line", 0) or 0
            if positioned and stub_line:
                eligible = [b for b in positioned if b[0] <= stub_line]
                if eligible:
                    _line, target_id, inner_callee = max(eligible, key=lambda c: c[0])
                    picked = self._call_result_type(
                        target_id, inner_callee, graph, scope_manager, lang_hint
                    )
                    if picked:
                        return picked, "receiver_assignment"
                    # Strict: the latest binding defines the variable's type;
                    # if its callee's type is unknown, an earlier binding
                    # must not shadow it.
                    return None
            else:
                # No usable position on the stub (or no positioned bindings):
                # fall back to first-match order, in capture sequence.
                for _line, target_id, inner_callee in bindings:
                    picked = self._call_result_type(
                        target_id, inner_callee, graph, scope_manager, lang_hint
                    )
                    if picked:
                        return picked, "receiver_assignment"

        # Source 5b: import alias — `import pyarrow as pa` binds the local
        # name pa to the pyarrow module. Captured at stub creation into
        # stub.metadata["receiver_aliases"] (file-local by Python semantics).
        aliases = (getattr(stub, "metadata", None) or {}).get("receiver_aliases") or {}
        if var_name in aliases:
            return aliases[var_name], "receiver_alias"

        # Source 6: the receiver name itself resolves to a type-like entity —
        # `GraphService.get_entity()` (staticmethod/class access) or an
        # imported module (`graph_service.get_entity()` returns the MODULE
        # entity; member scan in _resolve_method_call handles it via
        # the module branch, but returning the name here lets the type
        # resolution proceed for both cases).
        if var_name:
            info = scope_manager.resolve_symbol_strict(var_name, lang_hint)
            if info is not None:
                ent = graph.get_entity(info.symbol_id)
                if ent is not None and (
                    ent.type in _TYPE_LIKE_ENTITY_TYPES
                    or ent.type in (EntityType.MODULE, EntityType.NAMESPACE)
                ):
                    # Type-like access (`GraphService.get_entity()`) or an
                    # imported module (`graph_service.get_entity()`) — the
                    # member scan handles modules via the module branch.
                    return ent.name, "receiver_type"
                # External module alias (`import pyarrow as pa`): the module
                # qname types the receiver — member lookup synthesizes under
                # it via dotpath prefix rules.
                if info.is_external and info.symbol_id.endswith("/"):
                    qname = _external_qualified_name(info.symbol_id)
                    if qname:
                        return qname, "receiver_type"

        # Source 4b (weakest): file-wide parameter annotations — same param
        # name annotated elsewhere in the file.
        if stub_file:
            if _file_param_type_cache is not None:
                if stub_file not in _file_param_type_cache:
                    fmap: dict[str, str] = {}
                    # entities_by_file iterates a set — process the enclosing
                    # callable's signature first, then entities sorted by id,
                    # so first-wins ties resolve deterministically.
                    _ents = sorted(
                        graph.entities_by_file(stub_file), key=lambda e: e.id
                    )
                    _ents.sort(key=lambda e: e.id != caller_scope)
                    for entity in _ents:
                        esig = getattr(entity, "signature", None)
                        if not esig:
                            continue
                        for pname, (ann, _default) in _signature_param_map(
                            esig
                        ).items():
                            if ann and pname not in fmap:
                                picked = _pick_type_ident(ann)
                                if picked:
                                    fmap[pname] = picked
                    _file_param_type_cache[stub_file] = fmap
                picked = _file_param_type_cache[stub_file].get(var_name)
                if picked:
                    return picked, "receiver_type"

        return None

    def _resolve_receiver_attr_type(
        self,
        receiver_chain: str,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
        _file_param_type_cache: "dict[str, dict[str, str]] | None" = None,
        _assigned_by_scope_var: "dict[tuple[str, str], list[tuple[int | None, str, str | None]]] | None" = None,
    ) -> str | None:
        """Type of a multi-segment receiver chain (``a.b`` in ``a.b.m()``).

        Tries the chain itself as a symbol (``pkg.sub`` module paths,
        ``Outer.Inner`` nested types); ``self.attr``/``this.attr``/``cls.attr``
        chains additionally try the enclosing-class-qualified attribute
        (``MyClass.db``) since instance attributes register under the class.
        Returns the resolved key for type-like/module targets; None when the
        intermediate attribute's type is unknowable — the caller then leaves
        the stub unresolved rather than guessing the base variable's type.
        """
        candidates = [receiver_chain]
        base, _, rest = receiver_chain.partition(".")
        if base in ("self", "this", "cls") and rest:
            enclosing = self._infer_variable_type_with_source(
                base,
                stub,
                graph,
                scope_manager,
                lang_hint,
                _file_param_type_cache,
                _assigned_by_scope_var,
            )
            if enclosing:
                candidates.insert(0, f"{enclosing[0]}.{rest}")
        for cand in candidates:
            info = scope_manager.resolve_symbol_strict(cand, lang_hint)
            if info is None or info.is_external:
                continue
            ent = graph.get_entity(info.symbol_id)
            if ent is None:
                continue
            if ent.type in _TYPE_LIKE_ENTITY_TYPES or ent.type in (
                EntityType.MODULE,
                EntityType.NAMESPACE,
            ):
                return cand
        return None

    def _default_expr_type(
        self,
        default_text: str,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
    ) -> str | None:
        """Type implied by a parameter default expression.

        ``Depends(get_graph_service)`` → tries `Depends` (external → skipped),
        then inner call `get_graph_service` → its return annotation.
        Iterates callables outermost→innermost so ``x = f(g())`` binds ``f``'s
        return type, not ``g``'s.
        """
        # DI-wrapper inner callee: `Depends(get_svc)` / `Depends(get_svc())`
        # — when the outer callee resolves external (`fastapi.Depends`) or
        # produces no type, the sole call/ident argument is the real type
        # producer (mirrors the `assigned_inner` threading of the Source-5
        # assignment path). Without it a bare `Depends` types the var as
        # `fastapi.Depends` and member calls fabricate external edges.
        for m in re.finditer(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*\(", default_text):
            picked = self._call_result_type(
                m.group(1),
                _single_call_arg_ident(default_text, m.end()),
                graph,
                scope_manager,
                lang_hint,
            )
            if picked:
                return picked
        return None

    def _call_result_type(
        self,
        callee: str,
        inner_callee: str | None,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
    ) -> str | None:
        """Type produced by calling ``callee`` — its return annotation, or the
        class name itself when the callee resolves to a type (constructor).

        ``callee`` may be an entity_id (resolved edge target), an
        ``unresolved:`` stub id, or a bare callee name. ``inner_callee`` is the
        single-call-argument wrapper's inner callee (e.g. ``get_graph_service``
        inside ``Depends(get_graph_service)``) tried when the outer callee
        yields no type.
        """
        ent = graph.get_entity(callee)
        names: tuple[str, ...] | None = None
        if callee.startswith("unresolved:"):
            # The callee is a contextual stub. The stub entity may already
            # exist in the graph (EXTERNAL_SYMBOL) — typing off the stub id
            # itself is meaningless; recover the real callee ref from the
            # stub's target_name metadata (falling back to the id tail).
            callee_key = (
                (ent.metadata or {}).get("target_name") if ent is not None else None
            ) or callee.rsplit("::", 1)[-1]
            names = (callee_key, callee_key.rsplit(".", 1)[-1])
            ent = None
        elif ent is None:
            names = (callee,)
        if names is not None:
            # Stub id or bare callee name — resolve it (full dotted form
            # first, then last segment).
            for callee_name in names:
                info = scope_manager.resolve_symbol_dotpath(callee_name, lang_hint)
                if info is not None and info.is_external:
                    # External constructor/type — no entity may be
                    # materialized yet; the qualified name still types the
                    # binding (e.g. `app = FastAPI()` → `fastapi.FastAPI`).
                    # A DI wrapper's inner callee is preferred when present
                    # (`x = Depends(get_svc())` types x as get_svc's return);
                    # when the inner callee yields no type the wrapper's own
                    # qname must NOT be returned — `x = Depends(<unresolvable>)`
                    # must not type `x` as `fastapi.Depends`.
                    if inner_callee:
                        return self._call_result_type(
                            inner_callee, None, graph, scope_manager, lang_hint
                        )
                    qname = _external_qualified_name(info.symbol_id)
                    if qname and (
                        qname.rsplit(".", 1)[-1][:1].isupper()
                        or info.symbol_id.endswith("/")
                    ):
                        # Module externals (`pa = pyarrow`) type the binding
                        # regardless of case — the member lookup synthesizes
                        # under the module qname.
                        return qname
                    continue
                if info is not None:
                    ent = graph.get_entity(info.symbol_id)
                    break

        if ent is not None:
            if ent.type in _TYPE_LIKE_ENTITY_TYPES:
                return ent.name
            if ent.type in _CALLABLE_MEMBER_TYPES:
                rt = _return_type_name(getattr(ent, "signature", None))
                if rt:
                    return rt
            if ent.type == EntityType.EXTERNAL_SYMBOL:
                # External constructor (`app = FastAPI()`) — the binding's
                # type is the external class; member joins synthesize under
                # its qualified name via dotpath prefix rules. Only
                # capitalized externals count as type producers —
                # `x = pkg.func()` must not fabricate `pkg.func.member`.
                # A DI wrapper's inner callee (`x = Depends(get_svc())`)
                # still wins when it yields a type — and when it doesn't, the
                # wrapper's qname is wrong rather than merely unknown.
                if inner_callee:
                    return self._call_result_type(
                        inner_callee, None, graph, scope_manager, lang_hint
                    )
                qname = _external_qualified_name(ent.id)
                if qname and (
                    qname.rsplit(".", 1)[-1][:1].isupper() or ent.id.endswith("/")
                ):
                    # Module externals (`pa = pyarrow`) type the binding
                    # regardless of case — the member lookup synthesizes
                    # under the module qname.
                    return qname

        if inner_callee:
            return self._call_result_type(
                inner_callee, None, graph, scope_manager, lang_hint
            )
        return None

    def _resolve_package_alias(
        self,
        target_name: str,
        scope_manager: ScopeManager,
        lang_hint: str | None,
    ) -> Any | None:
        """Resolve an import-path ref against file-path-registered modules.

        Refs use the *import* namespace (`app.services.errors.ServiceError`,
        `@/components/x.Button`); project symbols register under the *file
        path* (`backend.app.services.errors.ServiceError`). Two derived
        bridges, both name-free (T11):

        - tsconfig/manifest alias pairs rewrite the ref prefix
          (`@/…` → `src/…`).
        - module-suffix alignment: split the ref into (module, symbol) at
          each boundary and match the module part as a path suffix against
          registered MODULE keys — unique suffix only; ambiguous suffixes
          are skipped rather than fabricating an edge.
        """
        index = getattr(scope_manager, "_batho_module_suffix_index", None)
        alias_pairs = getattr(scope_manager, "_batho_alias_pairs", None)
        if index is None or alias_pairs is None:
            root = self._root or get_active_root()
            _, alias_pairs = manifest_roots_and_aliases(root) if root else ([], [])
            index = build_module_suffix_index(scope_manager)
            scope_manager._batho_module_suffix_index = index
            scope_manager._batho_alias_pairs = alias_pairs
        if not index:
            return None

        for cand in alias_candidates(target_name, alias_pairs):
            parts = cand.split(".")
            for i in range(len(parts) - 1, 0, -1):
                mod, sym = ".".join(parts[:i]), ".".join(parts[i:])
                keys = index.get(mod)
                if keys and len(keys) == 1:
                    info = scope_manager.resolve_symbol_strict(
                        f"{next(iter(keys))}.{sym}", lang_hint
                    )
                    if (
                        info is not None
                        and not info.is_external
                        and not getattr(info, "is_ambiguous", False)
                    ):
                        return info
            # The whole ref may name a module itself (`app.services.errors`).
            keys = index.get(cand)
            if keys and len(keys) == 1:
                info = scope_manager.resolve_symbol_strict(next(iter(keys)), lang_hint)
                if (
                    info is not None
                    and not info.is_external
                    and not getattr(info, "is_ambiguous", False)
                ):
                    return info
        return None

    def _check_stdlib_method(
        self,
        var_type: str,
        method_name: str,
        scope_manager: ScopeManager,
        lang_hint: str | None = None,
    ) -> Any | None:
        """Check if method_name is a known stdlib method on var_type.

        Uses the StdlibSymbolTable to verify the method exists on the type,
        then resolves the stdlib module as the resolution target.
        """
        from batho.modules.dependency.stdlib_tables import StdlibSymbolTable

        table = StdlibSymbolTable()
        module_path = self._TYPE_TO_STDLIB_MODULE.get(var_type, var_type)

        # Try Rust first (most common case for the tokenizers benchmark),
        # then JavaScript/TypeScript.
        for lang in ("rust", "javascript", "typescript"):
            methods = table.get_symbols(lang, module_path)
            if methods and method_name in methods:
                return scope_manager.resolve_symbol_dotpath(module_path, lang_hint)

        return None
