# A quieter flock: Foreman agent vs per-project shepherds

Design proposal; not implemented yet (v1 plan, step L1). The owner picks one
option here before implementation starts.

## Problem

Every sheep question (`ask`), lifecycle alert (`bark`), review outcome and
unsettled permission prompt lands in Çoban's chat via `<coban-inbox>`. With
several tasks running in parallel, routine traffic interrupts the owner's
conversation with Çoban, burns Çoban's context window, and buries real
decisions.

We want an agent layer between the sheep and Çoban. The non-negotiable risk is
**silent swallowing**: a permission prompt, trust dialog, product decision,
bark or owner answer must never be dropped, guessed or stuck behind an extra
session.

## Today's inbox traffic

The `inbox` table (`src/coban/store.py`, `src/coban/core/inbox/`) carries four
kinds today, plus one planned kind:

| Kind | Producers today | Delivered to Çoban? |
|---|---|---|
| `owner_answer` | `AskService.answer` (`core/asks/service.py`) from the sidebar or CLI | Yes (`<coban-inbox from="owner">`) |
| `ask` | Sheep `coban ask` via `OutboxService` (`core/outbox/application.py`) or CLI (`core/inbox/service.py`) | Yes (`🐑 run (T-n) asks Q-id`) |
| `bark` | `core/bubi.py` (prompts, trust, stuck, model drift, nudges/block, time limit `INTERRUPT`/`STOP_LIMIT`, respawn fail, launch error, usage limit/resume); `core/review/service.py` (approved when `merge.auto: false`, ownership violation, max rounds, dirty worktree); `core/merge/service.py` (merge/PR error, `then_note`); `core/outbox/application.py` (rejected/failed outbox); `core/dispatch/service.py` & `core/sheep/service.py` (launch errors); `core/inbox/delivery.py` (reply delivery failed) | Yes (`🐕 Bubi (T-n): ...`) |
| `note` | `InboxService.queue_message` (review feedback, `coban shot` paths, `message_sheep`, outbox errors) | No (sheep-bound, delivered by Bubi) |
| `approval` *(planned)* | `core/bubi.py` for prompts `PromptService.match` cannot auto-approve; paired with `approve_prompt` / `deny_prompt` tools | Yes (replaces free-text `BARK_PROMPT` + `press_keys`) |

---

## Option 1: Foreman (one workspace-wide session beside Bubi)

One extra agent session runs in its own tmux window (`foreman`) beside Çoban
and Bubi. Çoban keeps planning, creating and dispatching tasks; Foreman reads
routine sheep traffic, answers grounded questions, retries straightforward
failures and sends Çoban escalations plus a compact digest of handled barks
and recently merged work.

### What reaches Çoban and what doesn't

| Inbox item / event | Route | Why / concrete examples |
|---|---|---|
| `owner_answer` (`A-n` sidebar reply) | **Direct to Çoban** (Python bypass) | Owner talks only to Çoban. |
| `bark` — `BARK_PROMPT`, `REMIND_PROMPT` *(until `approval` items replace them)*, `BARK_TRUST`, `BLOCK_TRUST`, ownership violation (`merge --force`), `approved` (`merge.auto: false`), `then_note`, Foreman health alerts, **unknown/missing `category`** | **Direct to Çoban** (Python bypass) | Prompts, trust and `--force` are owner-only; `approved` (`merge.auto: false`) waits on Çoban to merge; `then_note` is Çoban's follow-up; unknown categories fail closed to Çoban. |
| `approval` *(planned)* — `deny`/`ask` rule match, `agy` sandbox bypass or outside-workspace file access, unreadable/scrolled prompt | **Direct to Çoban** (Python bypass) | Hard-gated security boundaries (`owner_only=true`). |
| `approval` *(planned)* — parsed, in-worktree unmatched command (e.g. a repo test script not yet in `prompts.approve`) | **Foreman** (opt-in; default bypass until trusted) | Checked against workspace `approvals.md`: Foreman calls `approve_prompt` (once), `deny_prompt` with guidance, or `escalate`. |
| `ask` — grounded in task body, `agents/*.md`, `skills/`, `memory/` or `coban.yaml` | **Foreman → sheep** | E.g. "Should I add a test file or use the existing one?", "Which check command runs here?". Logged in `events` as `sender="foreman"`. |
| `ask` — scope, public API, CLI flags, schema, new dependency, UX or irreversible choice | **Foreman → escalate to Çoban** | Foreman attaches task context and a recommendation; Çoban decides or opens an `owner_ask`. |
| `bark` — `INTERRUPT` (`on_limit: escalate`), `BLOCK_USAGE`, `RETRY_USAGE`, outbox rejection, `delivery_failed` | **Foreman → `digest_pending` or escalate** | Tracked for wrap-up, resent, or steered via `message_sheep`; staged for the next digest (never silently closed) or escalated if unresolvable. |
| `bark` — `BLOCK` (nudges exhausted), `STOP_LIMIT`, `FAIL`, `BARK_STUCK`, `BARK_MODEL`, `max_rounds` review block, dispatch/launch/merge error | **Foreman → 1 bounded retry, else escalate** | Foreman inspects staged screen/logs; retries once within `max_retries` (moving the bark to `digest_pending` if resolved), or escalates with root cause if it fails again or needs a plan change. |
| Recently merged tasks *(new digest source)* | **Foreman → included in batched `digest`** | Clean auto-merges (`merge.auto: true`) do not bark today, and `_record_merge` barks only on `then_note`. The digest pulls merged tasks from `tasks` / merge `events` since the last digest watermark as a wave recap (not a noise reduction). |

