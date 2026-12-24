"""Registering, cloning and syncing projects."""

from __future__ import annotations

from pathlib import Path

from ruamel.yaml.comments import CommentedMap

from coban import gitops
from coban.config import ConfigError, ProjectDef
from coban.core.context import Ctx
from coban.core.errors import UserInputError
from coban.core.tasks.service import TaskService
from coban.locks import file_lock
from coban.runtimes import Runtime, get_runtime, runtime_names
from coban.store import tid


class ProjectService:
    """Resolve project sources and manage registered checkouts."""

    @staticmethod
    def _runtimes(ctx: Ctx) -> list[Runtime]:
        if ctx.cfg.profiles or "profiles" in ctx.cfg.model_fields_set:
            names = {profile.runtime for profile in ctx.cfg.profiles.values()}
        else:
            names = {agent.runtime for agent in ctx.ws.agents().values()}
        return [get_runtime(name, ctx.cfg) for name in sorted(names & runtime_names(ctx.cfg))]

    @staticmethod
    def trust_warnings(ctx: Ctx, projects: list[ProjectDef] | None = None) -> list[str]:
        """Check registered checkouts for pending folder trust without writing settings."""
        return [warning for runtime in ProjectService._runtimes(ctx)
                for project in (ctx.cfg.projects if projects is None else projects)
                if (warning := runtime.folder_trust_warning(ctx.ws.project_path(project)))]

    @staticmethod
    def _default_branch(repo: Path) -> str:
        ref = gitops.git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
        if ref:
            return ref.split("/", 1)[1]
        return gitops.current_branch(repo)

    @staticmethod
    def name_from_url(url: str) -> str:
        """Infer a project name from HTTPS, SSH or scp-style repository URLs."""
        return url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git").rsplit(":", 1)[-1]

    @staticmethod
    def add(
        ctx: Ctx, name: str | None = None, url: str | None = None, path: str | None = None,
        target: str | None = None, checks: list[str] | None = None,
        *, source: str | None = None, trust_messages: list[str] | None = None,
    ) -> ProjectDef:
        """Register a checkout, resolving source as an existing path or a URL when given."""
        if source is not None:
            is_path = Path(source).expanduser().exists()
            url, path = (None, source) if is_path else (source, None)
        if not url and not path:
            raise ConfigError("give a git url to clone or a local path")
        name = name or (
            ProjectService.name_from_url(url) if url else Path(path or "").resolve().name
        )
        if any(p.name == name for p in ctx.cfg.projects):
            raise ConfigError(f"project {name!r} already registered")
        proj = ProjectDef(name=name, url=url, path=str(Path(path).expanduser().resolve()) if path
                          else None, checks=checks or [])
        repo = ctx.ws.project_path(proj)
        if not gitops.is_repo(repo):
            if not url:
                raise ConfigError(f"{repo} is not a git repository")
            gitops.clone(url, repo)
        if not url:
            proj.url = gitops.git(repo, "remote", "get-url", "origin", check=False) or None
        proj.target = target or ProjectService._default_branch(repo)
        gitops.add_exclude(repo, [".coban-*"])

        def edit(data: CommentedMap) -> None:
            data.setdefault("projects", [])
            if data["projects"] is None:
                data["projects"] = []
            data["projects"].append(
                {k: v for k, v in proj.model_dump().items() if v not in (None, [])})

        ctx.ws.edit_config(edit)
        ctx.store.event("project.added", name=name, path=str(repo))
        folders = (repo.resolve(),)
        worktrees = ctx.ws.worktrees_dir.resolve()
        project_worktrees = (worktrees / proj.name).resolve()
        if worktrees in project_worktrees.parents and project_worktrees not in folders:
            folders += (project_worktrees,)
        for runtime in ProjectService._runtimes(ctx):
            try:
                message = runtime.ensure_folder_trust(folders)
            except UserInputError as exc:
                message = str(exc)
            if message and trust_messages is not None:
                trust_messages.append(message)
        return proj

    @staticmethod
    def remove(ctx: Ctx, name: str) -> None:
        """Unregister a project only after its open tasks have been resolved."""
        ctx.cfg.project(name)
        active = TaskService.open_tasks(ctx.store, project=name)
        if active:
            raise ConfigError(f"{name} has {len(active)} open task(s); cancel or finish them first")

        def edit(data: CommentedMap) -> None:
            data["projects"] = [p for p in data.get("projects") or [] if p.get("name") != name]

        ctx.ws.edit_config(edit)

    @staticmethod
    def finish(ctx: Ctx, name: str, force: bool = False) -> str:
        """Verify a feature landed, clean up its local branch and reset the target."""
        project = ctx.cfg.project(name)
        active = [task for task in TaskService.open_tasks(ctx.store, project=name)
                  if task.status not in ("draft", "failed")]
        if active:
            task_ids = ", ".join(tid(task.id) for task in active)
            raise ConfigError(f"{name} has {len(active)} active task(s): {task_ids}; finish or cancel them first")
        repo = ctx.ws.project_path(project)
        if not gitops.is_clean(repo, untracked=True):
            raise ConfigError(f"{name} checkout is dirty; commit or stash changes first")
        gitops.git(repo, "fetch", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*")
        head = gitops.git(repo, "ls-remote", "--symref", "origin", "HEAD")
        default = next((line.split("\t")[0].removeprefix("ref: refs/heads/")
                        for line in head.splitlines() if line.startswith("ref: refs/heads/")), None)
        if not default:
            raise ConfigError(f"{name}: cannot determine origin's default branch from HEAD")
        target = project.target
        if target == default:
            raise ConfigError(f"{name} already targets the default branch {default}")
        gitops.git(repo, "check-ref-format", "--branch", target)
        gitops.git(repo, "check-ref-format", "--branch", default)
        tip = gitops.git(repo, "rev-parse", "--verify", f"refs/heads/{target}^{{commit}}")
        upstream = gitops.git(repo, "rev-parse", "--verify", f"refs/remotes/origin/{default}^{{commit}}")
        proof = "verification skipped (--force)"
        if not force:
            if gitops.ok(repo, "merge-base", "--is-ancestor", tip, upstream):
                proof = "ancestor"
            elif gitops.rev(repo, f"{tip}^{{tree}}") in gitops.git(
                repo, "log", "--format=%T", upstream,
            ).splitlines():
                proof = "tree match"
            elif not any(line.startswith("+") for line in
                         gitops.git(repo, "cherry", upstream, tip).splitlines()):
                proof = "all patches upstream"
            else:
                raise ConfigError(f"{name}: {target} has not landed in origin/{default}; "
                                  "use --force to skip verification")
        remote_exists = gitops.ok(repo, "show-ref", "--verify", f"refs/remotes/origin/{target}")

        def edit(data: CommentedMap) -> None:
            for registered in data.get("projects") or []:
                if registered.get("name") == name:
                    registered["target"] = default

        with file_lock(ctx.ws.state_dir / f"merge-{name}.lock"):
            gitops.git(repo, "switch", "--", default)
            gitops.git(repo, "pull", "--ff-only", "--no-rebase", "origin", default)
            gitops.git(repo, "branch", "-D", "--", target)
            ctx.ws.edit_config(edit)
        remote_status = "remote branch still exists" if remote_exists else "remote branch does not exist"
        return f"Finished {name}: {proof}; deleted local {target}, target reset to {default}; {remote_status}."

    @staticmethod
    def sync(ctx: Ctx) -> list[str]:
        """Clone missing projects, fetch the rest."""
        out: list[str] = []
        for p in ctx.cfg.projects:
            repo = ctx.ws.project_path(p)
            if gitops.is_repo(repo):
                fetched = p.url and gitops.ok(repo, "fetch", "--quiet", "origin")
                out.append(f"{p.name}: {'fetched' if fetched else 'ok'} ({repo})")
            elif p.url:
                gitops.clone(p.url, repo)
                out.append(f"{p.name}: cloned into {repo}")
            else:
                out.append(f"{p.name}: missing at {repo} and no url to clone from")
        return out
