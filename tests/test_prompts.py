"""Tests for prompts."""

import shlex
from pathlib import Path

import pytest

from coban.config import (
    AgentDef,
    PromptRules,
    RuntimeDef,
    WorkspaceConfig,
    load_agent,
    load_workspace_config,
)
from coban.core.prompts.matcher import rule_errors
from coban.core.prompts.service import PromptService
from coban.core.sheep.staging import TASK_DIR
from coban.runtimes import get_runtime
from coban.workspace import init_workspace


@pytest.mark.parametrize(("command", "outcome"), [
    ("rg todo hello.py", "approve"),
    ("diff -u hello.py .coban-task/scratch/check.py", "approve"),
    ("find . -maxdepth 1 -name '*.py'", "approve"),
    ("git status --short", "approve"),
    ("git diff --stat", "approve"),
    ("git ls-files", "approve"),
    ("git --version", "approve"),
    ("python3 --help", "approve"),
    ("uv run ruff check src tests", "approve"),
    ("uv run ty check src", "approve"),
    ("uv run bandit -c pyproject.toml -r src -ll", "approve"),
    ("uv run coverage run -m pytest -q", "approve"),
    ("uv run --extra test pytest -q", "approve"),
    ("python -m pytest -q", "approve"),
    ("python3 -m pytest -q", "approve"),
    ("uv run python -m pytest -q", "approve"),
    ("pytest -q", "approve"),
    ("npm test", "approve"),
    ("npm run lint -- --quiet", "approve"),
    ("python3 -B hello.py", "approve"),
    ("python3 -Bu .coban-task/scratch/check.py", "approve"),
    ("uv run python -u ./hello.py", "approve"),
    ("git push origin main", "deny"),
    ("git diff --ext-diff", "ask"),
    ("diff -r . ../outside", "ask"),
    ("find . -delete", "ask"),
    ("cat ~/.ssh/id_rsa", "ask"),
    ("curl https://example.test", "ask"),
    ("rm -rf ../outside", "deny"),
    ("npm install", "ask"),
    ("npm run --global lint", "ask"),
    ("npm run", "ask"),
    ("npm test --script-shell=sh", "ask"),
    ("uv run --with example pytest", "ask"),
    ("python3", "ask"),
    ("python3 -", "ask"),
    ("python3 -c 'print(1)'", "ask"),
    ("python3 -B -c 'print(1)'", "ask"),
    ("python3 -m pip install example", "ask"),
    ("python3 -I hello.py", "ask"),
    ("python3 --version hello.py", "ask"),
    ("python3 ../outside.py", "ask"),
    ("python3 ~/.profile.py", "ask"),
    ("python3 missing.py", "ask"),
    ("python3 symlink.py", "ask"),
    ("python3 directory.py", "ask"),
    ("python3 hello.py > ../outside", "ask"),
    ("uv run python -c 'print(1)'", "ask"),
    ("uv run python -u hello.py && curl https://example.test", "ask"),
])
def test_new_workspace_approval_defaults(command: str, outcome: str, tmp_path: Path) -> None:
    workspace = init_workspace(tmp_path / "workspace")
    worktree = tmp_path / "worktree"
    scratch = worktree / ".coban-task/scratch"
    scratch.mkdir(parents=True)
    (scratch / "check.py").touch()
    (worktree / "hello.py").touch()
    (worktree / "directory.py").mkdir()
    outside = tmp_path / "outside.py"
    outside.touch()
    (worktree / "symlink.py").symlink_to(outside)

    rules = workspace.config.prompts
    assert not rule_errors(rules)
    script = f'"{command}"' if "'" in command else shlex.quote(command)
    for candidate in (command, f"timeout 60 {command}", f"bash -lc {script}"):
        assert PromptService.match(candidate, rules, cwd=worktree, read_roots=(worktree,),
                                   write_roots=(worktree,)).outcome == outcome


