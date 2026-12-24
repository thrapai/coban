"""Permission approval stays within explicit read and write roots."""

from pathlib import Path

import pytest

from coban.config import PromptRules
from coban.core.context import Ctx
from coban.core.inbox.service import InboxService
from coban.core.prompts.service import PromptService


@pytest.mark.parametrize("command,outcome,rule", [
    ("env UV_CACHE_DIR=.coban-task/uv-cache uv run pytest -q", "approve", "uv run pytest"),
    ('env COLUMNS=240 CACHE="$TMPDIR" uv run pytest', "approve", "uv run pytest"),
    ("env -i X=1 uv run pytest", "ask", ""),
    ("env --split-string='X=1 uv run pytest'", "ask", ""),
    ("env PATH=/x uv run pytest", "ask", ""),
    ("env TMPDIR=/tmp uv run pytest", "ask", ""),
    ("env UV_CACHE_DIR=../outside uv run pytest", "ask", ""),
    ("env X=1", "ask", ""),
    ("env uv run pytest", "ask", ""),
    ("env X=1 git push", "deny", "git push"),
    ("env X=1 git diff", "ask", "env X=1 git diff"),
])
def test_env_command_rules(command: str, outcome: str, rule: str, tmp_path: Path) -> None:
    (tmp_path / ".coban-task/tmp").mkdir(parents=True)
    rules = PromptRules(approve=["uv run pytest", "env"], deny=["git push"], ask=["env X=1 git diff"])
    decision = PromptService.match(command, rules, cwd=tmp_path, read_roots=(tmp_path,))
    assert (decision.outcome, decision.rule) == (outcome, rule)


@pytest.mark.parametrize("assignment", [
    "GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=example.key", "GIT_EXTERNAL_DIFF=diff",
    "GIT_PAGER=cat", "PAGER=cat", "MAN_PAGER=cat",
])
def test_read_rules_refuse_git_config_and_pager_assignments(assignment: str, tmp_path: Path) -> None:
    roots = (tmp_path,)
    rules = PromptRules(read=["git diff"])
    assert PromptService.match("git diff", rules, cwd=tmp_path, read_roots=roots).outcome == "approve"
    for prefix in ("", "env "):
        command = f"{prefix}{assignment} git diff"
        assert PromptService.match(command, rules, cwd=tmp_path, read_roots=roots).outcome == "ask"
        approve = PromptRules(approve=["git diff"], read=[])
        assert PromptService.match(command, approve, cwd=tmp_path, read_roots=roots).outcome == "approve"


@pytest.mark.parametrize("command,outcome", [
    ('COLUMNS=240 GIT_CEILING_DIRECTORIES="$TMPDIR" uv run pytest -q', "approve"),
    ('COLUMNS=240 git push', "deny"),
    ('COLUMNS=240 sudo true', "ask"),
    ('COLUMNS=240 PATH=/usr/bin uv run pytest', "ask"),
    ('LD_PRELOAD=local.so uv run pytest', "ask"),
    ('UV_CACHE_DIR=/tmp/cache uv run pytest', "ask"),
    ('VAR=$(pwd) uv run pytest', "ask"),
    ('VAR="$UNKNOWN" uv run pytest', "ask"),
    ('"COLUMNS=240" uv run pytest', "ask"),
    ('GIT_CEILING_DIRECTORIES=.:../outside uv run pytest', "ask"),
    ('uv run pytest --basetemp=link', "ask"),
    ('uv run pytest --basetemp .coban-task/tmp', "approve"),
    ('cat ../source', "ask"),
    ('cat ../source > /dev/null', "ask"),
    ('git status >/tmp/t387-result', "ask"),
    ('git status >.coban-task/tmp/result', "approve"),
    ('git status >"$TMPDIR/result"', "approve"),
    ('git status >"${TMPDIR}/../../../result"', "ask"),
    ('git -C .. status', "ask"),
    ('git -C . status', "approve"),
    ('git ls-remote origin', "ask"),
    ('npm view package', "ask"),
    ('tmux list-sessions', "ask"),
    ('uv run --project . pytest', "ask"),
    ('coban status', "ask"),
    ('coban ask "Use src/output.txt?"', "approve"),
])
def test_snapshot_scopes_workspace_and_agent_approvals(
    ctx: Ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, outcome: str,
) -> None:
    from coban.core.bubi import BubiService
    from coban.core.sheep.service import SheepService
    from coban.core.tasks.service import TaskService
    from tests.helpers import _prompt_screen

    worktree = tmp_path / 'worktree'
    (worktree / '.coban-task/tmp').mkdir(parents=True)
    (worktree / 'link').symlink_to(tmp_path / 'outside')
    task = TaskService.add_task(ctx.store, 'api', 'Review the task checkout')
    TaskService.update_task(ctx.store, task.id, worktree=str(worktree))
    ctx.ws.edit_config(lambda cfg: cfg.update(prompts={
        'approve': ['checks', 'git status', 'git -C', 'git ls-remote', 'npm view', 'cat', 'coban', 'coban ask'],
        'deny': ['git push'], 'ask': ['sudo'],
    }))
    ctx.ws.edit_config(lambda cfg: cfg['projects'][0].update(checks=['uv run --project']))
    agent = ctx.ws.root / 'agents/reviewer.md'
    agent.write_text(
        '---\nrole: reviewer\nruntime: claude\n'
        'prompts: {read: [tmux, uv run --project, uv run pytest]}\n---\n',
    )
    run = SheepService.add_run(ctx.store, task.id, 'reviewer', 'reviewer', 'claude', 'session')
    monkeypatch.setattr(SheepService, 'is_alive', lambda *args: True)
    monkeypatch.setattr(SheepService, 'screen', lambda *args: _prompt_screen('claude', command))
    snapshot = BubiService.snapshot(ctx, run, 100)
    assert snapshot.prompt_match is not None
    assert snapshot.prompt_match.outcome == outcome
    if command.endswith('sudo true'):
        assert snapshot.prompt_match.rule == 'sudo'


