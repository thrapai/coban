---
name: git-hygiene
description: How to commit work in a Çoban worktree - message format, commit size, what never to commit. Read before your first commit.
---
# Git hygiene

## Messages
- Follow the repository's commit style. Check `CONTRIBUTING.md`, `AGENTS.md`, or recent
  history when the project documents a format.
- Conventional Commits are one common example: `type(scope): message`, such as
  `feat(runs): add retry endpoint`. A scope may be required by the repository, but it is
  not required here.
  `!` marks a breaking change: `feat(api)!: drop v1 routes`.
- If the repository has no commit convention, use an imperative subject, lower case after
  the colon, no trailing period and fewer than 72 characters.
- Add a body only when the why isn't obvious from the subject.
- Follow the repository's policy for AI disclosure and attribution.
- The project's `AGENTS.md` wins if it defines another format.

## Commits
- Small, logical steps: each commit builds and passes tests on its own.
- Keep tests with the code they cover, in the same commit.
- Never commit secrets, `.env`, build output or editor files.
- Before `coban task done`: `git status` must be clean.