### Token cost, runtime and confinement

- **Sessions:** Always **+1** workspace-wide, regardless of active projects.
- **Model & effort:** Runs well on a **cheap, fast model** (`low`/`medium`
  effort)—it triages, reads short docs/logs and summarises rather than planning
  architecture or writing code.
- **Context growth:** Grows linearly with sheep traffic, but Foreman holds no
  human conversation state—SQLite is the source of truth. Recycle whenever
  `open` and `digest_pending` queues are empty and tokens exceed a threshold
  (e.g. 120k) or after an idle window.
- **Launch, confinement & runtime:** Any confined profile in `coban.yaml`
  (`foreman.profile`, falling back to a fast profile or `defaults.worker`; see
  [runtimes](../runtimes.md)), optionally on a different runtime/account than
  Çoban to protect Çoban's quota. With no task worktree, Foreman launches in
  `.coban/state/coordinators/foreman/` using the built-in runtimes' read-only
  confinement (`claude`, `codex`, `agy`, `qwen`): writable only in
  `{outbox/<gen>,scratch,tmp}`, with **no** access to `.coban/state.db`,
  project checkouts (write) or the tmux socket.
- **Reading & writing across the boundary:** Bubi refreshes a read-only
  `<actor-dir>/view/` snapshot (Foreman's inbox, staged `coban.yaml`,
  `agents/`, `skills/`, `memory/`, `approvals.md`, exported `tasks/`, and
  captured sheep screens/logs). Foreman's `coban` CLI reads `view/` and writes
  typed requests to its host-registered `COBAN_OUTBOX` (including `peek`
  refresh requests). Bubi drains the outbox on the host under a Foreman
  allowlist bound to the SQLite registration—never an env var. Unconfined
  runtimes (`shell`, YAML, unconfined plugins) bypass filesystem/tmux isolation
  and weaken Layer 2; reject unless `foreman.allow_unconfined: true`.

### Interaction and sidebar panel

- **Owner:** Still talks only to Çoban and clicks asks in the sidebar. Escape
  hatches: `coban peek foreman`, `coban attach foreman`, `coban foreman pause|resume`
  (instant fail-open to Çoban).
- **Çoban:** Creates/dispatches tasks as today, reads `<coban-inbox from="foreman">`
  escalations and digests, and can steer Foreman with `message_foreman(text)`
  or inspect `read_inbox(recipient="foreman")`.
- **Sidebar (`docs/panel.md`, `src/coban/sidebar/data.py`):**
  - Top of **🐑 Flock** adds one compact line: `🎩 Foreman · idle (fast)` /
    `handling 2` / `paused (direct)` / red `down (fail-open)`.
  - **🙋 You** (`other_needs` in `sidebar/data.py:456-466`) mixes open `ask`
    items **and** `approved`, `blocked` and `failed` tasks from task status.
    Filter `ask` rows to `recipient="coban"`, keep `approved` rows in `You (n)`
    by default (matching their direct route when `merge.auto: false`), and hide
    a `blocked`/`failed` row from `You (n)` only while Foreman holds an open
    triage item or active retry for it (showing `triaging` on the sheep row;
    escalation or fail-open restores it to `You (n)`).
  - `Tokens · last 7 days` adds a `Foreman` row when `panel_usage: true`.
    Token totals cover only `claude` and `codex` today ([runtimes](../runtimes.md)),
    so `agy`/`qwen` Foremen show no token row (`agy` quota bars still appear).

