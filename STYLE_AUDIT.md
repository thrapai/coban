# Coban Python style audit and refactor plan

Refactor mode: the owner's `python-style` is the bar, with project rules taking
precedence. Make service boundaries explicit, keep both front ends thin, and
preserve existing workspaces. This is a plan for approval; it changes no code.
Only T-20, T-21 and T-45 below intentionally change behavior. Held features stay held.

Evidence is from commit `077965b`, including the current tests. Read against
`python-style`, `python-stack`, `AGENTS.md`, `README.md`, `TODO.md`, the source,
tests and the referenced workspace task files. `tests/test_unit.py` citations
describe this snapshot; implementation tasks use T-41's per-module files.

## Where coban differs most

Rules already followed are omitted. Each row names the rule and representative
evidence, rather than every occurrence.

| Rule | Main deviation and evidence |
|---|---|
| Modular services; thin front ends | `core/` already exists, but task display queries SQL in the CLI (`src/coban/cli.py:439`); agent creation writes files there (`src/coban/cli.py:348`); MCP lists tasks straight from Store (`src/coban/mcp_server.py:57`). Move use cases into services, retaining presentation in adapters. |
| Static service APIs; private implementation | Services are module functions (`src/coban/core/tasks.py:28`, `src/coban/core/review.py:32`). Retry calls another module's private worktree helper (`src/coban/core/tasks.py:123`). Convert a whole concern and its callers together; expose the shared worktree operation through the owning service. |
| Extract repeated rules | CLI and MCP independently interpret a project source as path/URL (`src/coban/cli.py:287`, `src/coban/mcp_server.py:191`). Move that decision once into ProjectService. Their output formatting can remain different. |
| Dependencies passed explicitly | Context construction opens SQLite and imports Markdown immediately (`src/coban/core/context.py:13`); workspace discovery reads the environment (`src/coban/workspace.py:47`); sheep launch reads process settings (`src/coban/core/sheep.py:33`). Keep discovery at the composition boundary and pass settings/resources into services. |
| Variants: ABC, static contract, registry | An ABC and built-in mapping exist, but methods are instance methods (`src/coban/runtimes/base.py:52`), YAML variants hold instance state (`src/coban/runtimes/generic.py:17`), and accounting branches on runtime (`src/coban/core/usage.py:153`). Preserve the published runtime extension contract; discuss its exception below. |
| Complete types; validated boundary contracts | Store callbacks and SQL arguments lack types (`src/coban/store.py:180`, `src/coban/store.py:212`); task edits accept an unrestricted field dictionary (`src/coban/core/tasks.py:73`). Add typed requests and rows without changing serialized fields. |
| Domain values in StrEnum; frozen internal results | Status values are string collections (`src/coban/store.py:12`); Bubi actions use unrestricted strings and mutable dataclasses (`src/coban/core/bubi.py:58`); ownership decisions are mutable (`src/coban/ownership.py:69`). Preserve every stored/wire spelling, including legacy statuses. |
| Pydantic constraints and cross-field validation | Config forbids extra fields but does not strip identifier whitespace (`src/coban/config.py:34`); capacities/durations have no positive/nonnegative bounds (`src/coban/config.py:47`, `src/coban/config.py:107`). Existing effort validation is a useful model. New rejection/normalization rules need an explicit compatibility decision, not a silent refactor. |
| Configuration through Settings | Workspace configuration is a BaseModel (`src/coban/config.py:107`); process settings are read separately in context and tmux (`src/coban/core/context.py:32`, `src/coban/tmux.py:18`). A small process Settings boundary could unify these; YAML remains the editable workspace contract. |
| Builtin-based domain errors; user-input errors | ConfigError and StateError inherit Exception (`src/coban/config.py:30`, `src/coban/store.py:161`); a user mistake raises plain ValueError (`src/coban/memory.py:16`). CLI has a common renderer, but error categories need consistency across services and MCP. |
| Chain translated errors | Configuration validation discards its cause (`src/coban/config.py:201`). Preserve it for diagnostics while keeping concise user messages. |
| Catch only handled errors | Launch converts every Exception into a deferred launch (`src/coban/core/sheep.py:86`); automatic merge converts every Exception into a retry (`src/coban/core/review.py:166`). Separate expected transport failures from programming errors, while retaining intentional hook/pass isolation. |
| Descriptive names; verbs; private helpers | Persistence exposes `q`/`x` (`src/coban/store.py:212`, `src/coban/store.py:218`); public ownership helper `spec` is neither descriptive nor a verb (`src/coban/ownership.py:14`). Rename internals as their owner is refactored, without renaming commands or returned keys. |
| Public docstrings; one-line module ownership | Public Workspace and its methods lack intent docs (`src/coban/workspace.py:39`); abstract runtime methods lack docstrings (`src/coban/runtimes/base.py:88`); `src/coban/__main__.py:1` has no module docstring. Add concise intent docs in each owning task. |
| Standard logging; no full user content in logs | Hook diagnostics print exception text (`src/coban/core/hooks.py:104`); sheep events retain full human instructions (`src/coban/core/sheep.py:129`); approval events retain full commands (`src/coban/core/bubi.py:220`). Separate diagnostic logging from required durable history. Do not duplicate bodies into new logs; retention/redaction needs an owner decision. |
| Behavioral tests; mocks at real boundaries | Retry replaces SheepService's predecessor rather than the runtime/subprocess boundary (`tests/test_retry.py:35`); Bubi tests replace sheep liveness/screen functions (`tests/test_unit.py:1562`); shared helpers lack complete types (`tests/conftest.py:29`). Improve these within each module's refactor, retaining real-repo and race coverage. T-41 owns the file split already. |
| Human task guides and task index | README links guides as a list (`README.md:43`) but there is no `docs/README.md` task table. The usage guide repeats timing defaults in its watchdog description (`docs/usage.md:84`) while configuration gives the actual interval (`docs/configuration.md:53`). Keep commands/caveats and link to one authoritative configuration explanation. |
| Stack checks | Ruff uses width 100 and lacks W/C4/DTZ/G (`pyproject.toml:30`); dev tools omit ty, coverage, bandit and pre-commit (`pyproject.toml:28`); CI only runs lint/tests (`.github/workflows/ci.yml:11`). Treat tooling/dependency additions as a separate approved concern. |

