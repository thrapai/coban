"""Side-effect-free command matching within explicit read and write roots."""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from coban.config import PromptRules
from coban.core.prompts.models import Match
from coban.core.sheep.staging import TASK_DIR

_ASSIGNMENT = r"[A-Za-z_][A-Za-z_0-9]*="
_TEMP_VAR = r"(?:\$\{TMPDIR\}|\$TMPDIR)"
_TEMP_WORD = rf'(?:{_ASSIGNMENT})?(?:"{_TEMP_VAR}(?:/[^"$\`\\\n\r\x00]*)?"|{_TEMP_VAR}(?:/[A-Za-z0-9_./-]*)?)'
_PYTEST_PREFIXES = (["uv", "run", "pytest"], ["uv", "run", "coverage", "run", "-m", "pytest"])
_COBAN_REPORTS = {("ask",), ("task", "done"), ("review", "approve"),
                  ("review", "request-changes"), ("memory", "add")}
_DURATION = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)[smhd]?"
_SIGNAL = r"(?:[0-9]+|[A-Za-z][A-Za-z0-9]*(?:[+-][0-9]+)?)"
_SCRIPT = r"'[^']*'|\"(?:[^\"$`\\]|\\[^\n\r\x00$`])*\""
_PYTHON_SCRIPT_RULES = {(*runner, ":script.py") for runner in (
    ("python",), ("python3",), ("uv", "run", "python"), ("uv", "run", "python3"),
)}


@dataclass
class _Part:
    words: list[str] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)
    assignments: list[str] = field(default_factory=list)
    last_word: str = ""
    has_non_shell_space: bool = False


def _parts(command: str, temp_dir: Path | None = None) -> list[_Part]:
    # Keep quoted words intact so shell operators in literals never become syntax.
    # Double-quoted \$ and \` stay unsupported because shlex preserves backslashes that bash removes.
    word = (
        rf"(?!#)(?:{_SCRIPT}|\\[^\n\r\x00]|[^\s'\";&|<>$`(){{}}*?[\\])+"
    )
    temp = r"(?<![^\s;&|>])" + _TEMP_WORD + r"(?=$|[\s;&|>])"
    tokens = re.findall(r"<<-?|2>&1|[12]?(?:>>|>)|&&|\|\||[;&|\n]|" + temp + "|" + word + r"|[^\S\n]+", command)
    if any(token in ("<<", "<<-") for token in tokens):
        raise ValueError("no rule for inline code")
    if "".join(tokens) != command or any(c in command for c in "\r\x00"):
        raise ValueError("unsupported shell syntax")
    parts = [_Part()]
    redirect = False
    for token in tokens:
        part = parts[-1]
        if token in ("&&", "||", ";", "|", "\n"):
            if redirect or not part.words:
                raise ValueError("empty command or redirect")
            parts.append(_Part())
        elif token == "&":
            raise ValueError("background command")
        elif token == "2>&1":
            if redirect:
                raise ValueError("missing redirect target")
        elif re.fullmatch(r"[12]?>{1,2}", token):
            if redirect:
                raise ValueError("missing redirect target")
            redirect = True
        elif not token.isspace():
            value = shlex.split(token)[0]
            is_assignment = not redirect and not part.words and re.match(_ASSIGNMENT, token)
            if re.fullmatch(_TEMP_WORD, token) and temp_dir is not None:
                if not is_assignment and '"' not in token and any(c.isspace() for c in str(temp_dir)):
                    raise ValueError("unquoted temporary directory")
                value = re.sub(_TEMP_VAR, lambda _: str(temp_dir), value, count=1)
            elif re.fullmatch(_TEMP_WORD, token) and not is_assignment:
                raise ValueError("unsupported shell expansion")
            # Reject decorated tilde words before shlex's quote removal can change path expansion.
            if value.startswith("~") and token != value:
                raise ValueError("quoted or escaped tilde word")
            if is_assignment:
                if "~" in value and value != token:
                    raise ValueError("quoted or escaped tilde assignment")
                part.assignments.append(value)
            elif redirect:
                part.targets.append(value)
            else:
                part.words.append(value)
                part.last_word = token
            redirect = False
        elif token.strip(" \t"):
            part.has_non_shell_space = True
    if redirect or any(not part.words for part in parts):
        raise ValueError("empty command or redirect")
    return parts


def _prefix(command: str) -> list[str] | None:
    try:
        parsed = _parts(command)
    except ValueError:
        return None
    if len(parsed) != 1 or parsed[0].targets:
        return None
    return [*parsed[0].assignments, *parsed[0].words]


