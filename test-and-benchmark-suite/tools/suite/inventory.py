"""tools/suite/inventory.py — static AST inventory of the test suite.

Scans every ``test_*.py`` under the suite test roots (excluding fixtures)
and extracts the facts the restructure/manifest/analyzer need:

- test functions/classes with names, docstrings, decorators, async flags
- import set (``batho.*``, ``tests.*``, third-party signals)
- behaviour signals (subprocess, sleeps, orchestrator runners, fixture usage)
- provenance tokens (finding ids, phase/review/wave/spec/task tokens)

The scanner is deterministic: files are processed in sorted order and all
output collections are sorted.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .layout import scan_roots

FINDING_CANONICAL_RE = re.compile(r"ARCH-[A-Z]+(?:-[A-Z]+)?-\d{3}")

PROVENANCE_TOKEN_RE = re.compile(
    r"arch_[a-z]+_\d{3}|(?:(?<=^)|(?<=_))arch(?=_|$|\d)|phase\d|review_round\d?|review_fixes"
    r"|_wave\d|wave\d(?=_|$)|spec\d|(?:^|_)task_?\d|(?:^|_)t\d{2}(?:_|$)|_fixes$",
    re.IGNORECASE,
)

INTEGRATION_RUNNERS = (
    "run_build",
    "run_patch",
    "run_plugins_apply",
    "run_load",
    "run_export",
    "run_gc",
    "run_communities_apply",
)

INTEGRATION_FIXTURES = ("built_artifact", "patched_artifact", "cli_repo", "built_repo")

NETWORK_MODULES = ("requests", "httpx", "urllib", "socket", "aiohttp")


@dataclass(frozen=True, slots=True)
class TestFunctionFacts:
    name: str
    lineno: int
    is_async: bool
    decorators: tuple[str, ...]
    docstring: str
    fixtures: tuple[str, ...]
    class_name: str | None
    body_sha1: str
    uses_xfail: bool
    quarantine_expiries: tuple[str, ...] = ()
    xfail_finding_ids: tuple[str, ...] = ()


@dataclass(slots=True)
class FileFacts:
    path: str
    module_docstring: str
    loc: int
    test_functions: list[TestFunctionFacts] = field(default_factory=list)
    imports_batho: set[str] = field(default_factory=set)
    imports_tests: set[str] = field(default_factory=set)
    imports_thirdparty: set[str] = field(default_factory=set)
    signals: set[str] = field(default_factory=set)
    fixtures_used: set[str] = field(default_factory=set)
    finding_ids: set[str] = field(default_factory=set)
    provenance_tokens: set[str] = field(default_factory=set)
    helper_functions: list[str] = field(default_factory=list)
    helper_body_sha1s: dict[str, str] = field(default_factory=dict)
    max_sleep_ms: float = 0.0
    parse_error: str | None = None

    @property
    def test_count(self) -> int:
        return len(self.test_functions)


def _decorator_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parts = []
        cur: ast.expr = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
        return ".".join(reversed(parts))
    if isinstance(node, ast.Call):
        return _decorator_name(node.func)
    return ""


def _body_sha1(node: ast.AST) -> str:
    dump = ast.dump(node, annotate_fields=True, include_attributes=False)
    return hashlib.sha1(dump.encode()).hexdigest()


MULTI_FINDING_RE = re.compile(r"arch_([a-z]+(?:_[a-z]+)?)((?:_\d{3})+)", re.IGNORECASE)


def _finding_ids_in(text: str) -> set[str]:
    ids: set[str] = set()
    for match in MULTI_FINDING_RE.finditer(text):
        mod = match.group(1).upper().replace("_", "-")
        for num in re.findall(r"_(\d{3})", match.group(2)):
            ids.add(f"ARCH-{mod}-{num}")
    for match in FINDING_CANONICAL_RE.finditer(text):
        ids.add(match.group(0))
    return ids


def _provenance_tokens_in(name: str) -> set[str]:
    return {m.group(0).lower() for m in PROVENANCE_TOKEN_RE.finditer(name)}


def _is_trivial_body(body: list[ast.stmt]) -> bool:
    if not body:
        return True
    if len(body) == 1:
        stmt = body[0]
        if isinstance(stmt, ast.Pass):
            return True
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            return True
    return False


def _helper_body_sha1(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    if _is_trivial_body(node.body):
        return ""
    body_module = ast.Module(body=list(node.body), type_ignores=[])
    return hashlib.sha1(
        ast.dump(body_module, annotate_fields=True, include_attributes=False).encode()
    ).hexdigest()


def _sleep_ms(node: ast.Call) -> float | None:
    func = node.func
    if not (
        isinstance(func, ast.Attribute)
        and func.attr == "sleep"
        and isinstance(func.value, ast.Name)
        and func.value.id == "time"
    ):
        return None
    if not node.args:
        return None
    arg = node.args[0]
    if (
        isinstance(arg, ast.Constant)
        and isinstance(arg.value, (int, float))
        and not isinstance(arg.value, bool)
    ):
        return round(float(arg.value) * 1000.0, 1)
    return None


def _quarantine_expiries(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[str, ...]:
    expiries: list[str] = []
    for decorator in node.decorator_list:
        if not _decorator_name(decorator).endswith("quarantine"):
            continue
        if not isinstance(decorator, ast.Call):
            continue
        expires: str | None = None
        for keyword in decorator.keywords:
            if keyword.arg == "expires" and isinstance(keyword.value, ast.Constant):
                expires = str(keyword.value.value)
        if (
            expires is None
            and len(decorator.args) >= 2
            and isinstance(decorator.args[1], ast.Constant)
        ):
            expires = str(decorator.args[1].value)
        if expires is not None:
            expiries.append(expires)
    return tuple(expiries)


def _xfail_finding_ids(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, ...]:
    ids: set[str] = set()
    for decorator in node.decorator_list:
        if "xfail" not in _decorator_name(decorator):
            continue
        try:
            rendered = ast.unparse(decorator)
        except Exception:  # pragma: no cover - defensive
            continue
        ids.update(_finding_ids_in(rendered))
    return tuple(sorted(ids))


def scan_file(path: Path, repo_root: Path) -> FileFacts:
    rel = path.relative_to(repo_root).as_posix()
    source = path.read_text(encoding="utf-8")
    loc = len(source.splitlines())
    facts = FileFacts(path=rel, module_docstring="", loc=loc)
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:  # pragma: no cover - defensive
        facts.parse_error = str(exc)
        return facts

    facts.module_docstring = (
        (ast.get_docstring(tree) or "").splitlines()[0]
        if ast.get_docstring(tree)
        else ""
    )

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _record_import(facts, alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            _record_import(facts, module)
            for alias in node.names:
                _record_name_usage(facts, alias.name)
        elif isinstance(node, ast.Name):
            _record_name_usage(facts, node.id)
        elif isinstance(node, ast.Attribute):
            _record_attribute_usage(facts, node)
        elif isinstance(node, ast.Call):
            sleep_ms = _sleep_ms(node)
            if sleep_ms is not None and sleep_ms > facts.max_sleep_ms:
                facts.max_sleep_ms = sleep_ms

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test_"):
                facts.test_functions.append(_function_facts(node, None))
            else:
                facts.helper_functions.append(node.name)
                digest = _helper_body_sha1(node)
                if digest:
                    facts.helper_body_sha1s[node.name] = digest
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            facts.provenance_tokens.update(_provenance_tokens_in(node.name))
            facts.finding_ids.update(_finding_ids_in(node.name))
            for child in node.body:
                if isinstance(
                    child, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and child.name.startswith("test_"):
                    facts.test_functions.append(_function_facts(child, node.name))
                elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qualified = f"{node.name}.{child.name}"
                    facts.helper_functions.append(qualified)
                    digest = _helper_body_sha1(child)
                    if digest:
                        facts.helper_body_sha1s[qualified] = digest

    for func in facts.test_functions:
        facts.finding_ids.update(_finding_ids_in(func.name))
        facts.provenance_tokens.update(_provenance_tokens_in(func.name))
        facts.fixtures_used.update(func.fixtures)
    # replacement-probe convention: finding ids are cited in test docstrings
    # and xfail reasons, not symbol names — scan full docstring bodies too
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and node.name.startswith("test_"):
            doc = ast.get_docstring(node) or ""
            facts.finding_ids.update(_finding_ids_in(doc))
            for dec in node.decorator_list:
                try:
                    rendered = ast.unparse(dec)
                except Exception:  # pragma: no cover - defensive
                    continue
                facts.finding_ids.update(_finding_ids_in(rendered))
    facts.finding_ids.update(_finding_ids_in(Path(rel).name))
    facts.finding_ids.update(_finding_ids_in(facts.module_docstring))
    facts.provenance_tokens.update(_provenance_tokens_in(Path(rel).stem))
    facts.loc = loc
    return facts


def _function_facts(
    node: ast.FunctionDef | ast.AsyncFunctionDef, class_name: str | None
) -> TestFunctionFacts:
    decorators = tuple(
        sorted(d for d in (_decorator_name(d) for d in node.decorator_list) if d)
    )
    doc = ast.get_docstring(node) or ""
    fixtures = tuple(
        a.arg
        for a in node.args.args + node.args.kwonlyargs
        if a.arg not in ("self", "cls")
    )
    uses_xfail = any("xfail" in d for d in decorators)
    if not uses_xfail:
        for child in ast.walk(node):
            if isinstance(child, ast.Attribute) and child.attr == "xfail":
                uses_xfail = True
                break
    return TestFunctionFacts(
        name=node.name,
        lineno=node.lineno,
        is_async=isinstance(node, ast.AsyncFunctionDef),
        decorators=decorators,
        docstring=doc.splitlines()[0] if doc else "",
        fixtures=fixtures,
        class_name=class_name,
        body_sha1=_body_sha1(node),
        uses_xfail=uses_xfail,
        quarantine_expiries=_quarantine_expiries(node),
        xfail_finding_ids=_xfail_finding_ids(node),
    )


def _record_import(facts: FileFacts, module: str) -> None:
    if module.startswith("batho"):
        facts.imports_batho.add(module)
    elif module.startswith("tests"):
        facts.imports_tests.add(module)
    elif module in NETWORK_MODULES:
        facts.signals.add("network")
        facts.imports_thirdparty.add(module)
    elif module == "subprocess":
        facts.signals.add("subprocess")
    elif module == "threading":
        facts.signals.add("threading")
    elif module == "asyncio":
        facts.signals.add("asyncio_import")


def _record_name_usage(facts: FileFacts, name: str) -> None:
    if name in INTEGRATION_RUNNERS:
        facts.signals.add("orchestrator_runner")
    if name in INTEGRATION_FIXTURES:
        facts.signals.add("integration_fixture")


def _record_attribute_usage(facts: FileFacts, node: ast.Attribute) -> None:
    if (
        node.attr == "sleep"
        and isinstance(node.value, ast.Name)
        and node.value.id == "time"
    ):
        facts.signals.add("time_sleep")
    if (
        node.attr in ("run", "Popen", "call", "check_output")
        and isinstance(node.value, ast.Name)
        and node.value.id == "subprocess"
    ):
        facts.signals.add("subprocess")


def scan_suite(repo_root: Path) -> list[FileFacts]:
    files = sorted(
        path
        for root in scan_roots(repo_root)
        if root.exists()
        for path in root.rglob("test_*.py")
        if "fixtures" not in path.relative_to(root).parts
    )
    return [scan_file(path, repo_root) for path in files]


def inventory_to_json(files: list[FileFacts]) -> str:
    payload = []
    for f in sorted(files, key=lambda x: x.path):
        payload.append(
            {
                "path": f.path,
                "loc": f.loc,
                "test_count": f.test_count,
                "test_functions": [
                    {
                        "name": t.name,
                        "class_name": t.class_name,
                        "is_async": t.is_async,
                        "decorators": list(t.decorators),
                        "fixtures": list(t.fixtures),
                        "body_sha1": t.body_sha1,
                        "docstring": t.docstring,
                        "uses_xfail": t.uses_xfail,
                        "quarantine_expiries": list(t.quarantine_expiries),
                        "xfail_finding_ids": list(t.xfail_finding_ids),
                    }
                    for t in sorted(f.test_functions, key=lambda t: (t.lineno, t.name))
                ],
                "imports_batho": sorted(f.imports_batho),
                "imports_tests": sorted(f.imports_tests),
                "signals": sorted(f.signals),
                "fixtures_used": sorted(f.fixtures_used),
                "finding_ids": sorted(f.finding_ids),
                "provenance_tokens": sorted(f.provenance_tokens),
                "helper_functions": sorted(f.helper_functions),
                "helper_body_sha1s": dict(sorted(f.helper_body_sha1s.items())),
                "max_sleep_ms": f.max_sleep_ms,
                "module_docstring": f.module_docstring,
                "parse_error": f.parse_error,
            }
        )
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"
