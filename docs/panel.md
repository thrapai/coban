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

With the panel and `ui.handoff` enabled, a large chat adds a context warning
for Çoban. Press the tmux prefix (`Ctrl-b` by default), then `H` or `h`,
when you are ready to hand off. Çoban runs `coban handoff write` (or
`write_handoff`) to generate `memory/session-handoff.md` from live workspace
state, fills in its own sections, and runs `scripts/handoff.sh ready`. That
runs `coban handoff check` and refuses to arm `/clear` if any required section
is empty, a named draft file is missing on disk, or the handoff is older than
the latest Çoban message. Once the check passes, the chat clears when that
handoff turn ends. If you have sent a message, Coban saves your last message
and any reply in `.cache/handoff-exchange.txt`. The new session quotes the
saved text first, then resumes from `memory/session-handoff.md`. If there is no
owner message to carry over, it resumes directly from
`memory/session-handoff.md`.

If the clear pauses, press `Ctrl-b K` (or `k`) to retry once the prompt is
idle. `coban up` refreshes the packaged handoff scripts. If you later
disable the panel or handoff, restore those keys on the running tmux server.

For handoff troubleshooting, see `.cache/handoff.log` in the workspace. Coban
keeps about 200 KB of timestamped steps, including the last 15 pane lines when
an idle check fails. Çoban sees the last clear failure on its next prompt, and
a successful handoff clears the failure notice.
