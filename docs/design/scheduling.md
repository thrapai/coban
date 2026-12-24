# Scheduled and ops tasks

Exploration only; none of the fields or commands below are implemented. Keep task
state and missed reminders in SQLite, let Bubi check them, and keep permission to
act separate from the clock. A date can remind Çoban; it cannot authorize a prod write.

## Use cases

| Need | Proposed behavior |
|---|---|
| Owner/Çoban checklist | `kind: ops`; no agent, claims, worktree, review or dispatch |
| Deadline on any task | `due:` plus explicit `remind:` entries; bark even if work is held or blocked |
| Run-of-show prep | “T-42 due tomorrow: run the read-only pre-checks” |
| Wait for the owner's cue | `due: on cue` without a date; stays visible until closed |
| Start after limits reset | Work task with time-based `after:`; eligible then, subject to normal queue rules |
| Weekly Renovate batch | Recurring template creates separate work tasks, preserving each run's history |

## Task model and surfaces

Proposed contracts, to approve before implementation:

- `kind: work | ops`, default `work` for existing tasks. Work still requires a
  registered project. Ops may have `project: null`; never invent a placeholder project.
  Reject agents, effort overrides and nonempty `owns` on ops; branch/worktree stay null.
  Reject kind changes after work has started.
- `due:` is null, an ISO date, an offset-bearing timestamp, or `on cue`.
  A date is due that local calendar day and overdue the next day; a timestamp is
  overdue after that instant. `on cue` has no clock event or overdue state.
  A dated task can also require a cue in its checklist, as T-42 does.
- `remind:` is a list of `{at: <timestamp>, message: <text>}` entries on either kind.
  Start with explicit times; relative phrases such as “tomorrow” are display text,
  not persisted schedules. No implicit daily repeat. Due itself produces one alert.
- `after:` accepts task IDs and, additionally, one timestamp. All conditions must
  hold. Keep `depends_on` for IDs internally and in mirrors; add `after` for the time
  gate. CLI repeatable `--after` and MCP `after` must distinguish IDs from timestamps,
  reject malformed values, and preserve existing ID-only callers.
- Use a workspace timezone setting for date-only deadlines and display; store timed
  instants in UTC and render explicit offsets. The default should be UTC until the
  workspace chooses another named zone. Reject times without offsets. Recurrence
  needs a named zone to handle DST; reject ambiguous/nonexistent local times rather
  than guessing.

Work retains its current lifecycle. Ops uses `draft` (held), `todo` (open checklist),
`blocked`, `done`, `cancelled`; `done` is a new terminal state restricted to ops.
Explicit close records a summary; it does not run checks or require a sheep session.
The existing sheep `task done` continues to queue review. Propose a distinct
`task close T-42 --summary ...` and MCP `close_task` for ops.

An ops task is never dispatchable, including explicit dispatch, retry, workflows
and direct launch paths. Reject explicit dispatch with a useful message; bulk
dispatch skips ops. A future work task stays `todo` with a “waiting until” reason.
Passing its time gate never releases a draft or bypasses dependencies, capacity,
ownership or approvals. Deadlines never start work. Dependencies on work require
`merged`; dependencies on ops require `done`; cancellation satisfies neither.

SQLite remains authoritative. The editable `tasks/` mirror includes kind, project,
due, remind, after and depends_on; import uses the same validation as CLI/MCP.
Use `tasks/_ops/T-42-<slug>.md` for projectless ops, reserving `_ops` from project
names. Moving between project scopes must remove the old mirror safely.
Old mirrors lacking new fields retain/default values without losing metadata.

`coban status`, task list/show and MCP status/list/create/edit expose the same fields.
Show ops until done/cancelled, with “owner/Çoban” instead of an agent, `—` for no
project, next reminder, due/overdue/on-cue text, and waiting reasons for work.
Completed ops remain queryable. Load agent definitions once; stale agents or absent
projects must not crash display. Extend terminal filters, counts and dependency
checks together so `done` does not enter merge/cleanup paths.

### Example log rotation task

The proposed mirror shows a projectless task with two reminders.

```yaml
id: T-42
kind: ops
project: null
title: Rotate the example service log, on owner's cue
status: todo
agent: null
owns: []
depends_on: []
after: null
due: '2030-01-15'
remind:
  - at: '2030-01-14T09:00:00+00:00'
    message: 'T-42 due tomorrow: run the read-only pre-checks'
  - at: '2030-01-15T09:00:00+00:00'
    message: 'T-42 due today: prepare; wait for the owner to say do it'
```

Reminder times are suggestions for the owner. The body keeps pre-checks, the write,
verification and undo instructions, plus “write only on the owner's cue”. Close
only after verification and owner confirmation; do not cancel successful work.

## Who keeps the clock?

| Option | Fit and limits |
|---|---|
| Bubi pass | Recommended authority: already polls, dispatches and delivers durable inbox barks; independent of agent vendor. Timing is approximate and delayed by long checks. |
| Claude Code scheduling | Could wake Çoban or deliver a prompt; do not make session state the only reminder record. Cron/triggers, restart persistence and missed-run behavior are **to verify**. |
| Codex scheduling | Could be another wakeup adapter; local CLI help establishes no timed scheduler. Product support and persistence are **to verify**. |
| OS cron/systemd timer | Optional way to start/check Bubi while the machine is awake. Cron catch-up and systemd persistent-timer/WSL behavior are **to verify locally**. No process can notify while its host is asleep. |

