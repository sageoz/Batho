"""batho_plugin/rule_actions.py — action application, capture templating,
and verification checks.

Applies a matched rule's metadata/tag/verification actions in-place with
first-writer-wins scalar ownership, substitutes ``{1}``/``{name}`` capture
references from the rule's first regex match, and validates capture
references at load time.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from batho_plugin.rule_match import _to_relative_posix
from batho_plugin.rule_models import RuleDefinition

from batho.core.schemas import Entity, EntityType
from batho.utils.logging import get_logger

_LOGGER = get_logger(__name__, component="bsg_rules")

_CAPTURE_REF_NAME_RE = re.compile(r"[A-Za-z_]\w*\Z")
_CAPTURE_REF_BODY_RE = re.compile(r"\d+|[A-Za-z_]\w*\Z")


def _derive_scope_tier(entity: Entity) -> str:
    """Map entity shape to one of GLOBAL/MODULE/CLASS/LOCAL tiers."""

    if entity.type in {
        EntityType.MODULE,
        EntityType.NAMESPACE,
        EntityType.ENTRY_POINT,
        EntityType.DOCUMENT,
    }:
        return "GLOBAL"

    if entity.type in {
        EntityType.CLASS,
        EntityType.STRUCT,
        EntityType.INTERFACE,
        EntityType.TRAIT,
        EntityType.ENUM,
        EntityType.SECTION,
    }:
        return "MODULE"

    if entity.type in {EntityType.METHOD, EntityType.FIELD, EntityType.PROPERTY}:
        return "CLASS"

    if entity.parent_id:
        return "LOCAL"

    return "MODULE"


def _derive_service_tag(rel_file_path: str) -> str | None:
    # FAST PATH: String split instead of Path.parts
    parts = [
        part
        for part in rel_file_path.replace("\\", "/").split("/")
        if part and part != "."
    ]
    if not parts:
        return None

    for marker in ("services", "service", "apps", "modules"):
        if marker in parts:
            idx = parts.index(marker)
            if idx + 1 < len(parts):
                return parts[idx + 1]

    if len(parts) >= 2 and parts[0] in {"backend", "frontend", "api"}:
        return parts[1]

    return None


def _capture_group_text(match: "re.Match[str]", ref: "str | int") -> str:
    """Text of a capture group; non-participating groups substitute empty."""
    try:
        text = match.group(ref)
    except (IndexError, KeyError):
        return ""
    return text or ""


def _substitute_capture_refs(value: str, match: "re.Match[str] | None") -> str:
    """Substitute ``{1}``/``{name}`` capture references in a metadata value.

    ``{{``/``}}`` escape literal braces; a reference to a group that did not
    participate in the match substitutes as empty string. Values without
    brace references never reach here (callers gate on ``"{" in value``),
    and load-time validation guarantees every reference is addressable by
    the rule's first regex pattern — unparseable input is left literal as a
    defensive fallback only.
    """
    if match is None:
        return value
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == "{":
            if value.startswith("{{", i):
                out.append("{")
                i += 2
                continue
            end = value.find("}", i + 1)
            if end > i + 1:
                ref = value[i + 1 : end]
                if ref.isdigit():
                    out.append(_capture_group_text(match, int(ref)))
                    i = end + 1
                    continue
                if (
                    ref
                    and _CAPTURE_REF_NAME_RE.fullmatch(ref)
                    and ref in match.re.groupindex
                ):
                    out.append(_capture_group_text(match, ref))
                    i = end + 1
                    continue
            out.append("{")
            i += 1
        elif ch == "}":
            if value.startswith("}}", i):
                out.append("}")
                i += 2
            else:
                out.append("}")
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


class _CaptureReferenceError(ValueError):
    """T36: a metadata action value references captures the rule's first
    regex pattern cannot supply — a load-time validation failure, never a
    silent empty substitution at apply time."""


def _validate_group_ref(
    rule_id: str,
    key: str,
    ref: str,
    compiled: re.Pattern[str],
) -> None:
    """One capture reference must be addressable by the first pattern."""
    if ref.isdigit():
        index = int(ref)
        if index == 0:
            raise _CaptureReferenceError(
                f"rule '{rule_id}': metadata '{key}' references {{0}} — "
                "group numbering starts at 1 (the whole match is not "
                "addressable)"
            )
        if index > compiled.groups:
            raise _CaptureReferenceError(
                f"rule '{rule_id}': metadata '{key}' references {{{index}}} "
                f"but the rule's first regex pattern defines only "
                f"{compiled.groups} capture group(s)"
            )
        return
    if ref not in compiled.groupindex:
        raise _CaptureReferenceError(
            f"rule '{rule_id}': metadata '{key}' references {{{ref}}} but "
            "the rule's first regex pattern defines no such named group"
        )


def _validate_value_captures(
    rule_id: str,
    key: str,
    value: str,
    compiled: re.Pattern[str],
) -> None:
    """Scan one metadata value for well-formed capture references."""
    i = 0
    n = len(value)
    while i < n:
        if value[i] != "{":
            i += 1  # a bare '}' is always literal
            continue
        if value.startswith("{{", i):
            i += 2
            continue
        end = value.find("}", i + 1)
        ref = value[i + 1 : end] if end > i + 1 else None
        if ref is None or not _CAPTURE_REF_BODY_RE.fullmatch(ref):
            raise _CaptureReferenceError(
                f"rule '{rule_id}': metadata '{key}' has a malformed brace "
                f"reference in {value!r} — use {{1}}/{{name}} and escape "
                "literal braces as {{ and }}"
            )
        _validate_group_ref(rule_id, key, ref, compiled)
        i = end + 1


def _validate_capture_references(
    rule_id: str,
    metadata_values: dict[str, Any],
    regex_patterns: tuple[RegexMatcher, ...],
) -> None:
    """Load-time gate for capture-group templating (T36 F1.4/F1.6).

    Fails fast on: a brace reference with no `regex_patterns` declared,
    ``{0}``, positional references beyond the first pattern's group count,
    unknown named-group references, and malformed braces. Regex patterns
    themselves are compiled here read-only; pattern validity is reported by
    the existing structural pass, so an uncompilable pattern defers to it
    rather than raising twice.
    """
    templated = [
        (key, value)
        for key, value in sorted(metadata_values.items())
        if isinstance(value, str) and "{" in value
    ]
    if not templated:
        return
    if not regex_patterns:
        key, _value = templated[0]
        raise _CaptureReferenceError(
            f"rule '{rule_id}': metadata '{key}' uses a capture reference "
            "but the rule declares no regex_patterns"
        )
    try:
        compiled = re.compile(
            regex_patterns[0].pattern,
            re.IGNORECASE if regex_patterns[0].case_insensitive else 0,
        )
    except re.error:
        return
    for key, value in templated:
        _validate_value_captures(rule_id, key, value, compiled)


class _RuleApplyState(dict):
    """Per-entity tag cache carrying ownership + verification context.

    A dict subclass keeps the public ``_apply_rule_actions`` positional
    signature unchanged (Wave 1D isolation tests monkeypatch it) while giving
    the action engine out-of-band state: ``owned_keys`` implements
    first-writer-wins scalar metadata ownership, ``coverage_reports`` carries
    the per-file grouping used by ``verify_coverage``.
    """

    def __init__(
        self,
        initial: dict[str, set[str]] | None = None,
        *,
        owned_keys: set[str] | None = None,
        coverage_reports: dict[str, tuple[bool, str]] | None = None,
    ) -> None:
        super().__init__(initial or {})
        self.owned_keys: set[str] | None = owned_keys
        self.coverage_reports = coverage_reports


def _build_coverage_reports(
    entities: Iterable[Entity], root_path: Path
) -> dict[str, tuple[bool, str]]:
    """Per-file contiguity/overlap check over entity byte spans."""
    grouped: dict[str, list[Entity]] = defaultdict(list)
    for entity in entities:
        rel = _to_relative_posix(getattr(entity, "file", "") or "", root_path)
        grouped[rel].append(entity)
    reports: dict[str, tuple[bool, str]] = {}
    for rel, file_entities in grouped.items():
        ordered = sorted(
            file_entities,
            key=lambda ent: (
                int(ent.start_byte or 0),
                int(ent.end_byte or 0),
                str(ent.id),
            ),
        )
        cursor = 0
        ok = True
        reason = ""
        for ent in ordered:
            start = int(ent.start_byte or 0)
            end = int(ent.end_byte or 0)
            if end < start:
                ok, reason = False, "invalid_byte_range"
                break
            if start > cursor:
                ok, reason = False, "coverage_gap"
                break
            if start < cursor:
                ok, reason = False, "coverage_overlap"
                break
            cursor = end
        if ok and rel:
            candidate = Path(root_path) / rel
            try:
                if candidate.is_file():
                    file_size = candidate.stat().st_size
                    if cursor < file_size:
                        ok, reason = False, "coverage_gap"
                    elif cursor > file_size:
                        ok, reason = False, "coverage_beyond_file"
            except OSError as exc:
                _LOGGER.debug("coverage_file_stat_failed", path=rel, error=str(exc))
        reports[rel] = (ok, reason)
    return reports


def _verify_entity_coverage(
    entity: Entity,
    rel_file_path: str,
    coverage_reports: dict[str, tuple[bool, str]] | None,
) -> tuple[bool, str]:
    raw_bytes = getattr(entity, "raw_bytes", None)
    raw_content = getattr(entity, "raw_content", None)
    if raw_bytes is None and raw_content is None:
        return False, "missing_raw_content"
    start = int(entity.start_byte or 0)
    end = int(entity.end_byte or 0)
    if end < start:
        return False, "invalid_byte_range"
    if raw_bytes is not None:
        byte_length = len(raw_bytes)
    else:
        byte_length = len(str(raw_content).encode("utf-8"))
    if end - start != byte_length:
        return False, "byte_span_mismatch"
    if coverage_reports is not None:
        report = coverage_reports.get(rel_file_path)
        if report is not None and not report[0]:
            return False, report[1] or "coverage_gap"
    return True, ""


def _verify_entity_integrity(entity: Entity) -> tuple[bool, str]:
    content_hash = getattr(entity, "content_hash", None)
    if not isinstance(content_hash, str) or not content_hash.strip():
        return False, "missing_content_hash"
    raw_bytes = getattr(entity, "raw_bytes", None)
    raw_content = getattr(entity, "raw_content", None)
    if raw_bytes is not None:
        payload = bytes(raw_bytes)
    elif raw_content is not None:
        payload = str(raw_content).encode("utf-8")
    else:
        return False, "missing_raw_content"
    actual = hashlib.sha256(payload).hexdigest()
    if actual != content_hash.strip().lower():
        return False, "hash_mismatch"
    return True, ""


def _apply_rule_actions(
    rule: "RuleDefinition",
    entity: "Entity",
    rel_file_path: str,
    metadata: dict[str, Any],
    entity_tags_cache: dict[str, set[str]],
    regex_match: "re.Match[str] | None" = None,
) -> tuple[bool, set[str]]:
    """Apply all actions of a matched rule to *metadata* in-place.

    Returns ``(changed, updated_entity_tags)`` so callers can propagate tag
    cache updates without re-deriving them. ``entity_tags_cache`` is mutated
    when ``add_usn_tags`` fires; callers may pass a :class:`_RuleApplyState`
    to enable first-writer-wins scalar ownership and verification context.

    ``regex_match`` is the rule's first regex-pattern match (T36): metadata
    string values carrying capture references are substituted from it.
    Values without brace references pass through byte-identical (the
    zero-capture special case — no per-entity work).
    """
    changed = False
    entity_id = entity.id
    entity_tags = entity_tags_cache.get(entity_id, set())
    owned_keys: set[str] | None = getattr(entity_tags_cache, "owned_keys", None)
    coverage_reports = getattr(entity_tags_cache, "coverage_reports", None)

    def _claim_key(key: str) -> bool:
        if owned_keys is None:
            return True
        if key in owned_keys:
            return False
        owned_keys.add(key)
        return True

    for key, value in rule.actions.metadata.items():
        if not _claim_key(key):
            continue
        final_value = value
        if isinstance(value, str) and "{" in value:
            final_value = _substitute_capture_refs(value, regex_match)
        if metadata.get(key) != final_value:
            metadata[key] = final_value
            changed = True

    if rule.actions.add_usn_tags:
        current_tags = metadata.get("bsg.usn")
        existing = current_tags if isinstance(current_tags, list) else []
        merged_tags = sorted(
            {str(item) for item in existing} | set(rule.actions.add_usn_tags)
        )
        if existing != merged_tags:
            metadata["bsg.usn"] = merged_tags
            changed = True
            entity_tags = {
                str(t).strip().lower() for t in merged_tags if str(t).strip()
            }
            entity_tags_cache[entity_id] = entity_tags

    if rule.actions.derive_scope_tier and _claim_key("bsg.scope_tier"):
        scope_tier = _derive_scope_tier(entity)
        if metadata.get("bsg.scope_tier") != scope_tier:
            metadata["bsg.scope_tier"] = scope_tier
            changed = True

    if rule.actions.derive_service_tag and _claim_key("bsg.service_tag"):
        service_tag = _derive_service_tag(rel_file_path)
        if service_tag and metadata.get("bsg.service_tag") != service_tag:
            metadata["bsg.service_tag"] = service_tag
            changed = True

    if rule.actions.truncate_docstring:
        docstring = metadata.get("docstring")
        if docstring and isinstance(docstring, str):
            max_len = rule.actions.max_docstring_length
            if max_len > 0 and len(docstring) > max_len and _claim_key("docstring"):
                metadata["docstring"] = docstring[:max_len] + "..."
                changed = True

    if rule.actions.detect_language and _claim_key("bsg.language"):
        language = rule.actions.detect_language.get("language")
        if language and metadata.get("bsg.language") != language:
            metadata["bsg.language"] = language
            changed = True

    if rule.actions.detect_framework:
        framework = rule.actions.detect_framework.get("framework")
        language = rule.actions.detect_framework.get("language")
        if framework:
            current_frameworks = metadata.get("bsg.frameworks", [])
            if not isinstance(current_frameworks, list):
                current_frameworks = []
            framework_added = False
            if framework not in current_frameworks:
                metadata["bsg.frameworks"] = current_frameworks + [framework]
                framework_added = True
            if (
                language
                and _claim_key("bsg.language")
                and metadata.get("bsg.language") != language
            ):
                metadata["bsg.language"] = language
                changed = True
            elif framework_added:
                changed = True

    if rule.actions.detect_package_manager and _claim_key("bsg.package_manager"):
        package_manager = rule.actions.detect_package_manager.get("package_manager")
        if package_manager and metadata.get("bsg.package_manager") != package_manager:
            metadata["bsg.package_manager"] = package_manager
            changed = True

    if rule.actions.detect_infra:
        infra_type = rule.actions.detect_infra.get("infra_type")
        if infra_type:
            current_infra = metadata.get("bsg.infra", [])
            if not isinstance(current_infra, list):
                current_infra = []
            if infra_type not in current_infra:
                metadata["bsg.infra"] = current_infra + [infra_type]
                changed = True

    if rule.actions.assign_category and _claim_key("bsg.category"):
        category = rule.actions.assign_category.get("category")
        if category and metadata.get("bsg.category") != category:
            metadata["bsg.category"] = category
            changed = True

    if rule.actions.verify_coverage and _claim_key("bsg.verify_coverage"):
        passed, reason = _verify_entity_coverage(
            entity, rel_file_path, coverage_reports
        )
        metadata["bsg.verify_coverage"] = passed
        changed = True
        if passed:
            if "bsg.verify_coverage_error" in metadata:
                metadata.pop("bsg.verify_coverage_error", None)
        else:
            metadata["bsg.verify_coverage_error"] = reason
            _LOGGER.warning(
                "bsg_rule_verification_failed",
                rule_id=rule.rule_id,
                rule=rule.name,
                plugin=rule.plugin,
                entity_id=entity_id,
                check="verify_coverage",
                reason=reason,
            )

    if rule.actions.verify_integrity and _claim_key("bsg.verify_integrity"):
        passed, reason = _verify_entity_integrity(entity)
        metadata["bsg.verify_integrity"] = passed
        changed = True
        if passed:
            if "bsg.verify_integrity_error" in metadata:
                metadata.pop("bsg.verify_integrity_error", None)
        else:
            metadata["bsg.verify_integrity_error"] = reason
            _LOGGER.warning(
                "bsg_rule_verification_failed",
                rule_id=rule.rule_id,
                rule=rule.name,
                plugin=rule.plugin,
                entity_id=entity_id,
                check="verify_integrity",
                reason=reason,
            )

    if rule.actions.add_reconstruction_metadata:
        for key, value in rule.actions.add_reconstruction_metadata.items():
            metadata_key = f"bsg.reconstruction.{key}"
            if not _claim_key(metadata_key):
                continue
            if metadata.get(metadata_key) != value:
                metadata[metadata_key] = value
                changed = True

    if rule.actions.flag_for_reconstruction and _claim_key(
        "bsg.flag_for_reconstruction"
    ):
        if metadata.get("bsg.flag_for_reconstruction") is not True:
            metadata["bsg.flag_for_reconstruction"] = True
            changed = True

    return changed, entity_tags
