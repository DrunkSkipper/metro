"""The architecture map (notes/archmap.py): the map an architecture pass starts with — what is an
edge, what is not, and what the history says."""

import collections
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "notes"))
import archmap

SAMPLE = Path(__file__).parent / "fixtures" / "archmap_sample.py"
MODS = {"metro": Path("x"), "metro.types": Path("x"), "metro.loop": Path("x"), "metro.config": Path("x"), "metro.repl": Path("x")}


def test_an_import_is_an_edge_and_a_name_imported_is_the_module_it_lives_in() -> None:
    """`from metro.types import Message` is an edge to `metro.types` (the name is not a module);
    `from metro import loop` is an edge to the module `metro.loop` — and to the root package, whose
    `__init__` that import runs."""
    top, _, ext = archmap.imports(SAMPLE, "metro.sample", False, MODS, "metro")
    assert top == {"metro", "metro.types", "metro.loop"}
    assert ext == {"httpx2"}  # the standard library is not third-party


def test_an_import_inside_a_function_is_a_lazy_edge_and_one_under_type_checking_is_none() -> None:
    """The cycles a function-level import closes are broken at import time: kept apart as lazy
    edges; a `TYPE_CHECKING` import the runtime never executes is no edge at all."""
    top, lazy, _ = archmap.imports(SAMPLE, "metro.sample", False, MODS, "metro")
    assert lazy == {"metro.config"}
    assert "metro.repl" not in top | lazy


def test_a_relative_import_resolves_against_the_package() -> None:
    """`from .types import Message` in a package's module names that package's `types`; in the
    package's own `__init__.py` one dot is the package itself, two the one above."""
    assert archmap.package_of("metro.tools.files", False, 1) == "metro.tools"
    assert archmap.package_of("metro.tools", True, 1) == "metro.tools"
    assert archmap.package_of("metro.tools", True, 2) == "metro"


def test_cycles_are_strongly_connected_components_over_top_and_lazy_edges() -> None:
    edges = {"a": {"b"}, "b": {"c"}, "c": {"a", "d"}, "d": set(), "e": {"a"}}
    assert archmap.cycles(edges) == [["a", "b", "c"]]
    assert archmap.cycles({"a": {"b"}, "b": set()}) == []


def test_history_counts_a_commit_per_file_and_per_pair(tmp_path: Path, monkeypatch: object) -> None:
    """Three commits, one of them a 30-file sweep that pairs everything with everything and is
    skipped: two files touch 2 and 2, their pair 2; the swept files count nowhere."""
    files = [f"src/p/f{i}.py" for i in range(30)]
    out = "\x01".join(["", "src/p/a.py\nsrc/p/b.py", "src/p/a.py\nsrc/p/b.py", "\n".join(files)])
    monkeypatch.setattr(
        archmap.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=out),
    )
    hot, pairs = archmap.history(tmp_path, 90)
    assert hot == collections.Counter({"src/p/a.py": 2, "src/p/b.py": 2})
    assert pairs == collections.Counter({("src/p/a.py", "src/p/b.py"): 2})
