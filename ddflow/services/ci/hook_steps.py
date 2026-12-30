"""The `pre-commit run` calls of a ci command, one step each (B-full-run-loses-its-test-times).

ddflow's own whole-suite command joins several with `&&`. As one shell command they shared one test
report, which each pytest overwrote, and one time. Here each is a step: it ends the run when it
fails, as `&&` does, and has its own report and cost; pre-commit is asked for the seconds of each
check. A command of the project's own is not taken apart: it is one step, as written.

Ports and adapters: none. The caller runs a step; this module only reads text.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace

from ..cmdrunner import CommandRun

#: The step that runs the pre-push stage, and the only one of any other command.
FIRST = "hooks"
_RUN = "pre-commit run "
#: What makes a shell do more than run one program with its words.
_SHELL = frozenset(";|&<>$`(){}*?[]~#!\n")
_CHECK = re.compile(r"^\S.*\.{3,}.*(?:Passed|Failed|Skipped)\s*$")
_ID = re.compile(r"^- hook id: (\S+)\s*$")
_SECONDS = re.compile(r"^- duration: ([\d.]+)s\s*$")


@dataclass(frozen=True)
class Step:
    name: str
    command: str


def _name(command: str) -> str:
    """The one hook a `pre-commit run <hook> ...` names, or `FIRST`. "" when ``command`` is not one
    plain call of pre-commit."""
    try:
        words = shlex.split(command)
    except ValueError:
        return ""
    if not command.startswith(_RUN) or _SHELL & set(command):
        return ""
    rest = iter(words[2:])
    for word in rest:
        if word in ("-c", "--config", "--hook-stage"):
            next(rest, None)
        elif not word.startswith("-"):
            return word
    return FIRST


def steps(command: str) -> list[Step]:
    """The steps of ``command``: one, unless it is nothing but calls of pre-commit joined by `&&`."""
    parts = [Step(_name(part), part) for part in command.split(" && ")]
    if len(parts) > 1 and all(step.name for step in parts):
        return parts
    return [Step(FIRST, command)]


def _blocks(output: str) -> Iterator[list[str]]:
    """``output`` cut before each check's line. With ``--verbose`` the line after it is the check's
    id: another line that merely looks like one is what a check printed."""
    lines = output.splitlines(keepends=True)
    block: list[str] = []
    for at, line in enumerate(lines):
        if _CHECK.match(line) and at + 1 < len(lines) and _ID.match(lines[at + 1]):
            yield block
            block = []
        block.append(line)
    yield block


def read(output: str) -> tuple[str, dict[str, float]]:
    """The output of `pre-commit run --verbose` as it is without the option (a check that passed
    prints its line only), and the seconds of each check by its id."""
    told, seconds = [], {}
    for block in _blocks(output):
        head = [m for m in (_ID.match(block[1]) if len(block) > 1 else None,) if m]
        took = _SECONDS.match(block[2]) if head and len(block) > 2 else None  # noqa: PLR2004
        if head and took:
            seconds[head[0][1]] = seconds.get(head[0][1], 0.0) + float(took[1])
        failed = not head or block[0].rstrip().endswith("Failed")
        told += block if failed else block[:1]
    return "".join(told), seconds


def run(
    command: str, budget_s: int, one: Callable[[Step, int], CommandRun]
) -> tuple[CommandRun, dict[str, float]]:
    """``command`` step by step within ``budget_s`` seconds, each run by ``one``: the last that ran,
    with the output and the seconds of all, and what each check took."""
    todo, before, spent = steps(command), "", 0.0
    seconds: dict[str, float] = {}
    timed = todo[0].command.startswith(_RUN) and bool(_name(todo[0].command))
    for step in todo:
        words = f"{step.command} --verbose" if timed else step.command
        got = one(replace(step, command=words), max(1, int(budget_s - spent)))
        if timed:
            told, took = read(got.out)
            seconds |= took
            got = replace(got, out=told)
        spent += got.elapsed_s
        got = replace(got, command=command, out=before + got.out, elapsed_s=spent)
        before = got.output
        if not got.ran or got.code:
            break
    return got, seconds