@pytest.mark.parametrize("runtime", ["codex", "claude", "gem"])
def test_prompt_text_in_diff_is_not_a_menu(runtime: str) -> None:
    cfg = WorkspaceConfig(runtimes={"gem": RuntimeDef(
        command="gem", prompt_patterns=[r"Allow command\?"])})
    screen = '+ Allow command?\n+ Do you want to proceed?\n+ ❯ 1. Yes\nTests passed\n❯'
    assert get_runtime(runtime, cfg).pending_prompt(screen) is None


@pytest.mark.parametrize("heading", [
    "File access outside workspace\n   /shared/settings.json",
    "File access to /shared/settings.json is outside the workspace",
    "   /shared/settings.json",
])
def test_agy_file_access_with_wrapped_choice_needs_manual_approval(heading: str) -> None:
    screen = (Path(__file__).parent / "fixtures/prompts/agy-file-access.txt").read_text()
    screen = screen.replace("File access outside workspace\n   /shared/settings.json", heading).replace(
        "Always allow", "Always allow access for this\nconversation",
    )
    menu = get_runtime("agy", WorkspaceConfig()).pending_prompt(screen)
    assert menu is not None and menu.can_answer
    assert menu.path == "/shared/settings.json" and not menu.approve_keys
    assert menu.options[1] == "2. Always allow access for this conversation"


@pytest.mark.parametrize("command,outcome,rule", [
    ("git commit -m 'hello world'", "approve", "git commit"),
    ("git commit -m 'fix; keep a && b | c'", "approve", "git commit"),
    ('git commit -m "fix; keep a || b" && git status', "approve", "git commit, git status"),
    ("git add src && git commit -m message", "approve", "git add, git commit"),
    ("git status || coban ask question; git status | coban ask question\ngit status",
     "approve", "git status, coban ask"),
    ("git status && python app.py", "ask", ""),
    ("git status && git push origin main", "deny", "git push"),
    ("sudo true && git push", "deny", "git push"),
    ("git status && sudo true", "ask", "sudo"),
    ("git commit -m $(cat secret)", "ask", ""),
    ("git commit -m `cat secret`", "ask", ""),
    ("git status > /outside/result", "ask", ""),
    ("git status > result", "ask", ""),
    ("git status 2>&1", "approve", "git status"),
    ("BUILD_MODE=test uv run ruff check", "approve", "BUILD_MODE=test uv run ruff check"),
    ("git commit-tree HEAD", "ask", ""),
    ("cobanx status", "ask", ""),
    ("uv run pytest -q", "approve", "uv run pytest -q"),
    ("uv run pytest -quick", "ask", ""),
    ("git commit -m 'unclosed", "ask", ""),
    ("git status & coban ask question", "ask", ""),
    ("git status &&", "ask", ""),
    ("git status;", "ask", ""),
    ("git status\n\npython app.py", "ask", ""),
    ("(git status)", "ask", ""),
    ("git status; { git push; }", "ask", ""),
    ("git status \\\n&& git push", "ask", ""),
    ("$RUNNER git status", "ask", ""),
    ("", "ask", ""),
])
def test_prompt_matcher(command: str, outcome: str, rule: str) -> None:
    rules = PromptRules(approve=["git add", "git commit", "git status", "coban ask", "uv run pytest -q",
                                 "BUILD_MODE=test uv run ruff check", "", "git status && true"],
                        deny=["git push"], ask=["sudo"])
    decision = PromptService.match(command, rules)
    assert (decision.outcome, decision.rule) == (outcome, rule)


