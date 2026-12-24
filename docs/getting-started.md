# Getting started

This guide is for a new Coban user. In five minutes, you will have a workspace
running and a local project ready for its first task.

## Requirements

- Linux or WSL2, Bash, Git, tmux, Python 3.11 or newer, and uv.
- Claude Code (`claude`) on your PATH, signed in to Claude or configured with an
  API key. Sandboxed Claude Code sheep also need `bubblewrap` and `socat`.
- The CLI for each sheep runtime you use. Codex sheep need `codex` on your PATH,
  signed in with ChatGPT or configured with an OpenAI API key.
- An authenticated `gh` CLI and a GitHub `origin` remote only if you use GitHub
  PR mode. Local merge mode needs only a local Git checkout.

See [runtime setup](runtimes.md) for runtime-specific details and [GitHub and
gh](github.md) before enabling PR mode.

## Install and create a workspace

Install Coban from its GitHub repository, then create a workspace:

```sh
uv tool install git+https://github.com/thrapai/coban
coban init ~/coban-ws
cd ~/coban-ws
```

`coban init` creates a private Git workspace for your configuration, agents,
skills, memory and tasks. It prints the workspace path.

## Check the setup

```sh
coban doctor
```

Fix every `FAIL` before continuing. `WARN` entries may describe optional
features or trust that you still need to confirm.

## Start Coban

```sh
coban up
```

This opens Çoban, the Claude Code session you talk to, and starts Bubi in tmux.
On the first launch, Claude Code may ask whether you trust the workspace and its
Coban MCP server. Review the path, then confirm only if you created and trust
this workspace. A sheep runtime may ask you to trust a registered project later;
follow that runtime's prompt in the project checkout.

Use `coban up --detach` to leave it running without attaching to tmux. Use
`coban down` to stop Çoban and Bubi.

## Register your first project

From another terminal, register an existing local checkout:

```sh
cd ~/coban-ws
coban project add /path/to/your/repository --name my-project
coban project list
```

You can pass a Git URL instead; Coban clones it into the workspace's projects
directory.

## Create your first task

Ask Çoban to register a project, draft a task and show you the plan. For direct
CLI use:

```sh
coban task add my-project "Add a health endpoint test" --agent backend
coban task show T-1
coban dispatch T-1
```

Use the task ID printed by `coban task add` if it is not `T-1`. A new task is a
draft, so review it before dispatching. Çoban starts a sheep in its own branch
and Git worktree. Bubi runs configured checks, then starts review after the
sheep submits its commit.

## Where next

- [Usage](usage.md) for tasks, reviews, merges and the tmux panel.
- [GitHub and gh](github.md) for pull requests and safe GitHub CLI use.
- [Known issues](https://github.com/thrapai/coban/issues?q=is%3Aissue+is%3Aopen+label%3Aknown-issue) for current limitations.
- [Contributing](../CONTRIBUTING.md) for the fork-based contribution flow.