## What to keep

| Existing shape | Why keep it |
|---|---|
| `core/` as the service root | Project guidance explicitly requires it (`AGENTS.md:20`); put service packages there rather than introducing a competing `services/` root. |
| Pure Bubi decision function and table tests | Policy is independently testable (`src/coban/core/bubi.py:86`, `tests/test_unit.py:1336`). Keep `decide()` in `core/bubi.py` as AGENTS requires; a static class may own its I/O orchestration. |
| SQLite, synchronous processes and flock | This is a local, multi-process CLI: WAL and immediate write transactions already serialize state (`src/coban/store.py:184`, `src/coban/store.py:199`). PostgreSQL/Celery would add services the product does not need. |
| Stateful Store and Workspace resources | An open connection and a cached workspace are resources, not stateless business services (`src/coban/store.py:179`, `src/coban/workspace.py:101`). Pass them in; do not hide them behind static globals. |
| Git hardening and explicit repository paths | Validation pins trusted metadata and disables config execution (`src/coban/gitops.py:62`, `src/coban/gitops.py:102`). Preserve these protections through merge changes, including force paths. |
| Public lock entry points with private helpers | Review and launch already avoid recursive flock acquisition (`src/coban/core/review.py:92`, `src/coban/core/sheep.py:65`). Preserve lock names, order and transaction boundaries. |
| Runtime ABC and instance adapters | Multiple implementations are real, and plugins are loaded via entry points (`src/coban/runtimes/__init__.py:23`). Stateful YAML instances fit better than static subclasses plus a closed enum of runtime names. |
| Existing Pydantic, ruamel.yaml and small renderers | Extra-field rejection and effort validation exist (`src/coban/config.py:34`, `src/coban/config.py:149`); round-trip YAML already exists (`src/coban/workspace.py:194`). Keep `prompt.py` for all sheep/reviewer text (`AGENTS.md:23`), and pure rendering functions where classes add no service boundary. |
| Defensive display lookups | Report loads agents once and tolerates removed definitions (`src/coban/core/report.py:43`); keep that behavior in CLI/MCP task views. |
| Real repositories, race tests and shell e2e | Git tests exercise executable-config defenses (`tests/test_unit.py:100`); launch races use separate contexts (`tests/test_unit.py:1148`); e2e tests drive Bubi (`tests/test_e2e.py:34`). Preserve the assertions, not every current monkeypatch. |