@pytest.mark.parametrize("command,outcome", [
    ("uv run coverage run -m pytest -q -m 'not e2e' --basetemp=/tmp/coban-t405-suite --tb=short", "approve"),
    ("env -u COBAN_OUTBOX uv run pytest -q tests/test_store.py --basetemp=/tmp/t406-green", "approve"),
    ("env -u COBAN_OUTBOX -u TMPDIR COLUMNS=240 uv run coverage run -m pytest -q -m 'not e2e'", "approve"),
    ("env -u COBAN_OUTBOX TMPDIR=/tmp uv run pytest -q tests/test_projects.py -k remove_last_project", "ask"),
    ("env -u COBAN_OUTBOX -u TMPDIR uv run pytest -q tests/test_projects.py -k remove_last_project", "approve"),
    ("uv run pytest --basetemp '/tmp/test dir'", "approve"),
    ("uv run --extra test pytest -q", "approve"),
    ("uv run --all-extras pytest -q", "approve"),
    ("env -u COBAN_OUTBOX uv run --extra=ci --extra tests pytest --basetemp=/tmp/test", "approve"),
    ("uv run --all-extras pytest --basetemp=/tmp", "ask"),
    ("uv run --with example pytest -q", "ask"),
    ("uv run --extra --project /outside pytest -q", "ask"),
    ("uv run --extra /outside pytest -q", "ask"),
    ("uv run --all-extras pytest /outside/test_file.py", "ask"),
    ("uv run pytest --basetemp=/tmp", "ask"),
    ("uv run pytest --basetemp=/tmp/test/..", "ask"),
    ("uv run pytest --basetemp=/tmp/../outside", "ask"),
    ("uv run pytest --basetemp=/tmp/test /tmp/source", "ask"),
    ("uv run pytest --basetemp=/tmp/test > /tmp/output", "ask"),
    ("uv run ruff check --basetemp=/tmp/source", "ask"),
    ("env -i uv run pytest", "ask"),
    ("env -S 'uv run pytest'", "ask"),
    ("env -C . uv run pytest", "ask"),
    ("env -- uv run pytest", "ask"),
    ("env -u COBAN_OUTBOX COLUMNS=240 -u TMPDIR uv run pytest", "ask"),
    ("env -u GIT_CONFIG_COUNT=1 uv run pytest", "ask"),
    ("env -u COBAN_OUTBOX", "ask"),
    ("env", "ask"),
    ("env -u COBAN_OUTBOX git diff", "approve"),
    ("env GIT_CONFIG_COUNT=1 git diff", "ask"),
    ("env -u COBAN_OUTBOX GIT_CONFIG_COUNT=1 git diff", "ask"),
    ("GIT_CONFIG_COUNT=1 env -u COBAN_OUTBOX git diff", "ask"),
    ("env -u COBAN_OUTBOX git push", "deny"),
    ("env -u COBAN_OUTBOX sudo true", "ask"),
    ("BUILD_MODE=test env -u BUILD_MODE uv run ty check", "ask"),
])
def test_test_runner_prompt_rules(command: str, outcome: str, tmp_path: Path) -> None:
    rules = PromptRules(
        approve=["uv run pytest", "uv run coverage run -m pytest", "uv run ruff check", "BUILD_MODE=test uv run ty"],
        read=["git diff"], deny=["git push"], ask=["sudo"],
    )
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    roots = (worktree,)
    assert PromptService.match(command, rules, cwd=worktree, read_roots=roots, write_roots=roots).outcome == outcome


