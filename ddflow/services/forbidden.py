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
import posixpath
import re
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any

from ..config import Config
from ..infra.log import EventLog
from . import gate_kill_guard as GK
from . import pytest_guard as PG
from . import sessions as S
from .forbidden_compound import (
    Cmd,
    derive,
    keeps_find_action,
    line_words,
    shell_heredocs,
    strip_openers,
)
from .forbidden_config import refusal as config_refusal
from .forbidden_discard import (  # noqa: F401  (the names this module's callers and tests still read here)
    _CHECKOUT_VALUED,
    _DURATION,
    _EVENT_DISCARD_INSTEAD,
    _GIT_DISCARD_SUBCOMMANDS,
    _GIT_VALUED,
    _VALUED,
    _WRAPPERS,
    Refusal,
    _args,
    _checkout_positions,
    _dashdash_paths,
    _discard_reaches_events,
    _discard_refusal,
    _elsewhere,
    _git_discard,
    _head,
    _touches_events,
    _uncommitted_events,
    checkout_is_primary,
    is_primary,
)
from .forbidden_discard_paths import MOVES, moves_unreadably
from .forbidden_paths import ANYWHERE, merge_short_flags
from .forbidden_paths import refusal as path_refusal
from .forbidden_shell import (  # noqa: F401  (the names this module's callers and tests still read here)
    _COMMENT_BOUNDARY,
    _ansi_at,
    _ansi_c_end,
    _bare_word,
    _case_end,
    _comment,
    _comment_here,
    _dquote_close,
    _dquote_end,
    _find_body,
    _has_esac,
    _heredoc_name,
    _heredoc_openers,
    _heredoc_word,
    _param_end,
    _skip_span,
    _strip_continuations,
    _strip_heredocs,
    _sub_body,
    heredoc_substitutions,
)
from .forbidden_venv import refusal as venv_refusal
from .gates.cancel import run_owner
from .guard_runs import Attempt, first_refusal

#: One question about one command: its refusal, or None.
Guard = Callable[[], Refusal | None]

SOURCE = "forbidden-command"
#: `DDFLOW_HOOKS_ALLOW=pkill,git stash` lifts those entries for one session; `all` lifts all.
ENV_ALLOW = "DDFLOW_HOOKS_ALLOW"
PRIMARY = "@primary"

#: The builtins that move the shell, and the most directories one line is followed through.
_MAX_PLACES = 64
#: The wrappers that run their command in the shell itself; any other one starts a program,
#: and a `cd` run by it moves nothing here.
_OUTSIDE = _WRAPPERS - {"builtin", "command", "time"}
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "|&", "(", ")", ";;"})

#: `git stash` is forbidden because the stash stack is shared by every worktree, but these
#: subcommands only READ it; the entry refuses the writing verbs alone (B-hook-blocks-read-only-stash-list).
_STASH_READONLY = frozenset({"list", "show"})

#: A stale heartbeat loop needs no killing by name: `ddflow doctor` lists the ones whose item is
#: finished, with pids (LK-auto-heartbeat-2).
_KILL_HINT = (
    "kill only a process you started, by its pid (`kill <pid>`), or stop your own background "
    "job; a heartbeat loop needs no killing by name -- `ddflow doctor` lists the ones whose "
    "item is finished, with pids"
)