## Target layout

Paths below are relative to `src/coban/`. Use `core/<area>/service.py` for each
converted business concern, with a static `<Area>Service` API. Other services and
adapters call that class, never its internal modules or `crud`. Add `models.py`,
`types.py` and `crud.py` only where the concern actually needs them. Package
`__init__.py` files have a one-line ownership docstring; no forwarding function layer.

| Location / public API | Ownership after refactor |
|---|---|
| `core/context.py`: Ctx | Composition: discover settings/workspace, open Store, install task-mirror callback, construct the command context. Services receive it; tests can supply resources without importing human edits. |
| `config.py`; optional `settings.py` | Validated YAML/frontmatter contracts and loaders; process-only Settings if approved. Keep YAML names/defaults, quotes and instruction bodies. Do not strip shell commands or Markdown bodies. |
| `workspace.py`: Workspace | Workspace paths, discovery, definition loading and round-trip config I/O; resource methods stay stateful. Business operations live in services. |
| `store.py`: Store | SQLite connection, schema scripts, transactions and typed low-level row operations. Move domain queries to the relevant service's `crud.py` incrementally; preserve SCHEMA/user_version and data. |
| `core/tasks/`: TaskService | Task commands, transitions, dependencies, efforts, task read projections; task contracts/types/CRUD. `markdown.py` is internal mirror import/export/rendering, called through TaskService. |
| `core/workflows/`: WorkflowService | Workflow expansion and release, using TaskService; separate from single-task edits. |
| `core/projects/`: ProjectService | Source resolution, registration/removal/sync/trust warnings, using Workspace and hardened Git helpers. |
| `core/dispatch/`: DispatchService | Capacity, atomic claims, branch/worktree creation/reuse. Expose the existing reuse check for retry; no cross-service private calls. |
| `core/sheep/`: SheepService | Run lifecycle, launch/resume, messages, screen/log access and runtime selection; run CRUD and launch inputs belong here. |
| `core/review/`: ReviewService | Completion, ownership validation, check execution, review rounds/verdicts; review CRUD. Keep synchronous checks until T-43. |
| `core/merge/`: MergeService | Local/PR integration, refusal/conflict outcomes, cancellation/terminal cleanup. Git mechanics remain `gitops.py`. |
| `core/prompts/`: PromptService | Pure rule matching plus approval-history projection, with separate CRUD. Input remains parsed runtime menus; no approval side effects in matcher. |
| `core/inbox/`: InboxService | Questions, replies, barks, batching, delivery state and inbox CRUD. Keep delivery implementation internal to the service. |
| `core/usage/`: UsageService | Collection, cursor/totals transactions and reporting; private Claude/Codex readers in separate modules plus CRUD. A real second parser warrants separation, not another plugin registry. |
| `core/report/`: ReportService | Typed read projections for status/retro/events; reporting queries in CRUD. No business decisions in Rich/JSON renderers. |
| `core/up/`: UpService; `core/hooks/`: HookService | Shepherd/watchdog lifecycle and packaged plugin installation; hook event handling respectively. Hook transport output remains compatible. |
| `core/agents/`: AgentService; `core/memory/`: MemoryService | Existing CLI-only definition creation/setup use cases and memory scope/default resolution. Reuse `memory.py` for Markdown I/O and indexing. |
| `core/workspace/`: WorkspaceService | Workspace initialization/validation use cases, including Git initialization; reuse the Workspace resource and configuration loaders. |
| `core/bubi.py`: BubiService + `decide()` | Static pass/action/loop orchestration around the required pure function; immutable policy/snapshot/action results and private maintenance CRUD as needed. |
| `runtimes/`, `gitops.py`, `tmux.py`, `locks.py`, `prompt.py`, `memory.py` | Existing adapter and helper homes remain stable under AGENTS. No mechanical relocation to `utils/`; put genuinely new shared pure helpers there only when two owners need them. |
| `cli.py`, `mcp_server.py` | Argument/protocol adaptation, dependency composition, invoking service classes, error rendering and Rich/JSON serialization. No SQL, filesystem writes or duplicated business rules. Preserve the existing tool/command surface. |

Service requests use Pydantic at input boundaries; internal results use frozen
dataclasses where no validation is needed. Persisted rows are decoded explicitly,
including nullable legacy fields, before reaching service logic. Serialize back
to the exact current JSON/Markdown shape. Introduce enums within their owner;
runtime names remain open strings for YAML and entry-point extensions.

