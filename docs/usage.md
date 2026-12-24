# Using Çoban

Use this guide from your workspace root after [setting up Çoban](../README.md#quick-start).
You can ask Çoban to register projects, draft tasks, start sheep, answer questions
and merge reviewed work. Use the CLI when you want to inspect or act directly.

## Day one

Run `coban up` to open Çoban in tmux and start Bubi. Use `--detach` to
start in the background or `--no-bubi` to start without the watchdog.

Detach from tmux to leave Çoban running. Claude Code's `/exit` closes Çoban
and its panel while Bubi and the sheep keep working. Run `coban up` to resume
the conversation. `coban down` stops Çoban and Bubi. Add `--all` to stop the
sheep too.

## Register a project

```sh
coban project add ../api --name api
coban project list
```

Pass a local checkout or a Git URL. With a URL, Coban clones the project into
the configured projects directory. By default, the merge target is the
checkout's `origin/HEAD` branch if available, or its current branch. Set a
different branch with `--target`. Add repeatable `--check` options or edit
[coban.yaml](configuration.md#cobanyaml) to set the project's checks and setup
commands. If registration warns about Claude folder trust, follow the prompt
in that checkout before a Claude worker or reviewer needs it.

After finishing or cancelling a project's open tasks, use `coban project remove api`
to unregister it. Its checkout stays on disk.

## Finish a feature branch

If the project targets a feature branch, first land that branch in the
remote's default branch. Resolve any tasks beyond draft or failed that are
still open, and make sure the checkout is clean. Then run `coban project finish api`.

Coban fetches from `origin` and checks whether the feature landed, including
squash and cherry-pick merges. It switches the checkout to the default branch,
fast-forwards it, deletes the local feature branch and resets the project's
target. The remote feature branch stays on the server if it still exists.
Use `--force` only if you have verified the integration yourself. The flag
skips the integration check.

## A task's life

```sh
coban task add api "Add rate limiting" --agent backend --effort medium
coban task edit T-1 --body "Cover the health endpoint with a test."
coban task show T-1
coban dispatch T-1
```

The first command prints `Created T-1: Add rate limiting` in a fresh workspace.
Use the ID it prints. A new task is a **draft**. Use `--owns` for file patterns
and `--after` for dependency IDs. Both flags accept comma-separated values
and can be repeated. Edit the draft before
dispatching it, or add `--dispatch` at creation to release it immediately.

To widen ownership on a task that is already running or in review, pass
`--add-owns` to `coban task edit` (for example, `coban task edit T-1 --add-owns "docs/**"`),
or `add_owns` in MCP `edit_task`. It appends patterns without replacing existing
ones and works on any open task. Use `--add-owns` separately from `--owns`;
exclusion patterns (`!`) and patterns that overlap another task's active claims
are refused.

Dispatch with one or more task IDs to release drafts to **todo**. Released
tasks start when their dependencies have merged, their file claims allow it
and a worker slot is available. Plain `coban dispatch` and Bubi start ready
todos. [Workflows](configuration.md#workflows-workflowsnameyaml) also create
drafts unless you pass `--dispatch` to `coban workflow run`.

Use `coban task list --all` to include merged and cancelled tasks, or
`--status` with a comma-separated list to filter by status. Use
`coban events --task T-1` for the recent history.

### Review and merge

After committing its changes, the worker submits with
`coban task done --summary "Added coverage for the health endpoint."`.
The task moves to **in_review**. Bubi runs the project's configured checks
outside the sheep's sandbox, then starts the reviewer if they pass. Failed
checks or requested changes send the task back for another round, subject
to the [review policy](configuration.md#cobanyaml). Run `coban bubi once`
to drive a pass manually if the watchdog is down.

When the task is **approved**, run `coban merge T-1`. The default strategy
integrates the task into the project's target branch locally. Keep the
target checkout clean so Coban can update it. With the
`pr` strategy, the command pushes the task branch and opens a pull request.
After the PR lands, run `coban task merged T-1` to record it and release
dependent work.

### Retry or cancel

If the task becomes **blocked** or **failed**, read the reason in the inbox
or event history. Run `coban task retry T-1` to resume a blocked task in a
reusable worktree or return it to the queue. Earlier work can carry over.
Use `coban task cancel T-1` to stop its runs and remove the worktree.
Cancellation keeps a branch with commits beyond its saved base. Commit work
you want to keep before cancelling.

## Switch a task's profile

Inspect configured profiles with `coban profile list` and `coban profile show <name>`.
Set `--profile` for the worker and `--review-profile` for the reviewer when you
create or edit a task, dispatch it by ID, or retry it. Worker `--profile` never
spills over to the reviewer.

```sh
coban profile list
coban task add api "Add rate limiting" --agent backend --profile neon
coban task edit T-1 --profile codex --review-profile opus
coban dispatch T-1 --profile neon --review-profile opus
coban retry T-1 --profile codex
```

Change overrides while the task is draft, todo, blocked or failed. Clear an
override with `coban task edit T-1 --profile default` (or `''`) and
`--review-profile default` (or `''`). Deprecated `--runtime` and `--review-runtime`
flags remain accepted with warnings during the migration window; run
`coban migrate --dry-run` and `coban migrate` to move an older workspace to
runtime profiles.

## Task effort

Set `--effort` for the worker and `--review-effort` for the reviewer on
`coban task add` or `coban task edit`. Valid levels (`none`, `low`, `medium`,
`high`, `xhigh`, `max`) and defaults come from the resolved
[runtime profile](configuration.md#runtime-profiles-and-defaults). Use `default`
on edit to clear an override. The agent, owned paths, profile and effort settings
can change while the task is draft, todo, blocked or failed.

## Tasks as files

Each task appears in `tasks/<project>/T-<id>-<slug>.md`. Edit the title, body,
agent, owned paths, profile, `review_profile`, effort, `review_effort` or
`depends_on` there. Set `profile: null` or `review_profile: null` to clear an
override. Set `draft` or `todo` to hold or release a task before
launch. A new file with a title and no ID in a project's task folder creates
a draft.

`coban reply Q-1 "Yes, cover the health endpoint."` answers a sheep's
question. `coban send backend-1 "Keep the test focused."` sends a direct
instruction. Both save the text under **Çoban decisions** in the task file
and in `coban task show`. Replies also record the question ID and an excerpt.
New workers and reviewers receive these decisions when they start. Write
your task body above the generated section. Sending new instructions to an
approved worker returns the task to **running** for another review.

## Post-merge follow-up

```sh
coban task edit T-1 --then "Reinstall and show the configuration changes."
```

Use `--then` on add or edit to leave work for Çoban after the merge.
The note appears in the task details and in the file's read-only `then`
field. A local merge or marking a landed PR merged returns the note in
the result and puts it in the inbox. Pass empty text to clear it.

## Inspect or stop a sheep

Use `coban status` to find the sheep's name. Replace `backend-1` with that
name in these commands.

| Command | Use it to |
| --- | --- |
| `coban peek backend-1` | Read its current screen. |
| `coban logs backend-1` | Read its recent terminal log. |
| `coban attach backend-1` | Open its live tmux window. You can also attach to `coban` or `bubi`. |
| `coban keys backend-1 Down Enter` | Press keys in its window. Read the prompt first so you know what the selected option does. |
| `coban stop backend-1` | Stop that run. An active task becomes blocked if it has no live run left. |

If you stop a reviewer while its worker is still live, Bubi can run the
review again. Use task cancellation to halt the whole task.

## What Bubi does

Bubi dispatches ready work, runs checks and reviews, nudges quiet sheep and
reports stalled runs or permission prompts. Read the questions, approvals and barks with
`coban inbox`. Use `--all` for handled items. Answer questions with
`coban reply`. Run `coban inbox ack` to acknowledge delivered barks, or
pass a bark's Q-ID to acknowledge it explicitly.
Use `coban ask -` (or `coban ask`) to send a question from stdin.

When Bubi needs Çoban to decide on a readable permission prompt, the approval
item shows the command or path, the runtime's reason and choices, the sheep,
and the task's owned files. Use `coban approve Q-12` to allow it once or
`coban deny Q-12 "Use the normal submission path"` to decline and send the sheep
a reason. The MCP tools are `approve(id)` and `deny(id, why)`.
If the prompt disappeared or changed, Coban refuses the decision. If the same
menu is still visible after the reminder interval, Bubi sends a new approval
item. Unreadable prompts and trust requests still appear as barks.

Çoban uses `coban inbox wait` to receive new items. The prompt hook can
also deliver them when you send Çoban a message. **Çoban not reachable**
means an item has gone undelivered for two minutes. **Bubi stopped** means
no watchdog pass has completed in the last two minutes or Bubi has never
started. Run `coban up --restart` to restart Bubi while keeping a live
Çoban conversation. See the [watchdog settings](configuration.md#cobanyaml)
and [permission rules](configuration.md#sheep-permission-prompts).

## Asking the owner

Çoban records decisions, tests, approvals and merge requests with `ask_owner`.
Use structured choices so the owner can answer directly.

```sh
coban ask-owner add --kind decide --project sample --headline "Choose a release channel" \
  --option "Stable|Publish to all users" --option "Preview|Publish to testers first" \
  --recommended Preview "Which channel should the sample release use?"
coban ask-owner list
coban ask-owner answer A-1 Preview --note "Keep it there for one week"
```

Decisions, approvals and merges default to **Yes** and **No**. Tests default to
**Done**. Use **Chat** to discuss any ask, and use `--note -` to read a note from
stdin. An answer wakes Çoban through the inbox. After acting, Çoban runs
`coban ask-owner done A-1` or calls `close_owner_ask`.

Group up to four related questions with `--questions` (a JSON array of objects
with `text` and `options`) or the MCP `questions` argument. Each option has a
`label` and can have a `description`. Give grouped answers in question order.
Set `options` to an empty list for an open-ended question.

Use `park` and `unpark` to set asks aside and bring them back. Use
`list --all` for history and `list --json` for structured output. On first
use, Coban imports open and parked asks from `.cache/owner-asks.json`,
keeps their IDs and leaves the original file in place.

## Tmux side panel

Enable `ui.panel` in [`coban.yaml`](configuration.md#optional-workspace-ui)
to have `coban up` open the [read-only tmux side panel](panel.md#automatic-tmux-side-panel).
Owner asks, session handoff, and usage counters have their own settings.

## Token usage

```sh
coban usage
coban usage --since 7d -p api --by week,profile
coban usage --by month
coban usage --week --since 7d
coban usage --task T-1 --profile opus --runtime claude --model claude-opus-5-5 --role worker --by day --json
```

`coban usage` reports stored token counts for Çoban, workers and reviewers.
The default grouping is `runtime,model`. Combine any of `runtime`, `profile`, `model`,
`agent`, `role`, `task`, `project`, `day`, `week` and `month` with
commas. Time groups use UTC days, ISO weeks starting Monday or calendar
months. Time rows include a running total of known tokens across all
matching groups in report order.

Combine `--project` (or `-p`), `--task`, `--profile`, `--runtime`, `--model` and
`--role` to filter by exact values. Roles are `worker`, `reviewer` and
`coban`. Çoban has no task or project. For a grouped report, `--since 7d`
includes today and the previous six UTC days. Hour-based cutoffs also
include the full UTC day containing the cutoff.

Use `--week` for the current UTC ISO week, or `--week --since 7d` for
the week containing the instant seven days ago. The summary uses that
week's Monday through Sunday and shows totals by runtime and role plus
up to five tasks ranked by recorded tokens. Filters still apply.

```text
2026-W49 (UTC): 50 tokens
Runtime/role: codex/worker: 50
Top tasks: T-1: 50
```

`--json` returns an object with `rows` and `totals`. Totals count distinct
runs across the report. Time rows include `cumulative_total`. Add `--json`
to a weekly report for the same object with `week` and `top_tasks` added.
The MCP `usage` tool accepts the same filters and returns the same structure.

`unknown` (`null` in JSON) means no recorded count. When a total shows
`+ unknown`, the number covers known tokens and `unknown_runs` counts the
runs with missing usage. Codex cached input counts once, in cache reads.
Reasoning tokens already count in output.

Bubi collects usage from Claude Code transcripts under `~/.claude/projects/`
and Codex transcripts under `~/.codex/sessions/`. Keep the files until
collection catches up. Coban retains recorded counts after cleanup and
reports tokens only. See the [runtime notes](runtimes.md) for runtime setup
and transcript details.

## New machine

Clone your workspace repository and enter it, then run `coban sync` to fetch
existing projects and clone missing ones with a recorded URL. If you registered
a checkout with no URL, restore it at the configured path or edit the path in
[coban.yaml](configuration.md#cobanyaml). Run `coban up` to resume working.

## One-off inputs

Put files for a task in `scratch/sheep/T-<id>/` (for example,
`scratch/sheep/T-1/`) before dispatch. Coban stages regular files in the
worker's `.coban-task/` folder and lists their local paths in the prompt.
Use `scratch/inbox/` for the owner's drop folder.

Use `coban scratch` to list files and `coban scratch clean --older 7d`
to preview cleanup and confirm it. See [scratch configuration](configuration.md#scratch-inputs)
for retention rules. The MCP equivalents are `list_scratch` and `clean_scratch`.

For agent, workflow, memory and permission setup, see the
[configuration guide](configuration.md). See the [documentation index](README.md)
for other guides, or run `coban --help` and a subcommand's `--help` for CLI options.

## Reporting bugs and ideas

Use `coban report bug`, `coban report feature` or `coban report question` for feedback
about Coban itself. You can also ask Çoban to draft a report and show it to you.

```sh
coban report bug --title "Bubi misses an idle sheep" \
  --description "Bubi missed an idle sheep after a restart." \
  --happened "The sheep kept waiting." --expected "Bubi nudges the sheep." \
  --steps "Restart Bubi while a sheep is idle."
```

The report includes tool versions, configured profiles and the names of doctor checks.
Prompted fields are hidden as you type. Review the full redacted draft before
confirming. Avoid pasting transcripts, task bodies, code, or credentials into the
input fields.

After confirmation, Coban uses an authenticated GitHub CLI to create the issue. If
`gh` is unavailable or signed out, Coban provides a link to a prefilled GitHub form.
The CLI opens the form when a browser is available. Çoban shares the link for you to
open. You submit the form on GitHub.

Use `--dry-run` to print the draft only, or `coban report --dry-run` to print just the
environment block for a GitHub issue form. Use `--description -` to read a multiline
description from stdin. Supply the other fields as flags when piping text. Filing
from stdin still needs a terminal for confirmation.