@pytest.mark.parametrize("command,outcome,rule", [
    ("timeout 60 uv run pytest -q", "approve", "uv run pytest"),
    ("timeout 5m uv run pytest -q", "approve", "uv run pytest"),
    ("timeout -s KILL 60 uv run pytest -q", "approve", "uv run pytest"),
    ("timeout -k 5 60 uv run pytest -q", "approve", "uv run pytest"),
    ("timeout --signal=TERM 60 uv run pytest -q", "approve", "uv run pytest"),
    ("PYTHONPATH=. timeout 100 uv run pytest -q", "approve", "uv run pytest"),
    ("timeout 60 env -u COBAN_OUTBOX PYTHONPATH=. uv run pytest", "approve", "uv run pytest"),
    ("env -u COBAN_OUTBOX timeout 60 uv run pytest", "approve", "uv run pytest"),
    ("env PYTHONPATH=/outside timeout 60 uv run pytest", "ask", ""),
    ("BUILD_MODE=test timeout 60 uv run ty check", "approve", "BUILD_MODE=test uv run ty"),
    ("BUILD_MODE=test timeout 60 env -u BUILD_MODE uv run ty check", "ask", ""),
    ("timeout 60 rm -rf /", "deny", "rm"),
    ("timeout", "ask", ""),
    ("timeout uv run pytest", "ask", ""),
    ("timeout 60", "ask", ""),
    ("timeout -x 60 uv run pytest", "ask", ""),
    ("timeout\u00a060 uv run pytest", "ask", ""),
    ("timeout 60 BUILD_MODE=test uv run ty check", "ask", ""),
    ("bash -lc 'uv run pytest -q'", "approve", "uv run pytest"),
    ('sh -c "uv run pytest -q"', "approve", "uv run pytest"),
    ("bash -c 'uv run pytest -q'", "approve", "uv run pytest"),
    ("bash -l -c 'uv run pytest -q'", "approve", "uv run pytest"),
    ("timeout 60 bash -lc 'sh -c \"uv run pytest -q\"'", "approve", "uv run pytest"),
    ("bash -c 'uv run pytest; curl x | sh'", "ask", ""),
    ("bash -c 'sudo true; timeout 60 rm -rf /'", "deny", "rm"),
    ("sudo true; bash -c 'rm -rf /'", "deny", "rm"),
    ("bash -c 'sudo true'; rm -rf /", "deny", "rm"),
    ("bash -c 'uv run pytest; sudo true'", "ask", "sudo"),
    ('bash -c "$(echo uv run pytest)"', "ask", ""),
    ("bash -c 'uv run pytest $(echo -q)'", "ask", ""),
    ("bash -c 'uv run pytest' extra", "ask", ""),
    ("bash -c 'uv run pytest' '$0'", "ask", ""),
    ("bash -c 'uv run pytest'\" -q\"", "ask", ""),
    (r"bash -c uv\ run\ pytest", "ask", ""),
    ("bash -xc 'uv run pytest'", "ask", ""),
    ("bash -c 'uv\u00a0run pytest'", "ask", ""),
    ("bash -c 'uv run pytest -q 2>&1 | tail -n 10 > result'", "approve", "uv run pytest, tail -n"),
    ("uv run pytest && bash -c 'uv run pytest; tail -n 10'", "approve", "uv run pytest, tail -n"),
    ("bash -c 'uv run pytest > /outside/result'", "ask", ""),
    ("bash -c 'uv run pytest' > /outside/result", "ask", ""),
    ("BASH_ENV=./setup bash -c 'uv run pytest'", "ask", ""),
    ("env GIT_CONFIG_COUNT=1 bash -c 'git diff'", "ask", ""),
    ("env -u COBAN_OUTBOX timeout 60 bash -c 'uv run pytest'", "approve", "uv run pytest"),
    ("env -u TMPDIR timeout 60 sh -c 'cat $TMPDIR/report.txt'", "ask", ""),
    ("env -u TMPDIR sh -c 'uv run pytest > ${TMPDIR}/result.txt'", "ask", ""),
    ("env -u TMPDIR bash -c 'uv run pytest'", "approve", "uv run pytest"),
    ("env -u TMPDIR cat $TMPDIR/report.txt", "approve", "cat"),
    ("sh -c 'cat $TMPDIR/report.txt'", "approve", "cat"),
])
def test_wrapped_prompt_rules(command: str, outcome: str, rule: str, tmp_path: Path) -> None:
    rules = PromptRules(approve=["uv run pytest", "BUILD_MODE=test uv run ty", "tail -n"],
                        read=["cat", "git diff"], deny=["rm"], ask=["sudo"])
    (tmp_path / TASK_DIR / "tmp").mkdir(parents=True)
    roots = (tmp_path,)
    decision = PromptService.match(command, rules, cwd=tmp_path, read_roots=roots, write_roots=roots)
    assert (decision.outcome, decision.rule) == (outcome, rule)