Held work has these attachment points, with **no implementation in this wave**:

| Held work | Future attachment point and prerequisite |
|---|---|
| T-38 read-only/path-aware approval | PromptService matcher receives allowed roots from Bubi; runtime parsing remains separate. Preserve current conservative decisions until then. |
| T-39 installed-code MCP shim | `mcp_server.py` dispatches its stable tool signatures to service entry points; ReportService owns install warnings, UpService owns shipped plugin refresh. No reload/subprocess dispatch framework now. |
| T-40 short list + get_task | TaskService's existing list/detail projections; MCP selects future defaults, CLI retains its existing list behavior. |
| T-43 background checks | ReviewService check execution and BubiService polling; Store is the persistence boundary, ReportService shows progress. Add scheduling/concurrency/recovery state only in T-43. |
| T-26 project finish | ProjectService coordinates Workspace config updates and hardened `gitops.py`; reuse the T-21 comment-preserving edit path. |
| T-30 scratch | Workspace paths/templates and a future ScratchService with thin CLI/MCP commands; do not add the folder or cleanup policy now. |
| T-42 Codex Git sandbox paths | `runtimes/codex.py` and SheepService launch inputs; preserve existing narrow grants until that investigation. |
| TODO two-layer approvals | PromptService handles Bubi rules; InboxService will hold unmatched approvals; future CLI/MCP approve/deny calls plus durable audit events. Keep policy-file relocation in that feature. |
| TODO separate bark channel | InboxService delivery internals; HookService/MCP adapt a supported channel once investigated. Keep persisted delivery state independent of tmux transport. |
| TODO ops / scheduled tasks | TaskService models/types/CRUD, Store migration, Bubi due-time decisions, ReportService visibility. `kind`, optional project, `due`, `remind` and timed dependencies require a later schema/contract task. |

## Refactor plan

**Rules for every task:** land independently, convert its public API and all callers
in one commit, fully type/document touched code, and preserve CLI flags, MCP tool
names/signatures/results, YAML/Markdown formats, stored enum strings, SQLite schema
and existing data. The only behavior exceptions are the labeled folded fixes.
Run lint and existing per-module tests before/after, then the complete suite at
review. New bug behavior gets a failing test first. No new refactor-only tests
that merely repeat implementation; retain existing observable assertions.

Ownership notation: source paths here are relative to `src/coban/`; tests/docs are
repo-relative. A move owns both the old module and its new package. A service task
owns its listed caller files **only for that API's imports/calls**, including local
imports and test patch targets. `store.py` is included whenever its domain methods
move into that service's CRUD. Do not wrap old APIs indefinitely.

T-41 must land before source work. Reconcile its actual per-module filenames when
creating tasks; names below are intended destinations, not files claimed to exist
today. Update shared test helpers only if required for that concern, and serialize
that task. T-41's split is not repeated here.

1. **Record the architectural decisions and checks.** Own `AGENTS.md`, `docs/README.md`,
   `README.md`; no source/test ownership. Record approved exceptions below, change
   the Bubi test pointer to `tests/test_bubi.py`, add the short task index. **Low risk**;
   documentation only, no changed commands. No folded fix. Depends on owner decisions/T-41.

2. **Type the persistence foundation.** Own `store.py`, new `core/errors.py`,
   `tests/test_store.py`. Type SQL scalars/rows, callbacks and transaction context
   managers; make StateError a shared user-input/domain error while retaining its
   import path and message. Other error owners adopt the same categories when touched.
   Leave domain methods in Store until each owner
   moves them. **High risk**; migration/reopen tests must preserve old DBs, rollback,
   nested transactions and callback timing. No migration or folded fix.

3. **Config and runtime launch contract (T-20 part).** Own `config.py`, `runtimes/**`,
   `tests/test_config.py`, `tests/test_runtimes.py`, `tests/test_usage.py` (LaunchSpec
   callers), `docs/runtimes.md`. Complete types/docs and retain the instance plugin
   interface. **Behavior change:** optional YAML `binary`; honor it, otherwise skip
   leading assignments and skip preflight for compound commands rather than guessing.
   Tests: simple present/missing binaries; `FOO=1 tool`; `cd {workdir} && tool`;
   separators/pipes; explicit `binary: missing-tool`. Exercise generated scripts with
   fake executables, not just the preflight, to preserve command execution semantics.
   **Medium risk**; shell quoting, hook arguments, effort, resume and writable roots
   remain unchanged. Do not fold T-42 into this task.

