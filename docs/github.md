# GitHub and gh

`gh` is optional. Coban uses it when a project uses `merge.strategy: pr` and
when `coban report` files feedback in the Coban GitHub repository. Sheep do not
need `gh`; Çoban or the host performs these GitHub actions.

## Install gh

Use the official GitHub CLI package source. On Debian or Ubuntu, follow the
[Linux apt instructions](https://github.com/cli/cli/blob/trunk/docs/install_linux.md#debian-ubuntu):
add GitHub's apt repository, then install `gh`:

```sh
(type -p wget >/dev/null || (sudo apt update && sudo apt install wget -y)) \
  && sudo mkdir -p -m 755 /etc/apt/keyrings \
  && out=$(mktemp) && wget -nv -O$out https://cli.github.com/packages/githubcli-archive-keyring.gpg \
  && cat $out | sudo tee /etc/apt/keyrings/githubcli-archive-keyring.gpg > /dev/null \
  && sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
  && sudo mkdir -p -m 755 /etc/apt/sources.list.d \
  && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" | sudo tee /etc/apt/sources.list.d/github-cli.list > /dev/null \
  && sudo apt update \
  && sudo apt install gh -y
```

Do not install the snap package for Coban's GitHub workflow.

On macOS:

```sh
brew install gh
```

Confirm the install:

```sh
gh --version
```

## Authenticate

```sh
gh auth login
gh auth setup-git
gh auth status
```

`gh auth login` opens GitHub's login flow. Choose the Git protocol you use for
your repository. `gh auth setup-git` configures Git to use `gh` as its credential
helper for authenticated hosts.

## What Coban uses gh for

- With `merge.strategy: pr`, `coban merge` pushes the task branch and opens a
  pull request on the project's `origin` remote.
- `coban report bug`, `coban report feature` and `coban report question` can
  continue to GitHub to file feedback after showing you the draft. Without a
  signed-in `gh`, Coban gives you a link to a prefilled GitHub form instead.

Local merge mode does not need `gh`.

## Use gh carefully

`gh` acts as your GitHub account on every repository that account can reach.
Treat commands that push, open, edit or close remote objects as write actions.

- Do not add a blanket allow rule for `gh` in Claude Code.
- Read each `gh` command before you approve it, including commands proposed by
  an agent.
- Ask Çoban to confirm every `gh` command and show the text it will post before
  it runs.
- Read-only commands such as `gh auth status`, `gh repo view` and `gh pr view`
  are the safer commands to allow, but still check their target repository.

Keep GitHub PR mode off until you have authenticated intentionally and reviewed
your approval rules. See [permission prompts](configuration.md#sheep-permission-prompts).
