"""Repository-wide conventions that ruff cannot enforce on its own."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE_DIRS = ("app", "scripts")


def _modules() -> list[Path]:
    return sorted(
        p for d in SOURCE_DIRS for p in (ROOT / d).rglob("*.py") if p.name != "__init__.py"
    )


def test_every_function_and_class_has_a_docstring_right_after_def():
    # ruff D only checks public names; this covers private and nested ones too.
    missing = []
    for path in _modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            is_def = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
            if is_def and ast.get_docstring(node) is None:
                missing.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.name}")
    assert not missing, "Missing docstring right after the definition:\n" + "\n".join(missing)


def test_every_module_is_documented_in_docs():
    docs = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "docs").rglob("*.md"))
    undocumented = [rel for p in _modules() if (rel := p.relative_to(ROOT).as_posix()) not in docs]
    assert not undocumented, "Modules not referenced in docs/*.md:\n" + "\n".join(undocumented)
