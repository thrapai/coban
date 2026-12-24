"""Idempotent workspace migration from legacy runtime fields to named profiles."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from coban.config import (
    DEFAULT_EFFORTS,
    LEGACY_AGENT_FIELDS,
    AgentDef,
    ConfigError,
    DefaultsDef,
    Effort,
    ProfileDef,
    WorkspaceConfig,
)
from coban.core.agents.service import AgentService
from coban.core.context import Ctx
from coban.core.profiles.service import ProfileService
from coban.core.tasks.service import TaskService
from coban.runtimes import runtime_names, runtime_supported_efforts
from coban.store import Rec, tid
from coban.workspace import CONFIG_FILE, load_roundtrip_yaml

_DEFAULT_PERMISSION_MODE = "acceptEdits"


@dataclass(frozen=True)
class ProfileMigration:
    """Planned or applied changes from migrating a workspace to runtime profiles."""

    changed: bool
    changes: tuple[str, ...]
    config_changed: bool = False
    agents_updated: tuple[str, ...] = ()
    tasks_updated: tuple[int, ...] = ()

    @property
    def summary(self) -> str | None:
        """Return a one-line summary for `coban up`, or None when nothing changed."""
        if not self.changed:
            return None
        parts: list[str] = []
        if self.config_changed:
            parts.append(CONFIG_FILE)
        if self.agents_updated:
            count = len(self.agents_updated)
            parts.append(f"{count} agent" if count == 1 else f"{count} agents")
        if self.tasks_updated:
            count = len(self.tasks_updated)
            parts.append(f"{count} task mirror" if count == 1 else f"{count} task mirrors")
        return f"Migrated workspace to profiles: {', '.join(parts)}"


@dataclass(frozen=True)
class _ProfileSpec:
    runtime: str
    model: str | None = None
    effort: Effort | None = None
    efforts: tuple[Effort, ...] | None = None
    args: tuple[str, ...] = ()
    permission_mode: str | None = None
    remote_control: bool | None = None

    def to_yaml_map(self) -> CommentedMap:
        entry = CommentedMap()
        entry["runtime"] = self.runtime
        if self.model is not None:
            entry["model"] = self.model
        if self.effort is not None:
            entry["effort"] = self.effort
        if self.efforts is not None:
            seq = CommentedSeq(self.efforts)
            seq.fa.set_flow_style()
            entry["efforts"] = seq
        if self.args:
            seq = CommentedSeq(self.args)
            seq.fa.set_flow_style()
            entry["args"] = seq
        if self.permission_mode is not None:
            entry["permission_mode"] = self.permission_mode
        if self.remote_control is not None:
            entry["remote_control"] = self.remote_control
        return entry


@dataclass(frozen=True)
class _MigrationPlan:
    result: ProfileMigration
    profiles: dict[str, _ProfileSpec]
    defaults_worker: str
    defaults_qa: str | None
    defaults_reviewer: str
    write_config: bool
    agent_rewrites: dict[Path, str]
    task_updates: dict[int, dict[str, str | None]]


def _default_efforts_for(runtime: str, cfg: WorkspaceConfig) -> tuple[Effort, ...]:
    supported = runtime_supported_efforts(runtime, cfg)
    if supported is None:
        return DEFAULT_EFFORTS
    return tuple(level for level in DEFAULT_EFFORTS if level in supported)


def _spec_from_profile(profile: ProfileDef, cfg: WorkspaceConfig) -> _ProfileSpec:
    default_efforts = _default_efforts_for(profile.runtime, cfg)
    efforts = (
        None
        if profile.efforts is None or tuple(profile.efforts) == default_efforts
        else tuple(profile.efforts)
    )
    permission_mode = (
        None
        if profile.permission_mode is None or profile.permission_mode == _DEFAULT_PERMISSION_MODE
        else profile.permission_mode
    )
    return _ProfileSpec(
        runtime=profile.runtime,
        model=profile.model,
        effort=profile.effort,
        efforts=efforts,
        args=tuple(profile.args),
        permission_mode=permission_mode,
        remote_control=profile.remote_control,
    )


def _spec_from_agent(ctx: Ctx, agent: AgentDef | None, *, runtime: str | None = None) -> _ProfileSpec:
    resolved_runtime = runtime if runtime is not None else (agent.runtime if agent is not None else "codex")
    if agent is None:
        return _ProfileSpec(runtime=resolved_runtime, model=ctx.cfg.models.get(resolved_runtime))
    model = AgentService.model_for(ctx, agent, resolved_runtime)
    default_efforts = _default_efforts_for(resolved_runtime, ctx.cfg)
    effort = agent.effort
    raw_efforts = tuple(agent.efforts)
    if runtime is not None and runtime != agent.runtime:
        supported = runtime_supported_efforts(resolved_runtime, ctx.cfg)
        if supported is not None:
            raw_efforts = tuple(level for level in raw_efforts if level in supported)
            if effort is not None and effort not in supported:
                effort = None
    efforts: tuple[Effort, ...] | None = None
    if "efforts" in agent.model_fields_set and raw_efforts != default_efforts:
        efforts = raw_efforts
    permission_mode: str | None = None
    if "permission_mode" in agent.model_fields_set and agent.permission_mode != _DEFAULT_PERMISSION_MODE:
        permission_mode = agent.permission_mode
    remote_control = agent.remote_control if "remote_control" in agent.model_fields_set else None
    return _ProfileSpec(
        runtime=resolved_runtime,
        model=model,
        effort=effort,
        efforts=efforts,
        args=tuple(agent.args),
        permission_mode=permission_mode,
        remote_control=remote_control,
    )


def _load_raw_config(path: Path) -> CommentedMap:
    _, data = load_roundtrip_yaml(path.read_text())
    return data


def _has_legacy_fields(
    raw_cfg: CommentedMap,
    agents: dict[str, AgentDef],
    open_tasks: list[Rec],
) -> bool:
    if "models" in raw_cfg:
        return True
    if any(LEGACY_AGENT_FIELDS & agent.model_fields_set for agent in agents.values()):
        return True
    return any(
        task.get("runtime") is not None or task.get("review_runtime") is not None
        for task in open_tasks
    )


def _validate_inputs(
    cfg: WorkspaceConfig,
    agents: dict[str, AgentDef],
    open_tasks: list[Rec],
) -> None:
    known = runtime_names(cfg)
    for rt in cfg.models:
        if rt not in known:
            raise ConfigError(f"workspace models: unknown runtime {rt!r}")
    for agent in agents.values():
        mixed = sorted(LEGACY_AGENT_FIELDS & agent.model_fields_set)
        if agent.profile is not None and mixed:
            raise ConfigError(
                f"agent {agent.name}: cannot mix profile with legacy field(s): {', '.join(mixed)}"
            )
        if agent.profile is None and agent.runtime not in known:
            raise ConfigError(f"agent {agent.name}: unknown runtime {agent.runtime!r}")
    for task in open_tasks:
        for field in ("runtime", "review_runtime"):
            rt = task.get(field)
            if rt is not None and rt not in known:
                raise ConfigError(f"task {tid(task.id)}: unknown {field} {rt!r}")


def _unique_name(base: str, taken: set[str]) -> str:
    if base not in taken:
        return base
    index = 2
    while f"{base}-{index}" in taken:
        index += 1
    return f"{base}-{index}"


def _pick_role_default(
    role_profiles: list[tuple[str, str]],
    *,
    preferred_profile: str | None = None,
    preferred_runtime: str | None = None,
) -> str | None:
    if not role_profiles:
        return None
    counts = Counter(profile_name for _, profile_name in role_profiles)
    first_agent: dict[str, str] = {}
    for agent_name, profile_name in role_profiles:
        first_agent.setdefault(profile_name, agent_name)
    return min(
        counts,
        key=lambda name: (
            -counts[name],
            0 if preferred_profile is not None and name == preferred_profile else 1,
            0 if preferred_runtime is not None and name == preferred_runtime else 1,
            first_agent[name],
        ),
    )


def _rewrite_agent_text(
    text: str,
    *,
    drop_legacy: bool,
    profile_hint: str | None,
) -> str:
    if not text.startswith("---"):
        if profile_hint is None:
            return text
        return f"---\nprofile: {profile_hint}\n---\n\n{text}"

    opening, sep, rest = text.partition("\n")
    if not sep:
        return text

    if rest.startswith("---"):
        fm_text = ""
        tail = rest[3:]
    else:
        fm_text, closing_sep, tail = rest.partition("\n---")
        if not closing_sep:
            return text

    yml, meta = load_roundtrip_yaml(fm_text)

    insert_at: int | None = None
    keys_list = list(meta.keys())
    if drop_legacy:
        for idx, key in enumerate(keys_list):
            if key in LEGACY_AGENT_FIELDS:
                insert_at = idx
                break
        for key in list(meta.keys()):
            if key in LEGACY_AGENT_FIELDS:
                del meta[key]

    if profile_hint is not None:
        if "profile" in meta:
            meta["profile"] = profile_hint
        else:
            if insert_at is None:
                if "role" in meta:
                    insert_at = list(meta.keys()).index("role") + 1
                elif "description" in meta:
                    insert_at = list(meta.keys()).index("description") + 1
                else:
                    insert_at = len(meta)
            insert_at = min(insert_at, len(meta))
            meta.insert(insert_at, "profile", profile_hint)

    if not meta:
        return f"{opening}\n---{tail}"

    buf = StringIO()
    yml.dump(meta, buf)
    dumped = buf.getvalue()
    if not dumped.endswith("\n"):
        dumped += "\n"
    return f"{opening}\n{dumped}---{tail}"


def _validate_planned_profiles(
    cfg: WorkspaceConfig,
    profiles: dict[str, _ProfileSpec],
    defaults_worker: str,
    defaults_qa: str | None,
    defaults_reviewer: str,
) -> None:
    try:
        planned_profiles = {
            name: ProfileDef(
                runtime=spec.runtime,
                model=spec.model,
                effort=spec.effort,
                efforts=list(spec.efforts) if spec.efforts is not None else None,
                args=list(spec.args),
                permission_mode=spec.permission_mode,
                remote_control=spec.remote_control,
            )
            for name, spec in profiles.items()
        }
        planned_cfg = cfg.model_copy(
            update={
                "profiles": planned_profiles,
                "defaults": DefaultsDef(
                    worker=defaults_worker,
                    qa=defaults_qa,
                    reviewer=defaults_reviewer,
                ),
            }
        )
    except ValidationError as exc:
        raise ConfigError(str(exc)) from exc
    validation = ProfileService.validate(planned_cfg)
    if validation.errors:
        raise ConfigError("; ".join(validation.errors))


def _plan_migration(ctx: Ctx, *, auto: bool = False) -> _MigrationPlan:
    config_path = ctx.ws.root / CONFIG_FILE
    raw_cfg = _load_raw_config(config_path)
    has_profiles_key = "profiles" in raw_cfg
    cfg = ctx.cfg
    agents = ctx.ws.agents()
    open_tasks = TaskService.open_tasks(ctx.store)

    has_legacy = _has_legacy_fields(raw_cfg, agents, open_tasks)
    if (has_profiles_key or not has_legacy) if auto else (has_profiles_key and not has_legacy):
        return _MigrationPlan(
            result=ProfileMigration(changed=False, changes=()),
            profiles={},
            defaults_worker=cfg.defaults.worker,
            defaults_qa=cfg.defaults.qa,
            defaults_reviewer=cfg.defaults.reviewer,
            write_config=False,
            agent_rewrites={},
            task_updates={},
        )

    _validate_inputs(cfg, agents, open_tasks)

    # Start with any already-declared profiles so partial migrations preserve them.
    profiles: dict[str, _ProfileSpec] = {
        name: _spec_from_profile(defn, cfg) for name, defn in cfg.profiles.items()
    }
    spec_to_name: dict[_ProfileSpec, str] = {}
    for name, spec in profiles.items():
        if spec not in spec_to_name or name == spec.runtime:
            spec_to_name[spec] = name

    # Collect specs for all agents without an explicit profile:.
    agent_specs: dict[str, _ProfileSpec] = {}
    spec_agents: dict[_ProfileSpec, list[str]] = {}
    for name, agent in agents.items():
        if agent.profile is not None:
            continue
        spec = _spec_from_agent(ctx, agent)
        agent_specs[name] = spec
        spec_agents.setdefault(spec, []).append(name)

    # Collect workspace-level runtime specs needed for cfg.models.
    workspace_specs: dict[str, _ProfileSpec] = {}
    for rt, model in cfg.models.items():
        rt_specs = [spec for spec in spec_agents if spec.runtime == rt]
        if not any(spec.model == model for spec in rt_specs):
            workspace_specs[rt] = _ProfileSpec(runtime=rt, model=model)

    # Collect specs for open-task runtime overrides, including legacy reviewer spillover.
    task_worker_specs: dict[int, _ProfileSpec] = {}
    task_reviewer_specs: dict[int, _ProfileSpec] = {}
    task_override_specs: list[_ProfileSpec] = []
    for task in open_tasks:
        worker_agent = agents.get(task.agent) if task.agent else None
        reviewer_name = TaskService.resolve_reviewer(worker_agent, cfg.review)
        reviewer_agent = agents.get(reviewer_name) if reviewer_name else None
        task_rt = task.get("runtime")
        task_profile = task.get("profile")
        rev_rt = task.get("review_runtime")
        rev_profile = task.get("review_profile")

        if task_rt is not None and task_profile is None:
            spec = _spec_from_agent(ctx, worker_agent, runtime=task_rt)
            task_worker_specs[task.id] = spec
            task_override_specs.append(spec)

        effective_rev_rt = (
            rev_rt
            if rev_rt is not None
            else (
                task_rt
                if cfg.review.enabled
                and reviewer_name is not None
                and rev_profile is None
                and task_profile is None
                else None
            )
        )
        if effective_rev_rt is not None and rev_profile is None:
            spec = _spec_from_agent(ctx, reviewer_agent, runtime=effective_rev_rt)
            task_reviewer_specs[task.id] = spec
            task_override_specs.append(spec)

    # Group all newly discovered specs by runtime and assign deterministic names.
    specs_by_runtime: dict[str, list[_ProfileSpec]] = {}
    for spec in (*workspace_specs.values(), *spec_agents, *task_override_specs):
        if spec in spec_to_name:
            continue
        specs_by_runtime.setdefault(spec.runtime, [])
        if spec not in specs_by_runtime[spec.runtime]:
            specs_by_runtime[spec.runtime].append(spec)

    taken = set(profiles)
    for rt, candidates in specs_by_runtime.items():
        primary: _ProfileSpec | None = None
        if rt not in taken:
            ws_spec = workspace_specs.get(rt)
            if ws_spec is not None and ws_spec in candidates and not any(
                spec.model == ws_spec.model for spec in candidates if spec in spec_agents
            ):
                primary = ws_spec
            else:
                def _primary_rank(spec: _ProfileSpec, runtime: str = rt) -> tuple[int, int, int, int, int, str]:
                    used_by = spec_agents.get(spec, [])
                    matches_ws_model = int(runtime in cfg.models and spec.model == cfg.models[runtime])
                    is_role_home = int(
                        (runtime == "claude" and cfg.review.reviewer in used_by)
                        or (runtime != "claude" and any(agents[a].role != "reviewer" for a in used_by))
                    )
                    is_ws_only = int(not used_by)
                    has_extras = int(spec != _ProfileSpec(runtime=runtime, model=spec.model))
                    first_name = used_by[0] if used_by else ""
                    return (is_ws_only, -len(used_by), -matches_ws_model, -is_role_home, has_extras, first_name)

                primary = min(candidates, key=_primary_rank)
            profiles[rt] = primary
            spec_to_name[primary] = rt
            taken.add(rt)

        for spec in candidates:
            if spec == primary:
                continue
            used_by = spec_agents.get(spec, [])
            if used_by:
                hint = used_by[0]
                base = f"{rt}-2" if hint == rt else f"{rt}-{hint}"
            else:
                base = f"{rt}-task"
            chosen = _unique_name(base, taken)
            profiles[chosen] = spec
            spec_to_name[spec] = chosen
            taken.add(chosen)

    # Resolve each agent's target profile name.
    agent_profiles: dict[str, str] = {}
    for name, agent in agents.items():
        if agent.profile is not None:
            agent_profiles[name] = agent.profile
        else:
            agent_profiles[name] = spec_to_name[agent_specs[name]]

    # Determine role defaults.
    if has_profiles_key:
        defaults_worker = cfg.defaults.worker
        defaults_qa = cfg.defaults.qa
        defaults_reviewer = cfg.defaults.reviewer
    else:
        reviewer_agent_name = cfg.review.reviewer
        if reviewer_agent_name in agent_profiles:
            defaults_reviewer = agent_profiles[reviewer_agent_name]
        else:
            reviewer_choices = [
                (name, agent_profiles[name])
                for name, agent in agents.items()
                if agent.role == "reviewer"
            ]
            picked_reviewer = _pick_role_default(reviewer_choices, preferred_runtime="claude")
            if picked_reviewer is not None:
                defaults_reviewer = picked_reviewer
            else:
                defaults_reviewer = "claude"
                if "claude" not in profiles:
                    spec = _ProfileSpec(runtime="claude", model=cfg.models.get("claude"))
                    profiles["claude"] = spec
                    spec_to_name[spec] = "claude"

        worker_choices = [
            (name, agent_profiles[name])
            for name, agent in agents.items()
            if agent.role == "worker"
        ]
        picked_worker = _pick_role_default(worker_choices, preferred_runtime="codex")
        if picked_worker is not None:
            defaults_worker = picked_worker
        else:
            defaults_worker = "codex"
            if "codex" not in profiles:
                spec = _ProfileSpec(runtime="codex", model=cfg.models.get("codex"))
                profiles["codex"] = spec
                spec_to_name[spec] = "codex"

        qa_choices = [
            (name, agent_profiles[name])
            for name, agent in agents.items()
            if agent.role == "qa"
        ]
        picked_qa = _pick_role_default(
            qa_choices,
            preferred_profile=defaults_worker,
            preferred_runtime="codex",
        )
        defaults_qa = picked_qa if picked_qa is not None and picked_qa != defaults_worker else None

    _validate_planned_profiles(cfg, profiles, defaults_worker, defaults_qa, defaults_reviewer)

    # Plan open-task row/mirror migrations.
    task_updates: dict[int, dict[str, str | None]] = {}
    changes: list[str] = []
    for task in open_tasks:
        updates: dict[str, str | None] = {}
        if task.get("runtime") is not None:
            updates["profile"] = task.get("profile") or spec_to_name[task_worker_specs[task.id]]
            updates["runtime"] = None
        if task.get("review_runtime") is not None:
            updates["review_profile"] = task.get("review_profile") or spec_to_name[task_reviewer_specs[task.id]]
            updates["review_runtime"] = None
        elif task.id in task_reviewer_specs:
            updates["review_profile"] = spec_to_name[task_reviewer_specs[task.id]]
        if updates:
            task_updates[task.id] = updates

    # Plan coban.yaml changes.
    existing_profile_specs = {
        name: _spec_from_profile(defn, cfg) for name, defn in cfg.profiles.items()
    }
    write_config = (
        not has_profiles_key
        or "models" in raw_cfg
        or profiles != existing_profile_specs
    )
    if write_config:
        added_names = [name for name in profiles if name not in existing_profile_specs]
        desc_parts: list[str] = []
        if not has_profiles_key:
            desc_parts.append(f"add profiles ({', '.join(profiles)}) and defaults")
        elif added_names:
            desc_parts.append(f"add profiles ({', '.join(added_names)})")
        if "models" in raw_cfg:
            desc_parts.append("remove legacy models:")
        changes.append(f"{CONFIG_FILE}: {', '.join(desc_parts) or 'update profiles/defaults'}")

    # Plan agents/*.md rewrites.
    agent_rewrites: dict[Path, str] = {}
    agents_updated: list[str] = []
    for name, agent in agents.items():
        if agent.profile is not None:
            continue
        has_agent_legacy = bool(LEGACY_AGENT_FIELDS & agent.model_fields_set)
        if agent.role == "reviewer":
            role_default = defaults_reviewer
        elif agent.role == "qa":
            role_default = defaults_qa or defaults_worker
        else:
            role_default = defaults_worker
        target_profile = agent_profiles[name]
        profile_hint = target_profile if target_profile != role_default else None
        if not has_agent_legacy and profile_hint is None:
            continue
        path = Path(agent.path)
        original = path.read_text()
        rewritten = _rewrite_agent_text(
            original,
            drop_legacy=has_agent_legacy,
            profile_hint=profile_hint,
        )
        if rewritten != original:
            agent_rewrites[path] = rewritten
            agents_updated.append(name)
            if has_agent_legacy:
                hint_note = f" -> profile: {profile_hint}" if profile_hint else " (inherits role default)"
                changes.append(f"agents/{path.name}: migrate legacy fields{hint_note}")
            else:
                changes.append(f"agents/{path.name}: add profile: {profile_hint}")

    tasks_updated: list[int] = []
    for task_id, updates in task_updates.items():
        tasks_updated.append(task_id)
        mapped_parts: list[str] = []
        if "profile" in updates:
            mapped_parts.append(f"profile={updates['profile']}")
        if "review_profile" in updates:
            mapped_parts.append(f"review_profile={updates['review_profile']}")
        changes.append(f"task {tid(task_id)}: migrate runtime override ({', '.join(mapped_parts)})")

    changed = bool(write_config or agent_rewrites or task_updates)
    result = ProfileMigration(
        changed=changed,
        changes=tuple(changes),
        config_changed=write_config,
        agents_updated=tuple(agents_updated),
        tasks_updated=tuple(tasks_updated),
    )
    return _MigrationPlan(
        result=result,
        profiles=profiles,
        defaults_worker=defaults_worker,
        defaults_qa=defaults_qa,
        defaults_reviewer=defaults_reviewer,
        write_config=write_config,
        agent_rewrites=agent_rewrites,
        task_updates=task_updates,
    )


def _apply_config_edit(
    data: CommentedMap,
    profiles: dict[str, _ProfileSpec],
    defaults_worker: str,
    defaults_qa: str | None,
    defaults_reviewer: str,
    existing_profiles: dict[str, Any],
) -> None:
    profiles_map = data.get("profiles") if isinstance(data.get("profiles"), CommentedMap) else CommentedMap()
    for name, spec in profiles.items():
        if name not in existing_profiles:
            profiles_map[name] = spec.to_yaml_map()

    defaults_map = CommentedMap()
    defaults_map["worker"] = defaults_worker
    if defaults_qa is not None:
        defaults_map["qa"] = defaults_qa
    defaults_map["reviewer"] = defaults_reviewer

    had_profiles = "profiles" in data
    had_defaults = "defaults" in data
    models_pos = list(data.keys()).index("models") if "models" in data else None

    if "models" in data:
        del data["models"]

    if not had_profiles:
        if models_pos is not None:
            data.insert(min(models_pos, len(data)), "profiles", profiles_map)
        else:
            data["profiles"] = profiles_map
    else:
        data["profiles"] = profiles_map

    if not had_profiles and not had_defaults:
        profiles_pos = list(data.keys()).index("profiles")
        data.insert(profiles_pos + 1, "defaults", defaults_map)


def migrate_profiles(ctx: Ctx, *, dry_run: bool = False, auto: bool = False) -> ProfileMigration:
    """Migrate a workspace from legacy runtime fields to named profiles and role defaults."""
    plan = _plan_migration(ctx, auto=auto)
    if not plan.result.changed or dry_run:
        return plan.result

    if plan.write_config:
        existing = dict(ctx.cfg.profiles)
        ctx.ws.edit_config(
            lambda data: _apply_config_edit(
                data,
                plan.profiles,
                plan.defaults_worker,
                plan.defaults_qa,
                plan.defaults_reviewer,
                existing,
            )
        )

    for path, content in plan.agent_rewrites.items():
        path.write_text(content)

    for task_id, updates in plan.task_updates.items():
        TaskService.update_task(ctx.store, task_id, **updates)
        TaskService.export(ctx, task_id)

    return plan.result
