"""benchmarks/lib/corpus.py — deterministic synthetic corpus generators.

Fixed seeds, stable file ordering, no timestamps/UUIDs in generated
content (spec section 7.4 determinism contract).
"""

from __future__ import annotations

import random
from pathlib import Path


POLYGLOT_LANGUAGES: tuple[str, ...] = (
    "python",
    "javascript",
    "typescript",
    "go",
    "rust",
)

_EXTENSIONS: dict[str, str] = {
    "python": "py",
    "javascript": "js",
    "typescript": "ts",
    "go": "go",
    "rust": "rs",
}


def make_polyglot_repo(root: Path, n_files: int = 300, seed: int = 42) -> Path:
    """Deterministic five-language corpus with cross-file references."""
    rng = random.Random(seed)
    root.mkdir(parents=True, exist_ok=True)
    for i in range(n_files):
        lang = POLYGLOT_LANGUAGES[i % len(POLYGLOT_LANGUAGES)]
        ext = _EXTENSIONS[lang]
        pkg = root / f"pkg_{i % 20:02d}"
        pkg.mkdir(parents=True, exist_ok=True)
        marker = rng.randint(0, 9999)
        if lang == "python":
            body = (
                "import json\n"
                "import os\n\n"
                f"class Model_{i}:\n"
                "    def value(self):\n"
                f"        return {marker}\n\n"
                f"def handle_{i}(item):\n"
                f"    data = json.dumps({{'item': item, 'n': {marker}}})\n"
                "    return os.path.basename(data)\n"
            )
        elif lang == "javascript":
            body = (
                f"const base_{i} = {marker};\n"
                f"export function helper_{i}(value) {{\n"
                "  return value + base_" + str(i) + ";\n"
                "}\n"
                f"export class Service_{i} {{\n"
                "  run() { return helper_" + str(i) + "(1); }\n"
                "}\n"
            )
        elif lang == "typescript":
            body = (
                f"export interface Shape_{i} {{ id: number; label: string; }}\n"
                f"export function render_{i}(shape: Shape_{i}): string {{\n"
                f"  return shape.label + String({marker});\n"
                "}\n"
                f"export class Widget_{i} {{\n"
                "  build(shape: Shape_" + str(i) + "): string { return render_" + str(i) + "(shape); }\n"
                "}\n"
            )
        elif lang == "go":
            body = (
                "package main\n\n"
                "import \"fmt\"\n\n"
                f"type Record_{i} struct {{ ID int }}\n\n"
                f"func Handle_{i}(value int) string {{\n"
                f"    return fmt.Sprintf(\"%d\", value+{marker})\n"
                "}\n"
            )
        else:
            body = (
                f"pub struct Record_{i} {{ pub id: usize }}\n\n"
                f"pub fn handle_{i}(value: usize) -> usize {{\n"
                f"    value + {marker}\n"
                "}\n\n"
                f"impl Record_{i} {{\n"
                "    pub fn id(&self) -> usize { self.id }\n"
                "}\n"
            )
        (pkg / f"mod_{i:03d}.{ext}").write_text(body, encoding="utf-8")
    return root


def make_python_repo(root: Path, n_files: int = 5, seed: int = 42) -> Path:
    """Small deterministic Python repo with cross-file calls."""
    rng = random.Random(seed)
    root.mkdir(parents=True, exist_ok=True)
    (root / "utils.py").write_text(
        "def helper(obj):\n    print(obj)\n    return obj\n\n"
        "def format_output(data):\n    return str(data)\n",
        encoding="utf-8",
    )
    (root / "models.py").write_text(
        "class User:\n    def __init__(self, name):\n        self.name = name\n\n"
        "    def get_name(self):\n        return self.name\n",
        encoding="utf-8",
    )
    for i in range(n_files):
        body_lines = [
            "import json",
            "import os",
            "import sys",
            "from pathlib import Path",
            "",
            "from utils import helper",
            "from models import User",
            "",
            f"def fn_{i}(x):",
            "    user = User('alice')",
            "    helper(user)",
            "    data = json.dumps({'x': x})",
            "    base = os.path.basename(sys.argv[0])",
            f"    return x + len(data) + len(base) + {rng.randint(0, 999)}",
            "",
        ]
        (root / f"mod_{i}.py").write_text("\n".join(body_lines), encoding="utf-8")
    return root
