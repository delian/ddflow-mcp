"""A pytest with no file, directory or node-id target runs the WHOLE suite (Bb1af01a9a1).

D-agent-test-etiquette: an agent never starts the whole suite by hand. Two lanes did it by
accident: `pytest "${files[@]}"` with an empty array (the shell expands it to nothing) and a
`-k`/`-m` with no path (those narrow what RUNS, not what is collected). The command hook
(`forbidden`) asks here and refuses such a command.

Only a LITERAL target counts: a bare `$var`, `"${files[@]}"` or an expansion of a command
substitution (which the hook cannot expand, and which may be empty) is no target, while
`$DIR/tests/x.py` is (its tail is literal). An explicit `tests/` (the gate runner's own
command, a deliberate whole-suite run) is a target, as is any file, directory or `::` node
id. `.` is the project root, the same whole suite. A run that only collects or prints
(`--collect-only`, `--help`, `--version`, ...) starts no test and is left alone.
"""

from __future__ import annotations

import re
from collections.abc import Callable

#: pytest options whose value is the NEXT word (`-k expr`, `-n 4`, `--timeout 420`), so that
#: value is not mistaken for a target. An option missing here makes its value look like a
#: target, which lets the command through: the guard fails open, never closed.
_VALUED = frozenset(
    {
        "-k", "-m", "-n", "-p", "-c", "-o", "-W", "-r", "-X", "--maxfail", "--timeout",
        "--timeout-method", "--durations", "--durations-min", "--tb", "--junitxml", "--junit-prefix",
        "--basetemp", "--rootdir", "--confcutdir", "--import-mode", "--log-level", "--log-file",
        "--capture", "--color", "--dist", "--numprocesses", "--maxprocesses", "--tx", "--deselect",
        "--ignore", "--ignore-glob", "--override-ini", "--show-capture",
        "--cov-report", "--cov-config", "--randomly-seed", "--splits", "--group", "--store-durations",
        "--durations-path", "--result-log", "--stepwise-skip", "--assert", "--doctest-glob",
        "--pythonwarnings", "--workers", "--max-worker-restart", "--loadscope",
    }
)  # fmt: skip

#: Options after which pytest runs nothing, whatever it was given.
_NO_RUN = frozenset(
    {
        "--collect-only", "--co", "-h", "--help", "--version", "-V", "--fixtures",
        "--fixtures-per-test", "--markers", "--setup-plan", "--trace-config",
    }
)  # fmt: skip

#: `uv run` options that take the next word (`uv run --with pytest-xdist pytest`).
_UV_VALUED = frozenset(
    {
        "--with", "--with-editable", "--with-requirements", "--python", "-p", "--extra", "--group",
        "--only-group", "--package", "--directory", "--project", "--env-file", "--index",
        "--default-index", "--index-url", "--extra-index-url", "--find-links", "-f", "--config-file",
        "--refresh-package", "--reinstall-package", "--upgrade-package", "-P", "--no-binary-package",
        "--no-build-package", "--cache-dir", "--keyring-provider", "--link-mode", "--resolution",
        "--prerelease", "--exclude-newer", "--color", "--allow-insecure-host", "--python-platform",
    }
)  # fmt: skip

#: Runners whose `run` subcommand launches the command that follows (`poetry run pytest`).
#: Plain launchers whose options precede the command (`setsid -f pytest`).
_LAUNCHERS = frozenset({"setsid", "stdbuf", "ionice", "chrt"})
_RUNNERS = frozenset({"poetry", "pdm", "pipenv", "hatch", "rye"})

_EXPANSION = re.compile(r"\$\{[^}]*\}|\$\w+|\$[@*#?!$-]|\$\([^)]*\)?|`[^`]*`?|[<>]\([^)]*\)?")
_ROOT = re.compile(r"/+|(?:\.\.?(?:/+|$))+")
_LITERAL = re.compile(r"[\w:.]")

INSTEAD = (
    "this pytest names no file, directory or node id, so it collects and runs the WHOLE "
    "suite (an empty `$array`/`$var` expands to nothing, and -k/-m only narrow what runs, "
    "not what is collected). Name the tests your change reaches: `ddflow tests --item <item>` "
    "lists them. What the item owes beyond them, its gates run: `ddflow gate run <item> ci`, then "
    "`ddflow gate run <item> unit_tests`. The whole suite is not an item's to run"
)


def unwrap(head: list[str]) -> list[str]:
    """The command a launcher runs: `uv run [options] CMD ...` and `poetry run CMD ...` give
    `CMD ...`; any other command is returned as it is. `uvx CMD` and `setsid CMD` run CMD too."""
    if not head:
        return head
    cmd = head[0].rsplit("/", 1)[-1]
    rest = head[1:]
    if cmd in _LAUNCHERS:
        run, valued = rest, frozenset()
    elif cmd == "uvx":
        run, valued = rest, _UV_VALUED
    elif cmd == "uv" and rest[:1] == ["run"]:
        run, valued = rest[1:], _UV_VALUED
    elif cmd in _RUNNERS and rest[:1] == ["run"]:
        run, valued = rest[1:], frozenset()
    else:
        return head
    i = 0
    while i < len(run):
        w = run[i]
        if w == "--":
            return run[i + 1 :]
        if not w.startswith("-"):
            return run[i:]
        i += 2 if w in valued else 1
    return []


