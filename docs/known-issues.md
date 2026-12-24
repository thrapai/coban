# Known issues

These are workarounds for issues you may see in the early preview.

## Bubi says a command scrolled off screen

Long or multi-line commands can make Bubi report that “the command scrolled off
screen.” Ask Çoban to peek at the sheep and answer the prompt.

## Checks end with “exited twice without a result”

Reinstalling Coban or restarting Bubi while project checks run can end the checks
early. Resubmit or retry the task.

## Setup commands fail in a sheep sandbox

A task setup command such as `uv sync --locked` can fail because sheep sandboxes have
no network access. Ask Çoban to run the setup command on the host in the worktree.

## `coban status` shows a working Codex sheep as idle

The status display can be stale for Codex sheep. Check the sheep's session before
assuming it stopped.

## Antigravity menus or worktrees are wrong

Some Antigravity file-edit and survey menus are not detected, and an Antigravity
sheep may work in the wrong worktree path. Check its path and changes before review.

## Owner questions with grouped choices

An owner question with several grouped choices is rejected if more than one question
has a recommended option. Mark one option as recommended and put the other
recommendations in the question text, or send separate asks.