@pytest.mark.parametrize("command", [
    'uvx ty check app > /tmp/t37-ty-before.txt 2>&1',
    'sed -n 22,40p src/coban/tmux.py; '
    'grep -n "def coban_target" -A8 src/coban/core/inbox/service.py',
    "git show abc:src/coban/tmux.py | sed -n '/def x/,/^def /p'",
    "echo '#{x}' '$HOME' '`literal`' 'a>b'",
    'cat src/file >> result',
    'git status 2>&1',
])
def test_read_commands_and_redirections(command: str, tmp_path: Path) -> None:
    for name in ("node_modules/@acme/ui/dist", "app", "src/coban/core/inbox"):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    for name in ("src/coban/tmux.py", "src/coban/core/inbox/service.py", "src/file"):
        (tmp_path / name).touch()
    rules = PromptRules(approve=['uvx ty check', 'git status'])
    decision = PromptService.match(command, rules, cwd=tmp_path,
                             read_roots=(tmp_path,), write_roots=(tmp_path, Path('/tmp')))
    assert decision.outcome == 'approve'


@pytest.mark.parametrize("command", [
    'cat ~/.ssh/id_rsa', 'grep -r token ~/.config', 'sed -i s/a/b/ file',
    'find . -delete', 'find . -exec echo x +', 'echo $(cat x)', 'echo "$HOME"',
    'cat < /etc/passwd', 'echo x > ~/.bashrc',
    'sed -n "w result" file', 'sed -n p -e "w result"',
    'sed -n p -i file', 'grep -R token .', 'sed -n "1e touch result" file',
    "sed -n 's/x/y/w result' file", "sed -n '/start/,/end/p' /outside/file",
    'sort --out=result file', 'sort --compress-p=evil file', 'date --s now',
    'sort -o result file', 'uniq file result', 'git diff --output=result', 'git log --ext-diff',
    'rg --pre=evil x .', 'find . -fprint result', 'date -s now',
    'head /outside/file', 'cat /etc/passwd', 'cat link', 'cat /tmp/../etc/passwd',
    'cat file > link', 'echo x > result >&2', 'echo x &> result',
    'echo x > result 3>&1', 'cat file # comment', 'cat /e*/passwd', 'cat -f/etc/passwd',
    "tmux list-clients -F '#(touch /tmp/bad)'",
    "tmux list-clients ';' run-shell 'touch /tmp/bad'",
])
def test_unsafe_commands_ask(command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if command == 'echo x > ~/.bashrc':
        monkeypatch.setenv("HOME", "/coban-test-home")
    (tmp_path / 'link').symlink_to('/etc/passwd')
    rules = PromptRules(read=[*PromptRules().read, "diff", "rg", "find", "jq"])
    decision = PromptService.match(command, rules, cwd=tmp_path,
                             read_roots=(tmp_path, Path('/tmp')),
                             write_roots=(tmp_path, Path('/tmp')))
    assert decision.outcome == 'ask'


def test_path_roots_and_rule_precedence(tmp_path: Path) -> None:
    worktree = tmp_path / 'worktree'
    checkout = tmp_path / 'checkout'
    worktree.mkdir()
    checkout.mkdir()
    command = f'cat {checkout}/source'
    assert PromptService.match(command, PromptRules(), cwd=worktree,
                         read_roots=(worktree, checkout)).outcome == 'approve'
    assert PromptService.match(command, PromptRules(), cwd=worktree,
                         read_roots=(worktree,)).outcome == 'ask'
    assert PromptService.match('cat file', PromptRules(deny=['cat']), cwd=worktree,
                         read_roots=(worktree,)).outcome == 'deny'


@pytest.mark.parametrize("runtime", ["codex", "claude"])
def test_scrolled_command_barks_with_peek_hint(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, runtime: str,
) -> None:
    from coban.core import bubi
    from coban.core.bubi import BubiService
    from coban.core.sheep.service import SheepService
    from coban.core.tasks.service import TaskService

    task = TaskService.add_task(ctx.store, "api", "Clipped permission command")
    TaskService.set_status(ctx.store, task.id, "in_review", force=True)
    run = SheepService.add_run(ctx.store, task.id, "reviewer", "reviewer", runtime, "session")
    SheepService.update_run(ctx.store, run.id, target="s:w", state="working")
    screen = "Do you want to proceed?\n❯ 1. Yes\n  2. No\nEnter to confirm · Esc to cancel"
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: screen)
    monkeypatch.setattr(bubi.time, "time", lambda: 100.0)
    state = BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 100)
    policy = bubi.policy_for(ctx.cfg.bubi, ctx.ws.agent("reviewer").limits)
    action, = bubi.decide(state, policy)
    assert action.kind == "bark_prompt"
    assert state.prompt_match is None
    BubiService.act(ctx, SheepService.run(ctx.store, run.id), action, policy)
    body = InboxService.inbox(ctx.store, kind="bark")[0].body
    assert "the command scrolled off screen" in body
    assert f"coban peek {run.name} -n 80" in body
    assert "1. Yes" not in body
    reminder, = bubi.decide(
        BubiService.snapshot(ctx, SheepService.run(ctx.store, run.id), 1000), policy,
    )
    assert reminder.kind == "remind_prompt"
    BubiService.act(ctx, SheepService.run(ctx.store, run.id), reminder, policy)
    assert "the command scrolled off screen" in InboxService.inbox(ctx.store, kind="bark")[-1].body