### Failure modes and Bubi supervision

Bubi watches Foreman in `run_pass()` using pure rules in `decide()` (reusing
`TmuxRuntime`, `_USAGE_LIMIT_MESSAGES`, `AgyRuntime.quota_reset_at` and
`_codex_stuck_line`):

| Failure | Bubi's response |
|---|---|
| Window crashes | Respawn once (`respawns < 1`); on second crash mark `down`, **fail open** (reset all `open` and `digest_pending` Foreman items to `recipient="coban"`, `status="open"`, route new items to `coban`), bark once to Çoban. |
| Usage / rate limit | **Immediately fail open** (`open` + `digest_pending` → `coban`), bark once with reset time, auto-restart at reset or switch to `fallback_profile`. |
| Stuck / silent / slow | Per-item triage SLA (`escalate_after`, e.g. 2m for `approval`, 5m for `ask`/`bark`) reassigns untouched `open` items to `coban`; `max_digest_delay` (e.g. 15m) auto-escalates `digest_pending` barks that were never digested; nudge once, then recycle + fail open. |
| Runtime permission menu on Foreman | Bark directly to Çoban; SLA backstop fails pending items open. |
| Retry / reply loop | Hard host caps (`max_retries: 1` per task stage, `max_replies: 2` per run without progress) enforced when applying outbox requests; hitting a cap auto-escalates to Çoban. |

### Code changes and rough task split

- **Modules:** `store.py` (schema migration for `inbox.recipient`, `category`,
  `handled_at`, `escalated_from`, `escalation_note`, `digest_pending` status,
  digest watermark, coordinator runs and outbox registrations); `config.py`
  (`ForemanConfig`); `core/inbox/{crud,service,delivery}.py` (fail-closed
  bypass router, `stage_digest`, `escalate`, atomic `digest`, per-recipient
  delivery); `core/outbox/` (coordinator outbox registration & Foreman action
  allowlist); `core/foreman/` (`service.py`, read-only `view/` staging,
  worktree-less confinement launch); `core/bubi.py` (pure `decide()` rules,
  triage SLA, `max_digest_delay`, fail-open); `core/up/service.py` (`foreman`
  window); `core/report/`, `core/usage/`, `sidebar/data.py`.
- **CLI / MCP:** Çoban gets `message_foreman`, `pause_foreman` /
  `resume_foreman` (and `foreman` field in `status`). Confined Foreman uses CLI
  over `<actor-dir>/view/` + registered `COBAN_OUTBOX`: `inbox read`,
  `inbox stage`, `inbox escalate`, `inbox digest`, `reply`, `message`, `peek`,
  `task retry`, and optionally `prompt approve|deny`. Host outbox allowlist
  **blocks** `keys` / `press_keys`, `inbox ack`, `ask_owner`, `merge` /
  `merge --force`, `create_task`, `cancel_task`, `owner_only` approvals, and
  `message` on an `approved` task (which `InboxService._save_message` would
  reopen to `running`).
- **Task split (5 tasks):**
  1. Recipient-aware inbox schema (`digest_pending`, `category`), fail-closed
     bypass router, atomic `escalate`/`digest` (omitted-item check, merged-task
     source) and recipient-keyed delivery.
  2. Worktree-less coordinator confinement, `<actor-dir>/view/` staging and
     host-registered coordinator outbox with Foreman allowlist.
  3. `ForemanConfig`, `ForemanService`, `coban up` window, Bubi pure `decide()`
     rules (watch, SLA, `max_digest_delay`, fail-open, recycle, caps) and
     `approval` integration.
  4. `status`, sidebar (`other_needs`, Foreman line, 7-day tokens), CLI/MCP
     wiring and docs.
  5. Prompt-eval corpus, bark-accounting and crash/limit/freeze chaos tests.

---