Local evidence (2026-11-06): `claude --help` / `--version` (2.1.319),
`codex --help` / `--version` (0.166.0), repository docs and installed Claude plugin
docs inspected. Neither top-level help advertises a cron/schedule command. This
does **not** rule out session tools, slash commands or hosted schedulers. No network
verification performed. Çoban should verify Claude `/loop`/cron tools, scheduled
triggers and wakeups, including expiry, permission handling and session survival,
before choosing an adapter. Codex `queue` alone proves no delayed delivery guarantee.

Each Bubi pass, including the first after restart, checks all pending timestamps
`<= now`, even with no live sheep. Never check only “since the last pass”. Persist
each reminder/due occurrence and its inbox item atomically under a unique event
key; concurrent passes and crashes must not lose an alert or create new copies.
Reuse inbox delivery retries when Çoban is unavailable. Delivery may repeat after
a crash; the durable event remains singular. Editing a schedule replaces only
pending occurrences; completed/cancelled tasks suppress pending alerts.

After host sleep or Bubi downtime, the next start emits overdue alerts marked late
and makes eligible work available through normal dispatch. This includes, for
example, a suspended WSL host. Combine stale reminders
for one task into one catch-up bark listing missed times. Keep the original events
auditable. Acknowledging a bark does not close the task. Status should show overdue
items and Bubi's last pass even before delivery succeeds; there is no promised
notification while everything is stopped.

Recurring jobs should follow one-off scheduling. Store a template, named timezone,
next occurrence and a unique template/occurrence key; create ordinary tasks rather
than reopening a merged task. After downtime, report every missed occurrence and
propose one catch-up batch, leaving earlier slots explicitly marked missed. Never
silently discard slots or launch a backlog storm. Overlap policy and calendar syntax
need owner agreement before building recurrence.

## Secrets

Follow the vault design task referenced in [TODO.md](../../TODO.md). Store only a
vault reference such as `api-prod`, never a value in a body, mirror, reminder,
argument, inbox item or transcript. Proposed vault execution (`coban secret run
api-prod -- ...`) injects credentials into the permitted process; it is not
implemented by this design. Ops kind and reminders grant no secret access or
permission to write. If the vault is unavailable, leave the step blocked and tell
the owner; do not copy credentials into task text. Sheep receive none by default.

## Small implementation tasks, in order

1. **Ops model and guards.** `store.py`, `core/tasks/service.py`, `core/dispatch/service.py`,
   `core/sheep/service.py`, `core/review/service.py`, `core/merge/service.py`:
   migrate project nullability,
   default old rows to work, add ops terminal state and close service. Test guards,
   dependency completion, migration preservation and work lifecycle in the matching
   per-module test files. **Risk:** accidental dispatch or cleanup of ops; schema migration.
2. **Mirrors and front-ends.** `core/tasks/markdown.py`, `core/report/service.py`, `cli.py`,
   `mcp_server.py`, `docs/usage.md`: expose ops creation/edit/close and projectless
   mirrors. Test CLI/MCP parity, round trips,
   old files and stale references. **Risk:** duplicate mirrors or dropped fields.
3. **Time gates and deadlines.** `store.py`, `config.py`, `core/tasks/service.py`,
   `core/dispatch/service.py`, mirrors and both front-ends: validate times, preserve ID-based
   `after`, show due/waiting state. Test boundary instants, timezone dates, held
   drafts and combined dependencies. **Risk:** early starts or incompatible parsing.
4. **Durable reminders and catch-up.** `store.py`, `core/bubi.py`, `core/inbox/service.py`,
   report and front-ends: pending occurrences, atomic inbox insertion and restart
   catch-up. Keep `decide()` pure; any rule added there gets a `test_bubi_decide`
   table row. Test no-live-run passes, clock jumps, duplicate passes, crashes and
   delivery failure. **Risk:** missed or repeated barks; long passes delay delivery.
5. **Verify wakeups, then recurrence.** Check local/official runtime docs outside
   this sandbox; document chosen adapter in `docs/runtimes.md`/configuration docs.
   Only then add recurrence in `core/tasks/service.py`, `store.py`, Bubi and both front-ends,
   testing missed slots, DST and overlap. **Risk:** vendor/session dependence,
   duplicate jobs or large backlogs. No extra daemon or scheduler dependency yet.

## Questions for the owner

- Is `todo`/`done` enough for ops, with cue requirements in the checklist, or must
  giving the cue be a recorded action? Who may close an ops task?
- Should date-only tasks alert at 09:00 in the workspace timezone and become
  overdue the next day?
- Is next-start catch-up sufficient, or must a separate always-on host notify you
  while the host is asleep or suspended? Where should urgent overdue alerts reach you?
- For weekly Renovate, should an unfinished batch block the next one, and is one
  catch-up batch plus an explicit missed-slot report acceptable?
