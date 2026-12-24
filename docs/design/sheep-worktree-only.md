# Sheep get only their task worktree

Proposal for owner approval. Keep the existing linked task worktree and remove
the four workspace directory grants. Use the runtimes' own worktree-scoped
permissions, stage inputs in the checkout, and let Bubi apply reports from a
local outbox. Worker and reviewer use the same path in turn. This removes the
extra directory trust prompts seen in Claude Code 2.1.336 in T-378 and T-379.

## What sheep use today

| Outside the worktree | Why it is accessed |
|---|---|
| Workspace `coban.yaml`, `agents/`, `.coban/state.db`, and `tasks/` | `COBAN_WORKSPACE` directs the CLI to config, SQLite and task Markdown imports. `ask` writes inbox and run state. `task done` and review verdicts update state, events and task mirrors. Review uses lock files. Hooks open SQLite without importing Markdown. |
| Workspace `memory/` and `skills/` | The prompt names live note and skill files, and `memory add` writes workspace Markdown. Claude's generated plugin symlinks selected skill directories back into the workspace. |
| Workspace `.coban/runtime/<run>/`, `.coban/bin/`, `.coban/logs/`, and tmux socket | Launch reads prompts, settings and scripts and adds workspace shims to `PATH`. Claude edit, Stop and UserPromptSubmit hooks update activity, prompt or claim state. Codex notify writes `session.json` and marks the run idle. Host tmux captures logs and delivers replies. Sheep can also query it through a helper. |
| Project checkout and common Git directory | A linked worktree reads shared config, refs and objects. Both runtimes grant the linked Git directory, common object store and the parent directories of the task ref and reflog. `git -C` approvals allow inspection of sibling repositories. |
| Workspace `scratch/`, `scripts/`, `.cache/shared-ui/`, and host temp | Task references include documents, parity files and screenshots. Workspace helpers read other checkouts or worktrees, create test assets, or render screenshots from and to `/tmp`. The current matcher admits the host temp directory for reads and redirects. |
| User and system runtime data | The CLIs use user config, trust, credentials, plugins and sessions. Resume and usage depend on Claude's `~/.claude/projects` or Codex's `~/.codex/sessions`. Codex discovers and grants the uv cache, including a custom `UV_CACHE_DIR`. Builds and tests can also use npm, pnpm and Corepack caches, downloaded toolchains, browser binaries, user and system Git config, and system binaries, libraries and certificates. |

Codex uses `--add-dir` for the four workspace grants. Claude passes `.coban` in
`permissions.additionalDirectories` and the other three through `--add-dir`.
Reviewers already use the worker's `task.worktree`. [Launch specification](../../src/coban/core/sheep/service.py)

## Staged inputs and runtime permissions

- **Inputs.** Çoban supplies the task, review context and claim snapshot at
  launch. Copy selected skills and their supporting files, memory notes, and
  references such as reports parity files at a named revision into an ignored
  `.coban-task/`. Claude's skills plugin points at those copies. Put screenshots,
  scratch, temp files, uv and npm caches, and sheep hook files there too.
  Çoban can copy in later inputs when answering an ask. Reject links that point
  outside the staged input tree.