#: What to do instead, by the entry's first words.
_INSTEAD = {
    "pkill": _KILL_HINT,
    "killall": _KILL_HINT,
    "git stash": "the stash stack is shared by every worktree: set work aside in a temporary WIP commit",
    "git push": "do not push: `ddflow merge` lands the work, and the operator pushes",
    "git reset": "never reset the primary checkout: work in your item's worktree, or make a WIP commit",
    "rm": "`.ddflow/` holds the event log, the source of truth: change it through ddflow commands",
}
_FLAG_INSTEAD = (
    "no force flags: fix what the tool refused. The exceptions are the force verbs ddflow "
    'declares and gates itself: `ddflow review <item> --force --reason "<why>"` for an extra '
    "review round (--gate and the other options may sit anywhere, --reason is required, and a "
    "timeout or python -m launcher is fine), and `ddflow cleanup [--item <id>] --force` to "
    "remove a worktree after its work is saved"
)
#: A forced `git worktree remove` loses what the tree holds; ddflow's own verb moves it.
_WORKTREE_INSTEAD = (
    "to remove a worktree that holds work, `ddflow cleanup --item <id>` says what it holds "
    "and `ddflow cleanup --item <id> --force` moves the whole tree into .ddflow/local/salvage/ "
    "(MCP: ddflow_task action=cleanup item=<id> force=true)"
)
#: A `kill` while the look for live gate runs fails: no pid is known to be safe.
_KILL_UNCHECKED = (
    "try again from your item's worktree; if it fails there too, report it to the operator and "
    "leave the process running"
)
#: ddflow's global options that take a value: the word after one is not the subcommand.
_DDFLOW_VALUED = frozenset({"--repo", "--agent", "--reason"})
#: A `--force` on ddflow's own command is an override only the operator takes. The route that
#: needs no config edit: the operator runs the exact line, which the hook does not guard.
_OPERATOR_FORCE = (
    "report the exact command line to them; they run it from their own terminal (the hook "
    "guards agents' Bash only). For `complete` and `claim` there is a chat route that needs no "
    "--force: re-run with `--approval request`, the operator answers in chat, then `--approval <id>`"
)


def _sub_open_at(text: str, n: int, k: int) -> bool:
    """Does `text[k]` open a `$(` / `<(` / `>(` substitution or a `$'...'` quote?"""
    return (text[k] in "$<>" and k + 1 < n and text[k + 1] == "(") or _ansi_at(text, n, k)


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


def _readings(text: str, part: int) -> list[str]:
    """`_scan`'s ``part``, comments left whole, plus what only dropping every
    backslash-newline finds (a `#` glued to a `)` is no comment)."""
    whole = _scan(_strip_continuations(text, comments=True))[part]
    return whole + [x for x in _scan(_strip_continuations(text))[part] if x not in whole]


def _logical_lines(text: str) -> list[str]:
    """The command-position spans of `text`: `_scan` at its newlines, continuations stripped."""
    return _readings(text, 0)


def _substitutions(text: str) -> list[str]:
    """The interiors of the `$(` ... `)` / backquoted command substitutions in `text`."""
    return _readings(text, 1)


def _split(text: str) -> list[list[str]]:
    """The commands of `text` as their words (no `sh -c` string looked into). A reserved word
    or brace that only opens a command position is dropped (`{ cmd; }`, `then cmd`); a command
    a `|` fed carries the stage before it (`Cmd.prev`), for `echo SCRIPT | sh`."""
    cmds: list[list[str]] = []
    for line in _logical_lines(_strip_heredocs(text)):
        words = line_words(line)
        cur: list[str] = []
        last: Cmd | None = None
        piped = False
        for w in [*words, ";"]:
            if keeps_find_action(cur, w):
                cur.append(w)  # the end of a `find -exec ... ;` action, not a separator
            elif w in _SEPARATORS or (w and set(w) <= set(";&|()")):
                if words_ := strip_openers(cur):
                    last = Cmd(words_, last if piped else None)
                    cmds.append(last)
                cur = []
                piped = w in {"|", "|&"}
            else:
                cur.append(w)
    return cmds


def _run_substitutions(text: str) -> list[str]:
    """The command texts inside `text` the shell RUNS: substitutions outside here-doc bodies,
    those in an unquoted here-doc's body (a quoted body's are data, B18ba25d47b), and the body
    of a here-doc a shell reads (`cat <<'EOF' | bash`), at every level of the descent."""
    return [
        *_substitutions(_strip_heredocs(text)),
        *heredoc_substitutions(text),
        *shell_heredocs(text, _heredoc_openers),
    ]


