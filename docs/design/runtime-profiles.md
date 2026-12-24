# Runtime profiles

Design proposal; not implemented yet. Split agent definitions so **agents**
(`agents/*.md`) describe *who* a sheep is and **runtime profiles** (`coban.yaml`)
describe *what* it runs on. A task pairs worker and reviewer agents with profiles,
using workspace defaults per role and optional per-task overrides.

Replaces agent `runtime`, `model`, `models`, `effort`, `efforts`, `args`,
`permission_mode`, `remote_control`; workspace `models:`; task `runtime` and
`review_runtime`; `resolve_agent_runtime` (`config.py`); and `AgentService.model_for`.
Per-runtime `args` are unnecessary once each profile targets one runtime.

## Runtime and model vendor are separate

Antigravity (`agy`) serves Claude and OpenAI models alongside Gemini, so a runtime
never implies a model family, and the same model can be reached through multiple
runtimes on separate accounts and quotas (for example, Claude Opus via `claude` or
via `agy`). Coban must never infer behaviour from a model's name or vendor:

- **Runtime** owns CLI invocation, confinement, role permissions, hooks, prompt
  parsing, transcript paths and account quota.
- **Profile** owns runtime choice, opaque `model` ID, `effort`/`efforts`, Claude
  session toggles and optional unconfined `args`.

`agy models` lists kebab-case IDs such as `gemini-4-neon`, `gemini-4-hydrogen-high`,
`gemini-pro-orchestrator` and `claude-opus-5-5-high`. `runtimes/agy.py`
(`_model_name`) strips `gemini-pro-` and trailing effort words (`none..max`),
normalises punctuation and maps `orchestrator` → `orchestrator carbon` to match
`agy usage --json` groups (`"Claude and GPT models"` vs `"Gemini Models"` — both
belonging to the `agy` account, separate from a direct `claude` account).

## Schema and resolution

### `coban.yaml`: `profiles` and `defaults`

```yaml
profiles:
  codex:    {runtime: codex,  model: gpt-6.2-sol,     effort: medium, efforts: [low, medium, high, xhigh]}
  neon:     {runtime: agy,    model: gemini-4-neon,   efforts: []}    # effort unsupported on this model
  opus:     {runtime: claude, model: claude-opus-5-5, effort: high,   efforts: [medium, high, max]}
  agy-opus: {runtime: agy,    model: claude-opus-5-5, effort: high,   efforts: [low, medium, high, xhigh]}
  fast:     {runtime: claude, model: claude-sonnet-5, effort: low,    efforts: [low, medium]}

defaults:
  worker: codex
  qa: codex          # optional; falls back to defaults.worker
  reviewer: opus
```

- `ProfileDef` (`extra="forbid"`):
  - `runtime` (required): built-in (`claude`, `codex`, `agy`, `shell`), YAML `runtimes:` key, or `coban.runtimes` entry point; checked via one helper in `runtimes/__init__.py` (merging `Workspace.validate` and `AgentService.runtime_names`).
  - `model` (`str | None = None`): opaque model ID; `None` uses the runtime default.
  - `effort` (`Effort | None = None`) and `efforts` (`list[Effort] | None = None`): `effort` must be in `efforts`; omitted `efforts` defaults to `["low", "medium", "high"]` intersected with the runtime's `supported_efforts` (`[]` for `shell`).
  - `args` (`list[str] = []`): unconfined-only flags (YAML/legacy); ignored on worktree-only launches, with a validation warning on confined built-ins.
  - `permission_mode` (`str | None = None`) and `remote_control` (`bool | None = None`): Claude settings moved off agents (default `acceptEdits`, `remote_control.sheep`).
- `DefaultsDef`: `worker` (default `codex`), optional `qa` (falls back to `worker`), `reviewer` (default `claude`). Minimal workspaces omitting `profiles:` synthesize implicit `codex`/`claude` profiles; `coban init` writes them explicitly. `review.reviewer` still names the reviewer *agent*, not its profile; `coban.model`/`coban.args` stay separate (Çoban is not a sheep).

### Agents (`agents/<name>.md`), tasks and runs

