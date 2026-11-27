"""The shell constructs the forbidden-command check reads THROUGH (split out of `forbidden.py`).

The guard targets an agent's mistakes, not an adversary (D-scope-focus-2026-11 (10)): there is
no full shell parser. It reads the ordinary shapes an agent writes as the commands they hold:

* a leading reserved word or brace (`{ cmd; }`, `if cmd; then cmd; fi`, `for ..; do cmd; done`,
  `! cmd`, `function f { cmd; }`) is dropped, so the command after it is the command;
* `eval ARGS` runs its arguments joined, `sh`/`bash` fed a script on stdin (a here-string, a
  here-doc, or `echo SCRIPT | sh`) runs that script, `find ... -exec CMD {} ;` runs `CMD`;
* a wrapper such as `setsid` or `ionice` is skipped like `sudo` and `nohup`.

What it does NOT read: a name or script built at run time (`eval "$x"`, `sh script.sh`, `cat f | sh`),
an interpreter's own string (`python -c`, `perl -e`), or a path hidden behind a variable.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Iterable

from .forbidden_discard import _head
from .forbidden_shell import terminates

#: Reserved words and the brace that open a command position: what follows IS the command.
_OPENERS = frozenset({"{", "if", "then", "else", "elif", "do", "while", "until", "!", "}"})

_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_FINDERS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_ACTION_END = frozenset({";", "+"})
_ECHOES = frozenset({"echo", "printf"})
_ECHO_OPT = re.compile(r"-[neE]+")


class Cmd(list):
    """One command's words, with the stage before it when a `|` fed it (`prev`) and, for a
    command derived from another, the text to show in a refusal (`shown`)."""

    prev: Cmd | None = None
    shown: str = ""

    def __init__(self, words: Iterable[str] = (), prev: Cmd | None = None, shown: str = "") -> None:
        super().__init__(words)
        self.prev = prev
        self.shown = shown


def keeps_find_action(cur: list[str], word: str) -> bool:
    """Whether the `;` or `+` at `word` ends a `find -exec` action that is still open in `cur`
    (so it stays a word of the find, not a command separator): `find . -exec rm {} ; -delete`."""
    if word not in _ACTION_END:
        return False
    open_action = False
    for w in cur:
        if w in _FINDERS:
            open_action = True
        elif w in _ACTION_END:
            open_action = False
    return open_action


def line_words(line: str) -> list[str]:
    """One logical line as shell words, the operators (`;`, `|`, `&&`, parens) as words of
    their own; an unterminated quote is judged as written."""
    lex = shlex.shlex(line, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        return list(lex)
    except ValueError:
        return line.split()


def strip_openers(words: list[str]) -> list[str]:
    """`words` without the reserved words and braces that only open a command position, and
    without a `function NAME` header: `{ pkill x` is `pkill x`; a bare `}`, `fi`, `done` or
    `esac` is no command at all."""
    i = 0
    while i < len(words):
        w = words[i]
        if w in _OPENERS:
            i += 1
        elif w == "function" and i + 1 < len(words):
            i += 2
        elif w == "time":  # a reserved word: `time -p { cmd; }`
            i += 1
            while i < len(words) and words[i] in {"-p", "--"}:
                i += 1
        else:
            break
    rest = words[i:]
    return [] if rest and rest[0] in {"fi", "done", "esac"} and len(rest) == 1 else rest


def _base(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _is_shell(head: list[str]) -> bool:
    return bool(head) and _base(head[0]) in _SHELLS


#: Shell options that take their value as the next word (`sh -o pipefail`, `bash --rcfile F`).
_VALUED_OPTS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})


def _reads_stdin(head: list[str]) -> bool:
    """A shell with no `-c` string and no script operand reads its program from stdin."""
    i = 1
    while i < len(head):
        w = head[i]
        if w in _VALUED_OPTS or (
            w.startswith(("-", "+")) and not w.startswith("--") and w[-1] in "oO"
        ):
            i += 2  # the option and its value (`-o pipefail`, `-xo pipefail`)
            continue
        if w.startswith(("-", "+")):
            if not w.startswith("--") and "c" in w:
                return False  # `-c`: the program is the next word, not stdin
            i += 1
            continue
        return False  # a script operand
    return True


def _echoed(prev: Cmd | None) -> list[str]:
    """The text a piped `echo`/`printf` stage prints: its arguments joined, and each alone
    (a `printf '%s\\n' 'cmd'` prints `cmd` on a line of its own)."""
    if prev is None:
        return []
    head = _head(prev)
    if not head or _base(head[0]) not in _ECHOES:
        return []
    args = head[1:]
    while args and _ECHO_OPT.fullmatch(args[0]):
        args = args[1:]
    return [" ".join(args), *args] if args else []


def find_parts(head: list[str]) -> tuple[list[str], list[list[str]], bool]:
    """A `find` command as (start paths, the commands its -exec/-ok actions run, `-delete`
    present). A `{}` in an action stands for each start path."""
    i = 1
    while i < len(head) and head[i] in {"-H", "-L", "-P"}:
        i += 1
    paths: list[str] = []
    while i < len(head) and not head[i].startswith(("-", "(", "!")):
        paths.append(head[i])
        i += 1
    actions: list[list[str]] = []
    delete = False
    while i < len(head):
        w = head[i]
        if w == "-delete":
            delete = True
        elif w in _FINDERS:
            j = i + 1
            while j < len(head) and head[j] not in _ACTION_END:
                j += 1
            action = head[i + 1 : j]
            actions.append(action)
            i = j
        i += 1
    return paths or ["."], actions, delete


def _with_paths(action: list[str], paths: list[str]) -> list[str]:
    out: list[str] = []
    for w in action:
        out.extend(paths if w == "{}" else [w])
    return out


def derive(cmd: Cmd, head: list[str]) -> tuple[list[str], list[Cmd]]:
    """What `cmd` (whose own words, wrappers dropped, are `head`) runs besides itself: a
    list of command TEXT to scan again, and of derived commands."""
    texts: list[str] = []
    cmds: list[Cmd] = []
    if not head:
        return texts, cmds
    name = _base(head[0])
    if name == "eval" and len(head) > 1:
        texts.append(" ".join(head[1:]))
    elif name == "find":
        paths, actions, _delete = find_parts(head)
        for action in actions:
            if action:
                cmds.append(Cmd(_with_paths(action, paths)))
    elif _is_shell(head):
        if "<<<" in head and head.index("<<<") + 1 < len(head):
            texts.append(head[head.index("<<<") + 1])
        elif _reads_stdin(head):
            texts.extend(_echoed(cmd.prev))
    if len(head) < len(cmd) and "xargs" in cmd[: len(cmd) - len(head)]:
        for t in _echoed(cmd.prev)[1:]:  # `echo PATH | xargs rm -rf`
            cmds.append(Cmd([*head, *t.split()]))
    return texts, cmds


def shell_heredocs(text: str, openers: Callable[[str, str], tuple[list[str], str]]) -> list[str]:
    """The bodies of here-documents on a line with a shell stage (`bash <<EOF`, `cat <<EOF | sh`):
    the shell runs one of them (which is not worth parsing: each is scanned), so it is commands, not data. `openers(line,
    quote)` is `forbidden_shell._heredoc_openers`."""
    lines = text.split("\n")
    bodies: list[str] = []
    i, quote = 0, ""
    while i < len(lines):
        line = lines[i]
        i += 1
        names, quote = openers(line, quote)
        got: list[str] = []
        for name in names:
            end = next((j for j in range(i, len(lines)) if terminates(lines[j], name)), None)
            if end is None:
                break  # an unterminated body runs to the end: no later marker claims its lines
            got.append("\n".join(lines[i:end]))
            i = end + 1
        if got and _line_has_shell(line):
            bodies.extend(got)  # which one the shell reads is not worth parsing: scan each
    return bodies


def _line_has_shell(line: str) -> bool:
    """Whether a stage of `line` IS a shell (`grep -w sh <<EOF` names one as data, and is not)."""
    words = line_words(line)
    stage: list[str] = []
    for w in [*words, ";"]:
        if w in {";", "&&", "||", "|", "&", "|&", "(", ")"}:
            if _is_shell(_head(strip_openers(stage))):
                return True
            stage = []
        else:
            stage.append(w)
    return False
