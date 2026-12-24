# Runtimes

Any runtime can fill any sheep role. Çoban itself runs in a separate Claude Code
session. The [platform baseline](../README.md#requirements) is Linux or WSL2,
with tmux, Git, Python 3.11 or newer, uv, and Bash on the launch PATH. If Coban
cannot find the runtime executable on that PATH, Bubi blocks the task and reports
the missing executable.

The default local merge mode works with a local checkout alone. GitHub PR mode
requires an authenticated `gh` CLI and a GitHub `origin` remote. See
[merge settings](configuration.md#review-and-merge).

## Choose a runtime profile

Define named profiles and role defaults in `coban.yaml`, then let agents inherit
their role default or set an optional `profile:` hint in `agents/<name>.md`.

```yaml
profiles:
  codex: {runtime: codex, effort: medium, efforts: [low, medium, high, xhigh]}
  opus:  {runtime: claude, model: claude-opus-5-5, effort: high, efforts: [medium, high, max]}

defaults:
  worker: codex
  reviewer: opus
```

```markdown
---
role: worker
skills: [git-hygiene]
owns: ['api/**']
---
Implement and test API changes.
```

```sh
coban profile list
coban agent validate
```

```text
✓ all good
```

- **Runtime vs. model vendor.** A runtime owns CLI invocation, confinement, role
  permissions, hooks, prompt parsing, transcript paths and account quota. A profile
  pairs a runtime with an opaque `model` ID and effort settings. Coban never infers
  runtime or quota behaviour from a model's name.
- **Role defaults and agent hints.** `coban agent add NAME [--profile P]` writes
  `profile:` only when it differs from the role default. [Task overrides](usage.md#switch-a-tasks-profile)
  and [effort overrides](usage.md#task-effort) take precedence for that task.
- **Efforts per runtime.** Coban accepts `none`, `low`, `medium`, `high`, `xhigh`
  and `max` verbatim without aliasing `xhigh` and `max`:

| Runtime | Flag passed | Supported efforts |
| --- | --- | --- |
| `claude` | `--effort <level>` | `low`, `medium`, `high`, `xhigh`, `max` |
| `codex` | `-c 'model_reasoning_effort="<level>"'` | `none`, `low`, `medium`, `high`, `xhigh` |
| `agy` | `--effort <level>` (dropped when `/effort` reports unsupported) | `none`, `low`, `medium`, `high`, `xhigh`, `max` (model-dependent) |
| `qwen` | ignored | none |
| `shell` | ignored | none |
| YAML / plugin | `{effort}` placeholder / `Runtime.supported_efforts` | unchecked unless declared |

See the [profile and agent reference](configuration.md#runtime-profiles-and-defaults)
for reviewer selection and other settings.

## Claude Code

Sign in through Claude Code on the host or configure an Anthropic API key.
Coban installs the sheep hooks at launch. There is no `coban setup claude`
subcommand. [Claude Code quickstart](https://code.claude.com/docs/en/quickstart)

Install `bubblewrap` and `socat` before starting a sandboxed Claude Code sheep.
Coban checks for both and requires Claude's Bash commands to run
inside the sandbox. [Claude Code sandbox setup](https://code.claude.com/docs/en/sandboxing)

If project registration or agent validation warns about folder trust, open
`claude` in the registered project checkout and choose **Yes, I trust this
folder** if you trust it. Claude uses that checkout's trust entry for linked
worktrees. If the run still shows a trust dialog, open its pane and answer
there. Bubi alerts you once and leaves trust decisions to you. If Claude
exits while waiting for trust, resolve it and [retry the task](usage.md#retry-or-cancel).
See [how to open a sheep's pane](usage.md#inspect-or-stop-a-sheep).

Claude's `UserPromptSubmit` hook confirms receipt of the first prompt. Bubi
retries delivery after `startup_grace` if it receives no confirmation.
`Stop` marks the sheep idle. `PreToolUse` checks edit requests against
the staged file claims and blocks reviewer edits through Claude's edit tools.

## Codex CLI

Run `codex login` on the host and complete the browser sign-in, or follow the
API key steps in the [Codex authentication guide](https://developers.openai.com/codex/auth).
Coban stages a `notify` hook that reports completed turns and records the
Codex thread ID for [token usage](usage.md#token-usage).

Worktree-only Codex sheep already have the permissions they need to commit
and submit work. If you also use Codex sessions that show approval prompts,
you can inspect optional global allow rules for `coban`, `git add` and
`git commit`.

```sh
coban setup codex
```

The preview lists any missing rules. Run the command it prints.

```text
Run `coban setup codex --apply` to add them.
```

```sh
coban setup codex --apply
```

```text
✓ added
```

These rules apply to Codex sessions outside the Coban workspace too.

## Antigravity CLI

Install `agy` using the [Antigravity CLI setup guide](https://antigravity.google/docs/cli/tutorial/).
Run `agy` on the host and complete Google sign-in before assigning a task.
Use Antigravity CLI 1.5.27 or newer. The terminal sandbox requires `unshare`
and enabled Linux user namespaces on the host.

Define a profile with `runtime: agy` in `coban.yaml` for any sheep role. Use
`agy models` to find model IDs (Antigravity serves Gemini, Claude and OpenAI
models under its own account quota). For models that do not accept `--effort`
(such as `gemini-4-neon`), set `efforts: []` on the profile to catch overrides
early; at launch Coban also probes `/effort` and omits `--effort` when unsupported.
Avoid combining a model ID that carries a trailing effort suffix (`-high`) with
an explicit `effort:` (validation warns).

Coban launches with `--sandbox` and `--mode accept-edits`. It trusts the task
worktree for that session and grants prompt-free reads in the worktree,
including `.coban-task/`, and in the allowed tool paths. The shared Git
directory, the worktree's `.git` file and the staged run inputs are read-only.
Sandbox bypass, file access outside the workspace and unrecognized numbered
menus require an owner decision in the pane, even when choices wrap across rows.
For file access, Bubi includes the visible path in its alert and in the reminder
if the prompt stays open.

When Coban respawns a sheep, it starts a new Antigravity session and asks the
sheep to check Git for earlier work. Coban checks `agy mcp list` before launch
and requires a configuration without MCP servers or inherited plugins. Sheep
communicate with the confined `coban` CLI and outbox.

Run `agy usage` on the host to see your account's quota. After a quota
exhaustion message, Bubi looks up the run's profile model in `agy usage --json`
and uses the latest reset among that model's exhausted buckets. Coban's sidebar
displays `agy` quota groups whenever any configured profile uses `runtime: agy`.
Coban's token totals cover Claude Code and Codex.

## Qwen Code

Install `qwen` (`0.30.3` or newer) and `bubblewrap` on the host PATH. Install
Qwen under a system path or a [supported toolchain](#what-sheep-can-access) so
the sandbox can run it. Set `runtime: qwen` in `coban.yaml` and pass provider
flags through `args`. Coban expands `{run}` in `args` to the sheep's run name.

```yaml
profiles:
  qwen-local:
    runtime: qwen
    model: YOUR_MODEL_ID
    args:
      - --auth-type
      - openai
      - --openai-base-url
      - YOUR_PROXY_BASE_URL
      - --openai-api-key
      - "{run}"
```

New Qwen sheep run inside bubblewrap with `--approval-mode yolo` to skip
tool approval prompts. Profile `args` can set `--approval-mode`, `-y` or
`--yolo` to override the default. Worktree-only launches fail if bubblewrap
is missing. Host networking remains available for local proxies and package registries.

The sandbox gives Qwen read-only access to system files, supported local
toolchains, `~/.gitconfig`, shared Git metadata, the worktree's `.git` file
and staged inputs. Qwen can write to `~/.qwen` and a private `/tmp`. Workers
can also edit their checkout, and reviewers can write to their task's
outbox, temporary and scratch directories. The rest of the home directory
is outside the filesystem grants.

Legacy launches without worktree confinement default to `--approval-mode auto-edit`.
Coban passes the system and task prompts with `--append-system-prompt` and `-i`.
Interrupts send `Escape`, and Bubi can approve commands from Qwen's confirmation
menus once (`1`) when they match the [permission rules](configuration.md#sheep-permission-prompts).

## What sheep can access

New Claude, Codex, Antigravity and Qwen sheep work in their task's checkout, with
scratch and temporary files under `.coban-task/`. The sandbox grants read access to staged
inputs, the Coban launcher and supported local toolchains. Login files and
other project checkouts are outside the filesystem grants. Only Qwen accepts
profile `args` on worktree-only launches. Coban sets permissions by role and runtime.

- **Reviewers stay read-only** across all confined runtimes: Claude omits edit
  tools (`Write`, `Edit`, `MultiEdit`, `NotebookEdit`), Codex mounts the worktree
  read-only and writes only to `.coban-task/{outbox,tmp,scratch}`, and Antigravity
  and Qwen mount the checkout read-only with the same writable task directories.
  Worker logs and transcripts are staged read-only under
  `.coban-task/runs/<review-run>/worker-logs/` instead of mounting home session directories.

- **Claude, Antigravity and Qwen** can read shared Git metadata. Their terminal
  sandboxes keep it read-only, so workers leave their changes unstaged and run
  `coban task done --summary "fix(api): handle empty requests"`.
  Coban checks every changed path against the task's `owns`, stages the permitted
  files and commits on the host. Use a Conventional Commit message without
  trailers or AI attribution. Coban rejects changes to its internal files.
- **Codex** disables networking for tool commands and starts with approval
  policy `never`. Codex can commit through its linked worktree's Git metadata,
  the shared Git object store and the directories for Coban branch refs and
  reflogs. Those shared directories can contain other sheep's refs. Coban
  validates worktree pointers before checks, review and merge, and rejects
  repositories with `extensions.worktreeConfig` enabled. Let Coban handle
  merging and branch cleanup.

Sheep queue questions, completion requests, review verdicts and memory notes
in a local outbox. Bubi applies them on the host, where it also runs the
project's configured checks. If a check fails only inside the sheep's
sandbox, report the command and error to Çoban so it can be checked on the host.

## Permission prompts

Bubi can approve supported command menus from Claude, Antigravity, Qwen Code
and legacy Codex runs. It checks the complete displayed command against the
[permission rules](configuration.md#sheep-permission-prompts) and selects the
one-time approval. Other readable permission prompts appear in Çoban's inbox.
Use the MCP tools `approve(id)` and `deny(id, why)` or the CLI commands
`coban approve` and `coban deny` to answer them. Bubi pauses nudges and queued
replies while the menu is open. Trust prompts and unreadable menus generate
barks and need the [pane controls](usage.md#inspect-or-stop-a-sheep).

## Retry after a usage limit

When Bubi recognizes a Claude, Codex or Antigravity usage-limit message, it marks the task
blocked and reports a reason such as `usage limit until 21:11`. It saves the
reset time and stage across Bubi restarts and waits without nudging the sheep.
If the message gives no usable reset time, Bubi waits an hour.

Bubi retries the task at the reset even if the original pane has closed.
It keeps the branch and reuses the worktree when it can. A worker-stage retry
starts a fresh worker. If the worker already submitted and checks were pending,
Bubi returns the submission to the check queue. If the reviewer hit the limit,
Bubi relaunches the reviewer for the same branch and review round. The pending
reviewer retry uses one flock slot.

If you have already restored access, you can retry the same stage sooner from
the workspace. Substitute your task ID for `T-1`.

```sh
coban task retry T-1
```

`T-1 is in_review` means Bubi will continue checks or review on its next pass.
See [watchdog settings](configuration.md#bubi) for run time and idle limits,
and [token usage](usage.md#token-usage) for Coban's usage reports.

## Any other CLI

The built-in `shell` runtime runs the agent's instructions as a Bash script
and ignores effort. To run another CLI, define a named command under `runtimes:`
in `coban.yaml` and reference it from a profile under `profiles:`. This example
prints the staged instructions and task.

```yaml
runtimes:
  print-task:
    command: cat {prompt_file}
    binary: cat

profiles:
  printer: {runtime: print-task}
```

Use `{model}` and `{effort}` for launch settings (empty when unset),
`{prompt_file}` for combined instructions and task text, `{system_file}` and
`{task_file}` for the separate files, `{workdir}` for the checkout, and
`{run}` for the sheep name. Coban quotes the paths. Set `binary` explicitly
for a compound command if you want an executable check before launch.
Coban infers it for simple commands. See the [runtime settings](configuration.md#sessions-runtimes-and-panel)
for interrupt keys and menu patterns.

YAML runtimes use screen output to detect idleness. Their menu patterns
trigger alerts. The built-in shell and YAML runtimes run unconfined with the
host user's permissions. Their workers stage and commit their own changes.

## Plugins

Register a no-argument [`Runtime` subclass](../src/coban/runtimes/base.py)
under the `coban.runtimes` Python entry-point group. Implement the instance
methods `start`, `send`, `interrupt`, `stop`, `is_alive` and `screen`.
`pending_prompt` has a default menu parser. To create an approval item, return a
`PendingPrompt` with a command or path, one-time approval keys, denial keys,
and the displayed options. Bubi barks for detected permission menus that lack
these details and that it cannot approve automatically. For a tmux runtime, subclass
`TmuxRuntime` and implement `command`, with `prepare` for any launch files
you need. Use the entry-point name in agent frontmatter. Coban looks up
YAML definitions first, then built-ins, then plugins.

A runtime needs a confinement adapter to provide worktree-only guarantees.
Set `supports_worktree_only` when the adapter enforces those restrictions.
Coban commits for confined workers by default. Set `narrow_git_writes`
when the adapter gives those workers the Git write access they need to commit.