def _commands(text: str) -> list[list[str]]:
    """Each command of `text` as its words, of the strings given to `sh -c`, and of the
    `$(` ... `)` / backquoted command substitutions. The descent runs until no new command
    string is left, keyed by the string content so a chain is descended once through whatever
    mix of `sh -c` payloads and substitution bodies holds it (no fixed level cap to skip one
    past -- B-forbidden-guard-multiline-quote-bypass 16-iteration cap, critic #3)."""
    cmds = _split(text)
    todo = cmds
    bodies = _run_substitutions(text)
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
                        new_bodies.extend(_run_substitutions(s))
            texts, derived = derive(c, head)  # eval, a script piped to sh, find -exec
            found.extend(derived)
            for s in texts:
                if s not in seen:
                    seen.add(s)
                    found.extend(_split(s))
                    new_bodies.extend(_run_substitutions(s))
        for b in bodies:
            if b not in seen:
                seen.add(b)
                found.extend(_split(b))
                new_bodies.extend(_run_substitutions(b))
        cmds.extend(found)
        todo = found
        bodies = new_bodies
    return cmds


#: The public name of `_commands`, for a guard of another subject that judges a line's commands.
command_words = _commands
command_head = _head
MOVE_WORDS = MOVES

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


_PYTHON = re.compile(r"(?:python|pypy)\d*(?:\.\d+)*[a-z]?\Z")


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
    heads = [merge_short_flags(h) for h in (head, _python_module(head))]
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


def _lifted(env: dict[str, str]) -> tuple[bool, set[str]]:
    raw = env.get(ENV_ALLOW, "").strip()
    items = {s.strip() for s in raw.split(",") if s.strip()}
    return "all" in items, {" ".join(i.removesuffix(PRIMARY).split()) for i in items}


def ddflow_args(words: list[str]) -> list[str] | None:
    """The arguments of a command that is ddflow itself, launched directly or as `python -m
    ddflow`; None for any other command."""
    head = _head(words)
    for h in (head, _python_module(head)):
        if h and h[0].rsplit("/", 1)[-1] == "ddflow":
            return h[1:]
    return None


def ddflow_verb(args: list[str]) -> str:
    """The subcommand of a ddflow command line: its first word that is neither an option nor
    the value of a global option."""
    i = 0
    while i < len(args):
        if not args[i].startswith("-"):
            return args[i]
        i += 2 if args[i] in _DDFLOW_VALUED else 1
    return ""


def allowed(entry: str, words: list[str]) -> bool:
    """Whether ``words`` is the exempt command ``entry`` describes (`[hooks].allowed_commands`).
    An entry that starts `ddflow <verb>` is matched by its SUBCOMMAND: `<verb>` as a word
    elsewhere on the line (`ddflow remove X --force --reason cleanup`) exempts nothing."""
    if not matches(entry, words, ordered=False):
        return False
    want = entry.split()
    if want[0] != "ddflow" or not want[1:] or want[1].startswith("-"):
        return True
    head = _head(words)
    return any(
        h and h[0].rsplit("/", 1)[-1] == "ddflow" and ddflow_verb(h[1:]) == want[1]
        for h in (head, _python_module(head))
    )


def _removes_worktree(words: list[str] | None) -> bool:
    head = _head(words) if words else []
    args = _args(head) if head and head[0].rsplit("/", 1)[-1] == "git" else []
    return args[:2] == ["worktree", "remove"]


def _instead(entry: str, words: list[str] | None = None) -> str:
    if entry.startswith("-") and _removes_worktree(words):
        return f"{_WORKTREE_INSTEAD}. Otherwise: {_FLAG_INSTEAD}"
    if entry.startswith("-"):
        return (
            f"{_FLAG_INSTEAD}. If the operator authorised this override: {_OPERATOR_FORCE}"
            if words and ddflow_args(words) is not None
            else _FLAG_INSTEAD
        )
    words = entry.split()
    return _INSTEAD.get(" ".join(words[:2])) or _INSTEAD.get(words[0]) or "ask the operator"