4. **Workspace config editing (T-21).** Own `workspace.py`, `core/projects.py`,
   `tests/test_workspace.py`, `tests/test_projects.py`. Type/document the resource API
   and fix ruamel comment attachment for every config rewrite. **Behavior change:**
   a block immediately above `prompts:` stays there after project add; the new project
   is the last projects item before that block. Test through project add, with the
   last project's `checks:` list and quoted values; cover removal too. **Medium risk**;
   preserve comments, quotes, defaults and existing user manuals. No config schema change.

5. **Workflow service.** Own `core/tasks.py`, new `core/workflows/**`, `cli.py`,
   `mcp_server.py`, `tests/test_workflows.py`, `tests/test_e2e.py`, `tests/test_cli.py`,
   `tests/test_mcp_server.py`. Extract workflow expansion directly into WorkflowService,
   still calling the existing task create operation until step 6 updates that call.
   **Low risk**; dependency ordering, release/dispatch orchestration and CLI/MCP defaults
   stay the same. No folded fix; do not convert workflow expansion twice.

6. **Task service and Markdown contract.** Own `core/tasks.py`, `core/tasks_md.py`,
   new `core/tasks/**`, `store.py`; callers `core/context.py`, `core/workflows/**`,
   `core/dispatch.py`, `core/sheep.py`, `core/review.py`, `core/report.py`,
   `core/bubi.py`, `core/merge.py`, `core/projects.py`, `core/hooks.py`, `cli.py`,
   `mcp_server.py`; tests `test_tasks.py`, `test_tasks_md.py`, `test_store.py`,
   `test_retry.py`, `test_e2e.py`, `test_cli.py`, `test_mcp_server.py`, `test_workflows.py`,
   `test_bubi.py`, `test_dispatch.py`, `test_sheep.py`, `test_review.py`, `test_merge.py`,
   `test_report.py`, `test_hooks.py`, `test_projects.py`, `test_usage.py` under `tests/`,
   plus T-41's shared task builders if present.
   Introduce TaskService, validated create/edit/mirror requests, task types/CRUD;
   move lifecycle rules out of Store; hide Markdown internals behind the class.
   **High risk**; partial valid Markdown edits, omitted/null/default effort semantics,
   callback re-entry, draft release, transitions and retry/cancel preservation must
   still pass. No new behavior or folded fix; no task-list default changes.

7. **Project service.** Own `core/projects.py`, new `core/projects/**`, `cli.py`,
   `mcp_server.py`, `tests/test_projects.py`, `tests/test_workspace.py`,
   `tests/test_e2e.py`, `tests/test_cli.py`, `tests/test_mcp_server.py`,
   `tests/conftest.py` or T-41's `tests/helpers.py` where project setup calls it.
   Centralize source resolution and registration in ProjectService. **Medium risk**;
   local paths, cloning, target selection and read-only trust warnings stay unchanged;
   T-21's regression remains green. No further fix or T-26 implementation.

8. **Dispatch service.** Own `core/dispatch.py`, new `core/dispatch/**`, `store.py`;
   callers `core/tasks/**`, `core/review.py`, `core/hooks.py`, `core/merge.py`, `core/sheep.py`,
   `core/bubi.py`, `cli.py`, `mcp_server.py`; tests `tests/test_dispatch.py`,
   `tests/test_retry.py`, `tests/test_e2e.py`, `tests/test_cli.py`,
   `tests/test_mcp_server.py`. Move capacity/claim queries to CRUD, expose a supported
   worktree-reuse operation for retry. **High risk**; keep dispatch lock, transactional
   claims, draft selection, capacity and metadata validation. No folded fix.