def test_relative_traversal_outside_allowed_roots(tmp_path: Path) -> None:
    worktree = tmp_path / "tasks" / "worktree"
    worktree.mkdir(parents=True)
    assert PromptService.match("head ../../outside", PromptRules(), cwd=worktree,
                         read_roots=(worktree,)).outcome == "ask"


def test_read_lists_override_without_disabling_other_rules() -> None:
    rules = PromptService.rules_for(PromptRules(approve=["git status"]), PromptRules(read=[]))
    assert rules.read == []
    assert rules.approve == ["git status"]


@pytest.mark.parametrize("command", [
    "grep --dereference-recursive TOP .",
    "grep --dereference-rec TOP .",
    "diff -r a b",
    "diff -ru a b",
    "diff --recursive a b",
    "diff --rec a b",
])
def test_recursive_reads_cannot_follow_nested_symlinks(command: str, tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("TOP SECRET")
    for name in ("a", "b"):
        directory = worktree / name
        directory.mkdir(parents=True)
        (directory / "link").symlink_to(outside, target_is_directory=True)
    assert PromptService.match(command, PromptRules(read=["grep", "diff"]), cwd=worktree,
                         read_roots=(worktree,)).outcome == "ask"


@pytest.mark.parametrize("program", [
    'import "auth" as $a {search: "~/.codex"}; $a',
    'include "auth";', 'env', '$ENV',
])
@pytest.mark.parametrize("file_option", [None, "-f", "-nf", "--from-file", "--from-f"])
def test_jq_environment_and_module_reads_ask(
    program: str, file_option: str | None, tmp_path: Path,
) -> None:
    if file_option:
        (tmp_path / "filter.jq").write_text(program)
        command = f"jq {file_option} filter.jq"
    else:
        command = f"jq -n '{program}'"
    assert PromptService.match(command, PromptRules(read=["jq"]), cwd=tmp_path,
                         read_roots=(tmp_path,)).outcome == "ask"


@pytest.mark.parametrize("runtime", ["codex", "claude"])
def test_menu_question_in_command_is_not_scrolled_off(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch, runtime: str,
) -> None:
    from coban.core.bubi import BubiService
    from coban.core.sheep.service import SheepService
    from coban.core.tasks.service import TaskService
    from tests.helpers import _prompt_screen

    task = TaskService.add_task(ctx.store, "api", "Search menu text")
    TaskService.update_task(ctx.store, task.id, worktree=str(ctx.ws.root))
    run = SheepService.add_run(ctx.store, task.id, "reviewer", "reviewer", runtime, "session")
    command = 'grep -n "Do you want to proceed?" src'
    monkeypatch.setattr(SheepService, "is_alive", lambda *args: True)
    monkeypatch.setattr(SheepService, "screen", lambda *args: _prompt_screen(runtime, command))
    state = BubiService.snapshot(ctx, run, 100)
    assert state.command == command
    assert state.prompt_match is not None
    assert state.prompt_match.outcome == "approve"


@pytest.mark.parametrize("command", [
    "diff a b", "diff a plain", "diff --from-file=a b", "diff -- -a plain",
    "diff ~/worktree/a ~/worktree/b",
])
def test_diff_directories_cannot_follow_top_level_symlinks(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree = tmp_path / "worktree"
    monkeypatch.setenv("HOME", str(tmp_path))
    outside = tmp_path / "secret"
    outside.write_text("TOPSECRET")
    for name in ("a", "-a", "b"):
        (worktree / name).mkdir(parents=True)
    (worktree / "a" / "x").symlink_to(outside)
    (worktree / "-a" / "x").symlink_to(outside)
    (worktree / "b" / "x").write_text("public")
    (worktree / "plain").write_text("public")
    assert PromptService.match(command, PromptRules(read=["diff"]), cwd=worktree,
                         read_roots=(worktree,)).outcome == "ask"


@pytest.mark.parametrize("program", ['"m"|modulemeta', 'get_search_list'])
def test_jq_module_search_introspection_asks(program: str, tmp_path: Path) -> None:
    outside = tmp_path / "outside.jq"
    outside.write_text('module {secret: "TOPSECRET"};')
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "m.jq").symlink_to(outside)
    command = f"jq -n -L . '{program}'"
    assert PromptService.match(command, PromptRules(read=["jq"]), cwd=worktree,
                         read_roots=(worktree,)).outcome == "ask"


@pytest.mark.parametrize("command", [
    "cat ~nosuchuser/x", "ls ~nosuch", "echo ~nosuchuserzz",
    "diff a b", "rg x .", "find . -name '*.py'", "jq -n '{value: 1}'",
    "grep -rn x .", "grep -inr x .", "grep --recursive x .", "grep --rec x .",
    "grep --dereference-recursive x .", "grep --dereference-rec x .",
    "grep -d recurse x .", "grep -drecurse x .", "grep --directories=recurse x .",
    "grep --directories recurse x .", "grep --dir=recurse x .", "ls -L .", "ls -lL .",
    'grep -rl "highlight" node_modules/@acme/ui/dist 2>/dev/null | head',
])
def test_narrow_read_defaults_ask(command: str, tmp_path: Path) -> None:
    assert PromptService.match(command, PromptRules(), cwd=tmp_path,
                         read_roots=(tmp_path,)).outcome == "ask"


@pytest.mark.parametrize("command", [
    "diff first second", "rg x .", "find . -name '*.py'", "jq -n '{value: 1}'",
])
def test_removed_read_tools_can_be_explicitly_enabled(command: str, tmp_path: Path) -> None:
    for name in ("first", "second"):
        (tmp_path / name).write_text("same")
    rules = PromptRules(read=[command.split()[0]])
    assert PromptService.match(command, rules, cwd=tmp_path,
                         read_roots=(tmp_path,)).outcome == "approve"