def _gate_kill_refusal(words: list[str], cwd: str | Path) -> Refusal | None:
    """A `kill` naming a live gate run's pid (Bdc36133113): see `gate_kill_guard`. One whose pids
    cannot be looked up is refused too: a stopped run costs hours, a refused kill a retry."""
    head = _head(words)  # behind `X=1`, `env`, `sudo`, `command`: the command's own word
    if not head or head[0].rsplit("/", 1)[-1] != "kill":
        return None
    args = _args(head)
    hit = None
    with Attempt() as looked:
        hit = GK.live_target(args, cwd) if GK.pids_of(args) else None
    if looked.error is not None:
        why = f"{type(looked.error).__name__}: {looked.error}"
        return Refusal("kill", " ".join(words)[:200], _KILL_UNCHECKED, True, failed=why)
    if hit is None:
        return None
    pid, m = hit
    instead = f"leave it: pid {pid} is the live gate run `{m.item} {m.gate}`"
    if run_owner(m) is not None:
        instead += (
            f"; if it is your own, `ddflow gate cancel {m.item} {m.gate}` ends it and records it"
        )
    return Refusal(f"kill {pid}", " ".join(words)[:200], instead, True, gate_run=True)


def _pytest_refusal(words: list[str]) -> Refusal | None:
    """A pytest with no file, directory or node-id target (it runs the WHOLE suite,
    Bb1af01a9a1): see `pytest_guard`. Not an `xargs -r` run, which starts nothing on empty input."""
    if PG.xargs_guarded(words):
        return None
    head = _head(PG.without_redirects(words))
    for _ in range(4):  # `setsid nohup env X=1 uv run pytest`: peel each launcher in turn
        inner = _head(PG.unwrap(head))
        if inner == head:
            break
        head = inner
    for h in (head, _python_module(head)):
        if PG.is_pytest(h) and PG.whole_suite(h[1:]):
            return Refusal("pytest", " ".join(words)[:200], PG.INSTEAD, True, whole_suite=True)
    return None


def _data_guards(
    words: list[str],
    cwd: str | Path,
    lifted: set[str],
    env: dict[str, str],
    places: tuple[str, ...],
    adrift: bool,
) -> Iterator[Guard]:
    """The data-aware guards (not list entries): a data-losing git form, a kill of a gate
    run, a pytest that would run the whole suite (lifted by `DDFLOW_HOOKS_ALLOW=pytest`), an
    install from a worktree into the shared `.venv` (`DDFLOW_HOOKS_ALLOW=shared-venv`)."""
    yield partial(_discard_refusal, words, cwd, places, adrift or ANYWHERE in places)
    yield partial(_gate_kill_refusal, words, cwd)
    yield partial(path_refusal, words, lifted, places)
    if "pytest" not in lifted:
        yield partial(_pytest_refusal, words)
    yield partial(venv_refusal, words, cwd, env, lifted)


def _moved(words: list[str], places: tuple[str, ...]) -> tuple[str, ...]:
    """`places`, the directories the shell may stand in, after `words`. A `cd` or `pushd` adds
    its target read from every one of them; none is ever dropped, so control flow and subshells
    need no reading. Past `_MAX_PLACES` the line is read as `ANYWHERE`, where every relative
    operand counts as inside the log."""
    head = _head(words)
    if not head or head[0] not in MOVES or _OUTSIDE.intersection(words[: -len(head)]):
        return places
    end = head.index("--") if "--" in head else len(head)
    if head[0] == "pushd" and "-n" in head[1:end]:
        return places
    options = ("-", "+") if head[0] == "pushd" else ("-",)
    for target in [w for w in head[1:end] if not w.startswith(options)] + head[end + 1 :]:
        if len(places) > _MAX_PLACES:
            return places
        read = (posixpath.normpath(posixpath.join(p, target)) for p in places)
        places = tuple(dict.fromkeys((*places, *read)))
        if len(places) > _MAX_PLACES:
            places = (*places[:_MAX_PLACES], ANYWHERE)
    return places


def is_primary_here(cmds: list[list[str]], cwd: str | Path) -> bool:
    """Whether an `@primary` entry applies: the line works in the primary checkout, or in one git
    cannot name, which is judged as the primary."""
    return _elsewhere(cmds) or checkout_is_primary(cwd or Path.cwd()) is not False


