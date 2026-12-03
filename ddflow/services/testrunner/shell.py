"""Reading a test command as the shell would: its invocations, cut at control operators.

Shared by every adapter. Syntax this reading does not model (subshells, `$` expansion, backticks,
escapes, comments) is "cannot tell", which every caller treats as the safe side: the command may
stop early and an appended argument may not reach its runner.
"""

from __future__ import annotations

import shlex

#: Shell syntax this reading does not model (comments, subshells, `$` expansions and command
#: substitution, backticks, escapes and line continuations): outside quotes, and inside double
#: quotes where `$`, a backtick and a backslash still act, a command with any is "cannot tell".
_UNMODELLED = frozenset("()`#$\\")


def _newlines_as_separators(command: str) -> str:
    """``command`` with each newline outside quotes made a `;` (the shell ends a command there).
    A ValueError for syntax this reading does not model (`_UNMODELLED` outside quotes), which
    `fail_fast` reads as "cannot tell" and so as a command that may stop early."""
    out: list[str] = []
    quote = ""
    for ch in command:
        if quote:
            if quote == '"' and ch in "$`\\":
                raise ValueError(f"unmodelled shell syntax {ch!r} in double quotes")
            quote = "" if ch == quote else quote
            out.append(ch)
        elif ch in _UNMODELLED:
            raise ValueError(f"unmodelled shell syntax {ch!r}")
        elif ch in "'\"":
            quote = ch
            out.append(ch)
        else:
            out.append(" ; " if ch == "\n" else ch)
    return "".join(out)


#: The control operators that end one invocation and start another.
_SEPARATORS = frozenset({";", ";;", "|", "||", "|&", "&", "&&"})


def _segments(command: str) -> list[list[str]]:
    """``command``'s words cut at shell control operators (`&&`, `||`, `;`, `|`) and at the
    newlines that end a command: one list per invocation. A ValueError for a command shlex
    cannot read."""
    lex = shlex.shlex(_newlines_as_separators(command), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""  # comments are already dropped, by the shell's rule
    segments: list[list[str]] = [[]]
    for word in lex:
        if word in _SEPARATORS:  # a redirection (`<`, `>`, `2>&1`) stays in its invocation
            segments.append([])
        else:
            segments[-1].append(word)
    return segments


def single_invocation(command: str, allow_separator: bool = False) -> list[str] | None:
    """The words of ``command`` when it is ONE invocation with an open end nowhere (no `a && b`,
    no trailing `;`, no bare `--` unless ``allow_separator``), else None; None too for a command that cannot be read."""
    try:
        segments = [segment for segment in _segments(command) if segment]
    except ValueError:
        return None
    ends_open = command.rstrip(" \t\r").endswith(("\n", ";", "&", "|", "\\"))
    if len(segments) != 1 or ends_open or ("--" in segments[0] and not allow_separator):
        return None
    return segments[0]
