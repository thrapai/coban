# A vault for agent commands

Exploration only: no commands or configuration below exist yet. Recommend a
standalone vault runner, usable by any Claude Code or Codex setup, with Coban as
an adapter. Keep values outside agent processes; give agents permission to request
specific operations. Start with one encrypted backend, not a new secrets platform.

## Evidence and limits

Offline inspection on 2026-11-13: `claude --help`, `claude mcp add --help`
(Claude Code 2.1.325), `codex --help`, `codex mcp add --help` (0.167.0),
[TODO.md](../../TODO.md), and this checkout's runtime, check and capture code.
Both CLIs advertise MCP registration; Claude advertises allowed Bash tools;
Codex advertises sandbox modes. Help establishes interfaces, not their security.
No real credentials were read or exercised. `age`, `sops`, `pass`, `secret-tool`,
`op` and `bw` were absent from PATH; backend claims below are **to verify**.
No network research or cross-platform tests were performed.

The threat analysis below defines requirements, not verified isolation guarantees.
OS process visibility, sandbox read restrictions, key custody and CLI permission
matching on each target installation are **to verify** before deployment.

## Threat model

Protect against accidental disclosure, prompt injection and an agent attempting
to read or export credentials. Trust the owner, runner, backend and approved
operation implementation. Root/administrator compromise and a compromised remote
service are outside the guarantee; lost laptops require encryption and key custody.

| Leak today | Required prevention |
|---|---|
| Chat, tool arguments/results and transcripts | Pass references only; never provide a read/reveal tool or start the agent with secrets in its environment. |
| Task bodies, SQLite history and the `tasks/` mirror | Store references only; filter new writes before persistence/export. Do not silently rewrite durable history. |
| Sheep screens, tmux scrollback/captures and log files | Capture secret-using command output inside the runner before any terminal or tool sees it. Filtering a later capture cannot undo disclosure. |
| Check output, inbox messages and reviewer feedback | Sanitize before storage/delivery, including exception paths; keep check processes free of ambient credentials. |
| Shell history, tracing and `ps` arguments | Owner enters values at a hidden prompt outside an agent/tmux capture session. No value arguments, shell interpolation, `set -x` or credential-bearing command lines. |
| Broad filesystem reads in sheep sandboxes | Keep ciphertext, unlock credentials and runner state outside agent access. Mode 600 protects against other users, not agents running as the owner. |
| Child environments, process inspection, dumps and files | Isolate the runner identity/processes; restrict descendants, filesystem writes and egress. Do not write decrypted `.env` files into worktrees. |

**Env injection alone cannot meet the goal.** A command receiving a secret can
print it, encode it, save it or send it away. Allowing arbitrary `python`, a shell,
or an agent-editable script defeats a command allow-list. A same-user agent may
also read backend unlock material or inspect processes. Choose a separate OS
identity or equivalently enforced isolation; exact Linux/WSL/macOS mechanisms are
**to verify**. Without that boundary, label the runner accidental-leak protection,
not protection from hostile agents. Production use waits for this decision.

## Proposed interface

```sh
# Owner's private terminal; value and confirmation never echo.
vault set api-staging
vault list
vault rm api-staging

# Agent sees only a reference, approved operation and sanitized result.
vault run api-staging -- /opt/vault/operations/api-status
```

`set` prompts for env variable names and values, with hidden value input and no
echo fallback when a private TTY is unavailable. Treat values as data; never source
an imported `.env` file as shell code. `list` returns names and safe metadata only;
`rm` confirms the reference, never displays its value. Management is owner-only.
Removal blocks future use; it does not revoke an upstream token or erase backups.

`run` resolves an approved executable and structured arguments without a shell,
checks authorization, retrieves the bundle, and injects its env vars into one
bounded child process tree. Use a minimal environment, fixed working directory,
timeout and output limit; kill descendants on exit/cancellation. Never substitute
values into argv. Trusted operation files and their dependencies must be outside
agent write access. Missing policy, locked backend, expired grant or unavailable
audit/redaction fails closed with a value-free error. No automatic plaintext fallback.

Return exit status and sanitized stdout/stderr only. Replace known values across
chunk boundaries on both streams before releasing output; test overlapping values,
Unicode, multiline values, truncation and failures. Retain enough bytes to avoid
releasing partial matches. No raw output files or debug dumps. Rotation must keep
redaction coverage for still-running commands. Exact matching cannot catch every
encoding, substring, file write or network leak; start with trusted operations
returning a small, explicitly safe result. Redaction is a second defence.

