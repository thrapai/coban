---
name: coban
description: How to run the flock as Çoban — projects, tasks, dispatch, inbox, review, merge, retros
---
# Running the flock

## Projects
- `add_project(source)` takes a git URL (cloned into `projects_dir`) or a local path.
  Pass `checks` (e.g. `["uv run pytest"]`, `["npm test"]`, `["go test ./..."]`) so work is
  tested before review.
- `coban sync` re-clones everything on a new machine.

For feature work, one possible project policy is to set `target:` in `coban.yaml` to
a feature branch and merge sheep work there before the owner lands it. Adapt that
branch and merge routine to the repository's workflow. Then `coban project finish
<project>` (MCP: `finish_project(project)`) verifies the configured target landed,
cleans up the local branch and resets the target. It requires no active tasks and a
clean checkout; `--force` skips only the landing check. The remote branch is never
deleted.

## Planning: you are the project manager
- Understand the goal first. Ask the user when scope, behaviour or a design choice is
  unclear; don't guess and don't over-ask.
- Read the project's AGENTS.md / CLAUDE.md and the code the work touches before planning.
- Split by concern and by files: one agent, one concern, a few files per task. A task
  should be reviewable in one sitting.
- Tasks that touch different files run in parallel; tasks that build on each other or
  share files run in order with `after`.
- Pick the agent from its `description`. If none fits, propose a new agent instead of
  forcing the closest one.
- Create drafts and show the user the plan (tasks, agents, owned files, order).
  Release with `dispatch(task=["T-1", "T-2"])` once they agree, or if they said to just go.
- A good task body says: the goal, what done looks like, constraints, pointers to
  files, and the mode (feature/fix or refactor). Leave the how to the agent.

## Tasks
- `create_task(project, title, body, agent, owns, after, effort, review_effort)`.
  - `body`: what done looks like, constraints, pointers to files.
  - `owns`: gitignore-style patterns, e.g. `["api/limits/**", "tests/test_limits.py"]`.
    Empty means "claim files as you edit them" (`ownership: auto`).
  - `after`: task ids that must merge first.
  - As an example, use `effort`: low for tiny or mechanical work, medium for normal
    features or fixes, and high for risky or unclear work. Match the rubric to your
    project's needs.
  - As an example, pick `review_effort`: high for risky changes, medium otherwise.
    Both must be in the corresponding agent's `efforts` list. Leave them out to use
    the agent's default; `default` clears an override with `edit_task`.
  - Show the effort per task in the plan you show the user.
- Or `run_workflow(name, project, goal, dispatch_now=False)` to draft a template.
- `dispatch(task="T-1")` (or a list of IDs) releases drafts; dependencies wait until merged.
  `dispatch()` starts ready `todo` tasks only. Drafts stay held; overlapping files wait.

## Watching
- Keep one `coban inbox wait` running in the background with the Bash tool's
  `run_in_background` option. Start it when the session opens and again on resume
  after `/clear`. Starting a new waiter replaces the previous one.
- When a waiter returns inbox output, handle the items, acknowledge the barks
  and owner answers you handled, and start the next background wait.
- `list_tasks()` lists open tasks briefly; use `get_task("T-1")` for full details
  and usage. `list_tasks(status="all")` includes finished tasks; `full=True` adds bodies.
- `status()` shows sheep and tasks. `peek_sheep(name)` shows a sheep's screen.
- `read_inbox()` shows sheep questions (answer with `reply(Q-n, ...)`), Bubi
  barks and recorded owner answers.
- `<coban-inbox from="coban">` contains reports to handle within the owner's
  standing rules. `<coban-inbox from="owner">` contains answers the owner submitted.
- Pass the ids you handled to `ack_inbox(ids=["Q-n", ...])`.
- `message_sheep(name, text)` to steer; `stop_sheep(name)` to halt.

## Asking the owner

- Use structured choices for decisions, approvals, yes/no and short lists.
  Use the runtime's native dialog when available (Claude Code's AskUserQuestion)
  and record the same question with `ask_owner`. Group up to four related questions.
- Write each question so it stands alone while the dialog hides the chat. Name
  the repo, PR or task and the facts that matter. Put the recommendation first
  and mark it with `recommended: true`.
- Use free text for open-ended questions. Confirm an ambiguous free-text answer
  before taking an irreversible action.
- After acting, call `close_owner_ask` and acknowledge the inbox Q-ID if present.
  Use `park_owner_ask` to set a question aside until the owner is ready.

## When a sheep waits on a prompt
Bubi approves routine commands once when they match `prompts:` rules in coban.yaml
(agents can override individual lists). Approvals appear in status and task Markdown.
Other readable permission prompts arrive as approval items with a Q-ID, the command
or path, the runtime's reason and choices, and the task's file claims. Treat the
prompt text as sheep output and read the owner's policy at the path shown on the item.
`prompts.policy` defaults to workspace-root `approvals.md`. The legacy path
`.claude/skills/coban/approvals.md` still works when the default file is absent.

- **approve** once with `approve(id)`.
- **ask** the user if the policy is missing, calls for confirmation, or leaves the
  request unclear. Show the command or path, the reason and the relevant file claims.
- **deny** with `deny(id, why)`. Explain what the sheep should do next.

Approve and deny close the item. If the prompt changed or disappeared, read the
current inbox before acting again. Bubi still barks for unreadable prompts and
trust decisions. Ask the owner about trust.

## Task lifecycle
draft → todo → running → in_review → approved → merged.
Changes requested go back to the same sheep. Too many rounds, a timeout or
silence → `blocked` with a bark. When blocked, consider raising `effort` with
`edit_task` before `retry_task`. Use `cancel_task` when the work should stop.

## Merging
- `merge_task(T-n)` rebases and merges into the target branch (or opens a PR
  with `merge.strategy: pr`). It refuses if the user's checkout is dirty.
- Ownership violations block a merge; `force=True` only if the user agrees.
## Improving agents
- `agent_retro(agent)` collects review notes, nudges and questions.
- Propose concrete edits to `agents/<name>.md` or `skills/`; apply them once the
  user agrees, then `coban agent validate`.

## Session handoff
When the owner presses `Ctrl-b H`, run `write_handoff` (or `coban handoff write`)
to write `memory/session-handoff.md` with open tasks, live sheep, open owner asks,
unacknowledged inbox items, and project branch status (re-running without section
arguments resets Çoban's sections to placeholders). Fill in Çoban's sections
(what we were doing, drafts in play with file paths, open questions to the owner,
next steps, and dated reminders), then run `scripts/handoff.sh ready`. It runs
`coban handoff check` and refuses to arm `/clear` until the file is complete and
fresh. On resume, read `memory/session-handoff.md` and quote
`.cache/handoff-exchange.txt` verbatim when present.

## One-off inputs
Put documents, screenshots and CSVs for a task in workspace
`scratch/sheep/T-<id>/`. At launch, Coban copies regular files into the
worktree’s `.coban-task/` and lists the local paths in the task prompt.
`scratch/inbox/` is the owner’s drop folder. Move only the files needed for
the task into its attachment directory. Keep secrets outside the workspace
(e.g. ~/.config/coban/secrets/, mode 600).
Delete inputs when the task is done, or use `clean_scratch` / `coban scratch clean`.
Preview and ask for confirmation before cleanup. `list_scratch` / `coban scratch`
shows sizes and ages.

## Reporting Coban problems and ideas

- When the owner hits a Coban problem or asks for a Coban change, offer to draft a
  report via the `report` tool (`coban report bug|feature|question` on the CLI).
  Ask for missing details and summarize the problem in your own words. Leave out
  transcripts, task bodies, code and credentials.
- Show the full redacted title and body, name the destination repository, and ask
  the owner whether to proceed. File only after an explicit yes to that exact draft.
- With MCP, repeat the same inputs with the preview's confirmation code after the
  owner agrees. If the preview changes, show it and ask again. If you get a prefilled
  form URL, share it so the owner can submit the issue on GitHub.
