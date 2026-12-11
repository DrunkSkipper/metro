"""What the interpreter accepts without a word: a source tree's hygiene the linters do not name."""

from __future__ import annotations

import ast
from pathlib import Path

import metro

ROOT = Path(metro.__file__).parent
_REDEFINED_ON_PURPOSE = {"setter", "deleter", "overload"}  # a property's second def, a typing overload


def methods_defined_twice(source: str, where: str = "<source>") -> list[str]:
    """Every class in `source` that defines one name twice: `where:line Class.name`, in order."""
    twice: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ClassDef):
            continue
        seen: set[str] = set()
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            on_purpose = any(
                (isinstance(d, ast.Attribute) and d.attr in _REDEFINED_ON_PURPOSE)
                or (isinstance(d, ast.Name) and d.id in _REDEFINED_ON_PURPOSE)
                for d in item.decorator_list
            )
            if item.name in seen and not on_purpose:
                twice.append(f"{where}:{item.lineno} {node.name}.{item.name}")
            seen.add(item.name)
    return twice


def test_no_class_defines_one_method_twice() -> None:
    """The second definition wins and nothing says so: `Repl._reader` (the conversation window's adapter) was
    shadowed by an `/init` helper of the same name for an afternoon — every wheel scroll in a real terminal
    crashed while the fast suite stayed green (2026-12-11). A property's setter and a typing overload are the
    redefinitions a class means to make; the control snippets say the walker sees the one and not the other."""
    assert methods_defined_twice("class A:\n    def f(self):\n        pass\n\n    def f(self):\n        pass\n") == ["<source>:5 A.f"]
    assert not methods_defined_twice(
        "class A:\n    @property\n    def x(self):\n        return 1\n\n    @x.setter\n    def x(self, v):\n        pass\n"
    )
    twice: list[str] = []
    for path in sorted(ROOT.rglob("*.py")):
        twice += methods_defined_twice(path.read_text(encoding="utf-8"), str(path.relative_to(ROOT)))
    assert not twice, "\n".join(twice)
