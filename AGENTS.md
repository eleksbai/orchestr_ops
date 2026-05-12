# Repository Guidelines

## Project Structure & Module Organization

This is a Python 3.13 FastAPI prototype with separate Brain and Node services. Service package code lives in `orchestr_ops/brain/` and `orchestr_ops/node/`, shared helpers live directly under `orchestr_ops/`, and project metadata lives in `pyproject.toml`. Keep repository-level documentation in `README.md` and `AGENTS.md`.

Use this layout as the project grows:

```text
orchestr_ops/
  __init__.py
  brain/
  node/
  ...
tests/
  test_*.py
main.py
pyproject.toml
```

Do not commit generated Python files, build artifacts, or virtual environments; these are already covered by `.gitignore`.

## Build, Test, and Development Commands

- `uv sync`: installs dependencies and the editable package into `.venv`.
- `.venv/bin/python run_brain.py init-config`: creates the default LangChain LLM config at `config/llm.json`.
- `.venv/bin/python run_brain.py init-blacklist`: creates the default Brain-side high-risk blacklist at `config/blacklist.json`.
- `.venv/bin/python run_brain.py init-security`: creates the default security config and Brain keypair at `config/security.json`.
- `.venv/bin/python run_brain.py --entry http://127.0.0.1:9001`: starts the Brain UI/API service from the root entry point.
- `.venv/bin/python run_brain.py --entry http://127.0.0.1:9001 --db-path var/orchestr_ops.sqlite3`: starts Brain with an explicit SQLite log database.
- `.venv/bin/python run_node.py init-commands`: creates the default Node command templates at `config/commands.json`.
- `.venv/bin/python run_node.py --id relay-a --port 9001`: starts a public relay Node service from the root entry point.
- `.venv/bin/python run_node.py --private --id private-b --relay http://127.0.0.1:9001`: starts a private Node agent from the root entry point.
- `.venv/bin/orchestr-brain --entry http://127.0.0.1:9001`: installed wrapper equivalent for the Brain service.
- `.venv/bin/orchestr-node --id relay-a --port 9001`: installed wrapper equivalent for the Node service.

The local UI is served at `http://127.0.0.1:8000` when the Brain service runs with the default port.
Node `--id` is optional; when omitted, the node uses a stable `node-<12 character hash>` derived from the machine ID. Keep manually specifying IDs when running multiple nodes on the same host.

## Coding Style & Naming Conventions

Use Python 3.13 or newer, as required by `pyproject.toml`. Follow standard PEP 8 conventions: 4-space indentation, `snake_case` for functions and variables, `PascalCase` for classes, and `UPPER_SNAKE_CASE` for constants.

Keep modules focused and small. Prefer type hints for new public functions, and avoid side effects at import time. Put runnable script behavior behind an `if __name__ == "__main__":` guard, as in `main.py`.

## Testing Guidelines

Pytest is configured as a project dependency. For new behavior, place tests under `tests/` using names like `test_main.py` and `test_<feature>.py`.

Recommended command:

```bash
.venv/bin/python -m pytest
```

Tests should cover observable behavior and edge cases. Keep unit tests fast and deterministic; avoid network or filesystem dependencies unless explicitly isolated with fixtures.

## Commit & Pull Request Guidelines

This repository currently has no commit history, so no local convention is established. Use concise, imperative commit messages such as `Add CLI entry point` or `Configure pytest`.

Pull requests should include a short description, the reason for the change, and the commands run for verification. Link related issues when available. For user-visible behavior changes, include before/after notes or screenshots if applicable.

## Security & Configuration Tips

Do not commit secrets, local environment files, machine-specific configuration, runtime SQLite files, or knowledge-base data. `config/llm.json`, `config/security.json`, Brain key files, `var/`, and `data/kb/` are ignored. Brain owns planning, auditing, and blacklist firewall checks; Node only executes predefined operations from fixed command templates.