def rule_errors(rules: PromptRules) -> list[str]:
    """Report rules the matcher cannot use as a single command prefix."""
    errors: list[str] = []
    for outcome in ("deny", "ask", "approve", "read"):
        for rule in getattr(rules, outcome):
            if _prefix(rule) is None:
                errors.append(f"prompts.{outcome}: unusable rule {rule!r} (expected a supported command prefix)")
    return errors


def _inside(value: str, cwd: Path, roots: tuple[Path, ...]) -> bool:
    try:
        path = Path(value).expanduser()
        lexical = cwd / path
        path = lexical.resolve()
        home = Path.home()
        if any(lexical.is_relative_to(home / name) for name in (".ssh", ".config", ".codex")):
            return False
        if path.is_relative_to("/etc"):
            return False
        if any(path.is_relative_to(home / name) for name in (".ssh", ".config", ".codex")):
            return False
        if any(part.startswith(".claude") for part in (*lexical.parts, *path.parts)):
            return False
        return any(path.is_relative_to(root.resolve()) for root in roots)
    except (OSError, RuntimeError, ValueError):
        return False


def _read_safe(tool: str, args: list[str], cwd: Path) -> bool:
    if tool == "jq" and any(
        re.search(r"\b(?:import|include|env|ENV|modulemeta|get_search_list)\b", arg)
        or (arg.startswith("-") and not arg.startswith("--") and "f" in arg)
        for arg in args
    ):
        return False
    if tool == "diff" and any(
        arg.startswith("-") and not arg.startswith("--") and "r" in arg for arg in args
    ):
        return False
    if tool == "uniq" and sum(not arg.startswith("-") for arg in args) > 1:
        return False
    if tool == "sed":
        # Only print scripts: the full sed language can write files and execute programs.
        if len(args) < 2 or args[0] != "-n" or not re.fullmatch(
            r"(?:(?:[0-9]+|\$|/[^/\\]*/)(?:,(?:[0-9]+|\$|/[^/\\]*/))?)?p", args[1]
        ):
            return False
        args = args[2:]
        if any(arg.startswith("-") and arg != "--" for arg in args):
            return False
    blocked_flags = {"grep": "rRd", "ls": "RL", "git": "RL"}.get(tool, "")
    if any(
        arg.startswith("-") and not arg.startswith("--")
        and any(flag in arg[1:] for flag in blocked_flags) for arg in args
    ):
        return False
    if tool == "find":
        safe = {"-name", "-iname", "-path", "-ipath", "-type", "-maxdepth", "-mindepth",
                "-print", "-print0", "-size", "-mtime", "-mmin", "-empty", "-not", "-a", "-o"}
        if any(arg.startswith("-") and arg not in safe for arg in args):
            return False
    dangerous = ("--output", "--pre", "--hostname-bin", "--compress-program", "--upload-pack",
                 "--exec", "--ext-diff", "--textconv", "--config", "--include", "--follow",
                 "--debugger", "--run-tests", "--in-place", "--set", "--file",
                 "--dereference-recursive")
    if tool == "grep":
        dangerous += ("--recursive", "--directories")
    if tool == "diff":
        dangerous += ("--recursive",)
    if tool == "jq":
        # Reading filter files here would make matching depend on mutable program contents.
        dangerous += ("--from-file",)
    for arg in args:
        option = arg.split("=", 1)[0]
        if option.startswith("--") and option != "--" and any(
            option.startswith(blocked) or blocked.startswith(option) for blocked in dangerous
        ):
            return False
    if tool in ("sort", "date") and any(
        arg.startswith("-") and not arg.startswith("--") and
        any(flag in arg[1:] for flag in ("o" if tool == "sort" else "sf")) for arg in args
    ):
        return False
    if tool == "rg" and any(arg.startswith("-") and "L" in arg for arg in args):
        return False
    if tool == "diff":
        try:
            # Directory diff follows child symlinks even without recursive mode.
            return not any((cwd / Path(arg).expanduser()).is_dir() for arg in args)
        except (OSError, RuntimeError, ValueError):
            return False
    return True


def _path_safe(value: str, cwd: Path, roots: tuple[Path, ...]) -> bool:
    try:
        path = cwd / Path(value).expanduser()
        path_like = bool(value) and ("/" in value or value.startswith(("~", "."))
                                     or path.exists() or path.is_symlink())
        return not path_like or _inside(value, cwd, roots)
    except (OSError, RuntimeError, ValueError):
        return False