9. **Sheep service.** Own `core/sheep.py`, new `core/sheep/**`, `store.py`;
   callers `core/tasks/**`, `core/dispatch/**`, `core/review.py`, `core/merge.py`,
   `core/context.py`, `core/hooks.py`, `core/usage.py`,
   `core/inbox.py`, `core/bubi.py`, `core/report.py`, `core/up.py`, `cli.py`,
   `mcp_server.py`; tests `tests/test_sheep.py`, `tests/test_retry.py`,
   `tests/test_bubi.py`, `tests/test_dispatch.py`, `tests/test_review.py`,
   `tests/test_e2e.py`, `tests/test_cli.py`, `tests/test_mcp_server.py`.
   Centralize run lifecycle/CRUD and typed launch inputs. **High risk**; retain launch
   lock, deferred launches, one live worker on retry, session markers, installed-coban
   execution and sandbox grants. Narrow recoverable errors without dropping recovery;
   unexpected failures remain visible to Bubi. No folded fix or T-42 implementation.

10. **Review service.** Own `core/review.py`, new `core/review/**`, `store.py`;
    callers `core/merge.py`, `core/bubi.py`, `core/report.py`, `cli.py`; tests `tests/test_review.py`,
    `tests/test_check_retry.py`, `tests/test_merge.py`, `tests/test_e2e.py`,
    `tests/test_cli.py`. Move review/check contracts and queries into their owner;
    adapters no longer import a review-specific user error. **High risk**; keep review
    lock, verdict-before-retirement ordering, worker feedback queue, signal retry,
    timeouts, report text and Bubi-side checks. No folded fix; T-43 stays separate.

11. **Merge service and Git integration (T-45, T-20 cleanup).** Own `core/merge.py`,
    new `core/merge/**`, `gitops.py`, `store.py`; callers `core/tasks/**`,
    `core/review/**`, `core/bubi.py`, `cli.py`, `mcp_server.py`; tests
    `tests/test_merge.py`, `tests/test_merge_ff.py`, `tests/test_gitops.py`,
    `tests/test_tasks.py`, `tests/test_e2e.py`, `tests/test_cli.py`,
    `tests/test_mcp_server.py`; `docs/usage.md`, `docs/configuration.md`.
    Move orchestration/CRUD into MergeService and fully type/document Git helpers.
    **Behavior changes:** skip rebase when target is an ancestor; when it moved,
    preserve merge commits with `--rebase-merges`; fixable merge refusals keep approved
    status; actual conflicts block and name files; cleanup stops before workspace
    worktrees root. Tests use real repos for unchanged target with `--no-ff` history,
    moved nonoverlapping target, conflicts captured before abort, dirty/refused merge,
    target movement race, and empty-root preservation. Invalid metadata still blocks;
    dirty-target and fixable target-race refusals retain approval. Update the old failed-FF
    expectation deliberately to match T-45. **High risk**; preserve target/worktree
    safety, explicit merge mode, PR behavior, hardened Git options, claims and commits.

12. **Prompt policy service.** Own `core/prompts.py`, new `core/prompts/**`, `store.py`;
    callers `core/tasks/markdown.py`, `core/report.py`, `core/bubi.py`; tests
    `tests/test_prompts.py`, `tests/test_bubi.py`, `tests/test_report.py`.
    Separate pure decisions/types from approval-history CRUD; freeze results.
    **High risk**; deny/ask precedence, all wrapped-command joins, menu recheck and
    one-time-only approval remain identical. No folded fix or T-38 path approval.

13. **Inbox service.** Own `core/inbox.py`, new `core/inbox/**`, `store.py`;
    callers `core/dispatch/**`, `core/review/**`, `core/merge/**`, `core/hooks.py`,
    `core/report.py`, `core/bubi.py`, `core/up.py`, `cli.py`, `mcp_server.py`;
    tests `tests/test_inbox.py`, `tests/test_bark_delivery.py`, `tests/test_bubi.py`,
    `tests/test_review.py`, `tests/test_e2e.py`, `tests/test_cli.py`,
    `tests/test_mcp_server.py`. Own delivery state/CRUD and private tmux delivery.
    **High risk**; persist before notification, protect owner drafts, batch while busy,
    defer queued answers during menus, keep reminder/restart behavior. No folded fix
    or new bark channel/approval inbox kind.

14. **Usage service.** Own `core/usage.py`, new `core/usage/**`, `store.py`;
    callers `core/tasks/markdown.py`, `core/sheep/**`, `core/up.py`, `core/report.py`,
    `core/bubi.py`, `cli.py`, `mcp_server.py`; tests `tests/test_usage.py`,
    `tests/test_up.py`, `tests/test_sheep.py`, `tests/test_cli.py`,
    `tests/test_mcp_server.py`; existing `tests/fixtures/usage*/` only if import/layout
    changes require it. Separate reader-specific parsing from collection and CRUD.
    **High risk**; preserve bounded reads, cursor+totals atomicity, deduplication,
    resume resets, unknown totals, UTC days and old serialized cursors. No folded fix.

