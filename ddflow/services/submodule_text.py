"""The words of the submodule refusals, warnings and report (CN-submodule-detect).

Every refusal names the exact next calls (r-tell-dont-discover); the words live here so the
claim guard, the tree check and the `submodules` view say each thing once."""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from pathlib import Path

from ..core.submodules import Crossing, literal
from .submodules import Problem, Submodule

KNOB_CROSS = "submodules.cross_lease"
KNOB_TREE = "submodules.verify_tree"


def _knob_line(knob: str) -> str:
    return (
        f"The check is `[submodules].{knob.split('.')[1]}` (operator only): `ddflow config "
        f"{knob} warn --local` says it and goes on, `ddflow config {knob} off --local` stops "
        f"checking."
    )


def crossing_lines(cross: Sequence[Crossing]) -> list[str]:
    return [f"  - {c.text()}" for c in cross]


def _pair_calls(item: str, subs: Sequence[str]) -> str:
    """The paired-items calls: one inner item per crossed submodule, one outer for the rest."""
    q = shlex.quote
    names = [f"{item}-sub{i}" if len(subs) > 1 else f"{item}-inner" for i in range(len(subs))]
    split = " ".join(f"--into {n}" for n in [f"{item}-outer", *names])
    inner = ", ".join(
        f"`ddflow update {n} --globs {q(literal(sub) + '/**')}`"
        for n, sub in zip(names, subs, strict=True)
    )
    rest = (
        f"`ddflow update {item}-outer --globs <the files outside "
        f"{', '.join(q(literal(sub) + '/**') for sub in subs)}>`"
    )
    return f"`ddflow split {item} {split}`, then {inner} and {rest}"


def cross_refusal(item: str, cross: Sequence[Crossing]) -> str:
    """Why a claim of ``item`` is turned away, and the calls that get past it."""
    subs = sorted({c.submodule for c in cross})
    return (
        f"refusing to claim {item}: its lease would cross a submodule boundary.\n"
        + "\n".join(crossing_lines(cross))
        + "\n\nOne lease cannot hold two repositories' files: the parent repository tracks only "
        f"the commit of {', '.join(subs)}, so a change inside one is invisible to the parent's "
        "commit hook and its gates.\n"
        f"Narrow it to one side: `ddflow claim {item} --globs <the files on one side>`.\n"
        f"Or split it into paired items, one per repository: {_pair_calls(item, subs)}.\n"
        + _knob_line(KNOB_CROSS)
    )


def unknown_refusal(item: str, where: Path | str, knob: str) -> str:
    """A refusal because git could not list the submodules at all: "could not tell" is
    never read as "none" while the knob says refuse."""
    return (
        f"refusing to claim {item}: git could not list the submodules of {where}, so a "
        f"submodule boundary cannot be ruled out.\nSee why: `git -C {shlex.quote(str(where))} "
        f"ls-files --stage` and `git -C {shlex.quote(str(where))} config -f .gitmodules -l`; "
        f"then `ddflow claim {item}` again.\n" + _knob_line(knob)
    )


def cross_warning(item: str, cross: Sequence[Crossing]) -> str:
    return (
        f"{item}'s lease crosses a submodule boundary ([submodules].cross_lease = warn):\n"
        + "\n".join(crossing_lines(cross))
        + f"\nPaired items fix it: {_pair_calls(item, sorted({c.submodule for c in cross}))}."
    )


def inside_note(item: str, inside: dict[str, list[str]]) -> str:
    where = "; ".join(f"{s}: {', '.join(g)}" for s, g in sorted(inside.items()))
    return (
        f"{item}'s lease is wholly inside a submodule ({where}): that is another repository. "
        "The parent tracks only its commit; commit the work inside the submodule, then the "
        "new submodule commit in the parent."
    )


def problem_lines(problems: Sequence[Problem], tree: Path | str) -> list[str]:
    out: list[str] = []
    for p in problems:
        out += [f"  - {p.text()}", f"      fix: {p.fix(tree)}"]
    return out


def tree_refusal(item: str, tree: Path | str, problems: Sequence[Problem]) -> str:
    return (
        f"refusing to claim {item}: its worktree {tree} holds submodules that are not usable.\n"
        + "\n".join(problem_lines(problems, tree))
        + f"\n\nGit run in such a directory answers for the PARENT repository, so work there is "
        f"silently mis-scoped. The claim was undone; the tree is kept. Fix the above, then "
        f"`ddflow claim {item}` again.\n" + _knob_line(KNOB_TREE)
    )


def tree_warning(item: str, tree: Path | str, problems: Sequence[Problem]) -> str:
    return (
        f"{item}'s worktree {tree} holds submodules that are not usable "
        "([submodules].verify_tree = warn):\n" + "\n".join(problem_lines(problems, tree))
    )


def report(
    subs: Sequence[Submodule],
    cross: Sequence[Crossing],
    problems: Sequence[Problem],
    tree: Path | str,
    item: str = "",
) -> str:
    """The `submodules` view: what is there, what the item's globs cross, what is unusable."""
    if not subs:
        return "no submodules (no .gitmodules entry, no gitlink in the index)."
    lines = [f"{len(subs)} submodule(s) in {tree}:"]
    for s in subs:
        flags = ", ".join(
            x
            for x in (
                "declared" if s.declared else "not in .gitmodules",
                "tracked" if s.gitlink else "no gitlink",
            )
        )
        lines.append(f"  {s.path}  ({flags}){'  ' + s.url if s.url else ''}")
    lines.append(
        "usable: all initialised."
        if not problems
        else "NOT usable:\n" + "\n".join(problem_lines(problems, tree))
    )
    if item:
        lines.append(
            f"{item}'s globs cross:\n" + "\n".join(crossing_lines(cross))
            if cross
            else f"{item}'s globs cross no submodule."
        )
    return "\n".join(lines)
