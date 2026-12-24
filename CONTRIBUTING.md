# Contributing

Thank you for helping improve Coban. Keep changes focused.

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

1. Fork `https://github.com/thrapai/coban` on GitHub, then clone your fork.
2. Add the upstream repository and enter the clone:

   ```sh
   git remote add upstream https://github.com/thrapai/coban.git
   cd coban
   ```

3. Install Coban from the clone and register it in a Coban workspace:

   ```sh
   uv tool install --reinstall .
   cd ~/coban-ws
   coban project add ~/src/coban
   ```

4. Read the [development guide](docs/development.md) and [AGENTS.md](AGENTS.md).
5. Sync your clone, then create a branch from `master`:

   ```sh
   git pull upstream master
   git switch -c docs/my-change
   ```

6. Keep each pull request to one concern. Use a Conventional Commit title, such as
   `docs(readme): clarify setup`.
7. Run the checks in the [development guide](docs/development.md#checks) before
   pushing.

Push the branch to your fork, then open a
pull request against `thrapai/coban`'s `master`; never push to `master`.

When you need to catch up later, run `git pull upstream master`, resolve any
conflicts, and push the updated branch to your fork.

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
