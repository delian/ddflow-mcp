"""A git hook that ddflow wrote before it marked its own region: which lines are ddflow's, and what the
hook is without them. All else in it is a person's, and stays.

Ports and adapters: the shell is asked through the process adapter, and only whether a script parses."""

from __future__ import annotations

import re
from pathlib import Path

from ...adapters import proc
from ...adapters.digest import content_digest
from ...adapters.fs import which


def generated(check: str) -> re.Pattern[str]:
    """The line of a hook that runs ``check``, for `fullmatch`: each form ddflow wrote before it
    marked a region, and no later one, which always stands in a region. Each ends the script. All of it
    is fixed but the paths: a line with anything else in it is a person's."""
    call = rf'hooks {check} "\$@"'
    path = r'(?:[^"$`]|\$(?![\w({@*#?!$-]))+'  # as it was written in: a `$` that opens nothing is a letter

    def script(at: str) -> str:
        return rf'exec "{at}" {call}'

    def source(root: str, python: str) -> str:
        kept = r"\$\{PYTHONPATH:\+:\$PYTHONPATH\}"
        return rf'PYTHONPATH="{root}{kept}" exec "{python}" -m ddflow {call}'

    notice = re.escape(
        "'ddflow: not found (the launcher recorded in this hook no longer exists and none is on PATH), "
        "so this check was skipped. Install ddflow, then run: ddflow hooks install'"
    )
    probed = (  # what is run is what was looked for
        rf'(?:\[ -x "(?P<at>{path}/ddflow)" \]; then {script("(?P=at)")}'
        rf'|\[ -x "(?P<py>{path})" \] && \[ -f "(?P<root>{path})/ddflow/__init__\.py" \]; '
        rf"then {source('(?P=root)', '(?P=py)')})"
    )
    on_path = f"elif command -v ddflow >/dev/null 2>&1; then exec ddflow {call}"
    return re.compile(
        rf"(?:{script(f'{path}/ddflow')}|{source(path, path)}"
        rf"|if {probed}; {on_path}; else echo {notice} >&2; exit 0; fi)\s*"
    )


_GUARD = "[ $? -eq 0 ] || exit 1  # ddflow:guard "


def guard(above: str) -> str:
    """Put below a person's last line where that line was the end of the script: ddflow's line comes
    after it now, and a commit it refused must stay refused. It names what it was put under, so that
    `unguarded` can show ddflow wrote it."""
    sha = content_digest(above, "sha256", length=16)
    return f"{_GUARD}{sha} (the lines above ended this hook: their answer counts)\n"


def unguarded(head: str) -> tuple[str, str]:
    """``head``, the lines above the region, without the guard ddflow put there, and what to say of one
    that stays: only a line that fits what is above it is shown to be ddflow's."""
    lines = head.splitlines(keepends=True)
    guards = [n for n, line in enumerate(lines) if line.startswith(_GUARD)]
    ours = [n for n in guards if lines[n] == guard("".join(lines[:n]))]
    if ours:
        del lines[ours[-1]]
    stays = "; a `# ddflow:guard` line stays, take it out if you did not write it"
    return "".join(lines), stays if len(guards) > bool(ours) else ""


def around(text: str, marker: str, comments: list[str], check: str) -> tuple[str, str, str, bool]:
    """(shebang or "", the lines before ddflow's, the lines after, whether ddflow's line that runs ``check`` is
    there) of a hook written before the region; each line has its line end. Only what ddflow generated,
    its ``marker``, ``comments`` and line, is ddflow's; the rest is a person's. Without a generated line
    the person runs the check, and all goes before: ddflow's line ends the script."""
    first, end, rest = text.partition("\n")
    shebang, rest = (first + end, rest) if first.startswith("#!") else ("", text)
    lines = rest.splitlines(keepends=True)
    runs_check = generated(check)
    at = next((n for n, line in enumerate(lines) if line.strip() == marker), len(lines))
    comments = (
        [*comments]
        if any(runs_check.fullmatch(line) for line in map(str.strip, lines[at:]))
        else []
    )
    before: list[str] = []
    after: list[str] = []
    marked = met = False
    for line in lines:
        bare = line.strip()  # a person may have indented it
        if not marked and bare == marker:
            marked = True
        elif marked and not met and bare in comments:
            comments.remove(bare)  # each is ddflow's once, between its marker and its line
        elif marked and not met and runs_check.fullmatch(bare):
            met = True
        else:
            (after if met else before).append(line)
    return shebang, *("".join(part) for part in (before, after)), met


