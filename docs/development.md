# Development

This guide is for contributors working on Coban itself. After reading it, you can
set up a checkout, run the checks, and report a useful bug. For Coban's architecture
and user workflows, start with the [documentation index](README.md) and the
[project README](../README.md).

## Set up a checkout

Clone the repository, enter it, and install the locked dependencies with `uv`:

```sh
git clone https://github.com/thrapai/coban.git
cd coban
uv sync
```

Coban supports Python 3.11 and newer. `uv sync` installs the runtime dependencies
and the development tools declared in `pyproject.toml`.

Read [AGENTS.md](../AGENTS.md) before changing code. It describes the project
layout, ownership rules, and conventions for contributors and coding agents.

## Checks

Run these commands from the repository root:

```sh
uv run ruff check src tests
uv run ty check src
uv run bandit -c pyproject.toml -r src -ll
uv run pytest -q
```

The test suite includes tests marked `e2e`. They need `tmux`:

```sh
uv run pytest -q -m e2e
```

If `tmux` or another service is unavailable, run the rest:

```sh
uv run pytest -q -m "not e2e"
```

Measure coverage when you change or add tests. The project requires at least 90%:

```sh
uv run coverage run -m pytest -q
uv run coverage report
```

Install the repository hooks once per checkout. They run Ruff, ty, Bandit, and
file-hygiene checks; they do not run pytest:

```sh
uv run pre-commit install
uv run pre-commit run --all-files
```

## Reinstall a local Coban build

After merging a change to Coban itself, reinstall the local checkout and restart the
detached sessions:

```sh
uv tool install --reinstall <path-to-coban>
coban up --restart --detach
```

Then check the flock status. The MCP server keeps compatible tools available across the
reinstall; reconnect when it reports that new MCP tools are available.

## Service ownership

Put business behaviour in the service that owns it. These are the current service
boundaries:

| Package | Service | Owns |
| --- | --- | --- |
| `core/agents` | `AgentService` | Agent definitions |
| `core/dispatch` | `DispatchService` | Capacity, claims and task dispatch |
| `core/feedback` | `FeedbackService` | Redacted feedback drafts and GitHub issue submission |
| `core/hooks` | `HookService` | Agent hook events and lifecycle updates |
| `core/inbox` | `InboxService` | Questions, replies, barks and delivery |
| `core/mcp` | `McpService` | MCP session and tool dispatch |
| `core/memory` | `MemoryService` | Workspace learnings |
| `core/merge` | `MergeService` | Local and pull-request integration |
| `core/outbox` | `OutboxService` | Sheep reports and pending requests |
| `core/projects` | `ProjectService` | Registered projects and sync |
| `core/prompts` | `PromptService` | Permission matching and approval history |
| `core/report` | `ReportService` | Read-only flock status and reports |
| `core/review` | `ReviewService` | Checks, review rounds and verdicts |
| `core/scratch` | `ScratchService` | One-off inputs and cleanup |
| `core/sheep` | `SheepService` | Sheep lifecycle and runtime sessions |
| `core/tasks` | `TaskService` | Tasks, lifecycle rules and Markdown sync |
| `core/up` | `UpService` | Çoban and Bubi sessions and launch files |
| `core/usage` | `UsageService` | Transcript collection and token reporting |
| `core/workflows` | `WorkflowService` | Dependent task creation from workflows |
| `core/workspace` | `WorkspaceService` | Workspace initialization and Codex rules |

Keep CLI and MCP modules as thin parsing and rendering layers. Keep pure Bubi policy
decisions in `core/bubi.py`.

## Test isolation

Tests use the fixtures in [`tests/conftest.py`](../tests/conftest.py). Each test gets
a temporary workspace and Git configuration. The fixture also clears Coban's
workspace environment variables and gives tmux a unique socket, so tests do not
use the live flock.

Do not point tests at a real Coban workspace or project. Use `tmp_path` and the
existing fixtures for new tests. Tests that wait for review or merge must drive one
`BubiService.run_pass(ctx)` pass when their setup requires Bubi to act.

## Prompt fixture corpus

`tests/fixtures/prompts/` stores prompt screen fixtures for Claude Code, Codex and
Antigravity (`agy`). Each `<name>.txt` fixture has a `<name>.yaml` sidecar next to it
checked by [`tests/test_prompt_corpus.py`](../tests/test_prompt_corpus.py).

To add a new prompt screen from a stuck sheep:

1. Capture the live pane (the parsers inspect the last 60 lines):

   ```sh
   coban peek <sheep> -n 60 > tests/fixtures/prompts/<name>.txt
   ```

2. Replace any real project names, user names, hostnames, or private paths in the
   capture with neutral placeholders (for example `/home/user/project`).
3. Add a matching `tests/fixtures/prompts/<name>.yaml` sidecar with the expected parse:

   ```yaml
   runtime: claude # claude | codex | agy
   kind: permission # permission | trust | unknown | null (must not parse)
   command: "git status" # or null when no command is extracted
   path: null # expected path in the menu text, if any
   approve_keys: ["1", "Enter"] # one-time approval keys, or []
   options:
     - "1. Yes"
     - "2. No"
   once_option: "1. Yes" # or null
   no_option: "2. No" # or null
   ```

   For a screen that must **not** parse as a prompt (such as scrollback or a live
   composer), set `kind: null` and omit the other fields. If a new capture exposes a
   parser bug you are not fixing in the same change, add `xfail: "<reason>"`.
4. Run the corpus tests:

   ```sh
   uv run pytest -q tests/test_prompt_corpus.py
   ```

## Code and documentation changes

Put new business behaviour in the owning `core/` service, then wire it through the
CLI and MCP front-ends. Keep the front-ends focused on parsing and rendering. Add
tests in the module's existing test file, and update the relevant guide when user
behaviour changes.

Use Conventional Commit messages such as `docs(readme): clarify setup`. Before
handing off a change, make sure the checks pass and the worktree is clean.

## Report a bug

Open an issue on [GitHub](https://github.com/thrapai/coban/issues). Include:

- your OS and Python version;
- your Coban commit or installed package version, and the versions of the agent CLIs involved;
- the smallest reproduction, including the command and its output;
- which checks you ran and whether `tmux` or a sandbox prevented any check.

Do not include API keys, tokens, private workspace contents, or full agent prompts.
