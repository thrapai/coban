# Interactive tmux sidebar

Set `ui.panel: true` in [`coban.yaml`](configuration.md#optional-workspace-ui)
and run `coban up` to open `coban sidebar` in a right-hand tmux pane beside
Çoban. You can also run `coban sidebar` directly in any terminal inside your
workspace.

The pane uses 25% of the window width (kept between 36 and 50 columns where
space permits, and never more than half the window), refits on resize, and
hides the tmux status bar for that session. Press `q` or `Ctrl-Q` in the
sidebar to close it, and run `coban up` again to reopen it.

## Layout

The sidebar refreshes every 2 seconds without losing your scroll position or
selection. Switch tabs by clicking them or with `1`, `2` or `Tab`, and scroll
each tab independently with the mouse wheel or arrow / `j` / `k` / `PgUp` /
`PgDn` keys.

```text
 ╭─ Çoban ────────────────────────── 15:48 ─╮
 │  ,--.                                    │
 │ ( ●● )~  the flock at a glance           │
 │  `--´    🐕 Bubi checked 5s ago          │
 ╰──────────────────────────────────────────╯
       🙋 You (2)          🐑 Flock (1/4)

 🙋 I need your input                      2
 ───────────────────────────────────────────
   ok?    api · Publish v0.4 preview?     2m
   test   web · Smoke-test login flow    30m

 📋 Waiting tasks                          1
 ───────────────────────────────────────────
   ○ T-12 · web queued · after T-10
     Add dark mode toggle

 📦 Local, not pushed                      1
 ───────────────────────────────────────────
   ↑2    api                       feat/auth
```

- **🙋 You (`n`)**: open [owner asks](usage.md#asking-the-owner) (when
  `ui.owner_asks: true`), waiting tasks, and projects with local unpushed
  commits.
- **🐑 Flock (`running/max`)**: active sheep (workers, reviewers, checks and
  blocked prompts), plus rate limits, context usage and 7-day token totals when
  `ui.panel_usage: true`.

Antigravity shows weekly and five-hour limits for Gemini (`agy Gem`) and Claude/GPT (`agy C/G`), refreshed about once a minute.

## Answering asks

Click any ask or press `Enter` on it to open its detail view:

- Scrollable Markdown body
- One button per option (`✓ Yes` / `✗ No`, `✓ Done` for test asks, or custom
  choices)
- Optional one-line note field
- `💬 Chat` to discuss the ask with Çoban instead, and `← Back` (`Esc`)

Choosing an option records the answer (the same path as
`coban ask-owner answer`), queues the inbox item that wakes Çoban, and marks
the row **waiting on Çoban** until Çoban closes it.

## New-ask alerts and turning the bell off

When a new ask arrives while the sidebar is running, the **You** tab flashes
and the sidebar rings the terminal bell so tmux flags the pane.

- To disable the bell from Coban, set `ui.panel_bell: false` in `coban.yaml`.
- tmux also controls bell handling through `monitor-bell` and `bell-action`
  (for example, `set -g monitor-bell off` or `set -g bell-action none` in
  `~/.tmux.conf`).

## Handoff keys

New workspaces enable handoff by default. `ui.handoff` enables automatic handoff
at the context threshold. With `ui.panel` also enabled, press `Ctrl-b H` (or `h`)
to request a handoff. Çoban saves decisions in flight, draft paths, next steps,
and owner reminders in `memory/session-handoff.md`, then runs
`scripts/handoff.sh ready`.

When the turn ends, Coban checks the notes and refreshes the tasks, sheep,
owner asks, inbox, and project status from live state. It then starts a fresh
Claude Code session in the same pane with a resume prompt. If an owner exchange
was saved in `.cache/handoff-exchange.txt`, the new session quotes it first.
If an owner message triggers the threshold, the handoff saves that message and
its reply. An inbox wakeup keeps the last owner exchange.

The sidebar shows handoff progress and any failure reason. `Ctrl-b K` (or `k`)
retries a fresh handoff immediately. For details, see `.cache/handoff.log`.
`coban up` refreshes the packaged handoff scripts.
