# Repository Guidelines

## Project Structure & Module Organization

This is a Python 3.13 FastAPI prototype. The CLI entry point is `main.py`, package code lives in `orchestr_ops/`, and project metadata lives in `pyproject.toml`. Keep repository-level documentation in `README.md` and `AGENTS.md`.

Use this layout as the project grows:

```text
orchestr_ops/
  __init__.py
  ...
tests/
  test_*.py
main.py
pyproject.toml
```

Do not commit generated Python files, build artifacts, or virtual environments; these are already covered by `.gitignore`.

## Build, Test, and Development Commands

- `uv sync`: installs dependencies and the editable package into `.venv`.
- `.venv/bin/python main.py demo`: starts a local brain, one public relay, and two private nodes.
- `.venv/bin/orchestr-ops demo`: equivalent demo command after `uv sync`.
- `.venv/bin/python main.py brain --entry http://127.0.0.1:9001`: starts only the brain UI/API.
- `.venv/bin/python main.py node --id relay-a --port 9001`: starts a public relay node.
- `.venv/bin/python main.py node --private --id private-b --relay http://127.0.0.1:9001`: starts a private node that joins through a relay.

The local UI is served at `http://127.0.0.1:8000` in demo mode.

## Coding Style & Naming Conventions

Use Python 3.13 or newer, as required by `pyproject.toml`. Follow standard PEP 8 conventions: 4-space indentation, `snake_case` for functions and variables, `PascalCase` for classes, and `UPPER_SNAKE_CASE` for constants.

Keep modules focused and small. Prefer type hints for new public functions, and avoid side effects at import time. Put runnable script behavior behind an `if __name__ == "__main__":` guard, as in `main.py`.

## Testing Guidelines

No test framework is configured yet. For new behavior, add `pytest` and place tests under `tests/` using names like `test_main.py` and `test_<feature>.py`.

Recommended command once tests exist:

```bash
python -m pytest
```

Tests should cover observable behavior and edge cases. Keep unit tests fast and deterministic; avoid network or filesystem dependencies unless explicitly isolated with fixtures.

## Commit & Pull Request Guidelines

This repository currently has no commit history, so no local convention is established. Use concise, imperative commit messages such as `Add CLI entry point` or `Configure pytest`.

Pull requests should include a short description, the reason for the change, and the commands run for verification. Link related issues when available. For user-visible behavior changes, include before/after notes or screenshots if applicable.

## Security & Configuration Tips

Do not commit secrets, local environment files, or machine-specific configuration. Keep dependency changes explicit in `pyproject.toml`, and document any required environment variables in `README.md`.