### Claude Code and Codex

- **Claude Code:** a skill teaches reference-only usage; an allowed Bash rule may
  invoke the fixed runner operation. Existing `runtimes/claude.py` shows Coban's
  Bash permission style, but exact standalone rule matching is **to verify**.
  Never allow arbitrary `vault *` management or treat the skill as enforcement.
- **Both:** prefer an MCP `run(secret_ref, operation, parameters)` tool once the
  CLI works. It invokes the same runner and returns only the safe result; expose
  no `get_secret`. Proposed registration shapes follow installed help:
  `claude mcp add vault -- /opt/vault/bin/vault mcp` and
  `codex mcp add vault -- /opt/vault/bin/vault mcp`. The vault binary, MCP tool and
  end-to-end authorization flow are **to verify** in an implementation spike.
- **Codex:** CLI execution can use the same fixed operation where permitted;
  MCP avoids widening filesystem/network sandbox access just to reach a backend.
  Neither transport grants extra network rights. An external runner must enforce
  the caller's approved restrictions itself; MCP placement is not a sandbox.

Never put credentials in MCP `--env`, headers, config, skills or the agent's parent
environment. A client-side stdio adapter may call an isolated broker, but must not
hold its decryption keys. CLI approval and MCP approval are usability gates;
runner authorization remains authoritative.

## Scoping and audit

Owner-controlled policy binds each reference to canonical project roots, agent
identities, explicit task/run grants, approved operations and permitted hosts.
Sheep get nothing by default; Çoban also needs a grant. Do not trust caller-supplied
`agent`, cwd or `COBAN_*` values as identity. Bind a short-lived capability to an
authenticated runner channel and operation; capability storage must be outside
other agents' access. Standalone sessions need an owner-issued session grant too.

Command rules match an immutable executable/operation and validated arguments,
not a string prefix. Host rules need enforced egress restrictions and constrained
URLs, redirects, proxies and DNS behavior; a hostname string in policy is not
enforcement. These mechanisms are **to verify** in the isolation spike. Keep
production writes separate from read grants and require explicit owner approval.

Audit allow/deny, reference/version, authenticated actor, project/task/run,
operation ID, timestamp, policy version and completion status. Record before
execution and after exit, marking interrupted requests on recovery. Never log
values, full argv, payloads or raw output; even names can be sensitive. Keep logs
outside agent writes; retention and stronger tamper evidence need owner agreement.
Expiry denies new runs; revocation cancels active grants where possible. Track
rotation due dates and notify using reference names only. A reminder does not
rotate or revoke a provider token; changing a secret requires provider-side action.

## Backends compared

All capability and platform entries in this table are **to verify**; no backend
was installed or tested. “Encrypted” assumes decryption keys are kept separately.

| Backend | Headless Bubi / cron | WSL / Linux / macOS | Setup cost | No plaintext at rest? |
|---|---|---|---|---|
| Files + age / sops | Possible with provisioned identity; an unattended local key weakens theft protection | Expected CLI route on all three | Low for age; more policy/config for sops | Encrypted files yes; original mode-600 `.env` files no. Avoid decrypted temp files; identity custody remains a problem. |
| `pass` | Depends on GPG unlock/agent lifetime; must fail instead of hanging for a prompt | Linux/WSL route; macOS packages expected | Medium: GPG, recipients, backup | Encrypted entries; private key protection and GPG-agent access determine effective protection. |
| OS keyring / libsecret | Locked desktop session or missing D-Bus may obstruct unattended access; headless behavior needs verification | libsecret on Linux; macOS needs a separate Keychain adapter; other host integrations need verification | Medium to high for headless use | Depends on keyring implementation/configuration; do not assume encrypted storage from the API alone. |
| 1Password CLI | Service-account route may suit automation; desktop unlock dependency otherwise | Expected CLI support on all three; desktop integration differs | Account, vault permissions and automation credential provisioning | Expected encrypted vault/cache; service-account credential must itself be protected. Licensing, scope and offline behavior need checking. |
| Bitwarden CLI | Unlock/session credential needed; unattended flow and timeout behavior need checking | Expected CLI support on all three | Account/server, unlock and session management | Expected encrypted vault/cache; session/master credentials and any exports require protection. |