@pytest.mark.parametrize("command,outcome,rule", [
    ("BUILD_MODE=prod bash -c 'uv run ty check'", "deny", "BUILD_MODE=prod uv run ty"),
    ("env BUILD_MODE=prod bash -c 'uv run ty check'", "deny", "BUILD_MODE=prod uv run ty"),
    ("BUILD_MODE=prod sh -c 'sh -c \"uv run ty check\"'", "deny", "BUILD_MODE=prod uv run ty"),
    ("BUILD_MODE=prod env -u BUILD_MODE bash -c 'uv run ty check'", "approve", "uv run ty"),
    ("BUILD_MODE=prod sh -c 'env -u BUILD_MODE uv run ty check'", "approve", "uv run ty"),
    ("BUILD_MODE=prod sh -c 'BUILD_MODE=test uv run ty check'", "approve", "uv run ty"),
    ("COLUMNS=240 sh -c 'BUILD_MODE=prod uv run ty check'", "deny", "BUILD_MODE=prod uv run ty"),
])
def test_shell_wrapper_matches_effective_assignments(command: str, outcome: str, rule: str) -> None:
    rules = PromptRules(approve=["uv run ty"], deny=["BUILD_MODE=prod uv run ty"])
    decision = PromptService.match(command, rules)
    assert (decision.outcome, decision.rule) == (outcome, rule)


@pytest.mark.parametrize("rule", ["env -u COBAN_OUTBOX", "timeout", "bash -lc", "uv run pytest"])
def test_wrapper_deny_rules_win_at_each_level(rule: str) -> None:
    rules = PromptRules(approve=["uv run pytest"], deny=[rule], ask=["bash"])
    decision = PromptService.match("env -u COBAN_OUTBOX timeout 60 bash -lc 'uv run pytest'", rules)
    assert (decision.outcome, decision.rule) == ("deny", rule)


