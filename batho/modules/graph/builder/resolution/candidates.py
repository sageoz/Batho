"""batho/modules/graph/builder/resolution/candidates.py — single-pass candidate resolution pipeline.

Runs the full strategy cascade once per stub, collecting every distinct
candidate so ambiguity analysis needs no re-resolution (T08).
"""

from __future__ import annotations

import posixpath
from pathlib import Path
from typing import TYPE_CHECKING, Any

from batho.core.schemas import Entity
from batho.modules.extraction.scope_manager import ScopeManager
from batho.modules.graph.builder.resolution.common import _STDLIB_MODULE_PREFIXES
from batho.modules.graph.builder.resolution.external import (
    _register_synthesized_external,
)

if TYPE_CHECKING:
    from batho.modules.graph.builder.protocol import GraphBackend


class StubCandidateResolutionMixin:
    """Single-pass stub candidate resolution and ambiguity detection."""

    logger: Any
    _root: Path | None
    _stub_file_norm: dict[str, str]
    _stub_strategy_meta: dict[str, dict[str, Any]]

    def _resolve_stub_with_candidates(
        self,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
        _siblings_by_scope: "dict[str, list[Entity]] | None" = None,
        _file_param_type_cache: "dict[str, dict[str, str]] | None" = None,
        _assigned_by_scope_var: "dict[tuple[str, str], list[tuple[int | None, str, str | None]]] | None" = None,
    ) -> tuple[Any, str, list[tuple[Any, str]]]:
        """Run the full resolution pipeline once, collecting all candidates.

        This merges the primary resolution and ambiguity detection into a single
        pass: the first successful strategy becomes the primary (matching
        _resolve_single_stub's priority order), and all other distinct targets
        are collected as candidates for ambiguity analysis (T08).

        Returns:
            (primary_info, primary_strategy, all_candidates) where
            all_candidates is a list of (info, strategy) pairs including
            the primary. primary_info is None if unresolved.
        """
        target_name = stub.metadata.get("target_name")
        if not target_name:
            return None, "unresolved", []

        caller_scope = stub.metadata.get("caller_scope")
        lang_hint = self._lang_hint_for_stub(stub)
        all_candidates: list[tuple[Any, str]] = []
        seen_ids: set[str] = set()
        primary_info = None
        primary_strategy = "unresolved"
        exact_ambiguity_candidates: list[Any] = []

        def _try(info, strat):
            """Record a candidate. Sets primary on first success."""
            nonlocal primary_info, primary_strategy
            if not info:
                return
            if getattr(info, "is_ambiguous", False):
                return
            # A contextual stub is a reference-site record, never a
            # resolution target: registering one as a candidate lets
            # exact_match resolve stubs to stubs (or to themselves).
            if info.symbol_id.startswith("unresolved:"):
                return
            if info.symbol_id == stub.id:
                return
            if getattr(info, "is_heuristic", False) and strat == "exact_match":
                strat = "external_prefix"
            if info.symbol_id not in seen_ids:
                seen_ids.add(info.symbol_id)
                all_candidates.append((info, strat))
                if primary_info is None:
                    primary_info = info
                    primary_strategy = strat

        stub_file = getattr(stub, "file", "") or ""
        # Module symbols register under repo-relative dotted paths, so the
        # importer's file path must be normalized to repo-relative first —
        # stub.file is absolute on most builds. `self._root` is resolved
        # once at __init__ (loop-invariant) and `sf.resolve()` costs a
        # realpath syscall per distinct path, so the normalized form is
        # cached per raw path rather than recomputed per stub.
        if stub_file:
            if stub_file not in self._stub_file_norm:
                norm = stub_file
                sf = Path(stub_file)
                if sf.is_absolute() and self._root is not None:
                    try:
                        norm = sf.resolve().relative_to(self._root).as_posix()
                    except (ValueError, OSError):
                        norm = sf.as_posix().lstrip("/")
                self._stub_file_norm[stub_file] = norm
            stub_file = self._stub_file_norm[stub_file]

        # 0. Crate-scoped rewrite — `crate.<tail>` (the dot-normalized
        # `crate::` ref) is crate-root-relative, but the literal `crate.`
        # alias space is ONE global namespace: in a multi-crate workspace
        # same-named modules collide last-write-wins. The caller's own
        # crate spelling (the `<crate>/src` layout prefix on its file path)
        # is tried BEFORE the shared space so `crate::` edges stay
        # crate-local.
        if target_name.startswith("crate.") and stub_file:
            fparts = stub_file.split("/")
            if "src" in fparts[:-1]:
                base = ".".join(fparts[: fparts.index("src") + 1])
                _try(
                    scope_manager.resolve_symbol_strict(
                        f"{base}.{target_name[6:]}", lang_hint
                    ),
                    "scope_qualified",
                )

        # 1. Try resolving target_name directly — strict exact match only.
        # dotpath's external-prefix synthesis must not run at this step: it
        # would fabricate an external ghost as primary before first-party
        # package-alias resolution (1a) can reach the real local entity.
        _exact_info = scope_manager.resolve_symbol_strict(target_name, lang_hint)
        if _exact_info is not None and getattr(_exact_info, "is_ambiguous", False):
            # Preserve the full collision set; only an evidence-bearing
            # strategy (package_alias/import/scope/method) may pick one.
            # If none does, emit explicit ambiguity below — never an
            # insertion-order exact winner (ARCH-GRAPH-010).
            if hasattr(scope_manager, "resolve_symbol_candidates"):
                exact_ambiguity_candidates = list(
                    scope_manager.resolve_symbol_candidates(target_name, lang_hint)
                )
            else:
                exact_ambiguity_candidates = []
        else:
            _try(_exact_info, "exact_match")

        # 1a. Package-alias: align import-path refs against file-path-registered
        # modules (marker-chain/manifest evidence + suffix matching), so
        # `app.services.x.Y` finds `backend/app/services/x.py::Y` and tsconfig
        # alias refs like `@/lib/z.W` reach `src/lib/z` — first-party before
        # any external-prefix synthesis can claim the target.
        alias_info = self._resolve_package_alias(target_name, scope_manager, lang_hint)
        if alias_info is not None:
            _try(alias_info, "package_alias")

        # 1a-ext. External-prefix synthesis — deliberately AFTER first-party
        # strategies so a fabricated external can never keep primary over a
        # real local entity. dotpath re-runs the exact match internally;
        # seen_ids dedupes when 1 already found it.
        _try(
            scope_manager.resolve_symbol_dotpath(target_name, lang_hint),
            "external_prefix",
        )

        # 1b. Stdlib-prefix fast-path
        if "." in target_name:
            first_segment = target_name.split(".")[0]
            if first_segment in _STDLIB_MODULE_PREFIXES or first_segment.startswith(
                "std::"
            ):
                _try(
                    scope_manager.resolve_symbol_dotpath(first_segment, lang_hint),
                    "stdlib_method",
                )

        # 1c. Receiver-type-aware method resolution — the tier key varies with
        # the inference source (receiver_param 0.90 / receiver_assignment 0.75
        # / receiver_type 0.65, per T1 spec).
        method_res = self._resolve_method_call_with_tier(
            stub,
            graph,
            scope_manager,
            lang_hint,
            _file_param_type_cache,
            _assigned_by_scope_var,
        )
        if method_res is not None:
            _try(*method_res)

        # 1c-self. T34: intra-class `self.<name>` calls — the enclosing class
        # is recovered from the caller entity's parent chain, the member is
        # scanned on the class's own file, then along the INHERITS chain
        # (MRO). Strictly additive: fires only when the receiver-typing tiers
        # above found nothing, so existing receiver_* strategies are never
        # shadowed (a direct-scope tier is stronger evidence than the
        # 0.65 receiver_type fallback it replaces only on the gap it fills).
        if primary_info is None:
            self_res = self._resolve_enclosing_class_method(stub, graph, lang_hint)
            if self_res is not None:
                _try(*self_res)

        # 2. Try building qualified path from parent stubs
        for parent_id in sorted(graph.neighbors(stub.id, "in")):
            source_ent = graph.get_entity(parent_id)
            if source_ent and source_ent.is_contextual_stub:
                parent_name = source_ent.metadata.get("target_name")
                if parent_name:
                    full_path = f"{parent_name}.{target_name}"
                    _try(
                        scope_manager.resolve_symbol_dotpath(full_path, lang_hint),
                        "parent_chain",
                    )

        # 2b. Sibling-module join — attribute refs like `pydantic.Field(...)`
        # emit sibling stubs ("pydantic" + "Field") under the same caller_scope
        # with no stub->stub edge, so parent_chain cannot reach them. Join each
        # sibling's target_name with this leaf and try the qualified path; only
        # joins that hit a registered symbol resolve (the export table is the
        # false-positive guard). Strict resolution is required here —
        # resolve_symbol_dotpath synthesizes member ids under external module
        # prefixes without checking the export table, which would fabricate
        # `structlog/foo`-style edges for any unresolved bare name co-scoped
        # with a module import.
        if "." not in target_name and caller_scope and _siblings_by_scope:
            for sib in sorted(
                _siblings_by_scope.get(caller_scope, ()), key=lambda ent: ent.id
            ):
                if sib.id == stub.id:
                    continue
                sib_tn = sib.metadata.get("target_name")
                if not sib_tn:
                    continue
                # Guard: only join when the sibling is a module/namespace —
                # a sibling that resolves to a class/function (id not ending
                # in "/") would produce bogus member-of-class targets like
                # ".../BaseModel().Field". Unregistered siblings (project
                # module paths) stay eligible — their joined path can still
                # exact-match a registered qualified project symbol.
                sib_info = scope_manager.resolve_symbol(sib_tn, lang_hint)
                if sib_info is not None and not sib_info.symbol_id.endswith("/"):
                    continue
                _try(
                    scope_manager.resolve_symbol_strict(
                        f"{sib_tn}.{target_name}", lang_hint
                    ),
                    "sibling_module",
                )

        # 3a. T12: importer-relative specifiers — './x', '../x', '/x' address
        # files, so join against the stub's real file directory (stub.file),
        # not the caller-scope entity path (whose tail segment is an entity,
        # not a directory). Leading '/' is repo-root-relative (bundler
        # convention); '../' collapses via normpath — paths escaping root
        # yield no candidate (a bare-name fallback could fabricate an edge).
        if target_name.startswith(("./", "../", "/")) and not target_name.startswith(
            "//"
        ):
            if target_name.startswith("/"):
                qualified_try = target_name.lstrip("/")
            elif stub_file:
                if "/" in stub_file:
                    qualified_try = posixpath.normpath(
                        f"{stub_file.rsplit('/', 1)[0]}/{target_name}"
                    )
                else:
                    # Root-level importer — the specifier itself is already
                    # root-relative, and `../` escapes the root outright
                    # (rsplit on a slash-less name would treat the filename
                    # as its own dir and mask the escape).
                    qualified_try = posixpath.normpath(target_name)
                # Root-escaping specifiers produce no candidate — the old
                # `lstrip("./")` fallback stripped ALL leading dots into a
                # bare-name lookup that could hit an unrelated registered
                # symbol, fabricating an IMPORTS edge.
                if qualified_try == ".." or qualified_try.startswith("../"):
                    qualified_try = ""
            else:
                qualified_try = ""
            if qualified_try:
                info = scope_manager.resolve_symbol_strict(qualified_try, lang_hint)
                if not info:
                    info = scope_manager.resolve_symbol_strict(
                        qualified_try.replace("/", "."), lang_hint
                    )
                if not info and "-" in qualified_try:
                    # Module ids are snake_cased — 'spatial-collision.ts'
                    # registers as 'spatial_collision'.
                    info = scope_manager.resolve_symbol_strict(
                        qualified_try.replace("-", "_"), lang_hint
                    )
                if not info and "." in qualified_try.rsplit("/", 1)[-1]:
                    # Specifier may carry an explicit extension ('./x.ts')
                    # while modules register under the stem.
                    info = scope_manager.resolve_symbol_strict(
                        qualified_try.rsplit(".", 1)[0], lang_hint
                    )
                _try(info, "relative_path")

        # 3a-py. T33: Python dotted-relative imports — `from .writer import
        # read_ipc_table` captures target_name '.writer.read_ipc_table'.
        # Leading dots address the importer's package chain (PEP 328: one dot
        # = the current package, two the parent); ascents are bounded at the
        # top-level package by the package-roots machinery, module/member
        # split tries the longest module prefix that is a tracked file, and
        # the member must name an entity anchored in that module's file.
        # Same `relative_path` tier and confidence as the JS specifier path
        # above, gated on the Python-first-party shape so the JS path is
        # untouched.
        if primary_info is None:
            py_rel_res = self._resolve_python_relative_import(
                graph,
                target_name,
                stub_file,
                lang_hint,
            )
            if py_rel_res is not None:
                _try(*py_rel_res)

        # 3. Caller-scope qualified path — prefer the stub's real file dir
        # (stub.file): caller_scope paths are '<module>/<Entity>' shaped, so
        # a rsplit-derived 'parent dir' can land one level too deep inside the
        # module segment.
        dirs_to_try: list[str] = []
        if stub_file and "/" in stub_file:
            dirs_to_try.append(stub_file.rsplit("/", 1)[0])
        if caller_scope:
            parts = caller_scope.split()
            scope_path = parts[4] if len(parts) >= 5 else caller_scope
            base_path = scope_path.split("#")[0].split("(")[0]
            if "/" in base_path:
                scope_dir = base_path.rsplit("/", 1)[0]
                if scope_dir not in dirs_to_try:
                    dirs_to_try.append(scope_dir)
        for parent_dir in dirs_to_try:
            qualified_try = f"{parent_dir}/{target_name}"
            info = scope_manager.resolve_symbol_strict(qualified_try, lang_hint)
            if not info:
                info = scope_manager.resolve_symbol_strict(
                    qualified_try.replace("/", "."), lang_hint
                )
            _try(info, "scope_qualified")

        # 3b. T34: module-bounded attribute reads — `batho.mcp.errors.CLIENT_ERROR`
        # where the dotted chain walks to a first-party module and the
        # trailing attribute has no symbol-level entity: resolve the read to
        # the module entity (file-granularity dependency, 0.70) and preserve
        # the attribute name in `bounded_attribute` provenance so a future
        # constant-extraction pass can re-refine these resolutions.
        if primary_info is None:
            bounded_res = self._resolve_module_attribute_bounded(
                stub,
                graph,
                scope_manager,
                lang_hint,
            )
            if bounded_res is not None:
                _try(*bounded_res)

        if primary_info is None and exact_ambiguity_candidates:
            ordered = sorted(
                exact_ambiguity_candidates,
                key=lambda info: (info.symbol_id, info.symbol_type),
            )
            return (
                ordered[0],
                "ambiguous",
                [(info, "ambiguous") for info in ordered],
            )
        if primary_info is None:
            variant_targets = stub.metadata.get("import_target_variants") or ()
            if isinstance(variant_targets, (list, tuple)):
                for variant in variant_targets:
                    if (
                        not isinstance(variant, str)
                        or not variant
                        or variant == target_name
                    ):
                        continue
                    variant_meta = dict(stub.metadata)
                    variant_meta["target_name"] = variant
                    variant_meta.pop("import_target_variants", None)
                    variant_stub = stub._evolve(metadata=variant_meta)
                    v_info, v_strategy, v_all = self._resolve_stub_with_candidates(
                        variant_stub,
                        graph,
                        scope_manager,
                        _siblings_by_scope,
                        _file_param_type_cache,
                        _assigned_by_scope_var,
                    )
                    if v_info is not None and v_strategy != "ambiguous":
                        _try(v_info, v_strategy)
                        for cand_info, cand_strategy in v_all:
                            _try(cand_info, cand_strategy)
                    if primary_info is not None:
                        break
        if primary_info is None:
            return None, "unresolved", all_candidates
        if (
            getattr(primary_info, "is_heuristic", False)
            and getattr(primary_info, "is_external", False)
            and not getattr(primary_info, "is_ambiguous", False)
        ):
            _register_synthesized_external(
                graph, scope_manager, primary_info, target_name
            )
            extra = self._stub_strategy_meta.setdefault(stub.id, {})
            extra["external_unverified"] = True
        return primary_info, primary_strategy, all_candidates

    def _resolve_single_stub(
        self,
        stub: Entity,
        graph: "GraphBackend",
        scope_manager: ScopeManager,
    ) -> tuple[Any, str]:
        """Resolve a single stub using the full resolution pipeline.

        Thin wrapper around _resolve_stub_with_candidates that returns only
        the primary result. Kept for backward compatibility with tests and
        callers that don't need ambiguity candidates.

        Returns:
            (resolved_info, strategy) — resolved_info is the ResolvedInfo
            object from the scope manager, or None if unresolved. strategy
            is the resolution strategy string used for confidence scoring.
        """
        primary_info, primary_strategy, _ = self._resolve_stub_with_candidates(
            stub, graph, scope_manager
        )
        # Back-compat wrapper: no metadata channel here — discard any
        # strategy provenance so it cannot leak into a later stub's merge.
        self._stub_strategy_meta.pop(stub.id, None)
        return primary_info, primary_strategy

    def _check_ambiguity(
        self,
        resolved_info: Any,
        strategy: str,
        all_candidates: list[tuple[Any, str]],
    ) -> tuple[float, dict[str, Any]]:
        """Check if a resolution is ambiguous (multiple equally-plausible candidates).

        Takes pre-computed candidates from _resolve_stub_with_candidates,
        making this a cheap set-difference — no re-resolution needed.

        Returns (confidence, metadata_updates) — if ambiguous, confidence is 0.5
        and metadata includes ambiguous=True and ambiguous_candidates list.
        If not ambiguous, returns the original strategy confidence and empty metadata.

        Tie-break convention: the "primary" resolution is always the first
        strategy that succeeds in the pipeline's priority order
        (exact_match > package_alias > external_prefix > stdlib_method >
        receiver_param > receiver_assignment > receiver_type >
        enclosing_class_method > parent_chain >
        sibling_module > relative_path > scope_qualified >
        module_attribute_bounded). If a later
        strategy also resolves to a different target, the edge is marked
        ambiguous but the primary target is kept as the resolved target.
        This is deterministic — the same input always produces the same
        primary and the same ambiguous_candidates list.
        """
        # Filter to distinct target IDs different from the primary resolution.
        # Exclude external symbols — they are synthesized from module prefix
        # matches and don't represent real ambiguity.
        other_candidates = [
            (info, strat)
            for info, strat in all_candidates
            if info.symbol_id != resolved_info.symbol_id
            and not getattr(info, "is_external", False)
        ]

        if len(other_candidates) == 0:
            # Single candidate — not ambiguous. Unverified external-prefix
            # synthesis is capped at the external_prefix tier regardless of
            # which tier synthesised the member (ARCH-GRAPH-001).
            conf_map = self._resolution_confidence_map()
            confidence = conf_map.get(strategy, 0.5)
            if getattr(resolved_info, "is_heuristic", False):
                confidence = min(confidence, conf_map["external_prefix"])
            return confidence, {}

        # Multiple candidates — explicit ambiguity with deterministic sorted
        # candidate ids (insertion/registration order never leaks).
        unique_ids = sorted(
            {resolved_info.symbol_id} | {info.symbol_id for info, _ in other_candidates}
        )
        return self._resolution_confidence_map()["ambiguous"], {
            "ambiguous": True,
            "ambiguous_candidates": unique_ids,
        }