15. **Startup service (T-20 plugin refresh).** Own `core/up.py`, new `core/up/**`,
    `cli.py`, `tests/test_up.py`, `tests/test_cli.py`, `docs/runtimes.md`.
    **Behavior change:** stage the complete packaged plugin in a temporary sibling
    directory, then replace the runtime copy with recovery on swap failure.
    Test removal of an obsolete file, zipped resources, failed copy/swap preserving
    the previous usable copy, and existing restart-only-Bubi behavior. **Medium risk**;
    keep shepherd resume and preferences; do not copy into live user manuals.

16. **Report service and shared read projections.** Own `core/report.py`, new
    `core/report/**`, `core/tasks/**` (list/detail projections), `store.py`, `cli.py`,
    `mcp_server.py`; tests `tests/test_report.py`, `tests/test_tasks.py`,
    `tests/test_cli.py`, `tests/test_mcp_server.py`. Remove front-end SQL and duplicated
    task assembly; add typed projections with exactly existing fields/filter defaults.
    **Medium risk**; keep stale-agent fallbacks, unknown usage, escaping and reinstall
    warnings. No folded fix, T-39 reload or T-40 compact-list behavior.

17. **Front-end filesystem use cases.** Own new `core/agents/**`, new `core/workspace/**`,
    new `core/memory/**`, `memory.py`, `core/context.py`, `cli.py`, `mcp_server.py`, `__main__.py`;
    tests `tests/test_agents.py`, `tests/test_workspace.py`, `tests/test_memory.py`,
    `tests/test_cli.py`, `tests/test_mcp_server.py`.
    Move agent creation, Codex setup policy, workspace-init Git orchestration and
    memory default resolution behind services; keep low-level helpers in place.
    Services raise user-input errors for existing user mistakes. **Medium risk**;
    preserve existing commands/tool signatures; do not add MCP tools merely to mirror
    CLI-only maintenance. No folded fix.

18. **Hook service.** Own `core/hooks.py`, new `core/hooks/**`, `cli.py`;
    tests `tests/test_hooks.py`, `tests/test_bark_delivery.py`, `tests/test_e2e.py`.
    Make payload/output contracts explicit and move handling into HookService.
    **Medium risk**; retain ownership gates, hook JSON/exit codes and intentional
    fail-open recovery. Keep diagnostic logging separate from protocol stdout and
    never log complete tool payloads. No folded fix.

19. **Bubi orchestration.** Own `core/bubi.py`, new `core/bubi_crud.py` if needed,
    `store.py`, `cli.py`, `tests/test_bubi.py`, `tests/test_e2e.py`.
    Convert pass/action/loop API to BubiService; keep pure `decide()` at its required
    path, freeze result dataclasses, give actions a closed enum, move maintenance SQL
    to private CRUD. **High risk**; preserve restart-after-pass, isolation of a bad run,
    locking, action ordering and every decision-table row. No new rule or background
    worker. After this, Store contains no service business rules and adapters contain
    no domain queries; check imports for remaining cross-service private calls.

20. **Ownership helper.** Own `ownership.py`, `tests/test_ownership.py`.
    Type/document APIs, privatize implementation-only names and freeze decision
    results. **Low risk**; keep public call contracts and glob/path semantics.
    No folded fix or speculative utility framework.

21. **Transport helper.** Own `tmux.py`, `tests/test_tmux.py`, `tests/test_bark_delivery.py`.
    Complete types/docs without changing literal messages, socket selection or typing
    checks. **Low risk**; no public call changes, new transport or folded fix.

22. **Prompt rendering helper.** Own `prompt.py`, `tests/test_prompt.py`.
    Complete public intent docs and types. **Low risk**; rendered instructions,
    reviewer history and installed-coban commands stay identical. No folded fix.

23. **Lock helper.** Own `locks.py`, `tests/test_locks.py` (or T-41's file containing
    existing lock coverage). Type the context manager and document its non-reentrancy.
    **Low risk**; retain flock/release semantics, no lock API change or folded fix.