def _assignments_safe(assignments: list[str], cwd: Path | None, roots: tuple[Path, ...], read: bool) -> bool:
    for assignment in assignments:
        name, value = assignment.split("=", 1)
        if name in {"PATH", "HOME", "BASH_ENV", "ENV", "TMPDIR"} or name.startswith("LD_"):
            return False
        if read and (name in {"GIT_EXTERNAL_DIFF", "PAGER"} or name.startswith("GIT_CONFIG_")
                     or name.endswith("_PAGER")):
            return False
        if re.match(_TEMP_VAR, value) or (
            cwd is not None and any(not _path_safe(entry, cwd, roots) for entry in value.split(":"))
        ):
            return False
    return True


def _pytest_temp_safe(value: str, cwd: Path) -> bool:
    # This is a path boundary. Pytest creates the directory.
    root = Path("/tmp")  # nosec B108
    path = Path(value)
    try:
        return path.is_relative_to(root) and path.resolve() != root.resolve() and _inside(value, cwd, (root,))
    except (OSError, RuntimeError, ValueError):
        return False


def _arguments_safe(
    tool: str, args: list[str], cwd: Path, roots: tuple[Path, ...], read: bool, pytest_start: int,
) -> bool:
    if tool == "coban":
        # Local report commands take prose and metadata only.
        return True
    if tool == "sed" and read:
        args = args[2:]
    text_options = {"-m", "--message"} if tool == "git" and args[:1] == ["commit"] else set()
    skip_text = False
    options = True
    arguments = iter(enumerate(args))
    for index, arg in arguments:
        if skip_text:
            skip_text = False
            continue
        if tool == "git" and args[:1] == ["show"] and re.fullmatch(r"[A-Za-z0-9_@^~.\-]+:.+", arg):
            continue
        if options and arg == "--":
            options = False
            continue
        if options and arg.startswith("-"):
            option, equals, value = arg.partition("=")
            if index >= pytest_start and option == "--basetemp":
                if not equals:
                    _, value = next(arguments, (-1, ""))
                    if not value or value.startswith("-"):
                        return False
                if _pytest_temp_safe(value, cwd):
                    continue
            elif option in text_options:
                skip_text = not equals
                continue
            elif not equals:
                if "/" in option or "~" in option:
                    return False
                value = option[2:] if not option.startswith("--") else ""
        else:
            value = arg
        if not _path_safe(value, cwd, roots):
            return False
    return True


def _python_script(args: list[str]) -> str:
    for arg in args:
        if not re.fullmatch(r"-[Bu]+", arg):
            return arg if not arg.startswith("-") and arg.endswith(".py") else ""
    return ""


def _approval_safe(
    part: list[str], prefix: list[str], cwd: Path | None, roots: tuple[Path, ...], read: bool,
) -> bool:
    tool, *args = part
    rule_command = next((index for index, word in enumerate(prefix) if not re.match(_ASSIGNMENT, word)), len(prefix))
    command_prefix = prefix[rule_command:]
    if tool in {"tmux", "cd", "env"} or prefix in (["checks"], ["coban"], ["uv", "run", "--project"]):
        return False
    if tool == "coban" and not any(tuple(args[:len(report)]) == report for report in _COBAN_REPORTS):
        return False
    info = len(command_prefix) == 2 and command_prefix[1] in {"--help", "--version"}
    if info and part != command_prefix:
        return False
    if tuple(command_prefix) in _PYTHON_SCRIPT_RULES:
        script = _python_script(part[len(command_prefix) - 1:])
        if cwd is None or not script or not _inside(script, cwd, (cwd,)):
            return False
        try:
            if not (cwd / Path(script).expanduser()).is_file():
                return False
        except (OSError, RuntimeError, ValueError):
            return False
    if command_prefix == ["npm", "run"] and (len(args) < 2 or not args[1] or args[1].startswith("-")):
        return False
    if command_prefix in (["npm", "run"], ["npm", "test"]):
        extra = args[2:] if command_prefix == ["npm", "run"] else args[1:]
        if extra and extra[0] != "--":
            return False
    if tool == "git":
        while args[:1] == ["-C"]:
            if len(args) < 2 or cwd is None or not _inside(args[1], cwd, roots):
                return False
            cwd = (cwd / Path(args[1]).expanduser()).resolve()
            args = args[2:]
        if args and (args[0] == "ls-remote" or args[0].startswith("-") and not info):
            return False
    command = [tool, *args]
    if tool == "corepack":
        command = args
    if tuple(command[:2]) in {
        ("npm", "view"), ("npm", "ci"), ("npm", "install"), ("pnpm", "install"), ("uv", "lock"), ("uv", "sync"),
    }:
        return False
    if cwd is None:
        return not read
    if "/" in tool and not _inside(tool, cwd, roots):
        return False
    pytest_start = next((len(base) - 1 for base in _PYTEST_PREFIXES
                         if not read and prefix[rule_command:rule_command + len(base)] == base), len(args))
    return (not read or bool(roots) and _read_safe(tool, args, cwd)) and _arguments_safe(
        tool, args, cwd, roots, read, pytest_start,
    )