Provisional first backend: age-encrypted bundles owned by the isolated runner,
using the age CLI rather than implementing cryptography. Proceed only after
proving unattended key custody, recovery and process isolation; otherwise prefer
an existing managed vault the owner already uses. Do not implement five adapters.

## Standalone, with a Coban adapter

Keep storage, authorization, execution, redaction and audit in the standalone
tool. It must work without Coban IDs, SQLite or tmux. Coban contributes trusted
run context and requests grants; it must never retrieve values.

Proposed `coban.yaml` config names the runner endpoint and project/operation
references only. Owner-only `coban secret set/list/rm` and `coban secret run`
wrappers call a `core/secrets/service.py` boundary; CLI and MCP remain thin.
Grant edits need owner approval, not editable task text. No schema/storage-format
change is approved by this exploration.

Defence in depth must reach `core/sheep/service.py` / `tmux.py` captures,
`core/review/service.py` check output, `core/tasks/service.py` and
`core/tasks/markdown.py` imports/exports, and `core/inbox/service.py` writes.
Use the runner's sanitizer without exporting its values to Coban; transport and
cost are **to verify**. Sanitize before persistence and before CLI/MCP rendering.
Do not decrypt the whole vault just to screen arbitrary text. Unknown/preexisting
secrets remain undetectable; a suspected historical leak needs owner-led cleanup
and upstream revocation, preserving the existing history policy.

## Small implementation tasks, in order

Paths under `vault/` below are proposed standalone-repository files; Coban paths
are relative to `src/coban/`. Each stage requires tests before production use.

1. **Prove isolation and select backend.** Standalone `docs/threat-model.md`,
   `tests/test_isolation.py`: dummy credentials only; test same-user reads,
   process inspection, key custody, network denial and unattended restart on
   WSL/Linux, then macOS. **Risk:** claimed separation may be impossible with the
   chosen deployment; stop before building a misleading wrapper.
2. **Owner storage commands.** `vault/backend.py`, `vault/cli.py`,
   `tests/test_backend.py`: one backend, hidden input, atomic encrypted updates,
   metadata-only list, safe removal, locked/offline failure and recovery drill.
   **Risk:** key loss, plaintext remnants and inherited unlock credentials.
3. **Authorized runner and safe results.** `vault/policy.py`, `vault/runner.py`,
   `vault/redaction.py`, `vault/audit.py`, matching tests: deny-by-default grants,
   immutable operations, host enforcement, minimal env, bounded descendants,
   sanitizer and audit failure tests. **Risk:** bypass via mutable code, arguments,
   encoded output, process inheritance or egress.
4. **Standalone agent adapters.** `vault/mcp.py`, `skills/vault/SKILL.md`,
   `docs/agents.md`, `tests/test_mcp.py`: Claude and Codex dummy-secret smoke
   tests; inspect tool results, terminal output and transcripts for leaks.
   **Risk:** transport identity forgery or backend credentials reaching clients.
5. **Coban integration.** `core/secrets/service.py`, `config.py`, `cli.py`,
   `mcp_server.py`, `runtimes/`, `prompt.py`, configuration/runtime docs and
   corresponding tests: wrappers, authenticated run context, explicit grants,
   no inherited credentials. **Risk:** compatibility and sandbox bypass;
   approve any config/API change separately.
6. **Coban capture and lifecycle coverage.** Services named above plus
   `tests/test_sheep.py`, `test_review.py`, `test_tasks_md.py`, `test_inbox.py`,
   and `core/bubi.py` / `tests/test_bubi.py` for expiry/rotation reminders.
   Test failures, restart, rotation, task mirrors and screen captures with dummy
   secrets. **Risk:** sanitizing too late, history loss or leaking through a
   secondary output path. Keep old durable history intact.

## Questions for the owner

- Is the required boundary accidental disclosure, or hostile same-user agents?
  Accept a separate runner identity/VM and restricted operations for the latter?
- Which managed vault/subscription already exists, and must macOS work at launch?
- May Bubi run unattended after reboot, and where should its unlock key live?
- Which staging operations are first? Who approves prod grants and writes?
- What audit retention, backup/recovery and rotation cadence are acceptable?
- Should safe results be structured fields only, or is redacted command output
  acceptable given the encoding and substring limits?
