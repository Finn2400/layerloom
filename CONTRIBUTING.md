# Contributing

LayerLoom is currently alpha-stage research software. Contributions are welcome,
but please keep changes focused and testable.

## Local Setup

For running LayerLoom, use the [installation guide](docs/install.md). For
development, install [uv](https://docs.astral.sh/uv/getting-started/installation/),
then run these commands from the extracted repository folder. uv selects the
pinned managed Python and installs the committed dependency lock.

```bash
uv sync --managed-python --locked --extra gui --extra bench --extra dev
uv run --no-sync pytest
```

## Development Notes

- Keep large generated files out of git.
- Prefer small fixtures over real slicer projects in tests.
- Avoid changing the versioned GUI entrypoints unless needed for compatibility.
- Add stable wrappers for public commands instead of asking users to import files
  such as `3mf_gui_v65.py` directly.

## Before Opening A Pull Request

```bash
uv run --no-sync pytest
uvx ruff@0.15.22 check
uv run --no-sync python -m build
```

Ruff looks for mistakes such as names that do not exist, unused imports, and text
files opened without an encoding. `pyproject.toml` lists the rules. It does not
check formatting.

If GUI behavior changed, include manual test notes for the current Qt app.
