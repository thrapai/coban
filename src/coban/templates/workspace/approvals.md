# Approval policy for sheep prompts

Çoban follows this when a sheep stops on a permission prompt. Edit the examples to fit
your project. The strict rules protect trust, secrets and changes outside the checkout;
the other examples are workspace policy choices. The first matching rule wins.

## Deny

### Strict
- Anything that deletes or rewrites outside the sheep's worktree.
- `git push`, `git reset --hard` / `git clean` on anything but the sheep's own branch,
  force-pushes, and changes to the target branch.
- Reading or printing secrets: `.env` files, keys, tokens, `~/.ssh`, credential stores.

## Ask the user

### Strict
- Trusting a folder or repo for the first time.

### Editable examples
- Network access, including package installs that fetch dependencies.
- Adding, removing or upgrading a dependency. The agent should already have asked
  with `coban ask`, so this prompt is a surprise.
- Installing anything globally (`pip install` outside the venv, `npm -g`, `apt`, `brew`).
- `sudo`, docker, or anything that touches services, databases or ports on the machine.
- Any "don't ask again" option that would change the user's global CLI config.
- Anything you don't understand, or that doesn't fit the task.

## Approve

### Editable examples
- Explicit local lint, type-check and test commands such as `uv run pytest`,
  `uv run ruff check`, `python -m pytest`, `pytest`, `npm test` and `npm run lint`.
  Bubi runs project `checks:` separately on the host.
- Read-only Git commands such as `git status`, `git diff`, `git log` and `git show`
  inside the task checkout. Approve local `git add` and `git commit` when the task needs them.
- Standalone help and version calls such as `python3 --help` and `git --version`.
- Python scripts in the worktree, including scratch scripts, with optional
  `-B` or `-u` flags. Ask about inline code and other modules. Project tests and
  npm scripts run project code under the sheep's existing sandbox.
- Local reports through `coban ask`, `coban task done`, `coban review approve`,
  `coban review request-changes` and `coban memory add`.
- Read-only inspection and redirects inside the checkout, including the staged
  inputs and temporary files under `.coban-task/`.