## Option 2: Per-project shepherds (one sub-coordinator per busy project)

When a project has active work (or reaches a busyness threshold such as ≥ 2
concurrent tasks), Coban spawns a `shepherd-<project>` session that owns that
project's sheep traffic—and optionally task breakdown and dispatch within that
project—reporting milestones, cross-project blockers and owner decisions up to
Çoban. Idle project shepherds are reaped after a cooldown.

### What reaches Çoban and what doesn't

| Inbox item / event | Route | Why / concrete examples |
|---|---|---|
| `owner_answer` (`A-n`) | **Direct to Çoban** (Python bypass) | Owner talks only to Çoban; Çoban relays to the relevant shepherd if needed. |
| `bark` — `BARK_PROMPT`, `REMIND_PROMPT` *(until `approval` replaces them)*, `BARK_TRUST`, `BLOCK_TRUST`, ownership violation (`--force`), `approved` (`merge.auto: false`), workspace config errors, shepherd health alerts, **unknown/missing `category`** | **Direct to Çoban** (Python bypass) | Same fail-closed owner-only and merge-wait boundary as Option 1. |
| `approval` *(planned)* — `owner_only=true` (`deny`/`ask` rule, `agy` bypass/outside-workspace, unreadable) | **Direct to Çoban** (Python bypass) | Same hard security boundary as Option 1. |
| `ask`, `bark` (incl. `INTERRUPT` with `on_limit: escalate`), unmatched `approval` for a **busy** project `P` | **`shepherd-<P>`** | Handled with deep knowledge of repo `P` (architecture, conventions, active PRs/tasks); barks move to `digest_pending` or escalate to Çoban. |
| `ask`, `bark` (incl. `INTERRUPT`), unmatched `approval` for a **quiet** project (no active shepherd) | **Direct to Çoban** *(if lazy-thresholded)* or spawns a cold shepherd | Dual-path routing avoids idle sessions on one-off tasks, at the cost of inconsistent UX depending on task count. |
| Post-merge `then_note` | **Authoring recipient** (`shepherd-<P>` if it created the task, else `coban`) | Must track who owns the follow-up. |
| Project milestones & recently merged tasks *(new digest source)* | **`shepherd-<P>` → milestone digest to Çoban** | Includes handled `digest_pending` barks plus merged tasks read from task status / merge events; Çoban stitches cross-project progress. |

### Token cost, runtime and confinement

- **Sessions:** **+P** concurrent (one per busy project; 0 when idle, 3–5 when
  several projects run in parallel).
- **Model & effort:** Cheap models work if a shepherd only triages—but then `P`
  copies add little over one Foreman. If it also splits goals and manages
  reviews, it needs a **stronger planning model** (`medium`–`high` effort) per
  active project, multiplying spend and quota pressure by `P`.
- **Context growth:** Each shepherd stays focused on one repo, but system
  prompts, tool schemas and cache writes repeat `P` times, and idle-reap
  discards warm context.
- **Launch, confinement & runtime:** Any confined profile (`shepherds.profile`,
  optional per-project override on `ProjectDef`). Launches in
  `.coban/state/coordinators/shepherd-<project>/` with Option 1's read-only
  confinement, project-filtered `view/`, optional read-only mount of repo `P`,
  and host-registered `COBAN_OUTBOX` (`actor="shepherd:<project>"`), with the
  same `shell`/YAML unconfined-runtime caveat.

### Interaction and sidebar panel

- **Owner:** Still talks only to Çoban. Debug escape hatches:
  `coban peek shepherd-<project>`, `coban attach shepherd-<project>`,
  `coban shepherd pause <project>`.
- **Çoban:** Delegates explicitly (`delegate_project(project, goal)` or
  `message_shepherd(project, text)`) and receives `<coban-inbox from="shepherd:<project>">`
  escalations and milestone digests. Çoban must track which projects are
  currently delegated vs managed directly.
- **Sidebar (`docs/panel.md`):**
  - **🐑 Flock** tab groups active sheep under per-project shepherd headers
    (`api · 🧭 shepherd working · 2/4`). Fits tightly in the 36–50 column pane
    once 3+ projects run concurrently.
  - **🙋 You** tab applies the same `other_needs` rules as Option 1 (filter
    `ask` to `coban`, keep `approved` in `You (n)`, hide `blocked`/`failed`
    only while `shepherd-<P>` holds an active triage item).
  - `Tokens · last 7 days` folds shepherd spend into each project's row (still
    limited to `claude` and `codex` runtimes today).

