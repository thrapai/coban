# Troubleshooting

Run `coban doctor` from the directory where you plan to run Coban. It checks the
host and, when it finds a workspace, checks its definitions and project
checkouts. Follow the command and instructions under each failure, then run
doctor again. Doctor leaves repairs and trust decisions to you.

```sh
coban doctor
coban doctor --json
```

JSON has three arrays named `ok`, `warn` and `fail`. Entries have a check name,
message and a repair command when one applies. The CLI exits with status 1 when
`fail` contains an entry. Çoban can run the same checks through the `doctor` MCP
tool.

## Host checks

| Check | Why it matters | How to fix it |
| --- | --- | --- |
| tmux | Çoban, Bubi and sheep run in tmux panes. | Install tmux with your package manager and run `tmux -V`. |
| Git | Coban uses Git commits and worktrees. | Install Git with your package manager. On macOS, `xcode-select --install` also provides Git. |
| Git commit identity | Git needs a name and email to create commits. | Run the printed commands and enter your commit name and email. Coban checks registered checkouts when available. Set the global defaults for new repositories, or configure a registered checkout separately. |
| uv | Coban uses uv for installation and for projects that run their checks through uv. | Run the installer and reopen your shell so it picks up the new PATH. [uv installation](https://docs.astral.sh/uv/getting-started/installation/) |
| Linux tools | Confined Claude Code sheep need bubblewrap and socat. Qwen needs bubblewrap. Antigravity needs `unshare` from util-linux. | Install the missing package. If a namespace probe fails with the package installed, run the printed probe to see the OS error. Ask the host administrator to enable the required namespaces under the host's sandbox policy, or run Coban on a Linux or WSL2 host that supports them. |
| WSL | Doctor reports WSL2 as OK when the workspace and project paths are in the Linux filesystem. It warns when either uses a Windows drive mount such as `/mnt/c`, which can cause permission and performance problems. | Run `wsl.exe --list --verbose` to verify your distribution uses WSL2. Install the Linux versions of the tools inside that distribution and keep the workspace and projects under its Linux home directory. |

Doctor skips Linux-specific sandbox probes on macOS.

## Runtime checks

Doctor always checks Claude Code because it runs Çoban. In a workspace it also
checks runtimes declared by profiles or selected by agents. Qwen is optional.
For a YAML runtime that declares a `binary`, doctor checks that the binary is on
PATH. Runtime login checks look for locally visible credentials or ask the CLI
for login status. A warning means doctor could not verify the credentials.
Use the runtime's login command if you still need to sign in.

| Runtime | Why it matters | How to fix it |
| --- | --- | --- |
| Claude Code | Çoban needs a working, authenticated `claude` CLI. | Install Claude Code and run `claude auth login`, or configure an Anthropic API key. Coban stages its own sheep hooks. [Claude Code setup](https://code.claude.com/docs/en/setup) |
| Codex | Codex sheep need the `codex` CLI and credentials. Doctor uses `codex login status` and warns if you're signed out with an API key in the environment. | Run the installer and sign in with `codex login`. To sign in with an API key, run the command below the table. For sessions that use approval prompts, `coban setup codex --apply` adds optional global rules. Worktree-only sheep already have the permissions they need. [Codex CLI installation](https://github.com/openai/codex#installing-and-running-codex-cli) |
| Antigravity | Antigravity sheep need `agy` 1.5.27 or newer and an account or provider credentials. Their launch requires an empty MCP configuration and no inherited plugins. | Install or update `agy` and run `agy login`. Remove global MCP entries from the file doctor points to and move aside any inherited plugin directories it reports. [Antigravity CLI setup](https://antigravity.google/docs/getting-started/?app=antigravity&tab=cli) |
| Qwen Code | Qwen sheep need `qwen` 0.30.3 or newer and a configured provider. | Install `@qwen-code/qwen-code` with npm. Run `qwen` and use `/auth`, or check the provider arguments in your Qwen profile. [Qwen authentication](https://github.com/QwenLM/qwen-code/blob/main/docs/users/configuration/auth.md) |

This command registers an exported API key with Codex.

```sh
printenv OPENAI_API_KEY | codex login --with-api-key
```

Use `CODEX_API_KEY` in the command if that's where you keep your key.

See [runtime setup](runtimes.md) for profile examples and launch requirements.

## Workspace checks

| Check | Why it matters | How to fix it |
| --- | --- | --- |
| Workspace discovery and `coban.yaml` | Coban needs a valid workspace configuration to start tasks. | Run doctor inside the workspace or set `COBAN_WORKSPACE` to its root. If the file is invalid, open the printed file and correct the reported YAML or schema error. |
| Agents and definitions | Agent frontmatter, profiles, skill references and workflows determine how sheep launch. | Edit the reported definitions. Run `coban agent validate` for additional workspace and migration diagnostics. |
| Reviewer | Workspaces need at least one agent with `role: reviewer`. | Run `coban agent add reviewer --role reviewer` from the workspace, using the configured reviewer name. If that agent already exists, set its frontmatter role to `reviewer`. |
| Project path and Git checkout | Coban needs the root of a working checkout to create task worktrees. | Point the project's `path` at an existing checkout. If the checkout has a working tree but `core.bare=true`, use the printed Git command to set it to false. For an actual bare repository, create a working clone and register that checkout. |
| Folder trust | Claude Code, Codex, Antigravity and Qwen with folder trust enabled can record trust decisions that affect later launches. | Open the runtime in the printed project directory. Accept the trust prompt only if you trust that checkout. In Qwen, use `/permissions` to revisit the decision. |
