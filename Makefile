PY := uv run python
PREFIX ?= $(HOME)/.local

.PHONY: bootstrap run repl telegram doctor test fast lint format check clean build install

bootstrap:
	uv sync

# one-shot: make run P="explain this repo"
run:
	uv run metro $(P)

repl:
	uv run metro

telegram:
	uv run metro telegram

doctor:
	uv run metro doctor

test:
	$(PY) -m pytest -q

# the edit loop's check — lint + everything that spawns nothing (seconds); `check` once before done
fast: lint
	$(PY) -m pytest -q -m "not slow"

lint:
	uv run ruff check src tests docker && uv run ruff format --check src tests docker

format:
	uv run ruff format src tests docker && uv run ruff check --fix src tests docker

check: lint test

# one file with the interpreter bundled, per OS/arch → dist/metro (metro.spec); pyinstaller comes
# from an ephemeral layer, so pyproject.toml and uv.lock stay free of a build-only dependency
build:
	uv run --with pyinstaller pyinstaller --noconfirm metro.spec

# onto the PATH: ~/.local/bin by default; sudo make install PREFIX=/usr/local for system-wide
install: build
	install -d $(PREFIX)/bin && install -m755 dist/metro $(PREFIX)/bin/metro

clean:
	rm -rf .pytest_cache .ruff_cache build dist