def is_pytest(head: list[str]) -> bool:
    return bool(head) and head[0].rsplit("/", 1)[-1] in {"pytest", "py.test"}


def _is_target(word: str) -> bool:
    """Whether a positional word names something pytest will collect: a literal path or node
    id, not `.`, not an expansion that may be empty."""
    if not word or _ROOT.fullmatch(word):
        return False  # ".", "./", "..", "../", "../.." and "/": a root, never a named test
    if "$" in word or "`" in word or "<(" in word or ">(" in word:
        return bool(_LITERAL.search(_EXPANSION.sub("", word)))
    return True


def has_target(args: list[str]) -> bool:
    """Whether the pytest arguments `args` (after the command word) include a literal target,
    or ask for a run that starts no test (so a missing target is harmless)."""
    i = 0
    while i < len(args):
        w = args[i]
        if w == "--":
            return any(_is_target(x) for x in args[i + 1 :])
        if w in _NO_RUN:
            return True
        if w.startswith("-") and w != "-":
            i += 2 if w in _VALUED else 1
            continue
        if _is_target(w):
            return True
        i += 1
    return False


#: A redirection operator as a word of its own (`>`, `>>`, `>&`, `&>`, `>|`, `<`, `<<<`).
_REDIRECT = re.compile(r"&?(?:>{1,2}|<<-|<>|<{1,3})[&|]?")


def without_redirects(words: list[str]) -> list[str]:
    """``words`` without redirections: the file or stream a redirect names is no test target
    (`pytest > out.log` runs the whole suite). The descriptor before the operator goes too; an
    operator-looking word that is an option's value (`-k ">"`) stays."""
    out: list[str] = []
    skip = False
    for word in words:
        if skip:
            skip = False
        elif _REDIRECT.fullmatch(word) and not (out and out[-1] in _VALUED):
            if out and (out[-1].isdigit() or out[-1].startswith("{")) and out[-2:-1] != ["-n"]:
                out.pop()
            skip = True
        else:
            out.append(word)
    return out


def whole_suite(args: list[str]) -> bool:
    """True when a pytest given `args` would collect the whole project."""
    return not has_target(args)


#: What can execute or keep what a lookup printed: an expansion (`$?` is only a status), a command
#: or process substitution, `eval`, or a redirect anywhere but to /dev/null or another stream.
_USES_OUTPUT = re.compile(
    r"\$(?!\?)|`|[<>]\(|\beval\b|>(?![>|]?\s*/dev/null(?![\w/.-])|&\s*(?:\d|/dev/null(?![\w/.-])))"
)
#: Programs a pipe may feed on such a line: they only show what they read.
_READERS = frozenset({"cat", "grep", "head", "tail", "wc"})


def inert_lookup(
    words: list[str],
    line: str,
    commands: list[list[str]],
    head_of: Callable[[list[str]], list[str]],
) -> bool:
    """Whether ``words`` (one command of ``line``) only LOOKS a program up (`command -v pytest`) and
    nothing on the line can run what it printed. ``commands`` are all the line's commands: one fed
    by a pipe must be a reader. ``head_of`` drops a command's wrappers."""
    words = without_redirects(words)  # `>/dev/null command -v pytest` is the same lookup
    wrappers = words[: len(words) - len(head_of(words))]
    for i, word in enumerate(wrappers):
        if word == "command":
            for flag in wrappers[i + 1 :]:
                if flag == "--" or not flag.startswith("-"):
                    break
                if "v" in flag or "V" in flag:
                    return not _USES_OUTPUT.search(line) and all(
                        getattr(c, "prev", None) is None or c[0].rsplit("/", 1)[-1] in _READERS
                        for c in commands
                    )
    return False


#: `xargs` options that take the next word, so it is not mistaken for the command.
_XARGS_VALUED = frozenset({"-n", "-I", "-L", "-P", "-s", "-a", "-d", "-E", "-l"})


def xargs_guarded(words: list[str]) -> bool:
    """`xargs -r pytest` runs nothing on empty input, which is the safe form. Only the options
    BEFORE the command are xargs's own (`xargs pytest -r` hands `-r` to pytest)."""
    if not words or words[0].rsplit("/", 1)[-1] != "xargs":
        return False
    i = 1
    while i < len(words) and words[i].startswith("-"):
        if words[i] in {"-r", "--no-run-if-empty"}:
            return True
        i += 2 if words[i] in _XARGS_VALUED else 1
    return False
