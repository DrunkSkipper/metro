"""metro's architecture map, from the tree and the log — the map an architecture pass starts with,
made by a script and kept by the orchestrator (README, "A better architect prompt"): modules by
size, the import graph's fan-in / fan-out (top-level and lazy edges apart), its cycles, and from
`git log` the hotspots and the co-change pairs. Read-only, no network.

    uv run python notes/archmap.py [--src src/metro] [--pkg metro] [--since 90] [--top 15]

A `from a.b import c` names the submodule `a.b.c` when that is a module, else `a.b`; an import
inside a function is a lazy edge (the cycles it closes are broken at import time, not gone), one
under `if TYPE_CHECKING:` is no edge at all. Co-change counts the commits that touch a pair of
files, from commits of at most 20 files: a rename or a sweep would pair everything with everything.
"""

import argparse
import ast
import bisect
import collections
import datetime as dt
import itertools
import subprocess
import sys
from pathlib import Path


def modules(src: Path, pkg: str) -> dict[str, Path]:
    mods = {}
    for p in sorted(src.rglob("*.py")):
        rel = p.relative_to(src).with_suffix("")
        parts = list(rel.parts)
        name = ".".join([pkg, *parts]) if parts != ["__init__"] else ".".join([pkg, *parts[:-1]])
        mods[name] = p
    return mods


def package_of(me: str, is_pkg: bool, level: int) -> str:
    """The package a relative import of `level` dots resolves against (`__init__` is its own)."""
    base = me if is_pkg else me.rsplit(".", 1)[0]
    for _ in range(level - 1):
        base = base.rsplit(".", 1)[0]
    return base


def imports(path: Path, me: str, is_pkg: bool, mods: dict[str, Path], pkg: str) -> tuple[set[str], set[str], set[str]]:
    """(top-level targets, lazy targets, third-party roots) of one module."""
    tree = ast.parse(path.read_text())
    # `if TYPE_CHECKING:` bodies: imports the type checker sees and the runtime never executes
    typing = [
        (n.lineno, n.end_lineno or n.lineno)
        for n in ast.walk(tree)
        if isinstance(n, ast.If) and isinstance(n.test, ast.Name) and n.test.id == "TYPE_CHECKING"
    ]
    spans = sorted((f.lineno, f.end_lineno or f.lineno) for f in ast.walk(tree) if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef))
    starts = [a for a, _ in spans]
    ends: list[int] = []
    for _, b in spans:  # the furthest end among the functions that start at or before each one
        ends.append(max(ends[-1], b) if ends else b)
    top: set[str] = set()
    lazy: set[str] = set()
    ext: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Import | ast.ImportFrom):
            continue
        if any(a <= node.lineno <= b for a, b in typing):
            continue
        targets = [a.name for a in node.names] if isinstance(node, ast.Import) else []
        if isinstance(node, ast.ImportFrom):
            base = package_of(me, is_pkg, node.level) if node.level else (node.module or "")
            if node.module or node.level:
                base = f"{base}.{node.module}" if node.level and node.module else base
                targets = [base, *(f"{base}.{a.name}" for a in node.names)]
        i = bisect.bisect_right(starts, node.lineno) - 1
        in_func = i >= 0 and ends[i] >= node.lineno
        for t in targets:
            parts = t.split(".")
            while parts and ".".join(parts) not in mods:
                parts.pop()  # the module the imported name lives in
            name = ".".join(parts)
            if name and name != me:
                (lazy if in_func else top).add(name)
            elif parts or (t and t.split(".")[0] != pkg):
                root = t.split(".")[0]
                if root and root != pkg and root not in sys.stdlib_module_names:
                    ext.add(root)
    return top, lazy, ext