| Layer | May set |
|---|---|
| `coban.yaml` (`profiles`, `defaults`) | Runtime, model, `effort`/`efforts`, `args`, `permission_mode`, `remote_control`, role default profiles |
| `agents/<name>.md` | `name` (default stem), `description`, `role` (`worker \| qa \| reviewer`), `skills`, `owns`, `reviewed_by`, `limits`, `prompts`, optional `profile` hint, instructions body |
| Task (SQLite `tasks` + task Markdown) | `agent`, `profile`, `review_profile`, `effort`, `review_effort`, `owns`, `depends_on` (launch fields editable while `draft`, `todo`, `blocked` or `failed`) |
| Run & usage (`runs`, `usage` tables) | Nullable `profile` recorded alongside `runtime` at launch so status, Bubi and usage survive later `coban.yaml` edits |

`reviewer` is the one mandatory agent and ships from Coban's templates; users edit
it and add any worker or QA agents they need. An agent that prefers a specific
engine (such as a docs writer on a cheaper model) sets an optional `profile:` hint:

```markdown
---
description: Guides, API reference and release notes
role: worker
profile: fast          # optional preference; overridden by task --profile
skills: [docs-style]
owns: ['docs/**']
---
Keep guides short, accurate and scannable.
```

### Resolution order

`qa` agents (`agent.role == "qa"`) run as task workers (`run.role == "worker"`), so
profile resolution inspects `agent.role` for non-reviewer launches. Unlike legacy
`task.runtime`, `task.profile` never spills over to the reviewer.

