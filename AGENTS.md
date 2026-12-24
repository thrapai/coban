# Coban development guidance

Coban runs a flock of AI coding agents: Çoban (a Claude Code session) plans tasks,
sheep (Claude Code, Codex or any CLI in tmux) work in their own git worktrees, and
Bubi, a watchdog, keeps them moving. State lives in SQLite; tasks are mirrored to Markdown.

## Stack and commands

- Python 3.11+, typer, pydantic, PyYAML / ruamel.yaml, pathspec, rich, mcp; SQLite, tmux, git.
- Run development commands through uv: `uv run coban ...`. See
  [contributor checks](docs/development.md#checks) for lint and tests.
- Checks: `uv run ruff check src tests`, `uv run ty check src`, `uv run pytest -q`.
- Coverage: `uv run coverage run -m pytest -q` then `uv run coverage report` (90% floor).
  Use `-m 'not e2e'` locally when tmux is unavailable; `.coverage` is ignored.
- Security: `uv run bandit -c pyproject.toml -r src -ll` (medium severity and above).
- Install Git hooks with `uv run pre-commit install` (lint, types, security and file hygiene; no pytest).
- Renovate (`.github/renovate.json5`) proposes weekly updates; the owner must install its app on thrapai/coban.
- Sheep working on coban itself use the installed `coban` for `task done`, `ask` and
  `memory`, never `uv run coban`: unmerged code must not run against the real workspace.

## Layout

| Path | Owns |
|---|---|
| `src/coban/core/` | Static service APIs; see the [ownership map](docs/development.md#service-ownership) |
| `src/coban/cli.py`, `src/coban/mcp_server.py` | Thin front-ends over `core/`; no logic of their own |
| `src/coban/runtimes/` | How each agent CLI is launched and driven (`claude`, `codex`, `shell`, YAML-defined) |
| `src/coban/prompt.py` | Everything a sheep or reviewer is told |
| `src/coban/store.py` | The SQLite state store |
| `docs/` | [Task index](docs/README.md): usage, configuration, runtimes, design and contributing |

## Rules

- New behaviour goes in `core/`, then gets wired into both the CLI and the MCP server.
- Bubi's `decide()` in `core/bubi.py` stays a pure function. Every new rule gets a row in
  the `test_bubi_decide` table in `tests/test_bubi.py`.
- A new runtime subclasses the base in `runtimes/base.py`; document what you learned
  about the CLI in `docs/runtimes.md`.
- Docs are for humans: short, plain, scannable. Update them when behaviour changes.
- Every code change gets a test; tests live in one file per module.
  Documentation-only changes need no new tests. Run the [contributor checks](docs/development.md#checks).
- Commits use Conventional Commits (`feat(bubi): ...`); older history predates this.
- `coban.locks.file_lock` is a plain flock and is not reentrant. Public entry points
  take `review-<task>.lock` / `launch-<task>.lock`; private `_helpers` run inside them.
- Display code (`core/report/`, task lists) must not raise on stale references.
  Load `ws.agents()` once and use `.get()` with a fallback.

## Refactor rules

- Put converted business concerns in `core/<area>/service.py`, with a static
  `<Area>Service` class as their public API. Add `models.py`, `types.py` and `crud.py`
  only where needed. Keep pure `decide()` in `core/bubi.py`, and keep `prompt.py`,
  `runtimes/`, `gitops.py`, `tmux.py`, `locks.py` and `memory.py` in place.
  No `services/` root or mass move to `utils/`.
- CLI and MCP only parse, call services and render: no SQL, filesystem writes or
  business rules.
- The runtime plugin contract is an explicit exception to python-style's static
  ABC + StrEnum registry: keep instance methods and open runtime names for YAML
  runtimes and entry-point plugins. Preserve the contract in `docs/runtimes.md`.
- Keep SQLite via `sqlite3`, the current schema and migrations, and existing data.
  No SQLAlchemy, Alembic or PostgreSQL. Use pydantic-settings only for process
  settings, and only when a task needs it.
- Preserve CLI flags, MCP tool names/signatures/results, YAML/Markdown formats and
  stored enum strings, except for labelled bug fixes. Keep accepting all current
  inputs, including limits, identifiers and edit fields. Tighter validation needs
  a separate behaviour task and tests. Never trim user instructions or commands.
- Domain errors subclass builtins (`ValueError`, `LookupError`, `RuntimeError`, etc.);
  use a shared `UserInputError` for user mistakes. Keep CLI exit codes/messages and
  MCP signatures unchanged. No RFC 9457 problem JSON.
- Keep durable history, including sheep instructions and approval commands.
  Diagnostics use lazy module loggers and never log full user content or tool
  payloads. Hook stdout stays protocol-only. Redaction is a separate, later task.
- Ruff uses width 120 and rules `E W F I UP B C4 DTZ G`; do not reformat as part of lint fixes.
- Use `uv run ruff check src tests`, `uv run ty check src`, `uv run pytest -q`,
  `uv run coverage run -m pytest -q`, `uv run coverage report`,
  `uv run bandit -c pyproject.toml -r src -ll`, and `uv run pre-commit install`.
  Scope tooling changes to the task's owned files.