24. **Human documentation finish.** Own `docs/**`, `README.md`, `AGENTS.md`;
    no source/test ownership. Link guides from the task index, consolidate repeated
    defaults, document final service ownership and checks. Behavior docs for folded
    fixes already landed with steps 3/4/11/15; do not rewrite them again. **Low risk**;
    working commands and real security/runtime caveats remain. No folded fix.

25. **Contributor tooling.** Own `pyproject.toml`, `uv.lock`,
    `.pre-commit-config.yaml`, `.github/workflows/ci.yml`, `.github/renovate.json5`,
    `AGENTS.md`; no test behavior changes. Use Ruff with width 120 and the configured rule groups.
    Run ty, pre-commit, Bandit and coverage as documented in `docs/development.md`. Match Ruff hook
    and project versions; preserve supported Python versions. **Medium risk**;
    no runtime/library swap. Enabling a check is complete only when it passes: claim
    the exact source/tests needing fixes in separate serial tasks before enabling
    it, not a blanket formatting commit. No folded fix. No Makefile/container added
    just to wrap the existing uv workflow.

    The refactor wave is complete. Renovate covers uv, GitHub Actions and pre-commit,
    with weekly updates, monthly lockfile maintenance and no automerge. It starts
    after the owner installs the Renovate app on thrapai/coban.

**Scheduling:** steps 2–19 run in order because they share Store/front ends/callers.
Steps 20–23 can run in parallel with each other and with step 15: their source and
test ownership is disjoint. Verify T-41's actual test placement before enabling
that parallelism; shared existing lock coverage requires serial execution.
All finish before step 24. Steps 24–25 are serial because they share AGENTS.
Do not dispatch concurrent tasks with overlapping caller, helper or guide ownership.
This favors independently passing commits over a repository-wide rename followed
by a repair wave. Before dispatching each task, enumerate callers again against the
then-current tree, including T-41 helpers; claim any additional import-only test
files explicitly. The lists above describe the audited baseline, not a license to
edit arbitrary tests.

**Validation of this audit:** `uv run ruff check src tests` passed;
`uv run pytest -q -m 'not e2e'` passed: 434 passed, 12 deselected. No code or tests
changed. The tmux e2e suite is left to Coban's full outside-sandbox review check,
as instructed for sheep; this is not a claim that `uv run pytest -q` was run here.

## Open questions for the owner

1. **Layout exceptions:** approve `core/<area>/service.py` while retaining the
   AGENTS-mandated pure `core/bubi.py`, `prompt.py`, runtime adapters and infrastructure
   helpers in place? This follows service APIs without introducing a second root or
   relocating every helper to `utils/`.
2. **Runtime contract:** retain instance methods and open runtime names for YAML and
   third-party entry points? The skill's static ABC/StrEnum registry would otherwise
   break the published plugin interface (`docs/runtimes.md:123`). Recommendation:
   an explicit exception; no plugin API migration in this wave.
3. **Storage and settings dependencies:** keep SQLite/sqlite3 and current schema
   migrations, and approve pydantic-settings only for process settings if needed?
   AGENTS fixes the SQLite stack; PostgreSQL/SQLAlchemy/Alembic are not prerequisites
   for service CRUD separation. No dependency is authorized by this audit alone.
4. **Strict validation compatibility:** may later tasks reject zero/negative limits,
   normalize identifiers, or reject formerly accepted edit fields? Recommendation:
   preserve existing accepted inputs during pure refactors; draft explicit behavior
   tasks and tests for tightened validation. Never trim user instructions/commands.
5. **Error surface:** approve builtin-based domain errors and a shared UserInputError,
   preserving current CLI exit/messages and MCP signatures? RFC 9457/AppError codes
   fit a future HTTP API; imposing problem-details JSON on today's text-returning
   MCP tools changes their contract. Keep that outside this wave unless requested.
6. **Diagnostics versus durable history:** human instructions are deliberately kept
   for later reviews, and approval history stores commands. Should retention/redaction
   change? Recommendation: keep current history, add only lazy module-logger
   diagnostics without full content, preserve hook stdout and expected fail-open
   behavior, and handle redaction as its own behavior change.
7. **Tooling scope:** approve the proposed dev dependencies/checks and Renovate policy?
   Keep dependency ranges until the update policy is decided; do not re-pin unrelated
   packages. A local CLI needs neither Docker nor Redis/Celery to meet this refactor.
