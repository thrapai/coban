# Scratch inputs

- `inbox/` is the owner's drop folder. Cleanup leaves it alone.
- `sheep/T-<id>/` holds files Çoban attaches to a task. Coban copies them to the
  sheep's worktree at launch. `coban scratch clean` removes folders for merged
  or cancelled tasks after confirmation.

Use `coban scratch` to see files in both folders. The cleanup age applies to
older loose scratch files.

Secrets belong outside the workspace, for example in `~/.config/coban/secrets/`
with mode 600.