### Failure modes and Bubi supervision

Bubi runs the same pure watchdog rules as Option 1 (`open` SLA,
`max_digest_delay`, and `open` + `digest_pending` fail-open), repeated per live
shepherd (plus spawn/reap lifecycle):

- **Better fault isolation:** One crashed or stuck shepherd fails open *only*
  its project's items to Çoban; other projects stay quiet.
- **Worse operational surface:** `P` sessions to spawn, reap, recycle and track
  for quota resets. If all shepherds share one runtime account, a rate limit
  trips all `P` at once anyway.
- **Extra failure mode — split-brain planning:** If Çoban and `shepherd-<P>`
  both edit or dispatch tasks in `P`, they can race on claims or duplicate
  plans; Coban must enforce single-writer ownership per delegated project and
  route cross-project `after:` dependencies back through Çoban.

### Code changes and rough task split

- **Modules:** Option 1's shared inbox, coordinator confinement, `view/`
  staging, host outbox and Bubi groundwork, plus `ShepherdsConfig` and
  `ProjectDef.shepherd` (`config.py`), `core/shepherds/service.py` (registry,
  lazy spawn, idle reap, delegation state), project-scoped outbox allowlist
  (`actor="shepherd:<project>"`) across `TaskService`, `DispatchService`,
  `InboxService` and `PromptService`, and project-grouped Flock rendering in
  `sidebar/data.py`.
- **CLI / MCP:** `delegate_project`, `message_shepherd`, `pause_shepherd`,
  `stop_shepherd`; outbox-backed project-scoped `create_task` / `edit_task` /
  `dispatch` (host rejects other projects, cross-project `after:`,
  `keys`/`press_keys`, `inbox ack`, `ask_owner`, `merge --force`, `owner_only`
  approvals and `message` on `approved` tasks).
- **Task split (7 tasks):**
  1. Multi-recipient inbox schema (`digest_pending`, `category`), fail-closed
     bypass router, atomic `escalate`/`digest`, and recipient-keyed delivery.
  2. Worktree-less coordinator confinement, project-filtered `view/` staging,
     and host-registered coordinator outbox with project-scoped allowlist.
  3. `ShepherdService` (lazy spawn, idle reap, delegation lock, prompts).
  4. Bubi multi-shepherd watchdog (per-project fail-open, SLA &
     `max_digest_delay` backstops, `test_bubi_decide` rows).
  5. Delegation protocol, cross-project handoff, CLI/MCP and `approval` wiring.
  6. Project-grouped sidebar (`other_needs` rules), usage attribution and docs.
  7. Prompt-eval corpus, bark-accounting, isolation and chaos tests.

---

## Escalation rules and how to test them

Never trust an LLM prompt alone to prevent swallowed owner decisions. Both
options use **four layers**, with the first three enforced on the host in
Python:

1. **Fail-closed deterministic bypass (`InboxService.route`):**
   Every producer tags barks with a structured `category` (never parsing prose).
   `owner_answer`, `prompt` (`BARK_PROMPT`, `REMIND_PROMPT` until `approval`
   items replace them), `trust`, `ownership_violation`, `approved_manual`
   (`approved` with `merge.auto: false`), `then_note`, coordinator health barks
   and `owner_only=true` approvals always get `recipient="coban"`. **Any item
   with a missing or unknown `category` defaults to `recipient="coban"`**, so a
   new producer can never silently land in the middle layer.
2. **Host-enforced capability wall (confinement + registered outbox):**
   Writes flow through a host-registered `COBAN_OUTBOX` whose SQLite record
   binds the unforgeable `actor` (`foreman` or `shepherd:<project>`), not a
   shell env var. Confined built-in runtimes (`claude`, `codex`, `agy`, `qwen`)
   have no filesystem access to `.coban/state.db` or the tmux socket, so
   `coban keys` / `press_keys` / `tmux send-keys` cannot run. The host outbox
   allowlist rejects `keys`/`press_keys`, `ask_owner`, `merge --force`, raw
   `inbox ack` on barks, `owner_only=true` approvals, and `message` to a worker
   on an `approved` task (preventing `InboxService._save_message` from
   reopening it). On **unconfined runtimes** (`shell`, YAML, unconfined
   plugins), Layer 2 degrades to convention only; disallow them unless
   `allow_unconfined: true` is set explicitly.
