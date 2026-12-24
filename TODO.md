- gitops: isolate Git configuration before supporting `extensions.worktreeConfig` in sheep worktrees
- usage: plan work around subscription limits (rolling 5-hour window and weekly cap)
  - show how much of the current 5h window and week the flock has used, per tool
  - let Çoban pace dispatch to fit (hold low-priority tasks, pick lower effort, or move work between
    Claude and Codex) and warn before a window runs out mid-task
- usage follow-ups: count Claude Agent subagent transcripts; bound the Claude message-id cursor
- sheep permission prompts handled in two layers, so only the ones that matter reach me
  - layer 2, Çoban (judgment): unmatched prompts become an `approval` inbox item with the parsed command,
    reason, sheep, task and the task's owned files, plus an `approve(A-n)` / `deny(A-n, why)` tool,
    so Çoban doesn't need peek_sheep + press_keys; the policy text moves to `prompts.policy` (a file path)
  - audit: extend Bubi's automatic approval events/status/Markdown history to decisions by Çoban and me
- Bubi reports to Çoban, not into my chat
  - today barks are typed into Çoban's session, so they show up as if I had written them
  - Çoban should get them on a channel of its own and decide what I see; first check what Claude Code supports
    (an MCP server pushing events into a session, or hooks adding context), then wire coban's MCP server to it
  - fewer barks in the first place: the two-layer prompt approvals (above) handle routine prompts in Bubi
  - same need for driving Çoban from other clients (VS Code extension): barks can't depend on a tmux window
- explore a vault for agent secrets (API keys, tokens, `.env` values)
  - Keep secret values out of chats, task bodies, sheep screens and transcripts.
  - `coban secret set/list/rm` (value read without echo, never as an argument) and
    `coban secret run <name> -- <cmd>` that injects it as env vars for one command, so Çoban never sees the value
  - scope each secret to projects / agents; sheep get none by default, opt-in per task only, and only where
    the sandbox allows network anyway
  - redact known secret values from captured screens, check output, task mirrors and inbox text
  - audit who used which secret when (task, sheep, command); optional expiry / rotation reminder
  - compare backends before building one: plain files + age/sops, `pass`, OS keyring/libsecret,
    1Password / Bitwarden CLI; pick what works headless for Bubi. Include host-specific cases such as WSL.
- scheduled and ops tasks: work with a date/time that isn't a sheep's job
  - example: rotate the example service log on 2030-01-15, on cue, with reminders the day before and the day of
  - a task kind for Çoban/the owner (`kind: ops`): no agent, no worktree, never dispatched, no file ownership;
    optional project; checklist body; shown in `coban status` until closed
  - `due:` / `remind:` on any task (date, time, or "on cue"); Bubi barks to Çoban when one comes up, e.g.
    "T-42 due tomorrow: run the read-only pre-checks"
  - `after:` a time as well as a task, so a sheep task can be queued to start at a given time
  - ops steps that need a secret use the vault (above), e.g. `coban secret run api-prod -- ...`
  - first check what Claude Code already offers (scheduled/cron triggers, wakeups) before building our own clock
- a live view of the flock: which sheep are out and what each is doing right now
  - `coban status` today: sheep, task id, title cut to 40 chars, state, age, quiet; nothing about the actual work
  - per sheep: task + full title, agent @ effort, runtime/model, worktree branch, time out, time quiet
  - what it's doing: its current step (last tool call / command from the Claude hook or Codex notify,
    or the last screen line), commits so far, `git diff --stat` against the base
  - `coban status --watch` refreshes in place; `coban status <sheep>` for one sheep in full
  - same data through MCP `status()` so Çoban can answer "what's T-2 doing?" without `peek_sheep`
- follow-ups from the effort / merge / sandbox work (T-2..T-5)
  - sheep must use the installed `coban`: on T-5 a sheep ran `uv run coban task done` from its worktree, so its
    unmerged code changed the real workspace state (and queued a review the installed Bubi couldn't run);
    e.g. put an absolute `coban` first on the sheep's PATH, or warn when coban runs from a task worktree
  - long checks block the whole Bubi pass (every task waits ~25s); run checks in the background
- follow-ups from shipping Çoban's role and skill with coban (T-6)
  - the user's approval policy still lives at `.claude/skills/coban/approvals.md`, a skill folder with no skill
    in it now; move it to the workspace root (`approvals.md`, or `prompts.policy` when the two-layer approvals land)
