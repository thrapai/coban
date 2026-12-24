# Opt-in GitHub issue tracking

## Recommended design

Keep SQLite authoritative and keep the `tasks/` Markdown mirror. An owner can
enable a one-way GitHub issue mirror for one project and one explicit repository.
Start with `thrapai/coban`. Create issues when tasks are released and let Bubi
publish status and milestones from a durable queue. GitHub has no say in task
dispatch, review or merge. This is a proposal.

## Project configuration

```yaml
projects:
  - name: coban
    tracker:
      github:
        repo: thrapai/coban
```

An omitted `tracker` leaves the project local-only. Require an explicit
`OWNER/REPO` on github.com. Inferring from the registered Git `origin` would
save typing, but a fork or changed remote could send work to another audience.
Çoban can suggest a value from the registered checkout when the owner edits
the config. The owner chooses and approves the destination.

Persist the destination with the issue link and queued work. Disabling tracking
pauses delivery. A repo change pauses old jobs and links until the owner resolves
them. Recheck the approved destination before each write.

## What goes where

| Option | Effect |
|---|---|
| One-way mirror (recommended) | Coban owns task state. Collaborators follow progress and discuss the work on GitHub. |
| Two-way sync | GitHub edits could change task state. This needs conflict handling and rules about who can authorize a transition. |
| GitHub as inbox | Issues can propose new work. Start with an explicit import by Çoban. Automatic intake would need triage and could create drafts from unsolicited issues. |

Use the task title cleared by Çoban at release, with a short generated body
identifying the Coban task. A release without a cleared title, including one
from a workflow or Markdown import, holds issue delivery while work proceeds.
For existing linked issues, keep the original title and body. GitHub edits to
titles, descriptions and discussion stay on GitHub. Local edits stay local.
The tracker owns its status label and milestone comments. It preserves labels
managed by people. If delivery finds an issue closed while the task is active,
or reopened after a terminal update, report the discrepancy to Çoban. Keep
local state and leave the GitHub state for the owner to resolve.

## Lifecycle

Publishing every draft makes early planning visible and can leave abandoned
ideas in the issue list. Publish on first release to `todo` instead, including
tasks created directly as `todo`. A linked task put back on hold keeps its
issue with the `draft` label. The initial backfill can publish selected drafts
with explicit approval.

Open and closed alone give collaborators a done list. Use issue state plus
one `coban:<status>` label per issue so they can also see where active work
stands. Pre-create the labels using the existing Coban status names.
GitHub Projects is an option if the owner later needs a board across repos.

| Local milestone | GitHub action |
|---|---|
| First release, including a task created as `todo` | Create the issue if unlinked. Dispatch proceeds immediately. |
| Draft (already linked), todo, running, in review, changes requested, approved, submitted, blocked or failed | Keep an open issue and apply its current status label. Rapid transitions can share one label update. |
| Accepted worker submission | Post a short generated comment when the commit is accepted for checks and review. Çoban can separately queue a public work summary. |
| Recorded review verdict | Comment with the round and verdict, including changes requested even when the worker is already running again. |
| PR opened | Post the PR URL and show `submitted`. |
| Local merge or PR merge recorded | Comment with the merge result and target or PR URL. Apply `coban:merged` and close as completed if open. |
| Cancelled | For a linked issue, comment, apply `coban:cancelled` and close as not planned. Drop an unsent create if the task was cancelled, subject to reconciling any create already attempted. |

