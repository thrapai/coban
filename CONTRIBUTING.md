# Contributing

Thank you for helping improve Coban. Keep changes focused and generic so they work
for users outside your own projects.

## Report a problem or idea

Use one of these commands to report feedback from a Coban workspace:

```sh
coban report bug
coban report feature
coban report question
```

You can also use the [bug](.github/ISSUE_TEMPLATE/bug.yml) or
[feature](.github/ISSUE_TEMPLATE/feature.yml) issue template. Do not include API
keys, tokens, private workspace contents or full agent prompts.

## Propose a change

1. Read the [development guide](docs/development.md) and [AGENTS.md](AGENTS.md).
2. Branch from `master`.
3. Keep each pull request to one concern. Use a Conventional Commit title, such as
   `docs(readme): clarify setup`.
4. Run the checks in the [development guide](docs/development.md#checks) before
   pushing.

Coban must stay generic. Do not put names from your projects, paths or employers in
code, tests, docs or commit messages. Push your branch and open a pull request; never
push to `master`.

## Develop Coban with Coban

Use a Coban workspace to work on Coban itself:

```sh
git clone https://github.com/thrapai/coban.git ~/src/coban
uv tool install --reinstall ~/src/coban
cd ~/coban-ws
coban project add ~/src/coban
```

Ask Çoban for Coban changes like any other project. After a task merges, update the
clone's `master` if the change landed through a GitHub pull request. Then reinstall
from the clone and restart Bubi:

```sh
cd ~/src/coban
git pull --ff-only origin master
uv tool install --reinstall ~/src/coban
cd ~/coban-ws
coban up --restart
```

When `coban status` says new MCP tools are available, reconnect `/mcp` in Claude Code.
