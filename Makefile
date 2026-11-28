PY := uv run python

.PHONY: bootstrap run repl telegram doctor test lint format check clean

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

lint:
	uv run ruff check src tests && uv run ruff format --check src tests

format:
	uv run ruff format src tests && uv run ruff check --fix src tests

check: lint test

clean:
	rm -rf .pytest_cache .ruff_cache dist
