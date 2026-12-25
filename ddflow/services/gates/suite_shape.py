"""Does a command gate start a whole test suite on this host? (split out of `runner`, r-small-files)

The suite lock is held for a run that starts a full suite, and for nothing else: a no-op
(`true`, `echo ...`) or a `ddflow ci run` (which takes the lock itself) must not queue on it.
"""

from __future__ import annotations

import shlex

from .. import workers as WK
from .defs import GateDef

#: Command names that run NO test suite at all: POSIX no-ops and trivial shell builtins. A
#: `unit_tests` gate whose command is one of these must not be read as a full suite
#: (B-suite-lock-trivial-foreign-gate): `ddflow config.toml` documents the real suite
#: spellings (`npm test`, `cargo test`, `go test ./...`, `make check`), which keep the lock.
#: `test` and `[` are deliberately NOT here: a real suite binary named `test` (./test) must
#: keep the lock, so the ambiguous names over-lock (the safe direction).
_NO_SUITE = frozenset({"true", "false", ":", "echo", "printf", "date", "sleep", "pwd", "exit"})

#: Any of these makes the line a compound (at least two jobs), never a lone no-op.
_COMPOUND = ("&&", "||", "|", ";", "&", "$(", "<(", ">(", "\n", "`")

#: Shell words that lead a command to another: walk them (and their flag args) off.
_PREFIX = ("uv", "run", "env", "command", "builtin", "exec")


def _is_trivial(command: str) -> bool:
    """Is ``command`` a known non-suite no-op (`true`, `false`, `:`, `echo ...`)? A no-op names
    no test file, so the naive whole-suite read would queue it on the lock although it runs
    nothing but a shell builtin.

    The WHOLE command must be the no-op: any shell compound or substitution
    (`true; make check`, `true &&pytest`, `true <(pytest)`) still runs a suite, so it is not
    trivial."""
    if any(c in command for c in _COMPOUND):
        return False
    try:
        words = shlex.split(command, comments=True, posix=True)
    except ValueError:
        return False
    while words and (words[0] in _PREFIX or "=" in words[0] or words[0].startswith("-")):
        words = words[1:]  # the same prefix `_runs_ddflow_ci` walks off, plus its flag args
    if not words:
        return True  # a lone assignment (`A=B`) runs no command at all
    return words[0].rsplit("/", 1)[-1] in _NO_SUITE


#: The gates whose command is the project's whole suite: the `unit_tests` gate, the whole-suite run of
#: a red-branch standalone proof (`red_proof`), and the scheduled run (`cirun.deferred`), which is the
#: largest of them and used to hold no slot (B-deferred-slot).
SUITE_GATES = ("unit_tests", "merge_standalone", "deferred_full")


def _runs_whole_suite(gdef: GateDef) -> bool:
    """Does this gate start a full test suite on this host? One of `SUITE_GATES`, unless its
    command names test files (a narrowed run), is a known no-op (`true`), or is a `ddflow ci
    run`, which takes the lock itself (taking it here too would wait on ourselves)."""
    if gdef.id not in SUITE_GATES or _runs_ddflow_ci(gdef.command):
        return False
    if WK.count_test_files(gdef.command) is not None:
        return False
    return not _is_trivial(gdef.command)


_SHELL_OPERATORS = frozenset({";", "&&", "||", "|", "&", "(", ")"})


def _runs_ddflow_ci(command: str) -> bool:
    """Is the whole compound-free command one `ddflow [globals] ci ...` invocation?"""
    return _without_nested_global_options(_nested_ci_tokens(command))[:1] == ["ci"]


def _has_outer_substitution(command: str) -> bool:
    """Whether command substitution executes in the outer shell, not a single-quoted child."""
    single = double = escaped = comment = False
    for at, char in enumerate(command):
        if comment:
            comment = char != "\n"
        elif escaped:
            escaped = False
        elif char == "\\" and not single:
            escaped = True
        elif char == "'" and not double:
            single = not single
        elif char == '"' and not single:
            double = not double
        elif char == "#" and not single and not double and (at == 0 or command[at - 1].isspace()):
            comment = True
        elif not single and (char == "`" or (char == "$" and command[at + 1 : at + 2] == "(")):
            return True
    return False


_NESTED_CI_VALUE_OPTIONS = frozenset({"--repo", "--agent", "-a", "--reason"})


def _nested_ci_tokens(command: str) -> list[str]:
    """The ddflow tail of one shell command, without prefixes or unsafe composition."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return []
    if words[-1:] == [";"]:
        words = words[:-1]
    if (
        not words
        or "\n" in command
        or any(word in _SHELL_OPERATORS or word == "|&" for word in words)
        or _has_outer_substitution(command)
    ):
        return []
    while words and (words[0] in ("uv", "run", "env") or "=" in words[0]):
        words = words[1:]
    if not words or words[0].rsplit("/", 1)[-1] != "ddflow":
        return []
    return words[1:]


def _without_nested_global_options(words: list[str]) -> list[str]:
    """The subcommand tail after the CLI's supported global options."""
    while words and words[0].startswith("-"):
        if words[0] in ("--json", "--allow-older-version"):
            words = words[1:]
        elif words[0] in _NESTED_CI_VALUE_OPTIONS and len(words) > 1:
            words = words[2:]
        elif words[0].split("=", 1)[0] in _NESTED_CI_VALUE_OPTIONS:
            words = words[1:]
        else:
            break
    return words


def _runs_nested_ci(command: str) -> bool:
    """One nested `ddflow [global options] ci run`, with no additional shell command."""
    words = _without_nested_global_options(_nested_ci_tokens(command))
    if words[:1] != ["ci"]:
        return False
    return _without_nested_global_options(words[1:])[:1] == ["run"]