3. **Bark accounting, SLA deadlines and fail-open (`core/inbox/`, `core/bubi.py`):**
   A middle-layer actor cannot close a `bark` directly. Handling a bark either
   calls `escalate(item_id, summary, recommendation)` (atomically reassigning
   `recipient="coban"`, `status="open"`) or moves it to **`digest_pending`**
   (recording `handled_at`). Only `digest(item_ids, summary)` closes
   `digest_pending` items to `done`, in the **same SQLite transaction** that
   enqueues the `coban`-bound digest item; Python appends a deterministic line
   for each closed item and lists any other `digest_pending` barks the digest
   left out. Bubi enforces two deadlines: `escalate_after` (default 2m for
   `approval`, 5m for `ask`/`bark`) on `open` items, and `max_digest_delay`
   (default 15m from `handled_at`) on `digest_pending` items. Expiry, crash,
   usage limit or unreachability resets **all `open` and `digest_pending`**
   items back to `recipient="coban"`, `status="open"`.
4. **Strict answer rubric + audit trail (for ambiguous `ask` items):**
   The middle layer may only answer questions whose answer is explicitly in the
   task body, `agents/*.md`, `skills/`, `memory/` or `coban.yaml`. Anything
   touching scope, API/schema/CLI contracts, dependencies, product/UX choices
   or irreversible actions must call `escalate`. Every `reply` records
   `sender="foreman"` (or `shepherd:<project>`) in `events`, visible in
   `get_task`, `agent_retro` and the digest.

### Testing the guarantees

| Layer | Test suite | What it proves |
|---|---|---|
| Bypass router | Parametrized table in `tests/test_inbox.py` | Every `(kind, category, prompt_kind, match_outcome)` pair routes `owner_answer`, `BARK_PROMPT`/`REMIND_PROMPT`, `approved` (`merge.auto: false`), `trust`, `ownership_violation` and `owner_only` approvals to `coban`. |
| Fail-closed default | Unit tests in `tests/test_inbox.py` | Any bark with a missing (`None`) or unknown `category` defaults to `recipient="coban"`. |
| Bark accounting | Unit tests in `tests/test_inbox.py` & `tests/test_bubi.py` | Every bark ends in a delivered `digest` or an escalation to `coban`: atomic `digest` close, Python listing omitted `digest_pending` items, `max_digest_delay` expiry, and crash/limit fail-open of `digest_pending` items. |
| Watchdog & SLA | Table rows in `test_bubi_decide` (`tests/test_bubi.py`) | Crash → respawn → fail-open; usage limit → immediate fail-open; `open` past `escalate_after` or `digest_pending` past `max_digest_delay` → reassign to `coban`. |
| Capability wall | Outbox & confinement tests in `tests/test_outbox.py` / `tests/test_prompts.py` | Host rejects `keys`/`press_keys`, `inbox ack`, `owner_only` approvals, `merge --force`, `ask_owner`, `message` on `approved` tasks (and cross-project writes in Option 2); confined launch excludes `.coban/state.db` and tmux. |
| Fail-open chaos | Integration tests (`shell` with `allow_unconfined: true`) | Killing or freezing the middle-layer process delivers `owner_answer` immediately and fails open `open` and `digest_pending` items within deadlines. |
| LLM rubric | Offline fixture corpus (`tests/fixtures/escalation/`, ~25 anonymized asks split *must-answer* vs *must-escalate*) | Run on prompt or profile changes; require **0% false-answer rate** on *must-escalate* cases (false escalation is noisy; false answering swallows decisions). |

---

## Fit with planned approval inbox items and guaranteed delivery

- **Planned approval inbox items:** Moving from free-text `BARK_PROMPT` +
  `press_keys` to structured `kind="approval"` items (`command`, `prompt_kind`,
  `match_outcome`, `prompt_hash`, `owner_only`) makes routing clean—and keeping
  `BARK_PROMPT`/`REMIND_PROMPT` on the direct-to-Çoban bypass list ensures
  shipping routing before `approval` items never exposes a waiting prompt. Bubi
  sets `owner_only=true` on trust, `deny`/`ask`, `agy` sandbox-bypass /
  outside-workspace and unreadable menus. `approve_prompts` defaults to `false`;
  `approve_prompt`/`deny_prompt` re-verify `prompt_hash` under
  `review-<task>.lock` before pressing keys on the host.
