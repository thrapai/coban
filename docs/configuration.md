# Configuration

Edit `coban.yaml` in your workspace root. Coban uses `COBAN_WORKSPACE` if set.
Otherwise it looks for the nearest `coban.yaml` in the current directory or its
parents. To create a workspace, follow the [quick start](../README.md#quick-start).

## `coban.yaml`

This minimal file uses the defaults in an initialized workspace, including its
bundled `reviewer` agent. It has no registered projects.

```yaml
name: my-flock
```

This example uses an existing checkout at `~/src/api`, runs tests on submission
and leaves approved changes for you to merge.

```yaml
name: my-flock
max_parallel: 2
projects:
  - name: api
    path: ~/src/api
    target: main
    setup: [git submodule update --init]
    checks: [python -m unittest discover -s tests]
review:
  check_timeout: 5m
bubi:
  max_runtime: 2h
remote_control:
  coban: false
prompts:
  approve: [python -m unittest]
  ask: [curl]
  deny: [git push]
```

From the workspace, validate the YAML, agent definitions and workflow references.

```console
$ coban agent validate
✓ all good
```

Unknown keys and invalid values fail validation. Warnings such as missing
Claude folder trust can appear on a successful run.

### Workspace and project paths

| Key | Default | What it controls |
| --- | --- | --- |
| `name` | `coban` | Workspace name. Initialization uses the folder name as the basis. The tmux session is `coban-<name>`. |
| `projects_dir` | `~/.coban/projects` | Parent directory for managed project checkouts. |
| `worktrees_dir` | `~/.coban/worktrees` | Parent directory for task checkouts, stored under `<name>/<project>/<task-id>`. Keep it outside the workspace so sheep do not inherit Çoban's instructions. |
| `max_parallel` | `4` | Active worker and reviewer sessions counted when starting queued work. Workers parked for review and tasks awaiting merge free their slots. A worker sent back for changes can resume above the limit. |
| `ownership` | `auto` | `auto` lets sheep claim unowned paths. `strict` restricts edits to paths the task owns. `off` skips edit and merge ownership checks. |

Use [project registration](usage.md#register-a-project) to add entries to
`projects`. The list defaults to empty.

| Project key | Default | What it controls |
| --- | --- | --- |
| `name` | Required | Project name used by tasks. |
| `url` | Unset | Git URL for cloning a missing checkout. |
| `path` | `<projects_dir>/<name>` | Use an existing local checkout at this path. |
| `target` | `main` | Branch new tasks start from and merge into. |
| `setup` | `[]` | Shell commands run in each new worktree before the sheep starts. Reusing the worktree skips setup. Failures are recorded and shown to the sheep, which still starts. |
| `checks` | `[]` | Shell commands run in order after submission. A failure skips the remaining checks and sends the task back for changes, subject to the round limit. |
| `merge` | Inherit `merge.strategy` | Override the workspace strategy with `local` or `pr`. |
| `preview` | Unset | Starts a local app on demand for [task screenshots](design/shot.md#host-setup). |

Relative paths resolve from Coban's current directory. Use absolute paths or `~`
for a consistent location.

Setup and checks run on the host in the task worktree with stdin closed,
`CI=1` and `npm_config_yes=false`. A signal exit is retried once. Use commands
that exit when done so background processes cannot keep a check slot occupied.
See the [flock panel](panel.md) for check progress.

### Review and merge

| Key | Default | What it controls |
| --- | --- | --- |
| `review.enabled` | `true` | Start a reviewer after checks pass. Set to `false` to approve after checks without a reviewer. Ownership violations still block automatic merge. |
| `review.reviewer` | `reviewer` | Default reviewer agent. Agents can override it with `reviewed_by`. |
| `review.max_rounds` | `3` | Block the task when checks fail or changes are requested in its last allowed round. |
| `review.check_timeout` | `15m` | Timeout for each setup or check command. |
| `merge.strategy` | `local` | Integrate into the local target branch. `pr` pushes the task branch to `origin` and opens a pull request using `gh`. |
| `merge.mode` | `ff` | Local integration uses a fast-forward only. Set to `merge` to create a merge commit titled with the task's title. |
| `merge.auto` | `false` | Attempt to merge or open the pull request automatically after approval. |

To catch up with the target, Coban rebases the task branch, or merges the target
into it if the task branch already contains merge commits. For manual steps,
see [review and merge](usage.md#review-and-merge).

### Bubi

Use seconds or a duration such as `15s`, `3m`, `2h` or `1d`.

| Key under `bubi` | Default | What it controls |
| --- | --- | --- |
| `interval` | `15s` | Time between watchdog passes. |
| `max_parallel_checks` | `2` | Concurrent project check workers, with a minimum of 1. |
| `typing_quiet` | `10s` | Pause inbox delivery after owner typing. A populated composer also defers delivery. |
| `busy_bark_interval` | `20s` | Minimum time between inbox deliveries while Çoban is busy. |
| `idle_after` | `3m` | Quiet time before considering a sheep idle enough to nudge. |
| `max_nudges` | `3` | Nudges before blocking a sheep that stays idle. |
| `max_runtime` | `90m` | Run time before Bubi interrupts and asks the sheep to wrap up. Owner approval waits pause this clock. |
| `grace` | `2m` | Time to wrap up after the interrupt with `on_limit: stop`. |
| `on_limit` | `stop` | Stop the run and block the task after the grace period. `escalate` interrupts and alerts Çoban, leaving the run open. |
| `startup_grace` | `90s` | When to retry an unconfirmed first prompt for a runtime that confirms delivery. |
| `ask_reminder_after` | `15m` | When to remind Çoban of an unanswered sheep question. |
| `prompt_reminder_after` | `2m` | When to remind Çoban about a waiting permission prompt or create a new request if its answer left the same menu visible. |
| `stuck_after` | `3m` | When to alert Çoban once about a persistent Codex reconnect or capacity error. Recovery resets the timer. |

Override `idle_after`, `max_nudges` or `max_runtime` under `limits` in an agent
file. Bubi reloads settings each pass, including rules for waiting prompts.
See [what Bubi does](usage.md#what-bubi-does).

### Runtime profiles and defaults

Define named runtime profiles and role defaults in `coban.yaml`. `coban init` writes
starter `codex` and `claude` profiles; minimal configs that omit `profiles:` synthesize
implicit `codex` and `claude` entries.

```yaml
profiles:
  codex:    {runtime: codex,  model: gpt-6.2-sol,     effort: medium, efforts: [low, medium, high, xhigh]}
  neon:     {runtime: agy,    model: gemini-4-neon,   efforts: []}
  opus:     {runtime: claude, model: claude-opus-5-5, effort: high,   efforts: [medium, high, max]}
  fast:     {runtime: claude, model: claude-sonnet-5, effort: low,    efforts: [low, medium]}

defaults:
  worker: codex
  qa: codex          # optional; falls back to defaults.worker
  reviewer: opus
```

| Profile key | Default | What it controls |
| --- | --- | --- |
| `runtime` | Required | Built-in (`claude`, `codex`, `agy`, `shell`), YAML `runtimes:` key or `coban.runtimes` entry point. |
| `model` | Unset | Opaque model ID passed to the runtime. Omit to use the runtime's default. |
| `effort` | Unset | Default reasoning effort (`none`, `low`, `medium`, `high`, `xhigh`, `max`). Must be in `efforts`. |
| `efforts` | `[low, medium, high]` intersected with runtime support | Allowed effort levels for this profile (`[]` for models or runtimes that reject effort). |
| `args` | `[]` | Extra CLI arguments for unconfined YAML/shell launches. Ignored on worktree-only built-in launches (validation warns). |
| `permission_mode` | `acceptEdits` | Claude Code permission mode for worker and QA launches (reviewers omit edit tools). |
| `remote_control` | `remote_control.sheep` | Override Claude Code Remote Control for sheep using this profile. |

| Key under `defaults` | Default | What it controls |
| --- | --- | --- |
| `worker` | `codex` | Default profile for `worker` agents. |
| `qa` | `defaults.worker` | Optional default profile for `qa` agents. |
| `reviewer` | `claude` | Default profile for `reviewer` agents. |

Inspect profiles with `coban profile list` and `coban profile show <name>`. Existing
workspaces using legacy `models:` or agent runtime fields are migrated once by
`coban migrate [--dry-run]` (and automatically on `coban up` when `profiles:` is absent).

### Sessions, runtimes and panel

| Key | Default | What it controls |
| --- | --- | --- |
| `coban.model` | Unset | Model for Çoban's Claude Code session. Omit it to use Claude Code's default. |
| `coban.args` | `[]` | Extra arguments for that session. Give each flag and separate value its own list entry. |
| `remote_control.coban` | `false` | Enable Claude Remote Control for Çoban with an eligible Claude subscription. |
| `remote_control.sheep` | `false` | Default Remote Control setting for Claude Code sheep. Profiles can override it. |
| `runtimes` | `{}` | Named YAML runtimes. Each needs a `command` template and can set `binary` (preflight executable, inferred for simple commands), `interrupt` (keys, defaults to `[C-c]`) and `prompt_patterns` (regexes, defaults to `[]`). |
| `models` | `{}` | Deprecated fallback model per runtime; run `coban migrate` to move entries into `profiles:`. |

See the [runtime template and placeholders](runtimes.md#any-other-cli).

### Optional workspace UI

Set the features you want in `coban.yaml`. The booleans below default to
`false`. This example enables the full workspace UI.

```yaml
ui:
  owner_asks: true
  handoff: true
  handoff_tokens: 200000
  panel: true
  panel_usage: true
  panel_bell: true
```

| Key under `ui` | What it enables |
| --- | --- |
| `owner_asks` | Show open [owner asks](usage.md#asking-the-owner) in the prompt reminder and sidebar. The ask commands and inbox delivery are available to every workspace. |
| `handoff` | With the panel enabled, press `Ctrl-b H` to write Çoban's state to `memory/session-handoff.md` (`coban handoff write`), verify it (`coban handoff check`), and start a new Claude Code session. The new session quotes your last message and any reply when available, then resumes from `memory/session-handoff.md`. Press `Ctrl-b K` to restart from a fresh saved handoff. |
| `handoff_tokens` | Request a handoff at this many context input tokens, including cache reads and writes. Defaults to 200,000. The legacy `COBAN_HANDOFF_TOKENS` environment variable takes precedence when set in the launch environment. |
| `panel` | Open the interactive [`coban sidebar`](panel.md#interactive-tmux-sidebar) in a tmux pane beside Çoban. `coban init` sets this to `true`. To enable it in an existing workspace, set `panel: true` under `ui`. Enable `handoff` as well for the tmux handoff keys. |
| `panel_usage` | Show recorded token totals and live quota limits for runtimes referenced by configured profiles (plus Claude for Çoban) in the sidebar, and enable the supplied Claude Code status line. Requires `panel`. |
| `panel_bell` | Ring the terminal bell when a new owner ask arrives in the sidebar. Defaults to `true`. |

Run `coban down` followed by `coban up` to apply the settings. Bubi
restarts and the sheep keep working. Existing workspaces can add the
block above to keep the full UI. Earlier templates also put UI hooks
and a status line in `.claude/settings.json` and helper instructions in
`CLAUDE.md`. To switch individual features off in those workspaces,
remove the old UI entries and helper instructions, and update the
bundled helpers under `scripts/` from a newly initialized workspace.
Keep your custom Claude settings and instructions.

When upgrading an older owner-asks setup, remove its `owner-asks.py` prompt hook
and update the panel helpers using the new templates. `coban up` refreshes the
packaged handoff scripts. Coban imports the old ask file when you first use the
core ask commands.

## Sheep permission prompts

Bubi uses `prompts` to approve commands once on supported permission menus.
It sends other readable permission prompts to Çoban as approval requests,
and barks about trust and incomplete menus.
Codex's startup hook review needs the owner to choose how to proceed.

| Key under `prompts` | Default | What it does |
| --- | --- | --- |
| `policy` | `approvals.md` | Path to Çoban's decision policy in the workspace configuration. |
| `deny` | `[]` | Veto automatic approval. |
| `ask` | `[]` | Leave the decision to a human. |
| `approve` | `[]` | Allow matching commands after syntax, environment and path checks. Use narrow prefixes for local commands. |
| `read` | See below | Apply the same checks plus read-specific argument restrictions. |

New workspaces include rules for local inspection, Git reads, help and version
calls, lint and type checks, pytest, npm scripts and Python files. Review your
workspace's `prompts` block to see the installed rules. Test runners and npm
scripts execute project code under the sheep's existing sandbox. Use
`npm run <script> -- <arguments>` to pass arguments to an npm script.

The following `read` list applies when `prompts.read` is omitted.

```yaml
prompts:
  read: [cat, head, tail, sed -n, wc, cut, sort, uniq, grep, ls,
         git show, git log, git diff, date, echo]
```

Each list in agent frontmatter replaces the corresponding workspace list.
Set both `approve: []` and `read: []` there to disable automatic approval.

- **Precedence.** Bubi checks `deny`, `ask`, `approve`, then `read`. Prefixes
  match whole shell words. Each command joined by `&&`, `||`, `;`, `|` or a
  newline must qualify.
- **Pytest extras.** The `uv run pytest` prefix also matches when `--extra NAME`
  or `--all-extras` appears between `uv run` and `pytest`.
- **Python scripts.** `python :script.py` and `python3 :script.py` approve an
  existing `.py` file inside the worktree, including with `-B` or `-u` before the
  filename. The same rules accept `uv run` when written with that prefix.
  The template has separate `-m pytest` rules.
- **Environment prefixes.** A matching command can start with plain `NAME=value`
  assignments or an `env` prefix such as `env -u COBAN_OUTBOX -u TMPDIR COLUMNS=240`.
  Put `-u NAME` options before assignments. The `env` form needs at least one
  unset or assignment and a command. Other options, invalid names and a missing
  command require review. Deny and ask check both the wrapper and the command.
  Approve and read must match the command itself, so a bare `env` rule grants no approval.
  Path-like values must resolve inside the worktree. Assignments to `PATH`,
  `HOME`, `TMPDIR`, `LD_*`, `BASH_ENV` or `ENV` require review. Read rules
  also refuse `GIT_CONFIG_*`, `GIT_EXTERNAL_DIFF`, `PAGER` and `*_PAGER`
  in either assignment form.
- **Command wrappers.** Bubi unwraps `timeout DURATION COMMAND` with durations
  such as `60` or `5m` and optional `-s SIGNAL` / `--signal=SIGNAL` and
  `-k DURATION` / `--kill-after=DURATION` before the duration. `bash` and `sh`
  accept `-c`, `-lc`, or `-l -c` followed by one single- or double-quoted
  script argument. Extra arguments, unsupported shell syntax, and command
  substitution require review. The same rules apply inside the script, so
  `cd` requires review even inside a wrapper. Deny and ask check the wrapper
  and the inner commands. Approve and read must match the innermost command,
  so use `make` to approve `timeout 60 make`.
- **Paths and shell syntax.** Visible paths and their symlink targets must stay
  inside the task worktree. Bubi treats an argument as a path if it exists, is a symlink,
  contains `/` or begins with `~` or `.`. A path can begin with `$TMPDIR` or
  `${TMPDIR}` to use Coban's task temporary directory. Single-quoted text is
  literal. Approve rules for `uv run pytest` and `uv run coverage run -m pytest`
  also accept `--basetemp` pointing to a dedicated directory beneath `/tmp`.
  Output redirects can target the worktree or `/dev/null`. Input
  redirects, here-documents, unquoted globs and unsupported syntax require review.
  Here-documents report `no rule for inline code`.
- **Read rules.** The init template adds `rg`, `find`, `jq` and `diff` to `read`.
  Recursive grep, grep directory-selection options, `ls -L`, directory or
  recursive diff, sed write or execute scripts, and find actions such as
  `-exec` and `-delete` require review under read rules. Jq filter files
  (`-f` or `--from-file`) and programs using `import`, `include`, `env`,
  `$ENV`, `modulemeta` or `get_search_list` also require review. Bubi treats
  `git show <rev>:<path>` as a repository lookup and checks sed print scripts
  as scripts.
- **Wrapped menus.** Ambiguous displays must qualify when joined with spaces,
  without spaces and with newlines. If every line of a Claude command box
  except the last fills its width, the space and no-space joins must qualify.
  An explicit ask or deny vetoes approval in any form. Codex requires all three.

Tmux, remote queries such as `git ls-remote` and `npm view`, and online
dependency installs such as `npm install` and `uv sync` require review.

Coban records the task, sheep, command and actor (`bubi` or `coban`) for
each approval. Automatic approvals also record the matching rule. The flock
report and task Markdown show the count and last five approvals.

Çoban reads the owner's decision policy from `prompts.policy` in `coban.yaml`.
The default is `approvals.md` at the workspace root. Relative paths start at
the workspace root. If the default file is absent, Coban falls back to
`.claude/skills/coban/approvals.md` and reports a deprecation warning.
Move the old file to `approvals.md` or set `prompts.policy` to its new location.

## Agents: `agents/<name>.md`

```markdown
---
description: Server-side code and tests
role: worker
profile: codex
skills: [git-hygiene]
owns: ['api/**']
limits: {max_runtime: 2h}
---
Implement server-side changes and test the behavior you change.
```

The filename sets the default `name`. Set `role` to `worker` (default),
`reviewer` or `qa`. Set `profile` to prefer a named entry from `profiles:` in
`coban.yaml`, or omit it to inherit the role default (`defaults.worker`,
`defaults.qa` or `defaults.reviewer`). Use `skills` for skill directory names
and `owns` for default file claims. Write the agent's instructions below the
frontmatter. See the [agent example](agents.md) and [runtime setup](runtimes.md).

Runtime, model, effort levels, `permission_mode`, `remote_control` and `args`
belong on [profiles in `coban.yaml`](#runtime-profiles-and-defaults). Legacy
agent frontmatter fields still load with warnings until you run `coban migrate`,
and cannot be mixed with `profile:` in the same agent file. See
[task effort](usage.md#task-effort).

Set `reviewed_by` to another agent name to override the workspace reviewer.
Use `reviewed_by: none` to approve after project checks pass without a reviewer.

## Skills: `skills/<name>/SKILL.md`

Use `name` and `description` frontmatter, followed by instructions. Add the
directory name to the agent's `skills` list.

## Workflows: `workflows/<name>.yaml`

```yaml
description: Build, then test
steps:
  - {id: build, agent: backend, title: 'Build: {goal}'}
  - {id: test, agent: qa, title: 'Test: {goal}', after: [build]}
```

Save this as `workflows/feature.yaml`. The example uses the bundled `backend`
and `qa` agents and the `api` project above.

```console
$ coban workflow run feature -p api -g "rate limiting"
Created T-1 [backend] Build: rate limiting
Created T-2 [qa] Test: rate limiting (after T-1)
```

Task IDs depend on your workspace. List steps in dependency order. A step
can set `body` and `owns`, and both title and body can use `{goal}`.
The command creates drafts by default. Pass `--dispatch` to release them
immediately. See [a task's life](usage.md#a-tasks-life).

## Memory: `memory/`

Keep shared notes in `shared/`, project notes in `projects/<name>/` and agent
notes in `agents/<name>/` under `memory/`. Commit notes you want to share.

## Scratch inputs

New workspaces include `scratch/inbox/`, `scratch/sheep/` and
`scratch/README.md`. In an older workspace, create the scratch directories and
add these entries to its `.gitignore`.

```gitignore
.cache/
scratch/*
!scratch/README.md
```

Validation warns about missing or unignored scratch directories and
secret-looking filenames. Keep secrets outside the workspace. See
[one-off inputs](usage.md#one-off-inputs) for attachments and cleanup, or the
[documentation index](README.md) for other workspace tasks.