class CannotCheck(Exception):
    """No shell said that what is left of a hook parses, so it must not be written."""


_SHELLS = ("sh", "ash", "bash", "dash", "ksh", "mksh", "pdksh", "posh", "rbash", "yash", "zsh")


def _parses(script: str) -> bool:
    """Whether the shell a hook names takes it, asked with `-n`: nothing of it is run. A hook for
    something else than a shell is not judged. Raises `CannotCheck` when no shell answers."""
    first = script.partition("\n")[0]  # without a shebang git has sh run it
    words = first.removeprefix("#!").split() if first.startswith("#!") else ["sh"]
    shell = next((w for w in words if Path(w).name in _SHELLS), "")
    if not shell:
        return True
    found = which(shell)
    if not found:  # no other one is asked: what dash refuses may be good bash
        raise CannotCheck(f"there is no {shell}")
    try:
        ran = proc.run([found, "-n"], input=script.encode(), capture_output=True, timeout=10)
    except (OSError, proc.SubprocessError) as exc:
        raise CannotCheck(str(exc)) from exc
    return ran.returncode == 0


def _code(text: str) -> list[str]:
    return [x for x in text.splitlines() if x.strip() and not x.lstrip().startswith("#")]


#: The end of a line that takes the next command as its other half.
_JOINS = re.compile(r"(?:&&|\|&?)\s*\\?\s*(?:#.*)?$")


#: What an emptied block gets where `:` would go on for ever: ddflow's line ended the script.
_LOOPS = re.compile(r"(?:^|[\s;])(do|while)\s*(?:#.*)?$")
_ENDS = {"do": "break", "while": "false"}
#: The end of a last line that may want more: only then is the shell asked when nothing follows.
_WANTS = re.compile(r"(?:[(){&|!\\]|(?:^|[\s;])(?:then|do|else|elif|if|while|until))\s*(?:#.*)?$")


def goes_on(text: str) -> bool:
    """Whether the last line ends in a backslash that joins the next one to it; in a comment none does."""
    line = text.removesuffix("\n")
    if re.match(r"\s*#", line.rpartition("\n")[2]):
        return False
    return (len(line) - len(line.rstrip("\\"))) % 2 == 1


def without(before: str, after: str) -> str:
    """The hook once ddflow's lines between ``before`` and ``after`` are gone, and never one that the
    shell refuses. Where a person's line waited for ddflow's as its other half, `(exit $?)` takes the
    place and changes no answer; where it ended in a backslash, an empty comment ends it, as ddflow's
    did: so what follows is not joined to it. A block or function that held nothing else gets a `:`, a
    loop what ends it. Raises `CannotCheck`; the shell is asked only where commands could be joined or
    missed."""
    code, rest = _code(before), before + after
    if not code or not (_code(after) or _WANTS.search(code[-1])):
        return rest
    loop = _LOOPS.search(code[-1])
    if _JOINS.search(code[-1]) and not _parses(before):
        fills = ["(exit $?)"]
    elif goes_on(before):
        fills = [" #"]
    elif _parses(rest):
        return rest
    else:
        fills = [_ENDS[loop[1]] if loop else ":", "{ :; }"]
    for fill in fills:
        if _parses(filled := f"{before}{fill}\n{after}"):
            return filled
    raise CannotCheck("without ddflow's lines it does not parse")
