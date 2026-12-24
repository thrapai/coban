# Registry-only network for sandboxed sheep

Design note; not implemented yet. Confined sheep run without outbound network
access, so dependency tasks (lockfile updates, package installs, toolchain
downloads and build-time font fetches such as `next build`) cannot finish inside
the worktree. Today Çoban has to run those commands on the host and relay the
results back, which is slow and works around the worktree-only model.

This note proposes a narrow, opt-in `network: registries` mode that opens only
an explicit allowlist of package-registry hosts inside the runtime's own
sandbox, while keeping filesystem confinement, offline reviewers and host-side
checks intact.

## 1. Current runtime sandboxes and host allowlisting

All three confined runtimes block outbound network for shell commands today, but
each exposes a different mechanism for per-host allowlisting:

| Runtime | Code today | Network today | Per-host allowlist capability |
|---|---|---|---|
| `claude` | `src/coban/runtimes/claude.py` (`settings()`, `prepare()`, `command()`) | `settings["sandbox"]` sets `enabled: true`, `failIfUnavailable: true`, `allowUnsandboxedCommands: false` and `filesystem` rules; no `network` key is set. Launches with `--restricted --strict-mcp-config --no-chrome --tools ...` (omitting `WebFetch`/`WebSearch`) and requires `bwrap` + `socat`. Outbound traffic is blocked by Claude's local sandbox proxy. | Supports `sandbox.network.allowedDomains` (list of hostnames or wildcard patterns) in the staged `<input_dir>/settings.json` passed via `--settings`. Needs a host check to confirm `--settings` + `--restricted` honours `allowedDomains` and hard-blocks unlisted hosts without prompting. |
| `codex` | `src/coban/runtimes/codex.py` (`_worktree_options()`) | Passes `-a never --strict-config`, `-c default_permissions="coban-worktree"`, filesystem rules, and `-c permissions.coban-worktree.network.enabled=false`. Outbound network is explicitly disabled. | Permission profiles support `permissions.<name>.network.enabled=true`, `allow_local_binding=false`, and `permissions.<name>.network.domains={ "<host>" = "allow" }` routed through Codex's local network proxy (`deny` overrides `allow`; private/loopback networks stay blocked by default). Verify whether `features.network_proxy=true` is also required on the target CLI version. |
| `agy` | `src/coban/runtimes/agy.py` (`prepare()`, `command()`) | Preflights `unshare --user --map-root-user --mount --pid --fork --net true`. Stages `<input_dir>/agy-settings.json` with `toolPermission: "proceed-in-sandbox"`, `allowNonWorkspaceAccess: false`, filesystem `permissions.allow`/`deny` and no URL rules. Launches with `--sandbox --mode accept-edits --settings ...`. Sandbox bypass prompts are left to the owner. | Settings accept `read_url(<host>)` entries in `permissions.allow`, which Antigravity uses to populate its sandbox outbound allowlist. Because Linux `agy --sandbox` isolates commands in a `--net` namespace, verify on the host that `read_url(...)` in `--settings` actually proxies shell subprocesses (`npm`, `uv`, `next build`) without triggering a bypass prompt. |
| `shell`, YAML, plugins | `src/coban/runtimes/shell.py`, `generic.py` | Unconfined (`supports_worktree_only = False`); inherits host network. | Not applicable; `network` setting is a no-op on unconfined runtimes. |

**Fail-closed rule:** If a task requests `network: registries` on a confined
runtime whose adapter cannot enforce domain-level filtering (for example, `agy`
if its Linux sandbox does not bridge `read_url(...)` to shell commands), Coban
must reject the launch with `UserInputError` rather than disabling the sandbox
or falling back to unrestricted network.

## 2. Opt-in configuration and resolution

### Workspace allowlist in `coban.yaml`

Add an optional `network:` section to `WorkspaceConfig` (`src/coban/config.py`)
with a default `registries` allowlist that workspaces can override or extend:

```yaml
network:
  registries:
    - registry.npmjs.org
    - pypi.org
    - files.pythonhosted.org
    - github.com
    - objects.githubusercontent.com
    - release-assets.githubusercontent.com
    - fonts.googleapis.com
    - fonts.gstatic.com
```

- **Why the extra GitHub asset hosts matter:** `uv` fetches standalone Python
  builds from `github.com/.../releases/download/...`, which 302-redirects to
  GitHub's release asset CDN (`objects.githubusercontent.com` /
  `release-assets.githubusercontent.com`). Without those redirect targets,
  `uv` Python downloads fail even when `github.com` is allowed.
- **Tightening the list:** Workspaces whose host already has the required Python
  versions under `~/.local/share/uv/python` (mounted read-only by
  `worktree_tool_reads()` in `src/coban/runtimes/base.py`)—or that set
  `UV_PYTHON_INSTALL_MIRROR`—can remove the three GitHub entries. Workspaces
  using private npm or PyPI mirrors can add their internal registry hostnames.
- **Validation:** Accept bare DNS hostnames (and, if needed later, explicit
  subdomain patterns like `*.example.com`). Reject schemes (`https://`), paths,
  bare wildcards (`*`), IP literals, `localhost` and `.local` names.

### Per-task and per-agent opt-in

Network access stays **`off` by default**.

- **Per-task (primary):** `network: off | registries` on a task (`tasks.network`
  column, task Markdown frontmatter, `--network` on `coban task add` /
  `coban task edit`, and the matching MCP tools). Intended for dependency bumps
  and lockfile updates without granting network to unrelated tasks.
- **Per-agent (optional):** `network: off | registries` in `agents/<name>.md`
  (`AgentDef` in `src/coban/config.py`), useful for a dedicated dependency
  maintenance worker.

Resolution order:

| Role | Effective `network` |
|---|---|
| `worker`, `qa` | `task.network` (if set) → `agent.network` → `off` |
| `reviewer` | Always `off` (never inherits task or agent network) |

At launch, `SheepService._spec()` (`src/coban/core/sheep/service.py`) resolves
the mode and host list and passes `network_mode` and `network_hosts` on
`LaunchSpec` (`src/coban/runtimes/base.py`). Persist the resolved mode on the
`runs` row and record the resolved host list in a `run.launch` event so status
and review records survive later `coban.yaml` edits.

### Worktree-local caches

`staging.working_directories()` (`src/coban/core/sheep/staging.py`) already
places `UV_CACHE_DIR` and `npm_config_cache` under `.coban-task/`. When
`network: registries` is active, also point `UV_PYTHON_INSTALL_DIR` to
`.coban-task/uv-python` so `uv` can unpack a downloaded Python inside the
worktree instead of failing against the read-only host `~/.local/share/uv/python`.
Because `.coban-task/` is locally git-ignored and rejected by
`ReviewService.worktree_changes()`, downloaded caches cannot be committed.

## 3. Risks, mitigations and visibility

### Risks and mitigations

| Risk | Mitigation |
|---|---|
| **Install-time lifecycle scripts** (`npm` `preinstall`/`postinstall`, `setup.py` / sdist build backends) execute arbitrary code from newly fetched packages inside the worktree. | Inject `npm_config_ignore_scripts=true` in the sheep's environment whenever `network: registries` is active so `npm` skips lifecycle scripts by default without relying on the model to pass `--ignore-scripts`. Encourage `--only-binary` / wheel-only installs where practical. Keep filesystem confinement unchanged (no host credentials, no workspace state, `allowUnsandboxedCommands: false`). |
| **Broad scope of `github.com`:** Runtime proxies filter by domain/SNI, not URL path, so allowing `github.com` for `uv` releases allows HTTPS reads to any public GitHub path. | Default opt-in is `off`; document how to drop the GitHub entries when host Python installs or a private `UV_PYTHON_INSTALL_MIRROR` are available. No GitHub tokens or `.netrc` are mounted in the sandbox, preventing authenticated writes. |
| **Localhost / private-network pivoting** via proxy rules. | Keep `allow_local_binding=false` in Codex, reject private/loopback hosts in `network.registries` validation, and verify each runtime blocks private IPs by default. |
| **Silent sandbox fallback** if a runtime ignores domain settings or prompts for an unsandboxed bypass. | Fail closed (`UserInputError`) on unverified runtimes; leave `allowUnsandboxedCommands: false` on Claude and `-a never` on Codex; never auto-approve Antigravity sandbox-bypass prompts. |

