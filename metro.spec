# Frozen build — `make build` = uv run --with pyinstaller pyinstaller --noconfirm metro.spec
# → dist/metro: one file with the interpreter bundled, per OS/arch (`make install` copies it onto
# the PATH). Entry is `src/metro/__main__.py`, so `metro mcp telegram` is a valid subprocess of the
# binary itself (MCPBus uses it when `sys.frozen`).
import os

from PyInstaller.utils.hooks import collect_all, collect_submodules

# These packages resolve submodules by name at run time — invisible to the import scan.
# `mcp.cli` (the `mcp dev` CLI, unused here) is left out: it exits at import without its
# optional `typer`, and a SystemExit kills PyInstaller's isolated scan.


def _keep(name: str) -> bool:
    return not name.startswith("mcp.cli")


datas, binaries, hidden = [], [], []
for pkg in ("anthropic", "mcp"):
    d, b, h = collect_all(pkg, filter_submodules=_keep)
    datas += d
    binaries += b
    hidden += h
hidden += collect_submodules("pygments.lexers") + collect_submodules("pygments.styles")  # rich
# no certifi to collect: httpx2 verifies against the OS trust store (ssl.create_default_context)

a = Analysis(
    [os.path.join(SPECPATH, "src", "metro", "__main__.py")],
    pathex=[os.path.join(SPECPATH, "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
)
exe = EXE(PYZ(a.pure), a.scripts, a.binaries, a.datas, name="metro")