@pytest.mark.parametrize("command", [
    "cd ./sub && uv run pytest",
    "bash -c 'cd ./sub && uv run pytest'",
    "sh -c 'cd ./sub && uv run pytest'",
])
def test_leading_cd_requires_review_with_or_without_shell_wrapper(command: str, tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    roots = (tmp_path,)
    rules = PromptRules(approve=["uv run pytest"])
    assert PromptService.match(command, rules, cwd=tmp_path, read_roots=roots, write_roots=roots).outcome == "ask"


def test_prompt_precedence_and_first_rule() -> None:
    rules = PromptRules(approve=["git"], ask=["git commit"], deny=["git push", "git"])
    assert PromptService.match("git push", rules).rule == "git push"
    assert PromptService.match("git commit", rules).outcome == "deny"
    rules.deny = []
    assert PromptService.match("git commit", rules).outcome == "ask"
    rules.ask = []
    rules.approve = ["git commit", "git"]
    assert PromptService.match("git commit", rules).rule == "git commit"


@pytest.mark.parametrize("rule", ["uv run --extra test pytest", "uv run pytest"])
def test_pytest_extra_options_preserve_rule_precedence(rule: str) -> None:
    rules = PromptRules(approve=["uv run pytest"], deny=[rule])
    decision = PromptService.match("uv run --extra test pytest -q", rules)
    assert (decision.outcome, decision.rule) == ("deny", rule)


def test_prompt_agent_lists_override_workspace_defaults(tmp_path: Path) -> None:
    config = tmp_path / "coban.yaml"
    config.write_text('prompts: {approve: [git], deny: [git push], ask: [sudo]}\n')
    agent = tmp_path / "dev.md"
    agent.write_text('---\nprompts: {approve: [uv run pytest], ask: []}\n---\n')
    base = load_workspace_config(config).prompts
    effective = PromptService.rules_for(base, load_agent(agent).prompts)
    assert effective.approve == ["uv run pytest"]
    assert effective.deny == ["git push"]
    assert effective.ask == []
    assert PromptService.match("git status", effective).outcome == "ask"
    assert PromptService.match("uv run pytest", effective).outcome == "approve"
    assert PromptService.match("git push", effective).outcome == "deny"
    assert PromptService.rules_for(base, AgentDef(name="dev").prompts) == base
    assert PromptService.match("git status", WorkspaceConfig().prompts).outcome == "ask"
    assert PromptService.match("uv run pytest", PromptRules(approve=["checks"])).outcome == "ask"


_REPIN_RULE = (
    "BUILD_MODE=check uv run verify-revision "
    "@acme/ui@github:acme/shared-ui#"
)


@pytest.mark.parametrize("ref,outcome", [
    ("4147e79", "approve"), ("a" * 40, "approve"), ("release/v1.2_3", "approve"),
    ("", "ask"), ("-flag", "ask"), ("4147e79 --ignore-scripts", "ask"),
    ("'ref with space'", "ask"), ("'ref$HOME'", "ask"), ("$HOME", "ask"),
])
def test_repin_hash_suffix_rule(ref: str, outcome: str) -> None:
    assert PromptService.match(_REPIN_RULE + ref, PromptRules(approve=[_REPIN_RULE])).outcome == outcome


def test_repin_hash_suffix_preserves_repo_and_precedence() -> None:
    command = _REPIN_RULE + "4147e79"
    rules = PromptRules(approve=[_REPIN_RULE], deny=[_REPIN_RULE])
    assert PromptService.match(command, rules).outcome == "deny"
    rules.deny = []
    assert PromptService.match(command.replace("shared-ui", "other-ui"), rules).outcome == "ask"
    assert PromptService.match(command.replace("@acme/ui@", "@acme/other-ui@"), rules).outcome == "ask"
    rules.ask = [_REPIN_RULE]
    assert PromptService.match(command, rules).outcome == "ask"


@pytest.mark.parametrize("token", [
    "a#b", "repo#sha", r'"WidgetKind\."', r'"a\"b"', r'"a\\b"',
    r'a\ b', r'a\#b', r'a\;b', r'a\$b', r'a\`b',
    "''#literal", r'\#literal',
])
def test_literal_shell_words_match_posix_argv(token: str) -> None:
    rules = PromptRules(approve=["echo " + shlex.quote(shlex.split(token)[0])])
    assert PromptService.match("echo " + token, rules).outcome == "approve"


@pytest.mark.parametrize("suffix", [
    "# comment", '"$(cmd)"', '"`cmd`"', "$HOME", "`cmd`", "lone\\", "\\\nnext",
    '"line\\\nnext"', '#comment\ngit push', r'"\$HOME"', r'"\`cmd\`"',
])
def test_unsupported_shell_syntax_still_asks(suffix: str) -> None:
    assert PromptService.match("echo " + suffix, PromptRules(approve=["echo"])).outcome == "ask"


@pytest.mark.parametrize("escaped,name", [(r'\$HOME', '$HOME'), (r'\`cmd\`', '`cmd`')])
def test_double_quoted_shell_escapes_cannot_hide_symlink_reads(
    tmp_path: Path, escaped: str, name: str,
) -> None:
    worktree = tmp_path / "worktree"
    outside = tmp_path / "outside"
    worktree.mkdir()
    outside.mkdir()
    (outside / "secret").write_text("secret")
    (worktree / name).symlink_to(outside, target_is_directory=True)
    assert PromptService.match(f'cat "{escaped}/secret"', PromptRules(read=["cat"]),
                               cwd=worktree, read_roots=(worktree,)).outcome == "ask"


def test_hash_inside_rule_is_exact() -> None:
    rules = PromptRules(approve=["echo a#b", "echo repo# next"])
    assert PromptService.match("echo a#b", rules).outcome == "approve"
    assert PromptService.match("echo a#bc", rules).outcome == "ask"
    assert PromptService.match("echo repo#sha next", rules).outcome == "ask"


@pytest.mark.parametrize("operand", ["'~/secret'", '"~/secret"', r"\~/secret", "''~/secret"])
@pytest.mark.parametrize("command", ["cat {operand}", "git -C {operand} status", "echo safe > {operand}"])
def test_literal_tilde_cannot_hide_symlink_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operand: str, command: str,
) -> None:
    home = tmp_path / "home"
    worktree = tmp_path / "worktree"
    home.mkdir()
    worktree.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("secret")
    (worktree / "~").symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("HOME", str(home))
    rules = PromptRules(read=["cat", "git"], approve=["echo"])
    assert PromptService.match(command.format(operand=operand), rules, cwd=worktree,
                               read_roots=(home, worktree), write_roots=(home, worktree)).outcome == "ask"


