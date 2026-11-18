"""The commands an agent is told never to run, refused before they run (DX-forbidden-commands-hook).

Evidence 2026-10-17: three subagents each ran `pkill` once against a brief that said never.
A prompt is a request; a PreToolUse hook is the harness refusing. This module is the decision
only -- `check` says whether a Bash command line breaks `[hooks].forbidden_commands` -- and
`record` writes the refusal down; `api.setup` wires them to the hook.

Matching is by words, not substrings, so `git log --grep pkill` and `git commit -m "git push"`
are not hits:

* the command line is cut into the commands of its pipelines and `;`/`&&`/`||` lists (and the
  string after `sh -c`), heredoc bodies dropped;
* an entry's first word must be the command's own word, after `sudo`/`env`/`timeout N`/`VAR=x`
  wrappers (for `git`, its subcommand, after `-C dir` and the other global options); a
  `python -m MOD` command also counts as `MOD`;
* the rest of the entry's words are matched in order among the command's arguments, a flag
  anywhere (`-rf` matches `-fr`; `--force` matches `--force=1`), a path by its tail.
An entry that starts with `-` is a flag and matches in any command.
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..adapters import git
from ..config import Config
from ..infra.log import EventLog
from . import sessions as S
from .gates import running as R

SOURCE = "forbidden-command"
#: `DDFLOW_HOOKS_ALLOW=pkill,git stash` lifts those entries for one session; `all` lifts all.
ENV_ALLOW = "DDFLOW_HOOKS_ALLOW"
PRIMARY = "@primary"

_WRAPPERS = frozenset(
    {
        "sudo", "env", "nohup", "time", "command", "exec", "nice", "xargs", "builtin", "doas",
        "timeout",
    }
)  # fmt: skip
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "|&", "(", ")", ";;"})
#: What may come right before a `#` that begins a comment: a blank, or an operator
#: (`)`, `(`, `<`, `>`, `;`, `&`, `|`) -- bash starts a comment after any of these, not
#: only after a blank. `{` and `}` are reserved words that need a blank, not operators:
#: a `#` glued to them is a literal `#` inside a word. `\r` is not a blank to the shell:
#: a `#` glued to it stays inside the word, so a `;` after it is a separator, not a comment
#: (B-forbidden-guard-multiline-quote-bypass critic #1). The one exception: a `)` that
#: closes a `$(` / `<(` / `>(` substitution is NOT a boundary (bash glues the `#` to the
#: substitution's value), decided in `_comment` against the recorded closing parens.
_COMMENT_BOUNDARY = " \t\n;|&()<>"
#: git's global options that take their value as the NEXT word.
_GIT_VALUED = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"})

#: `git stash` is forbidden because the stash stack is shared by every worktree, but these
#: subcommands only READ it; the entry refuses the writing verbs alone (B-hook-blocks-read-only-stash-list).
_STASH_READONLY = frozenset({"list", "show"})

#: What to do instead, by the entry's first words.
_INSTEAD = {
    "pkill": "kill only a process you started, by its pid (`kill <pid>`), or stop your own background job",
    "killall": "kill only a process you started, by its pid (`kill <pid>`), or stop your own background job",
    "git stash": "the stash stack is shared by every worktree: set work aside in a temporary WIP commit",
    "git push": "do not push: `ddflow merge` lands the work, and the operator pushes",
    "git reset": "never reset the primary checkout: work in your item's worktree, or make a WIP commit",
    "rm": "`.ddflow/` holds the event log, the source of truth: change it through ddflow commands",
}
_FLAG_INSTEAD = (
    "no force flags: fix what the tool refused. The one exception is "
    '`ddflow review <item> --force --reason "<why>"` for an extra review round '
    "(--gate and the other options may sit anywhere, --reason is required, and a "
    "timeout or python -m launcher is fine)"
)
#: A `--force` on ddflow's own command is an override only the operator takes. The route that
#: needs no config edit: the operator runs the exact line, which the hook does not guard.
_OPERATOR_FORCE = (
    "report the exact command line to them; they run it from their own terminal (the hook "
    "guards agents' Bash only). For `complete` and `claim` there is a chat route that needs no "
    "--force: re-run with `--approval request`, the operator answers in chat, then `--approval <id>`"
)
#: A data-losing git form in the PRIMARY checkout while `.ddflow/events` holds uncommitted
#: changes: refused only then (Ba34619983b). A branch switch (`git checkout <branch>`) is not a
#: discard of the working tree and is left alone; committing the log first is the way past.
_EVENT_DISCARD_INSTEAD = (
    "commit the event log first: ddflow commits `.ddflow/events` at merge, complete, release "
    "and stop (`[log].commit_events`), so finish at one of those doors, or WIP-commit the "
    "shards yourself, before discarding tracked changes they may hold"
)
#: The git subcommands whose job is to discard tracked/untracked working-tree changes: they can
#: revert `.ddflow/events/*.jsonl` appends (or delete shards git has not committed) in the primary
#: checkout, which is why they are refused there while shards are uncommitted (Ba34619983b).
_GIT_DISCARD_SUBCOMMANDS = frozenset({"restore", "clean"})
#: `git checkout` flags whose value (the NEXT word) is a branch name, not a path. `-t`/`-l`
#: are boolean, not valued, so a valid `git checkout -l -b feature HEAD` stays a branch switch.
_CHECKOUT_VALUED = frozenset({"-b", "-B", "-o"})


@dataclass(frozen=True)
class Refusal:
    entry: str  #: the forbidden_commands entry that matched
    command: str  #: the command (one pipeline element) that matched it
    instead: str  #: the safe alternative
    data_aware: bool = False  #: a data-aware refusal (Ba34619983b), not a static-list entry
    gate_run: bool = False  #: a kill of a live gate run's pid (Bdc36133113)

    def message(self) -> str:
        if self.gate_run:
            return (
                f"ddflow refused `{self.command}`: {self.entry} names a live gate run. "
                f"Instead: {self.instead}. (A data-aware guard, not a "
                "[hooks].forbidden_commands entry.)"
            )
        if self.data_aware:
            return (
                f"ddflow refused `{self.command}`: {self.entry} would discard uncommitted "
                f"`.ddflow/events` lines. Instead: {self.instead}. (This is a data-aware guard, "
                "not a [hooks].forbidden_commands entry: commit the shards and it lets it through.)"
            )
        return (
            f"ddflow refused `{self.command}`: it matches [hooks].forbidden_commands "
            f"`{self.entry}`. Instead: {self.instead}. "
            "(The operator can lift it: DDFLOW_HOOKS_ALLOW in the session, or the config list.)"
        )


def _heredoc_name(line: str, i: int, n: int) -> tuple[str, int]:
    """The here-doc delimiter name (quotes removed) and the index one past the word, parsed from
    `i`: the word ends at the first UNQUOTED space/tab or shell operator; a `'...'`/`"..."` inside
    it is part of the word and may hold those chars (inside a double quote a backslash escapes
    only dollar, backtick, double quote or backslash) (Bdd23c77383)."""
    name: list[str] = []
    while i < n and line[i] not in " \t\r;|&()<>\n":
        c = line[i]
        if c == "\\":
            name.append(line[i + 1] if i + 1 < n else "\\")
            i += 2
        elif c in {"'", '"'}:
            q = c
            i += 1
            while i < n and line[i] != q:
                if line[i] == "\\" and i + 1 < n:
                    nxt = line[i + 1]
                    if q == '"' and nxt in ("$", "`", '"', "\\"):
                        name.append(nxt)  # a backslash quote-removes these four
                        i += 2
                    else:
                        name.append(line[i])  # an unmatched backslash stays, the next char too
                        i += 1
                else:
                    name.append(line[i])
                    i += 1
            i += 1
        else:
            name.append(c)
            i += 1
    return "".join(name), i


def _heredoc_word(line: str, i: int, n: int) -> tuple[str, int] | None:
    """The here-doc delimiter name and the index one past the `<<` word at `i` (its first `<`),
    or None when the `<<` opens none: a `<<<` here-string, a `(<<` or `1<<` shift."""
    if i > 0 and (line[i - 1] == "<" or line[i - 1] == "(" or line[i - 1].isdigit()):
        return None  # `<<<`, `(<<` or a shift: not a here-doc (the `(?<![<\d(])` guard)
    i += 2  # past `<<`
    if i < n and line[i] == "<":
        return None  # `<<<` here-string and shell additions to it
    if i < n and line[i] == "-":
        i += 1
    while i < n and line[i] in " \t\r":
        i += 1
    return _heredoc_name(line, i, n)


def _dquote_close(line: str, i: int, n: int) -> tuple[str, int]:
    """The ``(quote open, index past the close)`` of a double quote, scanning from `i` (a char
    INSIDE it): ``("", past the close)``, or (``'"'``, `n`) when it stays open to the line's
    end (including an empty ``""`` whose close is the line's last char, which still CLOSES it);
    a backslash escapes the next char, so a ``\\"`` is not the close."""
    j = i
    while j < n and line[j] != '"':
        if line[j] == "\\" and j + 1 < n:
            j += 2
        else:
            j += 1
    return ("", j + 1) if j < n else ('"', n)


def _comment_here(line: str, i: int, escaped: set[int]) -> bool:
    """The ``#`` at `i` begins a comment: at the line's start, or after a `_COMMENT_BOUNDARY`
    char that is not a backslash-escaped data char (an escaped boundary is literal text)."""
    return i == 0 or (line[i - 1] in _COMMENT_BOUNDARY and i - 1 not in escaped)


def _heredoc_openers(line: str, quote: str) -> tuple[list[str], str]:
    """The `<<` heredoc markers on `line` that sit OUTSIDE a quote, and the quote (if any)
    still open at the line's end. A `<<` inside `'...'`/`"..."` is literal text, not a heredoc
    (Bdd23c77383); an escaped ``\\<`` is not a marker, and a `'`/`"` inside a comment is data,
    not a quote opener. ``quote`` is the quote open from earlier lines: a quote may span lines,
    and a `<<` it swallows is still literal."""
    ms: list[str] = []
    i, n = 0, len(line)
    escaped: set[int] = set()
    while i < n:
        c = line[i]
        if quote == "'":
            j = line.find("'", i)
            if j < 0:
                return ms, "'"  # the single quote stays open to the next line
            quote, i = "", j + 1
        elif quote == '"':
            quote, i = _dquote_close(line, i, n)  # a quote opened on an earlier line: its close
        elif c == "\\":
            if i + 1 < n:
                escaped.add(i + 1)
            i += 2 if i + 1 < n else 1
        elif c == "#" and _comment_here(line, i, escaped):
            i = n  # a comment runs to end of line: its `'`/`"` are data, not quote openers
        elif c == "'":
            quote, i = "'", i + 1
        elif c == '"':
            quote, i = _dquote_close(line, i + 1, n)
        elif c == "<" and i + 1 < n and line[i + 1] == "<":
            w = _heredoc_word(line, i, n)
            if w is not None:
                ms.append(w[0])
                i = w[1]
                continue
            i += 1
        else:
            i += 1
    return ms, quote


def _strip_heredocs(text: str) -> str:
    """The command line without heredoc bodies, which are data, not commands. A `<<` that
    opens no body (a here-string, a shift, a quoted `a<<b`, a `<<` inside a quote) drops
    nothing: only a terminator line that really follows makes it a heredoc."""
    lines = text.split("\n")
    out: list[str] = []
    i = 0
    quote = ""
    while i < len(lines):
        line = lines[i]
        out.append(line)
        i += 1
        ms, quote = _heredoc_openers(line, quote)
        for m in ms:
            end = next((j for j in range(i, len(lines)) if lines[j].strip() == m), None)
            if end is not None:
                i = end + 1
                break
    return "\n".join(out)


def _strip_continuations(text: str) -> str:
    """`text` with a backslash-newline removed (a line continuation joins a `$` / backtick over
    the break, so it is still a command substitution). A single quote keeps its backslash; `'`
    inside a `"..."` is literal."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if _ansi_at(text, n, i):
            j = _ansi_c_end(text, n, i)
            out.append(text[i:j])
            i = j
        elif c == "'":
            j = text.find("'", i + 1)
            out.append(text[i:] if j < 0 else text[i : j + 1])
            i = n if j < 0 else j + 1
        elif c == '"':
            out.append('"')
            j = i + 1
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n and text[j + 1] == "\n":
                    j += 2  # a continuation inside the double quote: dropped
                elif text[j] == "\\":
                    out.append(text[j : j + 2])
                    j += 2
                else:  # includes a `'`, which is literal inside a double quote
                    out.append(text[j])
                    j += 1
            if j < n:
                out.append('"')
                j += 1
            i = j
        elif c == "\\" and i + 1 < n and text[i + 1] == "\n":
            i += 2
        elif c == "\\" and i + 1 < n:  # an escape: the quoted char is not a quote opener
            out.append(text[i : i + 2])
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _ansi_c_end(text: str, n: int, k: int) -> int:
    """Index after the `$'...'` that opened at `k`; a `\\'` inside is a literal quote, not the
    close, so `_find_body` must not take it for one (bash ANSI-C quoting)."""
    i = k + 2
    while i < n:
        if text[i] == "\\" and i + 1 < n:
            i += 2
        elif text[i] == "'":
            return i + 1
        else:
            i += 1
    return n


def _ansi_at(text: str, n: int, k: int) -> bool:
    """Does `text[k]` open a `$'...'` (bash ANSI-C quote)?"""
    return text[k] == "$" and k + 1 < n and text[k + 1] == "'"


def _sub_open_at(text: str, n: int, k: int) -> bool:
    """Does `text[k]` open a `$(` / `<(` / `>(` substitution or a `$'...'` quote?"""
    return (text[k] in "$<>" and k + 1 < n and text[k + 1] == "(") or _ansi_at(text, n, k)


def _bare_word(text: str, n: int, k: int, word: str) -> bool:
    """`text[k:]` starts the bare keyword `word` -- a word boundary on each side."""
    if not text.startswith(word, k):
        return False
    if k > 0 and text[k - 1] not in " \t\r\n;|&(":
        return False
    end = k + len(word)
    return end >= n or not (text[end].isalnum() or text[end] == "_")


def _case_end(text: str, n: int, k: int, bodies: list[str], sub_close: set[int]) -> int:
    """Index after the `esac` that closes the `case` at `k`; a quoted, commented or escaped
    span is text, so an `esac` inside it is not the keyword that ends the case (a double
    quote, `$(` body or backtick body a case arm holds is skipped too, so an `esac` a quote
    swallows does not drop the depth -- B-forbidden-guard-multiline-quote-bypass critic #2)."""
    depth = 1
    k += 4
    while k < n and depth:
        if text[k] == "#" and _comment(text, k, -1, sub_close):
            k2 = text.find("\n", k)
            k = k2 if k2 >= 0 else n
        elif text[k] == "'":
            k2 = text.find("'", k + 1)
            k = k + 1 if k2 < 0 else k2 + 1
        elif _ansi_at(text, n, k):
            k = _ansi_c_end(text, n, k)
        elif text[k] == '"':
            k = _dquote_end(text, n, bodies, sub_close, k)
        elif text[k] == "`" or (text[k] in "$<>" and k + 1 < n and text[k + 1] == "("):
            k = _sub_body(text, n, bodies, sub_close, k)
        elif text[k] == "\\":
            k += 2 if k + 1 < n else 1
        elif _bare_word(text, n, k, "case"):
            depth += 1
            k += 4
        elif _bare_word(text, n, k, "esac"):
            depth -= 1
            k += 4
        else:
            k += 1
    return k


def _comment(text: str, k: int, j: int, sub_close: set[int]) -> bool:
    """`text[k]` is the `#` of a comment that starts right there: the body that opened at `j`
    begins with it, or the char before it is in `_COMMENT_BOUNDARY` -- but a `)` that closed a
    `$(` / `<(` / `>(` substitution is NOT one: bash keeps the `#` literal, glued to the
    substitution's value, so a `;` after it still separates a command
    (B-forbidden-guard-multiline-quote-bypass residual: `echo $(echo hi)#; git push` runs
    `git push`)."""
    if text[k] != "#":
        return False
    if k == j:
        return True
    prev = text[k - 1]
    if prev == ")":
        return k - 1 not in sub_close
    return prev in _COMMENT_BOUNDARY


def _has_esac(text: str, n: int, k: int) -> bool:
    """A `case` at `k` opens a case STATEMENT, whose `)` separators are pattern terminators,
    only if a bare `esac` closes it somewhere ahead; a bare `case` WORD (`echo case`) has none
    and is just a word (B-forbidden-guard-multiline-quote-bypass bare-case)."""
    j = text.find("esac", k + 4)
    while j >= 0:
        if _bare_word(text, n, j, "esac"):
            return True
        j = text.find("esac", j + 1)
    return False


def _param_end(text: str, n: int, bodies: list[str], sub_close: set[int], k: int) -> int:
    """Index just past the `}` that closes the `${` parameter expansion at `k`. The braces nest
    (``${x:-${y}}``), and a `}` / `)` inside a quoted span, an escape or a `$(` / backtick body
    in between is part of the expansion, never the closing `}` -- so a `)` inside the expansion
    is not the close of an enclosing `$(` body, and a `$(` a ``${x:-...}`` holds still records
    its body (B-forbidden-guard-multiline-quote-bypass critic #2)."""
    depth = 1
    i = k + 2
    while i < n and depth:
        if text[i] == "$" and i + 1 < n and text[i + 1] == "{":
            depth += 1
            i += 2
        elif text[i] == "}":
            depth -= 1
            i += 1
        elif text[i] == "\\" and i + 1 < n:
            i += 2
        elif text[i] == "'":
            j = text.find("'", i + 1)
            i = i + 1 if j < 0 else j + 1
        elif text[i] == '"':
            i = _dquote_end(text, n, bodies, sub_close, i)
        elif text[i] == "`" or text[i : i + 2] in ("$(", "<(", ">("):
            i = _sub_body(text, n, bodies, sub_close, i)
        else:
            i += 1
    return i


def _find_body(
    text: str,
    n: int,
    bodies: list[str],
    sub_close: set[int],
    j: int,
    closer: str,
    case_ok: bool = True,
) -> int:
    """The index of `closer` for the `$(` / backtick opened before `j`; nested quotes,
    substitutions and a nested `( ... )` subshell inside are navigated (so the first plain `)`
    is not taken for this body's close) but mark no newline. An escaped closer is not the end.
    ``case_ok`` is False inside a `$((` arithmetic body, whose `case`/`esac` are arithmetic
    tokens, not a shell case statement (B-forbidden-guard-multiline-quote-bypass critic: a
    post-arithmetic `esac` must not swallow a later command)."""
    k = j
    while k < n:
        if text[k] == closer:
            return k
        k = _skip_span(text, n, bodies, sub_close, k, j, closer, case_ok)
    return k


def _skip_span(
    text: str,
    n: int,
    bodies: list[str],
    sub_close: set[int],
    k: int,
    j: int,
    closer: str,
    case_ok: bool = True,
) -> int:
    """Index after the span that starts at `k` when it is data, not `closer`: a comment (its
    `)` is text), a nested `( ... )` subshell, a `case` statement, a quote, an escape, a
    `${...}` parameter expansion, or a nested substitution. A plain char is not a span (one
    past it)."""
    if _comment(text, k, j, sub_close):
        k2 = text.find("\n", k)
        return k2 if k2 >= 0 else n
    c = text[k]
    if closer == ")" and c == "(":
        # a nested ( ... ) subshell: its plain `)` (and a `#` after it) is not this body's
        # close, so skip to one past it (groq critic: `echo $( (echo hi) )#; git push`).
        return _find_body(text, n, bodies, sub_close, k + 1, ")", case_ok) + 1
    if case_ok and closer == ")" and _bare_word(text, n, k, "case") and _has_esac(text, n, k):
        return _case_end(
            text, n, k, bodies, sub_close
        )  # a case's `)` separators end patterns, not this `$(` body
    if c == "'":
        k2 = text.find("'", k + 1)
        return k + 1 if k2 < 0 else k2 + 1
    if _ansi_at(text, n, k):
        return _ansi_c_end(text, n, k)
    if c == '"':
        return _dquote_end(text, n, bodies, sub_close, k)
    if c == "\\":  # an escaped closer (\) / \`) is not the end of the body
        return k + 2 if k + 1 < n else k + 1
    if text[k : k + 2] == "${":
        return _param_end(
            text, n, bodies, sub_close, k
        )  # a `)` inside ${...} is not this body's close
    if c == "`" or text[k : k + 2] in ("$(", "<(", ">("):
        return _sub_body(text, n, bodies, sub_close, k)
    return k + 1


def _dquote_end(text: str, n: int, bodies: list[str], sub_close: set[int], j: int) -> int:
    """The index after the `"` that opened at `j`, recursing into the `$(` / backtick bodies a
    double-quoted span holds. `<(` / `>(` are NOT special inside double quotes: bash prints
    them literally and runs no command, so they stay text
    (B-forbidden-guard-multiline-quote-bypass critic #5, dquote process substitution)."""
    k = j + 1
    while k < n:
        cc = text[k]
        if cc == '"':
            return k + 1
        if cc == "\\":
            k += 2 if k + 1 < n else 1
        elif cc == "`" or (cc == "$" and k + 1 < n and text[k + 1] == "("):
            k = _sub_body(text, n, bodies, sub_close, k)
        else:
            k += 1
    return k


def _sub_body(text: str, n: int, bodies: list[str], sub_close: set[int], k: int) -> int:
    """Index just past the substitution that opened at `k`: a backtick (closer `` ` ``), a `$(` or
    a `<(` / `>(` process substitution (closer `)`); its body is recorded (a nested
    substitution's commands run as commands). A `$((` arithmetic expansion runs no commands,
    but its closing `))` still keeps a following `#` literal, so its OUTER `)` is recorded."""
    is_arith = text[k] == "$" and k + 2 < n and text[k + 1] == "(" and text[k + 2] == "("
    closer = "`" if text[k] == "`" else ")"
    start = k + 3 if is_arith else (k + 2 if text[k] != "`" else k + 1)
    k2 = _find_body(text, n, bodies, sub_close, start, closer, case_ok=not is_arith)
    if is_arith:
        sub_close.add(k2 + 1)  # the outer `)` of `$((...))`: bash glues a following `#` to it
        return k2 + 2
    bodies.append(text[start:k2])
    if closer == ")":
        sub_close.add(k2)
    return k2 + 1


def _scan(text: str) -> tuple[list[str], list[str]]:
    """Split `text` at the newlines that ARE command separators, and note the interiors of the
    `$(` ... `)` / backquoted command substitutions (whose commands run as commands). A newline
    is data only inside a quote's literal body; a single-quoted `$(` or backtick is data. A
    comment (`#` to end of line) is data too: its characters are dropped from the lines, so a
    `;` or reserved word inside one is not a command (a `` `# ... ; git push` `` body is a
    comment, not a command -- critic #1, backtick comment)."""
    n = len(text)
    cut = [False] * n
    drop = [False] * n
    bodies: list[str] = []
    sub_close: set[int] = set()

    i = 0
    while i < n:
        c = text[i]
        if c == "\n":
            cut[i] = True
            i += 1
        elif c == "#" and _comment(text, i, 0, sub_close):
            k2 = text.find("\n", i)  # a comment: its quotes are data to the end of the line
            e = k2 if k2 >= 0 else n
            drop[i:e] = [True] * (e - i)
            i = e
        elif c == "'":
            k2 = text.find("'", i + 1)
            i = i + 1 if k2 < 0 else k2 + 1
        elif c == '"':
            i = _dquote_end(text, n, bodies, sub_close, i)
        elif c == "\\":
            i += 2 if i + 1 < n else 1
        elif c == "`":
            k2 = _find_body(text, n, bodies, sub_close, i + 1, "`")
            bodies.append(text[i + 1 : k2])
            drop[i : min(k2 + 1, n)] = [True] * (min(k2 + 1, n) - i)
            i = k2 + 1
        elif _sub_open_at(text, n, i):
            if _ansi_at(text, n, i):
                i = _ansi_c_end(text, n, i)  # `$'...'` is data, kept inline
            else:
                end = min(_sub_body(text, n, bodies, sub_close, i), n)
                # an unclosed `$(` / `<(` / `>(` does not grow the line masks
                drop[i:end] = [True] * (end - i)  # the body is captured in `bodies`, not inline
                i = end
        else:
            i += 1

    lines: list[str] = []
    cur: list[str] = []
    for i, ch in enumerate(text):
        if ch == "\n" and cut[i]:
            lines.append("".join(cur))
            cur = []
        elif not drop[i]:
            cur.append(ch)
    if cur:
        lines.append("".join(cur))
    return lines, bodies


def _logical_lines(text: str) -> list[str]:
    """The command-position spans of `text`: `_scan` at its newlines, continuations stripped."""
    return _scan(_strip_continuations(text))[0]


def _substitutions(text: str) -> list[str]:
    """The interiors of the `$(` ... `)` / backquoted command substitutions in `text`."""
    return _scan(_strip_continuations(text))[1]


def _split(text: str) -> list[list[str]]:
    """The commands of `text` as their words (no `sh -c` string looked into)."""
    cmds: list[list[str]] = []
    for line in _logical_lines(_strip_heredocs(text)):
        lex = shlex.shlex(line, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        try:
            words = list(lex)
        except ValueError:  # an unterminated quote: judge the words as written
            words = line.split()
        cur: list[str] = []
        for w in [*words, ";"]:
            if w in _SEPARATORS or (w and set(w) <= set(";&|()")):
                if cur:
                    cmds.append(cur)
                cur = []
            else:
                cur.append(w)
    return cmds


def _commands(text: str) -> list[list[str]]:
    """Each command of `text` as its words, of the strings given to `sh -c`, and of the
    `$(` ... `)` / backquoted command substitutions. The descent runs until no new command
    string is left, keyed by the string content so a chain is descended once through whatever
    mix of `sh -c` payloads and substitution bodies holds it (no fixed level cap to skip one
    past -- B-forbidden-guard-multiline-quote-bypass 16-iteration cap, critic #3)."""
    cmds = _split(text)
    todo = cmds
    bodies = _substitutions(text)
    seen: set[str] = set()
    while todo or bodies:
        found: list[list[str]] = []
        new_bodies: list[str] = []
        for c in todo:
            head = _head(c)
            if head and head[0].rsplit("/", 1)[-1] in _SHELLS:
                i = _sh_c(head) if len(head) > 1 else -1
                if i >= 0:
                    s = head[i]  # _sh_c returns the command-string word's index directly
                    if s not in seen:
                        seen.add(s)
                        found.extend(_split(s))
                        new_bodies.extend(_substitutions(s))
        for b in bodies:
            if b not in seen:
                seen.add(b)
                found.extend(_split(b))
                new_bodies.extend(_substitutions(b))
        cmds.extend(found)
        todo = found
        bodies = new_bodies
    return cmds


#: Bash long options that take their value as the next word (`bash --rcfile FILE -c 'x'`).
_VALUED_LONG = frozenset({"--rcfile", "--init-file"})


def _sh_c(head: list[str]) -> int:
    """The index of the word bash runs as the `-c` command string, or -1. Bash reads its
    option words first (`-x`, `+x`, `-o NAME`, `--rcfile FILE`), and `-c` makes the FIRST
    non-option argument the command string; option words AFTER `-c` do not stop it, so
    `bash -c -x 'git push'`, `bash -c -- 'git push'`, `bash -c - 'git push'` and
    `bash -co pipefail 'git push'` all RUN `git push` (B-forbidden-guard-multiline-quote-bypass
    critic #6). A `c` inside a cluster is `-c` (`sh -xc 'pkill'`); a `+c` reads the next
    non-option as the run string too (bash treats `-c` and `+c` alike); an optname that CLOSES a
    cluster (`bash -xo pipefail -c 'pkill'`) and a valued long option (`--rcfile FILE`) consume
    their value; the LAST `-c`/`+c` before the operand wins (`bash -co pipefail -c 'pkill'`
    runs the `-c`). Returns the command-string word's index, or -1 (no `-c` still set)."""
    c_set = False
    i = 1
    while i < len(head):
        w = head[i]
        if w in {"--", "-"}:
            # `--` and a lone `-` end the option words: the command string is the NEXT word.
            return i + 1 if c_set and i + 1 < len(head) else -1
        if not w.startswith("-") and not w.startswith("+"):
            return i if c_set else -1  # the first non-option: the command string, or a script
        if w.startswith("--"):
            i += 2 if w in _VALUED_LONG else 1  # a valued long option consumes its word
            continue
        body = w[1:]
        j = 0
        while j < len(body):
            ch = body[j]
            if ch == "c":
                c_set = True  # `-c`/`+c` both read the next non-option as the run string
            if ch in "oO":
                # `-o`/`-O`/`+o`/`+O` optname takes the rest of THIS token, or the NEXT word
                # when `o`/`O` CLOSES it (`-xo pipefail`): both are the option's value.
                if j == len(body) - 1:
                    i += 1
                break
            j += 1
        i += 1
    return -1


#: Each wrapper's options that take their value as the next word (`sudo -u root`, `nice -n 5`);
#: its other options (`sudo -n`, `time -p`, `xargs -t`) stand alone.
_VALUED = {
    "sudo": frozenset({"-u", "-g", "-C", "-p", "-h", "-r", "-t", "-U", "-D", "-R", "-T"}),
    "doas": frozenset({"-u", "-C"}),
    "nice": frozenset({"-n"}),
    "env": frozenset({"-u", "-C", "-S"}),
    "xargs": frozenset({"-n", "-I", "-L", "-P", "-s", "-a", "-d", "-E", "-l", "-i"}),
    "timeout": frozenset({"-k", "-s", "--kill-after", "--signal"}),
}
_PYTHON = re.compile(r"(?:python|pypy)\d*(?:\.\d+)*[a-z]?\Z")
_DURATION = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)[smhd]?")


def _head(words: list[str]) -> list[str]:
    """`words` from the command's own word on: wrappers, their options and values, and
    VAR=x assignments dropped (`timeout 5 cmd` runs `cmd`)."""
    i = 0
    wrapper = ""
    while i < len(words):
        w = words[i]
        if w in _WRAPPERS:
            wrapper = w
            i += 1
        elif "=" in w and not w.startswith("-") and w.split("=")[0].isidentifier():
            i += 1
        elif wrapper and w.startswith("-"):
            i += 2 if w in _VALUED.get(wrapper, ()) else 1
        elif wrapper == "timeout" and _DURATION.fullmatch(w):
            i += 1  # the duration is the wrapper's own word...
            wrapper = "timeout-run"  # ...and only the one: the next word is the command
        else:
            break
    return words[i:]


def _python_module(head: list[str]) -> list[str]:
    """`python [-P ...] -m mod args` as `mod args`: the module is the command that runs."""
    if not head or not _PYTHON.match(head[0].rsplit("/", 1)[-1]):
        return head
    i = 1
    while i < len(head) and head[i].startswith("-") and head[i] != "-m":
        if head[i] in ("-c", "-", "--"):
            return head  # an inline program, stdin or a script after `--`, not a module
        if head[i].startswith("-m"):
            return [head[i][2:], *head[i + 1 :]]  # `-mddflow`
        i += 2 if head[i] in ("-W", "-X") else 1
    return head[i + 1 :] if i + 1 < len(head) and head[i] == "-m" else head


def _args(head: list[str]) -> list[str]:
    """The words after the command word; for git, after its subcommand too (kept as word 0)."""
    if not head:
        return []
    cmd = head[0].rsplit("/", 1)[-1]
    rest = head[1:]
    if cmd != "git":
        return rest
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        i += 2 if rest[i] in _GIT_VALUED else 1
    return rest[i:]


def _word(entry: str, seen: str) -> bool:
    if entry.startswith("--"):
        return seen == entry or seen.startswith(entry + "=")
    if entry.startswith("-"):
        return (
            seen.startswith("-") and not seen.startswith("--") and set(entry[1:]) <= set(seen[1:])
        )
    # a path: the entry as a whole run of its components (`.ddflow` in `./.ddflow/events`)
    return entry == seen or f"/{entry}/" in f"/{seen.strip('/')}/"


def matches(entry: str, words: list[str], *, ordered: bool = True) -> bool:
    """Whether the command `words` is one the (primary-marker-free) `entry` describes. A
    `python -m MOD args` command is both itself and `MOD args`: an entry may name either
    (`python -m http.server` keeps matching; `ddflow review ...` is matched when launched as
    `python -m ddflow review ...`)."""
    want = entry.split()
    if not want:
        return False
    head = _head(words)
    if not head:
        return False
    heads = [head, _python_module(head)]
    return any(_matches_head(want, h, ordered) for h in heads if h)


def _git_subcommand_matches(want: list[str], args: list[str]) -> bool:
    """Does the `git` entry `want` (its words after `git`) name what `args` (the command's
    words after `git` and its global options) runs? The subcommand is the first word; the
    GENERIC `git stash` entry matches only stash's WRITING verbs, so the read-only
    `list`/`show` do not (B-hook-blocks-read-only-stash-list). An entry that itself names
    `stash list`/`stash show` still forbids them: only `want == ["stash"]` is exempt."""
    if not want or want[0].startswith("-") or not args or args[0] != want[0]:
        return False
    if len(want) == 1 and want[0] == "stash" and args[1:2] and args[1] in _STASH_READONLY:
        return False
    return True


def _matches_head(want: list[str], head: list[str], ordered: bool) -> bool:
    if want[0].startswith("-"):
        # A flag entry matches the whole argv word, quoted or not: bash strips a quote before
        # the command runs, so `git push '--force'` is still the force flag; only a flag text
        # that is a SUBSTRING of a larger argument (`_word` requires the whole word) is data,
        # not a flag (B-hook-flag-match-matches-quoted-text).
        return any(_word(want[0], w) for w in head) and (
            _inorder(want[1:], head)
            if ordered
            else all(any(_word(x, a) for a in head) for x in want[1:])
        )
    cmd = head[0].rsplit("/", 1)[-1]
    if cmd != want[0]:
        return False
    args = _args(head)
    rest = want[1:]
    if cmd == "git" and rest and not rest[0].startswith("-"):
        # git's subcommand is its first word after the global options, not any argument
        if not _git_subcommand_matches(rest, args):
            return False
        args, rest = args[1:], rest[1:]
    return _inorder(rest, args) if ordered else all(any(_word(w, a) for a in args) for w in rest)


def _inorder(want: list[str], seen: list[str]) -> bool:
    i = 0
    for w in want:
        while i < len(seen) and not _word(w, seen[i]):
            i += 1
        if i == len(seen):
            return False
        i += 1
    return True


def is_primary(cwd: str | Path) -> bool:
    """Whether `cwd` is in the primary checkout (not an item's worktree)."""
    r = git.run(cwd or Path.cwd(), "rev-parse", "--git-dir", "--git-common-dir")
    try:
        git_dir, common = r.out.split("\n")[:2]
    except ValueError:
        return False
    if not r.ok:
        return False
    return (Path(cwd) / git_dir).resolve() == (Path(cwd) / common).resolve()


def _elsewhere(cmds: list[list[str]]) -> bool:
    """Whether the command line may act on another checkout than the cwd's (`git -C dir`,
    `--git-dir=...`, `GIT_DIR=... git`, `cd dir && ...`): then the cwd cannot say which one,
    so it is judged as the primary. Only git's own options count, not `make -C`."""
    for c in cmds:
        head = _head(c)
        lead = c[: len(c) - len(head)]  # the assignments in front of the command word
        if head and head[0] in ("cd", "pushd"):
            return True
        if any(w.startswith(("GIT_DIR=", "GIT_WORK_TREE=")) for w in lead):
            return True
        if head and head[0].rsplit("/", 1)[-1] == "git":
            for w in head[1:]:
                if not w.startswith("-"):
                    break  # the subcommand: git's own options are over
                if w.startswith(("-C", "--git-dir", "--work-tree")):
                    return True
    return False


def _lifted(env: dict[str, str]) -> tuple[bool, set[str]]:
    raw = env.get(ENV_ALLOW, "").strip()
    items = {s.strip() for s in raw.split(",") if s.strip()}
    return "all" in items, {" ".join(i.removesuffix(PRIMARY).split()) for i in items}


def _runs_ddflow(words: list[str]) -> bool:
    """Whether the command is ddflow itself, launched directly or as `python -m ddflow`."""
    head = _head(words)
    return any(h and h[0].rsplit("/", 1)[-1] == "ddflow" for h in (head, _python_module(head)))


def _instead(entry: str, words: list[str] | None = None) -> str:
    if entry.startswith("-"):
        return (
            f"{_FLAG_INSTEAD}. If the operator authorised this override: {_OPERATOR_FORCE}"
            if words and _runs_ddflow(words)
            else _FLAG_INSTEAD
        )
    words = entry.split()
    return (
        _INSTEAD.get(" ".join(words[:2]))
        or _INSTEAD.get(words[0])
        or "ask the operator, who can lift it"
    )


def _dashdash_paths(rest: list[str]) -> list[str] | None:
    """The pathspecs after the ``--`` separator (every following word is a path), or None when
    `rest` has no ``--``. A bare ``--`` yields an empty list: git discards the named paths, and
    with none named the discard is unconstrained."""
    for i, w in enumerate(rest):
        if w == "--":
            return rest[i + 1 :]
    return None


def _touches_events(pathspec: str) -> bool:
    """Whether a git discard `pathspec` may reach ``.ddflow/events``: the whole tree (``.``), or
    a path under ``.ddflow`` (``.ddflow`` itself, ``.ddflow/...``, ``./.ddflow/...``). A git
    pathspec magic foretoken is not parsed past ``:(top)`` (the path root-relative): a negation
    (``:!x``/``:^x``) or any other ``:(...)`` selects a whole set (everything but the name), which
    must stay conservative and read as reaching the tree, not a scoped path."""
    p = pathspec.strip()
    if p.startswith(":"):
        if p.startswith(":(top)"):
            p = p[len(":(top)") :]
        else:
            return True
    # `./`, `././`, `./`+ more segments all mean "this directory" = the whole tree under it.
    while p.startswith("./"):
        p = p[2:]
    if p in ("", "."):
        return True
    # a glob metachar selects a pattern this hook does not resolve; it could match `.ddflow/events`
    if any(ch in p for ch in "*?["):
        return True
    if p == ".ddflow" or p.startswith(".ddflow/"):
        return True
    return "/.ddflow/" in "/" + p.strip("/") + "/"


def _discard_reaches_events(specs: list[str] | None) -> bool:
    """Whether discarding `specs` may lose an event line: it names no path (no ``--``, or a bare
    ``--`` -- unconstrained, so everything), or one of its paths reaches ``.ddflow`` (B3e73cca818)."""
    return not specs or any(_touches_events(p) for p in specs)


def _checkout_positions(rest: list[str]) -> list[str]:
    """The positionals of a `git checkout` with no ``--``: `-b`/`-B`/`-o` take the next word as
    their value (a branch name, not a path); `-t`/`-l` are boolean, so a valid
    `git checkout -l -b feature HEAD` yields one positional."""
    positions: list[str] = []
    i = 0
    while i < len(rest):
        w = rest[i]
        if w in _CHECKOUT_VALUED:
            i += 2
            continue
        if not w.startswith("-"):
            positions.append(w)
        i += 1
    return positions


def _git_discard(words: list[str]) -> tuple[str, list[str] | None] | None:
    """The git discard subcommand `words` and the pathspecs it names (a list after ``--`` or a
    checkout's positionals; None when the discard is unconstrained), or None when `words` is not
    git, is not a discard, or is a branch switch. `git reset --hard` is the static
    `forbidden_commands` entry's job, not this one."""
    head = _head(words)
    if not head or head[0].rsplit("/", 1)[-1] != "git":
        return None
    args = _args(head)
    if not args:
        return None
    sub = args[0]
    scoped = args[1:]
    # `--pathspec-from-file` lets git read pathspecs the command line does not show: the discard
    # is then not scoped to the visible paths, so it is unconstrained.
    if sub in (_GIT_DISCARD_SUBCOMMANDS | {"checkout"}) and any(
        w.startswith("--pathspec-from-file") for w in scoped
    ):
        return sub, None
    if sub in _GIT_DISCARD_SUBCOMMANDS:
        return sub, _dashdash_paths(scoped)
    if sub == "checkout":
        rest = scoped
        specs = _dashdash_paths(rest)
        if specs is not None:
            return "checkout", specs
        # `-f`/`--force` discards regardless of target.
        if "-f" in rest or "--force" in rest:
            return "checkout", None
        positions = _checkout_positions(rest)
        # a path starts with `.`/`/` (never a branch), or two positionals is the `<tree-ish>
        # <path>` restore form; one bare positional is judged a branch switch.
        if any(w.startswith((".", "/")) for w in positions) or len(positions) > 1:
            return "checkout", positions
    if sub == "switch" and (
        "-f" in args[1:] or "--force" in args[1:] or "--discard-changes" in args[1:]
    ):
        return "switch", None
    return None


def _uncommitted_events(cwd: str | Path) -> bool:
    """Whether the checkout at `cwd` holds an event shard git has not committed (new or
    appended); False when there is none, or when git could not tell (B-fails-safe to NOT
    refuse: a transient git error must not block a command the operator relies on)."""
    top = git.run(cwd or Path.cwd(), "rev-parse", "--show-toplevel")
    if not top.ok or not top.out.strip():
        return False
    entries = git.status(top.out.strip(), ".ddflow/events", untracked="all")
    if entries is None:
        return False
    return any(e.path.endswith(".jsonl") for e in entries)


def _discard_refusal(words: list[str], cwd: str | Path) -> Refusal | None:
    """A data-losing git form in the primary checkout while `.ddflow/events` holds uncommitted
    changes is a silent loss the static list cannot name (Ba34619983b): the refusal, or None.
    It holds back only when this checkout is NOT the primary (`is_primary`, so a worktree -- other
    than being the cwd -- is exempt), or the shards are all committed. A `git -C other`/`cd other`
    in the line is not resolved: refusing a discard named `-C` elsewhere LOOKS primary is the safe
    refusal, losing the events is not, and resolving each `cd`/`-C` target per command is not this
    hook's job."""
    found = _git_discard(words)
    if found is None:
        return None
    form, specs = found
    # Discarding paths that all stay outside ``.ddflow`` cannot lose an event line, so it clears
    # the guard (B3e73cca818). A ``cd``/``git -C`` elsewhere makes the raw pathspec relative to an
    # unknown dir (which the hook does not resolve), so that stays conservative and keeps refusing.
    if not _discard_reaches_events(specs) and not _elsewhere([words]):
        return None
    if not is_primary(cwd or Path.cwd()):
        return None
    if _uncommitted_events(cwd or Path.cwd()):
        return Refusal(form, " ".join(words)[:200], _EVENT_DISCARD_INSTEAD, True)
    return None


def _gate_kill_refusal(words: list[str], cwd: str | Path) -> Refusal | None:
    """A `kill` naming the pid of a live gate run recorded in the running registry (Bdc36133113):
    a shell under another agent SIGTERMed detached gate runs, each loss 1-4 hours of queue.
    Looked up in this checkout's `.ddflow/runs` and the primary's. Only literal numeric pids (and a
    `-PGID` group, whose leader a gate run is) are resolved, not `$VAR` or `$(cat f)`, which a
    hook cannot expand; a `pkill` pattern is already a forbidden entry."""
    if not words or words[0].rsplit("/", 1)[-1] != "kill":
        return None
    args = _args(words)
    if "-0" in args or "-s0" in args:  # signal 0 only probes liveness: the wait-loop idiom
        return None
    pids = [int(w.lstrip("-")) for w in args if w.lstrip("-").isdigit()]
    if not pids:
        return None
    here = Path(cwd or Path.cwd())
    top = git.run(here, "rev-parse", "--show-toplevel", "--git-common-dir")
    roots = [here]
    lines = top.out.split("\n")
    if top.ok and len(lines) > 1:
        primary = (here / lines[1]).resolve().parent
        wts = primary / ".ddflow" / "worktrees"  # a lane's gate run marks its own tree
        roots = [Path(lines[0]), primary, *(sorted(wts.iterdir()) if wts.is_dir() else [])]
    for pid in pids:
        for root in roots:
            m = R.gate_run_for_pid(root, pid)
            if m is not None:
                return Refusal(
                    f"kill {pid}",
                    " ".join(words)[:200],
                    f"leave it: pid {pid} is the live gate run `{m.item} {m.gate}`; kill only a "
                    "process you started, and if it is yours lift this with DDFLOW_HOOKS_ALLOW=all",
                    True,
                    gate_run=True,
                )
    return None


def _data_refusal(words: list[str], cwd: str | Path) -> Refusal | None:
    """The data-aware refusals (not list entries): a data-losing git form, a kill of a gate run."""
    return _discard_refusal(words, cwd) or _gate_kill_refusal(words, cwd)


def check(
    command: str,
    cfg: Config,
    *,
    cwd: str | Path = "",
    env: dict[str, str] | None = None,
) -> Refusal | None:
    """The first forbidden command in `command`, or None. `cwd` decides `@primary` entries."""
    entries = [e for e in cfg.hooks.forbidden_commands if e.strip()]
    if not command.strip():
        return None
    everything, lifted = _lifted(os.environ if env is None else env)
    if everything:
        return None
    primary: bool | None = None
    cmds = _commands(command)
    for words in cmds:
        if any(matches(a, words, ordered=False) for a in cfg.hooks.allowed_commands):
            continue
        for raw in entries:
            only_primary = raw.endswith(PRIMARY)
            entry = " ".join(raw.removesuffix(PRIMARY).split())
            if entry in lifted or not matches(entry, words):
                continue
            if only_primary:
                if primary is None:
                    primary = _elsewhere(cmds) or is_primary(cwd or Path.cwd())
                if not primary:
                    continue
            return Refusal(entry, " ".join(words)[:200], _instead(entry, words))
        if r := _data_refusal(words, cwd or Path.cwd()):
            return r
    return None


def record(log: EventLog, cfg: Config, refusal: Refusal, session_id: str, harness: str) -> None:
    """The refusal as a session note, so `ddflow report` can list it. Best effort."""
    sid = S.harness_session_id(session_id) or S.resolve(log)[0]
    if not any(e.kind == "session.started" and e.subject == sid for e in log.read_all()):
        log.append("session.started", sid, {"tool": "hook", "cwd": str(Path.cwd())})
    text, _ = S.redact(f"Refused `{refusal.command}` (forbidden: {refusal.entry})", cfg)
    data: dict[str, Any] = {"text": text, "item": "", "source": f"{SOURCE}:{harness}"}
    log.append("session.note", sid, data)