def _listed_refusal(
    words: list[str], raw: str, lifted: set[str], primary: Callable[[], bool]
) -> Refusal | None:
    """The refusal of `words` by the forbidden-command entry `raw`, or None."""
    entry = " ".join(raw.removesuffix(PRIMARY).split())
    if entry in lifted or not matches(entry, words):
        return None
    if raw.endswith(PRIMARY) and not primary():
        return None
    return Refusal(entry, _shown(words), _instead(entry, words))


def load_config(repo: Path) -> tuple[Config, Exception | None]:
    """The project's config for the command guard, and why it is the built-in one instead: a
    config that cannot be read must not switch the guard off."""
    with Attempt() as read:
        cfg = Config.load(repo)
        words = [*cfg.hooks.forbidden_commands, *cfg.hooks.allowed_commands]
        if not all(isinstance(w, str) for w in words):
            raise ValueError("[hooks] forbidden_commands or allowed_commands is no list of words")
    if read.error is None:
        return cfg, None
    cfg = Config()
    cfg.root = Path(repo)
    return cfg, read.error


def built_in_note(why: Exception) -> str:
    """What a refusal by the built-in list adds, so nobody looks for the entry in the config."""
    return f" (The project's config cannot be read, so the built-in list applies: {type(why).__name__}: {why})"


def check(
    command: str,
    cfg: Config,
    *,
    cwd: str | Path = "",
    env: dict[str, str] | None = None,
) -> Refusal | None:
    """The first forbidden command in `command`, or None. `cwd` decides `@primary` entries. A
    guard that raises leaves the others, and the rest of the line, judged: its error is raised
    only when nothing refuses."""
    entries = [e for e in cfg.hooks.forbidden_commands if e.strip()]
    if not command.strip():
        return None
    env = dict(os.environ) if env is None else env
    everything, lifted = _lifted(env)
    if everything:
        return None
    return first_refusal(_guards(command, cfg, entries, cwd or Path.cwd(), env, lifted))


def _guards(
    command: str,
    cfg: Config,
    entries: list[str],
    cwd: str | Path,
    env: dict[str, str],
    lifted: set[str],
) -> Iterator[Guard]:
    """Every guard of every command of the line, in the order they are asked."""
    cmds = _commands(command)
    places: tuple[str, ...] = (str(cwd),)
    nested = len(cmds) > len(_split(command))  # a derived command's place in the line is unknown
    adrift = False  # a `cd "$D"` came before: where the shell stands is not on the line
    for words in cmds if nested else ():
        places = _moved(words, places)
        adrift = adrift or moves_unreadably(_head(words))
    for words in cmds:
        places = places if nested else _moved(words, places)
        adrift = adrift or moves_unreadably(_head(words))
        if any(allowed(a, words) for a in cfg.hooks.allowed_commands):
            continue
        for raw in entries:
            yield partial(_listed_refusal, words, raw, lifted, lambda: is_primary_here(cmds, cwd))
        yield partial(config_refusal, words, cfg.root, places, lifted)
        looks = PG.inert_lookup(words, command, cmds, _head)  # `command -v pytest`
        yield from _data_guards(
            words, cwd, lifted | {"pytest"} if looks else lifted, env, places, adrift
        )


def _shown(words: list[str]) -> str:
    return (getattr(words, "shown", "") or " ".join(words))[:200]


def record(log: EventLog, cfg: Config, refusal: Refusal, session_id: str, harness: str) -> None:
    """The refusal as a session note, so `ddflow report` can list it. Best effort."""
    sid = S.harness_session_id(session_id) or S.resolve(log)[0]
    if not any(e.kind == "session.started" and e.subject == sid for e in log.read_all()):
        log.append("session.started", sid, S.start_data(cfg, tool="hook"))
    text, _ = S.redact(f"Refused `{refusal.command}` (forbidden: {refusal.entry})", cfg)
    data: dict[str, Any] = {"text": text, "item": "", "source": f"{SOURCE}:{harness}"}
    log.append("session.note", sid, data)