- **Guaranteed inbox delivery:** Today `core/inbox/delivery.py` assumes one
  recipient (`coban`), one `inbox-wait.lock`, `coban.*` KV keys and Claude
  hooks, and sets `notified_at` before handling. Build guaranteed delivery
  **recipient-keyed from the start** (`recipient`, per-recipient locks/state,
  durable ack/lease retry). Non-Claude middle-layer profiles cannot reuse
  `deliver_reply()` verbatim (it binds a sheep run and `review-<task>.lock`,
  and `_empty_prompt()` in `delivery.py:80-81` returns `True` unconditionally
  for `qwen`); they need a coordinator-scoped wake loop with explicit idle
  detection for `qwen`, backed by Bubi's SLA timeout.

---

## Comparison and recommendation

| Dimension | Option 1: Foreman | Option 2: Per-project shepherds |
|---|---|---|
| Noise reduction | High (all routine `ask`/triage traffic + digests) | High (plus project-level planning delegation) |
| Extra sessions | 1 | `P` (1 per busy project) |
| Token / quota cost | Low (1 cheap/fast profile, easy idle recycle) | Medium–high (`P` sessions; planning needs stronger models) |
| Zero-swallow simplicity | High (one bypass table, one fail-open switch) | Medium (dual-path quiet vs busy routing, `P` fail-open states) |
| Sidebar fit (36–50 cols) | Clean (+1 status line) | Tight (project-grouped headers across narrow pane) |
| Code footprint | Small (~5 tasks, no task-auth rewrite) | Larger (~7 tasks, project-scoped auth & delegation locks) |
| Cross-project tasks | Natural (Çoban still plans all projects) | Needs explicit cross-project handoff rules |

### Recommendation: Option 1 (Foreman)

Build **Foreman** for v1, opt-in via `foreman.enabled: true` and conservative
at first (`foreman.approve_prompts: false`).

1. **Matches the actual pain:** Today's bottleneck is sheep chatter drowning
   Çoban's chat, not cross-project planning. Foreman silences routine `ask`,
   retry, usage-limit and failure-triage traffic and adds a wave digest of
   handled barks and merged tasks, keeping Coban's clean split: Çoban plans and
   talks to the owner, Foreman triages and digests, Bubi enforces deterministic
   rules.
2. **Lowest risk of swallowing owner items:** One fail-open switch reverts to
   today's exact behaviour in one Bubi pass, with no quiet-vs-busy branch or
   split-brain planning state.
3. **Cheap and quota-friendly:** One low-effort session on any confined profile
   (even a different runtime/account than Çoban), recycled whenever the flock
   goes quiet.
4. **No throwaway work:** Recipient-keyed inbox, fail-closed bypass router,
   `digest_pending` accounting, coordinator confinement + registered outbox,
   and Bubi supervision are the exact primitives Option 2 would build on later.

### When per-project shepherds become worth it

Revisit Option 2 only when **planning context**—not sheep noise—becomes the
bottleneck:

- **3–4+ unrelated projects** run concurrently for days with **8+ active
  sheep**, forcing Çoban to constantly reload codebases to author tasks and
  interpret escalations.
- Projects diverge sharply in **autonomy and workflow policy** (e.g. auto-split
  and auto-merge vs strictly gated), making one workspace-wide prompt too broad.
- Single-Foreman triage latency visibly queues sheep across unrelated projects.

## Open questions for the owner

1. Should `foreman.approve_prompts` default to `false` initially (only `ask`
   and `bark` go to Foreman; all unsettled `approval` items go straight to
   Çoban until trust is earned)?
2. `approved` barks with `merge.auto: false` default to direct-to-Çoban so
   merges don't stall; should we also allow an opt-in to batch them into
   digests or an explicit `foreman.auto_merge_projects` list?
3. What default deadlines feel right for automatic fail-open to Çoban
   (proposed: `2m` for `approval`, `5m` for `ask`/`bark`, `15m`
   `max_digest_delay` for `digest_pending` barks)?