def _unwrap_env(part: list[str]) -> tuple[list[str], list[str], set[str]]:
    if part[0] != "env":
        return part, [], set()
    index = 1
    unset: set[str] = set()
    while part[index:index + 1] == ["-u"]:
        if index + 1 >= len(part) or not re.fullmatch(_ASSIGNMENT, part[index + 1] + "="):
            return part, [], set()
        unset.add(part[index + 1])
        index += 2
    start = index
    while index < len(part) and re.match(_ASSIGNMENT, part[index]):
        index += 1
    # env also treats non-identifier names containing "=" as assignments.
    if 1 < index < len(part) and part[index] and not part[index].startswith("-") and "=" not in part[index]:
        return part[index:], part[start:index], unset
    return part, [], set()


def _unwrap_timeout(part: list[str]) -> list[str]:
    index = 1
    while index < len(part):
        option, equals, value = part[index].partition("=")
        if (option in ("-s", "-k") and not equals) or option in ("--signal", "--kill-after"):
            if not equals:
                index += 1
                value = part[index] if index < len(part) else ""
            pattern = _SIGNAL if option in ("-s", "--signal") else _DURATION
            if not re.fullmatch(pattern, value):
                return part
            index += 1
        else:
            break
    if (index + 1 < len(part) and re.fullmatch(_DURATION, part[index])
            and part[index + 1] and not part[index + 1].startswith("-")
            and not re.match(_ASSIGNMENT, part[index + 1])):
        return part[index + 1:]
    return part


def _without_pytest_extras(part: list[str]) -> list[str]:
    if part[:2] != ["uv", "run"]:
        return part
    index = 2
    while index < len(part):
        option, equals, extra = part[index].partition("=")
        if part[index] == "--all-extras":
            index += 1
            continue
        if option != "--extra":
            break
        if not equals:
            index += 1
            extra = part[index] if index < len(part) else ""
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", extra):
            return part
        index += 1
    if index > 2 and part[index:index + 1] == ["pytest"]:
        return [*part[:2], *part[index:]]
    return part


def _matches_prefix(part: list[str], assignments: list[str], words: list[str]) -> bool:
    candidate = [*assignments, *part] if re.match(_ASSIGNMENT, words[0]) else part
    if words[-1] == ":script.py":
        command_start = next((index for index, word in enumerate(words) if not re.match(_ASSIGNMENT, word)), len(words))
        if tuple(words[command_start:]) in _PYTHON_SCRIPT_RULES:
            return candidate[:len(words) - 1] == words[:-1] and bool(_python_script(candidate[len(words) - 1:]))
    # A final # admits exactly one non-empty ref on the same repository word.
    if words[-1].endswith("#"):
        return (len(candidate) == len(words) and candidate[:-1] == words[:-1]
                and candidate[-1].startswith(words[-1])
                and re.fullmatch(r"(?!-)[0-9A-Za-z._/-]+", candidate[-1][len(words[-1]):]) is not None)
    return candidate[:len(words)] == words


@dataclass
class _Candidate:
    variants: list[tuple[list[str], list[str], list[str]]] = field(default_factory=list)
    cwd: Path | None = None
    assignments: list[str] = field(default_factory=list)
    approval_variants: int = 0
    needs_rule: bool = True
    reason: str = ""