| Role | Profile | Effort (validated against resolved profile's `efforts`) |
|---|---|---|
| `worker` | `task.profile` → `agent.profile` → `defaults.worker` | `task.effort` → `profile.effort` → runtime default |
| `qa` | `task.profile` → `agent.profile` → `defaults.qa` → `defaults.worker` | `task.effort` → `profile.effort` → runtime default |
| `reviewer` | `task.review_profile` → `reviewer_agent.profile` → `defaults.reviewer` | `task.review_effort` → `profile.effort` → runtime default |

## Efforts per runtime and validation

Canonical effort vocabulary: `none`, `low`, `medium`, `high`, `xhigh`, `max`. Coban
passes the level verbatim and never silently aliases `xhigh` ↔ `max` (`agy` and
newer Claude models treat them as distinct levels).

| Runtime | Flag passed | `supported_efforts` |
|---|---|---|
| `claude` | `--effort <level>` | `low`, `medium`, `high`, `xhigh`, `max` |
| `codex` | `-c 'model_reasoning_effort="<level>"'` | `none`, `low`, `medium`, `high`, `xhigh` (`max` rejected) |
| `agy` | `--effort <level>` when supported (dropped via read-only `/effort` probe) | `none`, `low`, `medium`, `high`, `xhigh`, `max` (model-dependent) |
| `shell` | ignored | `()` (none allowed) |
| YAML / plugin | `{effort}` placeholder / `Runtime.supported_efforts` | `None` (unchecked) unless plugin declares a tuple |

`agy` ignores `--effort` for some models (such as `gemini-4-neon`). At launch, Coban
asks `agy` via its read-only `/effort` command and drops `--effort` when `agy` reports
the model does not support it. Declaring `efforts: []` on those profiles also rejects
`--effort` up front.

Validation catches mistakes early:

1. `ProfileDef` rejects unknown effort strings and any `effort` not in `efforts`.
2. `coban agent validate` checks every profile's `efforts` against its runtime's
   `supported_efforts` (for example, `max` on a `codex` profile fails and prints the
   supported list), checks `defaults.*` and `agent.profile` references exist, and
   warns if an `agy` model ID carries a trailing effort suffix (`-medium`, `-high`)
   alongside an explicit `effort`.
3. `TaskService.create` / `edit` / `dispatch` / `retry` (and Markdown import) resolve
   both profiles and validate `effort` and `review_effort` against their `efforts`;
   changing `agent`, `profile` or `review_profile` re-validates existing effort overrides.

## Role-specific permissions (generated, not in `args`)

Profiles are shared across roles, and worktree-only launches ignore raw `args` so
flags cannot weaken sandboxing. `LaunchSpec` carries the resolved `ProfileDef`
(replacing `AgentDef` mutation in `SheepService._spec`), and Coban derives all
role-specific permissions from `(role, runtime)`:

1. **Reviewer read-only worktree:**
   - `claude`: omit `Write,Edit,MultiEdit,NotebookEdit` from `--tools` (keeping `Bash,Read,Glob,Grep,Skill,TodoWrite`), keep `PreToolUse` and read-only Git/input `denyWrite`; host verdict check rejects dirty worktrees.
   - `codex`: mount `spec.workdir` as `"read"`, skip `prepare_git_dirs` (no Git write grants), and grant `"write"` only to `.coban-task/{outbox,tmp,scratch}` (keeping `spec.input_dir` `"read"`).
   - `agy`: grant `read_file({worktree})` instead of `write_file({worktree})` and `write_file(...)` only for `.coban-task/{outbox,tmp,scratch}` in `agy-settings.json`.
   - `shell` / YAML: unconfined; host outbox verification still rejects dirty worktrees.
2. **Reviewer access to worker logs and transcripts:** instead of raw `--add-dir` on `~/.claude/projects` or `~/.codex/sessions` (exposing other projects and triggering trust prompts), stage read-only copies of `.coban/logs/<worker>.log` and `run.usage_path` (if present) under `.coban-task/runs/<review-run>/worker-logs/` (inside read-only `spec.input_dir`) and link them in `review_prompt`. Never mount home session dirs.
3. **Worker and QA Git writes:** `narrow_git_writes` (`codex`) calls `prepare_git_dirs` for `worker`/`qa` only. Confined runtimes without it (`claude`, `agy`) keep Git metadata read-only for all roles and commit on the host on `task done`.
4. **Outbox and ownership claims:** `worker`/`qa` receive `owns` claims in `.claims.json` and `task done`; `reviewer` gets `role: "reviewer"` (blocking edit tools) and `review approve|request-changes`, `ask`, `memory add`.
5. **Claude session toggles:** `permission_mode` applies to `worker`/`qa` (edit tools stay omitted for `reviewer`); `remote_control` inherits `remote_control.sheep`.

## Migration and deprecation

An idempotent migrator (`WorkspaceService.migrate_profiles`, runnable via
`coban migrate [--dry-run]` and auto-run by `coban up` when `profiles:` is absent
and legacy fields exist) rewrites existing workspaces once:

1. **Synthesize `profiles:` and `defaults:` in `coban.yaml`** (via `ws.edit_config`,
   preserving comments): deduplicate `(runtime, model, effort, efforts, args,
   permission_mode, remote_control)` across agents and `coban.yaml` `models:`. Name
   each runtime's primary profile after the runtime (`codex`, `claude`, `agy`) so old
   task runtimes map directly; give variants deterministic names (`claude-reviewer`,
   `claude-docs`). Set `defaults.worker`, `defaults.reviewer` (from `review.reviewer`)
   and optional `defaults.qa`; remove `models:`.
2. **Rewrite `agents/*.md` frontmatter** (body untouched): drop migrated fields; add
   `profile: <name>` only when an agent differs from its role default.
3. **Migrate SQLite and mirrors:** `Store._migrate()` (v11) adds `tasks.profile`,
   `tasks.review_profile`, `runs.profile` and `usage.profile`, copying `runtime` →
   `profile` and `review_runtime` → `review_profile`. The migrator re-exports open
   task Markdown mirrors.
4. **Idempotent:** re-running once `profiles:` is populated and legacy keys are absent
   makes no changes.

- **`coban agent validate`** emits **warnings** (exit 0) for legacy `models:`, agent
  frontmatter keys, task `runtime`/`review_runtime` or `args` on confined built-ins
  (pointing to `coban migrate`); it emits **errors** (exit 1) for unknown runtimes or
  profiles, invalid efforts, missing `reviewer` when review is enabled, or mixed
  legacy and `profile:` fields in one agent.
- **Compatibility window:** before migration runs, Coban synthesizes in-memory
  profiles from legacy fields so upgrades keep working. Legacy fields and
  `--runtime`/`--review-runtime` stay accepted with warnings for **one release cycle**,
  then are removed in a cleanup task.

## Usage, quota and status

- **Bubi:** `_USAGE_LIMIT_MESSAGES`, Codex model-drift/`model_switch`/`stuck` checks
  and `visible_idle` stay keyed on `run.runtime`. For `AgyRuntime`, Bubi reads
  `cfg.profiles.get(run.profile)` for `model` (falling back to the pane footer) and
  queries `agy usage --json` — using `agy`'s own account quota groups, never vendor.
- **Sidebar usage providers:** `UsageProviderRegistry` stays keyed on **runtime**
  (`codex`, `claude`, future `agy`), filtered to runtimes referenced in `cfg.profiles`
  (plus `claude` for Çoban). Flock rows display `run.profile or run.runtime`.
- **Token usage & trust:** `UsageService` transcript discovery (`~/.claude/projects`,
  `~/.codex/sessions`) stays keyed on `run.runtime`; `usage.profile` adds `profile`
  to `GROUP_FIELDS` and filters (`--by profile`, `--profile`). `ProjectService.trust_warnings`
  checks `cfg.profiles` for `runtime: claude` instead of `agent.runtime`.

## CLI and MCP surface

- **Profiles:** `coban profile list` (MCP `list_profiles`) prints `name`, `runtime`,
  `model`, `effort`, `efforts`, `default`; `coban profile show <name>` shows one.
- **Tasks:** `--profile` / `--review-profile` on `task add`, `task edit` (`""` or
  `default` clears), `dispatch <ids...>`, and `task retry`; matching MCP args on
  `create_task`, `edit_task`, `dispatch`, `retry_task`. `--runtime`/`--review-runtime`
  remain deprecated aliases during the compatibility window.
- **Agents & migrate:** `coban agent add NAME [--profile P]` replaces `--runtime`/`--model`;
  `coban agent list` and MCP `list_agents` show `profile` (hint or inherited default).
  `coban migrate [--dry-run]` runs workspace migration on demand.
- **Status and display labels:**
  - `coban status` sheep table shows `profile` (`neon (agy)` when name ≠ runtime, or
    `codex` when equal); `--json` and MCP expose both `profile` and `runtime`.
  - `coban status` / `task list` render `agent_label` as
    `backend (neon) · reviewer (opus @ high)` (omitting unset efforts; tolerating
    deleted agents or profiles).
  - `coban task show` prints `profile`/`review_profile` in frontmatter when set and
    `Sheep backend-1 (worker, neon/agy): working`.

## Implementation plan

1. **Config, profile service, runtime contracts and validation.**
   *Owns:* `src/coban/{config,workspace}.py`, `src/coban/core/{agents,profiles,projects}/service.py`,
   `src/coban/runtimes/{__init__,base,claude,codex,agy,generic,shell}.py`,
   `tests/test_{config,agents,runtimes,projects}.py`.
   `ProfileDef`, `DefaultsDef`, expanded `Effort`, `AgentDef.profile`, `ProfileService`,
   shared runtime-name helper, `Runtime.supported_efforts`, `LaunchSpec.profile`,
   per-`(role, runtime)` permissions (read-only reviewer), trust warnings and validation.
2. **Store, task resolution, launch, staging and Bubi.**
   *Owns:* `src/coban/{store,prompt}.py`, `src/coban/core/tasks/{models,crud,service,markdown}.py`,
   `src/coban/core/dispatch/service.py`, `src/coban/core/sheep/{crud,service,staging}.py`,
   `src/coban/core/review/service.py`, `src/coban/core/bubi.py`,
   `tests/test_{store,tasks,tasks_md,sheep,review,bubi}.py`.
   Schema v11 (`tasks.profile`, `tasks.review_profile`, `runs.profile`, `usage.profile`),
   profile/effort resolution across create/edit/dispatch/retry/launch, staged reviewer
   worker logs, and Bubi `agy` quota lookup via `run.profile`.
3. **Automatic idempotent workspace migration.**
   *Owns:* `src/coban/core/workspace/{migrate,service}.py`, `src/coban/core/up/service.py`,
   `tests/test_migrate.py`.
   `coban.yaml`, `agents/*.md` and open-task mirror migration with `--dry-run`, auto-run
   on `coban up`.
4. **Reports, usage, sidebar, CLI, MCP, templates and docs.**
   *Owns:* `src/coban/core/report/{models,service}.py`, `src/coban/core/usage/{service,crud}.py`,
   `src/coban/sidebar/{data,usage}.py`, `src/coban/{cli,mcp_server}.py`,
   `src/coban/templates/workspace/{coban.yaml,agents/*.md}`,
   `docs/{agents,configuration,runtimes,usage}.md`,
   `tests/test_{report,usage,core_usage,sidebar,cli,mcp_server,init_templates}.py`.
   `coban profile list/show`, MCP `list_profiles`, task/agent/usage/migrate flags,
   status and sidebar labels, starter templates and user guides.
5. **Cleanup (next release cycle).**
   *Owns:* `src/coban/{config,cli,mcp_server}.py`, `src/coban/core/tasks/{models,markdown}.py`,
   affected tests. Remove legacy config fields and `--runtime`/`--review-runtime` aliases.