- **Codex.** Remove `--add-dir` and use a workspace-write policy for the task.
  Use a custom permission profile for worktree-only project reads and writes,
  with no implicit host temp roots or escalation. Default `workspace-write`
  protects `.git` and the Git directory it points to, so specifically allow
  task Git metadata as needed for `git add` and `git commit`.
  [Protected paths](https://developers.openai.com/codex/agent-approvals-security#protected-paths-in-writable-roots),
  [Writable roots and permission profiles](https://developers.openai.com/codex/config-reference)
- **Claude.** Remove every `--add-dir` and `permissions.additionalDirectories`.
  Limit file tools and sandboxed Bash to the working directory, apart from the
  Git access needed by the task. Require the Bash sandbox and disable
  unsandboxed retries. Use Coban's local hooks and exclude inherited tools or
  hooks that can reach the workspace. [Claude permissions](https://code.claude.com/docs/en/permissions),
  [Claude Bash sandbox](https://code.claude.com/docs/en/sandboxing)
- **Claude trust.** Keep the real linked worktree path and the existing Claude
  config. The owner trusts the registered main checkout once in Claude. Its
  linked worktrees inherit that decision. If Claude still asks, Bubi alerts the
  owner and leaves the decision to them. Coban leaves the trust file untouched.
  [Current Claude launch and trust](../runtimes.md#claude-code)

Native policies constrain sheep tools and shell commands. The CLI itself still
uses its own config and sessions. Linked worktrees still rely on a common Git
store. Verify that Git can commit with task-scoped permissions before cutover.
If the runtime needs a shared writable Git grant, keep the rollout pending
until the owner approves a way to handle that access.

## Report back through one outbox

Keep the sheep CLI syntax. Sheep commands write to a run-specific outbox under
`.coban-task/`. Bubi reads it before run recovery, review and cleanup.

| Request | What Bubi applies |
|---|---|
| `ask` | Save the inbox question, mark the run waiting and notify Çoban. The CLI reports that the question is queued and returns so the sheep can yield its turn. The host saves the answer and pastes it into that run's tmux pane through the existing safe-delivery and retry path. |
| `task done` | Verify the active worker's checkout is clean and its HEAD matches the request. Record the summary and queue checks and review for that commit. Tell the sheep if submission is rejected. |
| `review approve\|request-changes` | Accept only from the active reviewer for the current review round and checked commit. Apply the existing verdict and handoff, including sending the worker the review notes when changes are requested. |
| `memory add` | Write the existing Markdown format with attribution from the run record. Allow the run's project or agent and the existing shared scope. A reviewer can save an agent note for the assigned worker. |
| Hooks and usage | Queue busy, idle, prompt-received and session events. Claude checks the local claim snapshot. Review checks live ownership. Coban uses registered Claude session IDs and validated Codex thread IDs or launch markers to collect usage and resume sessions on the host. |

- Write size-limited JSON to a temporary file. Sync it, rename it atomically
  into the outbox, then sync the directory.
- Bind task, role and run to the host's outbox registration. Read regular files
  only and reject links, invalid requests, stale runs and stale review rounds.
  Stop the prior process before switching to a new run's outbox.
- Record a receipt by run and request ID in the same SQLite transaction as the
  state change. Resume unfinished mirror exports and memory writes on restart.
  Use a stable memory filename per request to avoid duplicates.
- Return the outcome to the submitting run. Keep receipts after checkout
  cleanup. Ignore `.coban-task/` locally and reject commits that include it.

## Bubi approvals

Shrink read and redirect roots to the task checkout. This removes reads from the
project checkout, workspace and host temp, including default `cat`, `head`,
`grep`, `ls` and Git reads there. Drop read-only tmux rules and pane-reading
helper approvals because they reach the host session. Remove `git -C`
`show`, `grep`, `log` and `diff` rules that target other checkouts. Remove
workspace helper approvals for asset builds, environment setup, screen captures,
line-range reads and image reads. Replace blanket `coban` with the local report
commands. Retire
`git ls-remote`, `npm view` and installs that need outside data. Stop inheriting host
`checks` or broad prefixes such as `uv run --project` as sheep approvals. Require
visible path arguments in remaining approvals to resolve inside the checkout.
Apply this to workspace, agent and template rules. Approvals stay inside the
runtime's sandbox.

## Migration and acceptance

| Task | File ownership and acceptance |
|---|---|
| 1. Add request transport | Own the new outbox service, `cli.py`, `store.py` and transport tests. Exercise queueing without workspace access, partial writes, retries across a crash, duplicates, misrouted identities, stale generations, oversized requests and symlinks. |
| 2. Apply requests | Own the Bubi pass, `core/{inbox,review,memory,hooks,usage}/` and service tests. Verify ask/reply across a restart, verdicts bound to the reviewed commit, memory attribution, hook lifecycle and usage/resume. |
| 3. Stage inputs | Own `core/sheep/`, `prompt.py` and their tests. Verify staged prompts, skill files and references resolve inside the checkout. Verify Git excludes scratch, caches and outboxes. |
| 4. Limit runtime permissions | Own `runtimes/` and runtime tests. Test file tools and Bash against host temp, workspace state and sibling worktrees. Verify local scratch and commits on both CLIs. |
| 5. Cut over approvals | Own Bubi's approval snapshot, `core/prompts/`, `config.py`, templates, approval tests and runtime docs. Run the full flow on both CLIs. With Claude Code **2.1.336**, accept trust interactively in the main checkout only. Launch a worker and reviewer in a fresh linked worktree using that same config and verify both receive their first prompt without a folder-trust or extra-directory menu. |

Drain existing runs before enabling the new launch settings.
