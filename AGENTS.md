# AGENTS.md

## Project status and navigation
- Start with [docs/PROJECT_GUIDE.md](docs/PROJECT_GUIDE.md) for the file map, data flow, async/undo contracts and targeted checks.
- Use the [documentation index](docs/README.md) to find the current specification and its tests. The material in `docs/archive/` is historical, including old agent instructions, status files and test totals.
- Update the stage checklist in [the implementation plan](docs/planning/IMPLEMENTATION_PLAN.md) when starting or finishing a stage. Keep the affected specification and test scenario in sync. For new specifications, use the [template](docs/specs/TEMPLATE.md) and keep existing requirement IDs stable.

## Authoritative design docs (all in Russian)
Read these before making structural decisions.

- [Architecture](docs/architecture/ARCHITECTURE.md) covers layers, modules, MVVM and the Command pattern.
- [Development rules](docs/architecture/DEVELOPMENT_RULES.md) define the hard constraints below.
- [Implementation plan](docs/planning/IMPLEMENTATION_PLAN.md) tracks stages and current status.
- [Test plan](docs/testing/TEST_PLAN.md) covers test layout and scenarios.

## Stack
- Python 3.10+, PySide6 (Qt GUI), `pygit2` and the system Git CLI. GitPython is not a dependency.
- Tests: `pytest`, `pytest-qt`, `pytest-asyncio`.
- Architecture: MVVM + Command pattern (undo/redo via `CommandProcessor`).

## Hard rules (from `docs/architecture/DEVELOPMENT_RULES.md`)
- `core/` MUST NOT import PySide6. Keep Core independent of Qt. Isolate pygit2 and Git CLI calls there.
- ViewModels use Qt signals/slots but must not know about specific widgets.
- Widgets are passive: read ViewModel state, call methods, never store Git operation state.
- Every mutating Git operation (commit, merge, rebase, branch create, checkout, stash, push, pull, fetch) MUST be a subclass of `GitCommand` and routed through `CommandProcessor`. Toolbar Undo/Redo binds to `CommandProcessor`, not to operations directly.
- Wrap `pygit2` exceptions in `core/` into domain exceptions (`GitError`, `MergeConflictError`, `AuthError`, …). ViewModels surface errors via the `error_occurred(str)` signal, never raw Python exceptions.
- Network or long-running ops (push/pull/fetch/clone/rebase, large merges) MUST run in `QThread`/`QRunnable` with a spinner and re-entrancy guard.
- ViewModel command methods are verbs: `commit_changes()`, `checkout_branch(name)`, `merge_branch(source, target)`.
- Widget classes use the suffix `Widget`, `Panel`, or `Dialog`.
- Paths, hotkeys, theme parameters, and panel layout live in JSON/YAML configs loaded via `utils/config.py` (persisted on exit, restored on launch).
- Follow PEP 8.

## Test layout
- `tests/core/` — unit tests. Use `tempfile.TemporaryDirectory` + `pygit2.init_repository` for fixture repos; mock or use a local bare repo for clone/push/pull tests.
- `tests/viewmodels/` — ViewModel tests, no GUI; verify signals (`repository_changed`, `conflict_state_changed`, `staged_files_changed`, …) and `CommandProcessor` undo/redo bounds.
- `tests/ui/` — integration tests with `pytest-qt`; cover open repo, commit, branch switch, merge, conflict resolution, undo, drag-and-drop.
- Performance: synthetic 5000-commit repo, graph layout < 1s.

## Gotchas for new sessions
- `README.md` contains the project overview, requirements, installation, and launch instructions; `docs/PROJECT_GUIDE.md` provides development details.
- All planning docs are in Russian. If responding in another language is preferable for the user, ask first.
- Lint/format: `ruff check src/ tests/` (configured in `pyproject.toml`, line-length 100, py310).
- Tests: `python -m pytest` (set `QT_QPA_PLATFORM=offscreen` on headless Windows/CI for `pytest-qt`).
- Entry point: `python -m src.main` (no console script in `pyproject.toml` yet — deferred).
- Source layout: `src/` is the top-level package (so imports look like `from src.core.models import ...`). Tests rely on `pythonpath = ["src"]` from `pyproject.toml`'s `[tool.pytest.ini_options]`.
