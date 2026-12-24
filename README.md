<img alt="coban" src="docs/assets/coban-logo-tile.svg" width="320">

# Çoban

Early preview: expect rough edges. See [known issues](https://github.com/thrapai/coban/issues?q=is%3Aissue+is%3Aopen+label%3Aknown-issue).

Run coding agents in parallel from one Claude Code session, with a Git worktree for each task.

You talk to **Çoban**, the Claude Code session that plans and assigns work.
**Sheep** do the work, each on its own branch and in its own worktree.
**Bubi**, Çoban’s watchdog, nudges idle sheep and alerts you when a task needs attention.
In Albanian, *çoban* means herdsman.

## Requirements

- Linux or WSL2, Bash, Git, tmux, Python 3.11+, and uv.
- Claude Code on your PATH, signed in or configured with an API key.
- See the [getting started guide](docs/getting-started.md#requirements) for
  runtime details and optional tools.

CLI versions checked for this guide were Claude Code 2.1.337 and Codex 0.174.0.
Coban starts with local access. With an eligible Claude subscription, set
`remote_control.coban` to `true` in `coban.yaml` to enable Claude Remote Control
for Çoban. See [session settings](https://github.com/thrapai/coban/blob/master/docs/configuration.md#sessions-runtimes-and-panel).

## Quick start

```sh
uv tool install git+https://github.com/thrapai/coban
coban init ~/coban-ws
cd ~/coban-ws
coban up
coban doctor  # fix any FAIL before continuing
```

`coban init` creates a local Git workspace for your configuration, agents and
tasks and prints `Workspace ready at` with its path. `coban up` opens Çoban in
tmux and starts Bubi. On first launch, confirm that you trust your new workspace
and its Coban MCP server.

Give Çoban a local repository and a task to plan.

> Register my project at /path/to/my/repo. Draft a task to add a test for
> the health endpoint and show me the plan.

Tell Çoban to start the task when the plan looks right.

## How it works

```text
you → Çoban → task → sheep (worktree + branch) → project checks → reviewer → merge
        ↑                  │
        └── alerts ── Bubi ← questions
```

By default, tasks with overlapping file claims wait for each other. Coban
checks changes against those claims during review and before merging. New
Claude Code and Codex sheep use worktree-scoped permissions. Bubi can approve
a command prompt when the command matches permission rules and its visible
paths stay inside the checkout.

After a sheep submits a commit, Bubi runs any configured project checks and
starts the reviewer if they pass. Once review clears the task, you can ask
Çoban to merge it.

## Where next

- [Getting started](docs/getting-started.md) for installation, the first workspace and first task.
- [GitHub and gh](docs/github.md) for pull requests and safe GitHub CLI use.
- [Usage](https://github.com/thrapai/coban/blob/master/docs/usage.md) for projects,
  tasks, the [tmux side panel](https://github.com/thrapai/coban/blob/master/docs/panel.md)
  and [token usage](https://github.com/thrapai/coban/blob/master/docs/usage.md#token-usage).
- [Configuration](https://github.com/thrapai/coban/blob/master/docs/configuration.md) for agents, file claims and permission rules.
- [Runtimes](https://github.com/thrapai/coban/blob/master/docs/runtimes.md) for Claude Code, Codex and other CLIs.
- [Development](https://github.com/thrapai/coban/blob/master/docs/development.md) to contribute or run the checks.
- [Contributing](CONTRIBUTING.md) for the fork-based contribution flow.
- [Documentation index](https://github.com/thrapai/coban/blob/master/docs/README.md) to find a guide by task.

## Project status

Coban is an early-stage, single-maintainer project. Codex Remote Control is
experimental. Report bugs with `coban report bug` (or use [GitHub Issues](https://github.com/thrapai/coban/issues))
with your OS, CLI versions and steps to reproduce. See [known issues](https://github.com/thrapai/coban/issues?q=is%3Aissue+is%3Aopen+label%3Aknown-issue)
before filing a report.

## Safety and disclaimers

Coban starts AI coding agents that can run commands on your machine. Bubi can
auto-approve prompts that match your `prompts.approve` rules. Review those rules,
keep backups and commits, and use coban at your own risk.

You are responsible for following the terms of the AI providers whose accounts
you use, including Anthropic and OpenAI, and for using several agents at once.

See [SECURITY.md](https://github.com/thrapai/coban/blob/master/SECURITY.md) to report a vulnerability.

Licence: MIT, see [LICENSE](https://github.com/thrapai/coban/blob/master/LICENSE).
