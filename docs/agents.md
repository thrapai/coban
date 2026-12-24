# Agent files

Agent files in `agents/<name>.md` describe *who* a sheep is: its role, instructions,
skills, default file ownership and optional profile preference. Runtime choice, models
and effort levels live in [runtime profiles](configuration.md#runtime-profiles-and-defaults)
in `coban.yaml`. Edit or replace the bundled backend, frontend, QA and reviewer roles
for your project.

Most agents omit `profile` and inherit the workspace default for their role
(`defaults.worker`, `defaults.qa` or `defaults.reviewer`). Add a `profile:` hint
when one role prefers a different engine:

```markdown
---
description: Guides, API reference and release notes
role: worker
profile: fast
skills: [docs-style]
owns: ['docs/**']
---
Keep guides short, accurate and scannable.
```

Create starter roles with `coban agent add NAME [--role worker|qa|reviewer] [--profile P]`
and inspect resolved profiles with `coban agent list` and `coban profile list`.
`coban agent validate` checks every profile, default and agent reference.

Coban resolves each launch independently by role:

- **Worker:** task `--profile` → agent `profile` → `defaults.worker`.
- **QA:** task `--profile` → agent `profile` → `defaults.qa` → `defaults.worker`.
- **Reviewer:** task `--review-profile` → reviewer agent `profile` → `defaults.reviewer`.

Task `--profile` never spills over to the reviewer. Legacy agent frontmatter keys
(`runtime`, `model`, `models`, `effort`, `efforts`, `args`, `permission_mode`,
`remote_control`) remain accepted with validation warnings during the migration
window; run `coban migrate` to move them to `coban.yaml`. See
[agent fields](configuration.md#agents-agentsnamemd) and
[switching a task's profile](usage.md#switch-a-tasks-profile).

The bundled [`feature` workflow](../src/coban/templates/workspace/workflows/feature.yaml)
is also an editable example. Change its agents, steps and dependencies to match your
delivery process.