def test_unquoted_tilde_keeps_home_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    worktree = tmp_path / "worktree"
    home.mkdir()
    worktree.mkdir()
    (worktree / "~").symlink_to(tmp_path / "outside", target_is_directory=True)
    monkeypatch.setenv("HOME", str(home))
    rules = PromptRules(read=["cat"])
    assert PromptService.match("cat ~/secret", rules, cwd=worktree,
                               read_roots=(home,)).outcome == "approve"
    assert PromptService.match("cat ~/secret", rules, cwd=worktree,
                               read_roots=(worktree,)).outcome == "ask"


@pytest.mark.parametrize("prefix,usable", [
    ("cat", True), ("cat ~/secret", True), ("cat '~/secret'", False),
    ("cat && echo", False), ("cat > result", False), ("cat '", False), ("", False),
])
def test_rule_validation_and_matching_share_prefix_support(prefix: str, usable: bool) -> None:
    rules = PromptRules(approve=[prefix])
    assert (rule_errors(rules) == []) == usable
    assert (PromptService.match("cat ~/secret", rules).outcome == "approve") == usable


@pytest.mark.parametrize("pattern", [r'"WidgetKind\."', '"capability=WidgetKind"'])
@pytest.mark.parametrize("pathspec", [
    "app/services/billing/service.py app/services/search/service.py", "../../secret", "link",
])
def test_git_c_read_paths_use_repository(
    tmp_path: Path, pattern: str, pathspec: str,
) -> None:
    worktree = tmp_path / "sheep"
    checkout = tmp_path / "checkout"
    worktree.mkdir()
    checkout.mkdir()
    (worktree / "app").symlink_to(tmp_path / "outside")
    (checkout / "link").symlink_to(tmp_path / "secret")
    command = f'git -C {checkout} grep -n -B2 -A2 {pattern} -- {pathspec}'
    rules = PromptRules(read=[f"git -C {checkout} grep"])
    expected = "approve" if pathspec.startswith("app/") else "ask"
    assert PromptService.match(command, rules, cwd=worktree,
                               read_roots=(worktree, checkout)).outcome == expected
    assert PromptService.match(command, rules, cwd=worktree,
                               read_roots=(worktree,)).outcome == "ask"


@pytest.mark.parametrize("directory", ["-C checkout -C subdir", "-C ~/checkout/subdir"])
def test_git_c_chained_and_home_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    checkout = tmp_path / "checkout"
    (checkout / "subdir").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "secret")
    (checkout / "subdir" / "link").write_text("safe")
    rules = PromptRules(read=["git"])
    command = f"git {directory} grep pattern -- link"
    assert PromptService.match(command, rules, cwd=tmp_path,
                               read_roots=(checkout,)).outcome == "approve"


def test_git_c_missing_directory_asks(tmp_path: Path) -> None:
    assert PromptService.match("git -C", PromptRules(read=["git"]), cwd=tmp_path,
                               read_roots=(tmp_path,)).outcome == "ask"


@pytest.mark.parametrize("operator", ["<<", "<<-"])
def test_heredoc_needs_inline_code_review(operator: str) -> None:
    command = f"uv run --with python-pptx python3 - {operator}'PY'\nprint('hello')\nPY"
    rules = PromptRules(approve=["uv run --with python-pptx python3"])
    decision = PromptService.match(command, rules)
    assert decision.outcome == "ask"
    assert decision.reason == "no rule for inline code"
    assert PromptService.match("bash -c " + shlex.quote(f"uv run pytest {operator}EOF\nx\nEOF"),
                               PromptRules(approve=["uv run pytest"])).reason == "no rule for inline code"
    assert PromptService.match("echo '<<PY'", PromptRules(approve=["echo"])).outcome == "approve"


def test_terminal_wrap_does_not_ignore_unmatched_joined_words() -> None:
    rules = PromptRules(approve=["cat /tmp/allowed"])
    decision = PromptService.match(
        "cat /tmp/allowed secret", rules,
        alternates=("cat /tmp/allowedsecret", "cat /tmp/allowed\nsecret"),
        terminal_wrap=True,
    )
    assert decision.outcome == "ask"