With `merge.strategy: local`, queue closure from the successful local
transition to `merged`. A push can happen separately. A failed merge queues
no closure. With `pr`, include `Closes #<number>` in the approved PR body
when the issue link is ready, the PR belongs to the same repo, and the base is
known to be the default branch. Otherwise use a plain issue link where
available. A pending issue never delays a PR. When its issue becomes available,
the tracker can post the PR URL there. Çoban still records the actual merge with
`coban task merged`. Bubi then closes the issue if required and treats an issue
already closed as completed as delivered.
[GitHub closing keywords](https://docs.github.com/en/issues/tracking-your-work-with-issues/using-issues/linking-a-pull-request-to-an-issue)

## Existing GitHub issues

- **Import.** Propose `coban task from-issue 42 --project coban`. Çoban fetches
  the open issue from the configured repo and creates a linked draft with its
  title and URL. Çoban reviews the issue and writes the local instructions
  before release. Comments, assignees and issue state grant no authority to
  dispatch or run instructions. Repeat import returns the existing task.
- **Link.** Propose `coban task link-issue <task> 42` for an existing open task
  and open issue. Validate the repo, issue type and current links on the host.
  Bind one task to one issue and one issue to one task. Claim the link before
  scheduling updates. If issue creation is already in flight, reconcile it
  first. Linking keeps the local description and GitHub discussion.
- Add equivalent MCP tools and show the URL in task details. Both commands
  validate GitHub explicitly. If a lookup fails, leave the local task and
  link state as they were and let Çoban retry.

## Approval and execution

Make confirmation a selectable policy: require approval for each command, or
allow explicit standing approval per project for the built-in host tracker to
read issues, create and comment, apply its pre-created status labels, and close
issues in the named repo. Provisioning labels needs separate approval. PR
commands, commands Çoban runs manually, auth changes and other repos still
require per-command confirmation under either policy. Under per-command approval,
keep delivery queued pending the decision.

The approved publication includes the cleared title, task ID, generated
milestones, any applicable target name or PR URL, and summaries supplied
explicitly as public text by Çoban. The tracker has no path that copies raw
task bodies, sheep summaries, review notes, logs or credentials. Queue the
actual publishable text so retries use the same content. Çoban checks the
repo's audience before enabling it.

- **Çoban host.** Registers the destination, handles issue lookups for import
  and linking, and queues backfill and public summaries. Reads and writes use
  the approved repo explicitly, independent of the current directory and Git
  remote. PR creation uses the existing owner confirmation and runs on the host.
- **Sheep.** Submit completion and review verdicts using the worktree outbox
  in the [worktree-only design](sheep-worktree-only.md#report-back-through-one-outbox).
  They get no GitHub credentials or tracker commands. Any automatic merge that
  a review would trigger goes through the host, including PR work on projects
  without a tracker.
- **Bubi host.** Accepts outbox requests against the active run and commit.
  Local services record tracking work as part of the task, submission,
  verdict or merge transaction. Bubi sends issue creates, updates, comments
  and closes after commit, even with no live sheep. Only the host tracker
  invokes `gh` for those writes.

## Offline delivery and recovery

Calling GitHub inside each task command would make GitHub part of the critical
path. Use a SQLite queue instead. Keep task and issue bindings, pending events
and retry state in SQLite. Retain one queue item per milestone, with the
latest desired status allowed to replace a pending label update. Serialize
delivery on the host. Run a small batch in a bounded background job from
Bubi's pass, outside task locks and SQLite write transactions.

- An offline task continues through review and merge. Bubi creates its issue
  when it can, delivers queued milestones, then applies the final state.
  Retry network failures with backoff and respect GitHub's retry deadline.
  [GitHub REST API rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)
- Use a unique task-to-issue binding and stable operation markers that
  distinguish workspaces for create and comment. After a timeout or crash
  around a write, look for the exact marker from the tracker identity in the
  approved repo before replay.
  If the result remains uncertain, pause that write and ask Çoban to reconcile
  it. Compare current state before retrying label and close operations.
- Surface pending and paused delivery in task details. Bubi sends one inbox
  bark per persistent failure episode with the repo, affected task or batch,
  and what to fix. Missing `gh`, expired authentication, permissions, deleted
  issues and missing labels pause the affected delivery. Resume after repair
  without losing links or queue entries.

## First migration

Let existing work enter on its next release, or run one approved backfill to
cover the open planning queue. Use the backfill for Coban, with individual
selection so the owner can keep drafts private.

1. On the host, run `coban task list --project coban` and select `draft` and
   `todo`. Pull the same selection from `TaskService.tasks` when implementing
   the command, so the preview uses complete titles and needs no task ID list.
2. Preview pending creates and existing links against `thrapai/coban`. Show
   the exact title, body and status for each create, including the drafts.
   The owner confirms the destination and approved rows. Link matching issues
   explicitly and leave any private drafts out of the batch.
3. Enable tracking for the approved destination and recheck each approved row
   at enqueue time. Skip changed, ineligible or already linked rows and report
   them. Queue issues using the normal delivery path. Keep draft tasks held and
   local statuses intact. Resume the approved batch after interruption using
   the same link and operation keys.
4. Report issue URLs, skipped rows and pending deliveries. Verify one full
   task lifecycle on Coban before opting in another project.

## Implementation tasks

Code paths below are under `src/coban/`. Each task owns its corresponding tests.

| Task | File ownership and acceptance |
|---|---|
| 1. Config and persistence | `config.py`, `store.py`, new `core/tracker/`, `docs/configuration.md`. Add static `TrackerService` in `service.py` and SQLite operations in `crud.py`. Test default-off config, binding uniqueness and migration of an existing DB. |
| 2. Queue local events | `core/tasks/`, `core/review/`, `core/merge/`, `core/tracker/service.py`. Record intents with existing task creation/status, review and merge writes. Exercise Markdown, dispatch and workflow releases through their existing entry points. Test a rapid changes-requested round, both merge strategies and rollback. Defer review-triggered merge to Bubi's existing host pass. |
| 3. Deliver on the host | `core/tracker/`, `core/bubi.py`, `core/inbox/service.py`. Keep `decide()` pure. Use a private GitHub adapter with explicit destinations and bounded calls. Test no-live-run delivery, approval revocation, deduplication after a crash, outages and permanent failures with mocked `gh`. |
| 4. Intake, publication and display | `core/tracker/`, `core/tasks/service.py`, `core/report/`, `cli.py`, `mcp_server.py`, `docs/usage.md`. Keep the front-ends thin. Test link/import, title clearance and public summary parity, host-only access, conflicts and stale references. |
| 5. Preview and backfill | `core/tracker/`, `cli.py`, `mcp_server.py`, `docs/usage.md`. Test preview without writes and repeat runs with a mixed draft/todo/linked inventory. Run the approved batch only after host-side delivery is in place. |

The tracker spans tasks, review and merge, so give it a service of its own.
Use GitHub as the sole backend behind `TrackerService`. Add backend abstractions
when a second backend is needed. Land overlapping file owners in order.

## Questions for the owner

- Does project opt-in cover the scoped tracker commands, or should Bubi ask
  before every GitHub operation?
- Can release publish the title after Çoban checks it, and is a generated
  issue body with separately supplied public summaries enough for the pilot?
- Which existing drafts should be published and which should be linked or held
  privately when we preview the backfill?
- When someone closes a linked issue early, is a bark and manual resolution
  enough, or should we consider an explicit owner action to apply it locally?