def cycles(edges: dict[str, set[str]]) -> list[list[str]]:
    """Strongly connected components of more than one module (Tarjan, iterative)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on: set[str] = set()
    stack: list[str] = []
    found: list[list[str]] = []
    n = 0
    for root in edges:
        if root in index:
            continue
        index[root] = low[root] = n
        n += 1
        stack.append(root)
        on.add(root)
        work = [(root, iter(sorted(edges[root])))]
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in edges:
                    continue
                if w not in index:
                    index[w] = low[w] = n
                    n += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter(sorted(edges[w]))))
                    advanced = True
                    break
                if w in on:
                    low[v] = min(low[v], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[v])
            if low[v] == index[v]:
                scc = []
                while True:
                    w = stack.pop()
                    on.discard(w)
                    scc.append(w)
                    if w == v:
                        break
                if len(scc) > 1:
                    found.append(sorted(scc))
    return found


def history(src: Path, since: int) -> tuple[collections.Counter, collections.Counter]:
    """(commits per file, commits per pair) over the window, from commits of at most 20 files."""
    since_day = (dt.date.today() - dt.timedelta(days=since)).isoformat()
    # a commit marker of our own: an empty `--format=` prints no separator between commits
    out = subprocess.run(
        ["git", "log", f"--since={since_day}", "--name-only", "--format=%x01", "--", str(src)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    hot: collections.Counter = collections.Counter()
    pairs: collections.Counter = collections.Counter()
    for chunk in out.split("\x01"):
        files = sorted({ln for ln in chunk.strip().splitlines() if ln.strip()})
        if not files or len(files) > 20:
            continue
        hot.update(files)
        pairs.update(itertools.combinations(files, 2))
    return hot, pairs


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--src", default="src/metro")
    ap.add_argument("--pkg", default="metro")
    ap.add_argument("--since", type=int, default=90, help="days of git history")
    ap.add_argument("--top", type=int, default=15)
    args = ap.parse_args()
    src = Path(args.src)
    mods = modules(src, args.pkg)
    top: dict[str, set[str]] = {m: set() for m in mods}
    lazy: dict[str, set[str]] = {m: set() for m in mods}
    ext: dict[str, set[str]] = {}
    lines = {m: len(p.read_text().splitlines()) for m, p in mods.items()}
    for m, p in mods.items():
        top[m], lazy[m], ext[m] = imports(p, m, p.name == "__init__.py", mods, args.pkg)

    def fan(d: dict[str, set[str]], m: str) -> int:
        return sum(1 for v in d.values() if m in v)

    def short(m: str) -> str:
        return m[len(args.pkg) + 1 :] or "(root)"

    print(f"{args.pkg}: {len(mods)} modules, {sum(lines.values()):,} lines — {src}")
    print("\nmodules (lines · imports · imported by · lazy imports · lazy imported by · third-party):")
    for m in sorted(mods, key=lambda k: -lines[k]):
        print(f"  {short(m):<22} {lines[m]:>5} · {len(top[m]):>2} · {fan(top, m):>2} · {len(lazy[m]):>2} · {fan(lazy, m):>2} · {','.join(sorted(ext[m]))}")
    print("\nhubs (imported by): " + " · ".join(f"{short(m)} {fan(top, m)}" for m in sorted(mods, key=lambda k: -fan(top, k))[: args.top]))
    print("fan-out: " + " · ".join(f"{short(m)} {len(top[m])}" for m in sorted(mods, key=lambda k: -len(top[k]))[: args.top]))
    sccs = cycles({m: top[m] | lazy[m] for m in mods})
    print(f"\ncycles ({len(sccs)}):")
    for s in sccs:
        print("  " + " <-> ".join(short(m) for m in s))
    print("\nlazy edges (the ones a top-level import would close a cycle with, or a startup cost):")
    for m in sorted(mods):
        if lazy[m]:
            print(f"  {short(m)} -> {', '.join(sorted(short(x) for x in lazy[m]))}")

    hot, pairs = history(src, args.since)
    print(f"\nhotspots ({args.since} days, commits touching the file):")
    for f, n in hot.most_common(args.top):
        print(f"  {n:>4} · {f}")
    print(f"\nco-change ({args.since} days, commits touching both; commits of at most 20 files):")
    for (a, b), n in pairs.most_common(args.top):
        print(f"  {n:>4} · {Path(a).stem} + {Path(b).stem}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