### How the reviewer and checks see network usage

1. **Audit record:** Every run records `runs.network` (`off` or `registries`)
   and logs the exact allowlisted hosts in its launch event. `coban task show`
   and status views display `network: registries` when non-default.
2. **Reviewer prompt:** When any worker run for the task had `network != "off"`,
   `prompt.review_prompt()` (`src/coban/prompt.py`, called from
   `ReviewService._start_review()` in `src/coban/core/review/service.py`) adds a
   `## Network access` section listing the worker run(s), mode and allowlisted
   hosts, reminding the reviewer to check lockfile diffs, unexpected dependency
   additions, lifecycle script changes and the staged worker logs under
   `.coban-task/runs/<review-run>/worker-logs/`. The reviewer itself stays
   offline and read-only.
3. **Host checks:** `ReviewService.run_checks()` continues to run on the host
   outside the sheep's sandbox. Projects can keep offline/frozen checks (such as
   `uv sync --frozen` or `npm ci --ignore-scripts`) so any package the sheep
   fetched must be cleanly reflected in the committed lockfile rather than
   relying on worktree cache state.

## 4. Implementation plan

Each step ships and passes checks on its own.

| Step | Scope and files | Acceptance |
|---|---|---|
| **1. Host spike (no code)** | Manually test the installed `codex`, `claude` and `agy` CLIs on Linux with a two-host allowlist (`pypi.org`, `registry.npmjs.org`). | Confirm for each CLI: (a) an allowed host succeeds inside the sandbox, (b) an unlisted host fails without a bypass prompt, and (c) `uv` and `npm` work with worktree-local caches. Record the verified flags/settings and whether `agy` can participate or must fail closed. |
| **2. Config, task opt-in and first runtime (`codex`)** | `config.py` (`network.registries` + validation), `store.py` (`tasks.network`, `runs.network`), `core/tasks/`, `cli.py`, `mcp_server.py`, `runtimes/base.py` (`LaunchSpec`), `core/sheep/` (`staging.py` `UV_PYTHON_INSTALL_DIR` + `npm_config_ignore_scripts=true`, `service.py`), `runtimes/codex.py`. | Smallest end-to-end slice: a task with `--network registries` runs `codex` with `permissions.coban-worktree.network.domains` populated from `coban.yaml`; reviewers stay `enabled=false`; other confined runtimes fail closed with `UserInputError`; default tasks remain unchanged. |
| **3. Remaining confined runtimes (`claude`, `agy`)** | `runtimes/claude.py`, `runtimes/agy.py` and their tests. | Add `sandbox.network.allowedDomains` in `ClaudeRuntime.settings()`. Add `read_url(...)` in `AgyRuntime.prepare()` only if Step 1 verified Linux shell proxying; otherwise keep `agy` failing closed with a clear message. |
| **4. Reviewer and status visibility** | `prompt.py`, `core/review/service.py`, `core/report/` and tests. | `review_prompt()` renders `## Network access` whenever a worker run used network; `coban task show` surfaces the task/run network mode; launch events record the resolved allowlist. |
| **5. Per-agent opt-in and docs** | `config.py` (`AgentDef.network`), resolution tests, `docs/configuration.md`, `docs/runtimes.md`, `docs/usage.md`. | Agent frontmatter `network: registries` applies when `task.network` is unset, never applies to reviewers, and all user-facing docs reflect the new setting. |