def _candidates(
    command: str, cwd: Path | None, read_roots: tuple[Path, ...], write_roots: tuple[Path, ...],
    *, temp_dir: Path | None, can_approve: bool = True, shell_script: bool = False,
    inherited_env: dict[str, str] | None = None,
) -> Iterator[_Candidate]:
    try:
        parts = _parts(command, temp_dir)
    except ValueError as exc:
        reason = "no rule for inline code" if str(exc) == "no rule for inline code" else (
            "unparsable or unsupported shell syntax"
        )
        yield _Candidate(reason=reason)
        return

    for parsed in parts:
        part = parsed.words
        assignments = parsed.assignments.copy()
        local = assignments.copy()
        environment = inherited_env.copy() if inherited_env is not None else {}
        environment.update((a.split("=", 1)[0], a) for a in assignments)
        variants = [(part, local, list(environment.values()) if inherited_env else [])]
        script_temp_dir = temp_dir
        has_timeout = False
        while part[0] in {"env", "timeout"}:
            if part[0] == "env":
                inner, added, unset = _unwrap_env(part)
                assignments.extend(added)
                local = [*(a for a in local if a.split("=", 1)[0] not in unset), *added]
                for name in unset:
                    environment.pop(name, None)
                environment.update((a.split("=", 1)[0], a) for a in added)
                if "TMPDIR" in unset:
                    # The invoking shell has already expanded its own words and redirects.
                    script_temp_dir = None
            else:
                inner = _unwrap_timeout(part)
                has_timeout = True
            if inner is part:
                break
            part = inner
            variants.append((part, local, list(environment.values()) if inherited_env else []))
        variants.reverse()
        pytest_part = _without_pytest_extras(part)
        if pytest_part is not part:
            variants.insert(1, (pytest_part, *variants[0][1:]))

        safe = can_approve and all(
            cwd is not None and (target == "/dev/null" or _inside(target, cwd, write_roots))
            for target in parsed.targets
        )
        is_shell = part[0] in {"bash", "sh"} and len(part) > 1 and part[1].startswith("-")
        if parsed.has_non_shell_space and (shell_script or has_timeout or is_shell):
            safe = False
        if is_shell:
            yield _Candidate(variants, needs_rule=False)
            if part[1:-1] in (["-c"], ["-lc"], ["-l", "-c"]) and re.fullmatch(_SCRIPT, parsed.last_word):
                safe = safe and _assignments_safe(assignments, cwd, read_roots, read=True) and not any(
                    a.startswith(("BASH", "SHELLOPTS=", "CDPATH=", "POSIXLY_CORRECT=")) for a in assignments
                )
                yield from _candidates(part[-1], cwd, read_roots, write_roots,
                                       temp_dir=script_temp_dir, can_approve=safe, shell_script=True,
                                       inherited_env=environment)
            else:
                yield _Candidate()
            continue

        approval_variants = 2 if pytest_part is not part else 1
        yield _Candidate(variants, cwd, assignments, approval_variants if safe and part[0] != "timeout" else 0)


def match(
    command: str, rules: PromptRules, alternates: tuple[str, ...] = (),
    *, cwd: Path | None = None, read_roots: tuple[Path, ...] = (),
    write_roots: tuple[Path, ...] = (), terminal_wrap: bool = False,
) -> Match:
    """Match commands within the supplied roots, including timeout and literal shell scripts."""
    if alternates:
        candidates = (command, *alternates)
        decisions = [match(candidate, rules, cwd=cwd, read_roots=read_roots,
                           write_roots=write_roots) for candidate in candidates]
        for outcome in ("deny", "ask"):
            for candidate, decision in zip(candidates, decisions, strict=True):
                if decision.outcome == outcome and (
                    not terminal_wrap or "\n" not in candidate or outcome == "deny" or decision.rule
                ):
                    return decision
        return decisions[0]
    temp_dir = cwd / TASK_DIR / "tmp" if cwd is not None else None
    candidates = list(_candidates(command, cwd, read_roots, write_roots,
                                  temp_dir=temp_dir if temp_dir is not None and temp_dir.is_dir() else None))
    approved: dict[int, str] = {}
    for outcome in ("deny", "ask", "approve", "read"):
        prefixes = [(rule, words) for rule in getattr(rules, outcome) if (words := _prefix(rule)) is not None]
        for index, candidate in enumerate(candidates):
            variants = candidate.variants
            if outcome in ("approve", "read"):
                variants = variants[:candidate.approval_variants]
            for rule, words in prefixes:
                # Check inherited assignments without hiding rules for explicit ones.
                matched_part = next((part for part, local, effective in variants
                                     if _matches_prefix(part, local, words)
                                     or effective and _matches_prefix(part, effective, words)), None)
                if matched_part is None:
                    continue
                if outcome == "deny":
                    return Match("deny", rule, f"matches deny rule {rule}")
                if outcome == "ask":
                    return Match("ask", rule, f"needs the user (matches ask rule {rule})")
                read = outcome == "read"
                if (not _assignments_safe(candidate.assignments, candidate.cwd, read_roots, read)
                        or not _approval_safe(matched_part, words, candidate.cwd, read_roots, read)):
                    continue
                approved.setdefault(index, rule)
                break
    if len(approved) == sum(candidate.needs_rule for candidate in candidates):
        return Match("approve", ", ".join(dict.fromkeys(approved.values())))
    return Match("ask", reason=next((candidate.reason for candidate in candidates if candidate.reason),
                                    "no matching approve rule"))
