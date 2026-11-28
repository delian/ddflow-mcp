"""Failure text with the ci tree's path blanked, so a failure has one digest (GM-ci-path-normalise).

A test failure that prints a path prints the checkout it ran in: a ci scratch tree
(``/tmp/ddflow-ci.k3j2h1x9``), the base's scratch tree (``ddflow-base.*``), a lane worktree
(``.../.ddflow/worktrees/<item>``) or a pytest temp directory. The same failure on the base
and on the candidate then reads as two failures, and an old red looks new
(B-baseline-red-hides-new-cause compares digests). `normalise` rewrites those tree roots to
``<tree>`` and keeps everything after them: a different repo-relative path or a different
message still differs. `digest` is the comparison key.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from ...core.digest import content_digest

TREE = "<tree>"
PYTEST_TMP = "<pytest-tmp>"
#: Where a path starts and ends inside failure text: not in the middle of another path or word.
_START = r"(?<![\w.\-/])"
_END = r"(?=\.?(?:[/\s:'\")\],]|$))"
#: A scratch tree ddflow makes: the directory name is the marker, whatever the temp root is.
_SCRATCH = re.compile(
    _START + r"(?:/[^\s:'\",)\]]*?)?/ddflow-(?:ci|base|mut)\.[A-Za-z0-9_]+" + _END
)
#: A lane worktree: ``<anything>/.ddflow/worktrees/<item>``.
_WORKTREE = re.compile(_START + r"(?:/[^\s:'\",)\]]*?)?/\.ddflow/worktrees/[^/\s:'\"]+" + _END)
#: pytest's own temp tree, under a directory named tmp, T (macOS) or temp (a custom root is
#: named in ``roots``): the user and the run counter differ between runs.
_PYTEST = re.compile(
    _START
    + r"(?:/(?:[^\s:'\",)\]]*?/)?(?:tmp|T|temp)|"
    + re.escape(TREE)
    + r")/pytest-of-[^/\s]+/pytest-\d+"
    + _END
)
#: A scoped private basetemp, whose root may be outside a checkout or a conventional temp folder.
#: Admission needs pytest's own run directory and either a following test-work path or the end of
#: the basetemp itself: an arbitrary lookalike with an unrelated file below it is not erased.
#: The whole location through ``pytest-N`` is replaced; the test-work path and diagnostic text stay.
#: Separator runs are capped at two: one literal path delimiter or its repr-escaped spelling.
_PYTEST_RUN = r"\d{8}T\d{7,12}(?:Z-[0-9a-f]{8})?"
_SCOPED_PYTEST = re.compile(
    r"(?<![\w.\-/\\])"
    r"(?:(?:[A-Za-z]:)?[/\\]{1,2}|"
    + re.escape(TREE)
    + r"[/\\]{1,2}|"
    + re.escape("$HOME")
    + r"[/\\]{1,2})"
    + r"(?:[^/\\\s:'\",)\]]+[/\\]{1,2})*"
    + r"pytest-of-[^/\\\s]+[/\\]{1,2}pytest-\d+"
    + r"(?:(?=[/\\]{1,2}(?:popen-gw\d+|test_[^/\\\s]*|"
    + _PYTEST_RUN
    + r")(?:[/\\]{1,2}|\.?(?=[\s:'\")\],]|$)))"
    + r"|(?=\.?(?=[\s:'\")\],]|$)))"
)
#: An xdist worker is a scheduling detail of that run, not part of the failing test's identity.
_PYTEST_WORKER = re.compile(
    re.escape(PYTEST_TMP) + r"[/\\]{1,2}popen-gw\d+(?=[/\\]|\.?(?=[\s:'\")\],]|$))"
)
#: Normalise separators in the matched path alone, ending at the same boundary as the other roots.
_PYTEST_TAIL = re.compile(re.escape(PYTEST_TMP) + r"(?P<tail>[/\\]{1,2}[^\s:'\")\],]*)")
#: A generated run's filename below that scoped root. pytest may cut a public summary after the
#: timestamp (7 digits) or after the fractional seconds (12), before the ``Z-<run-id>`` suffix.
#: Any other filename -- and every argument, status, warning or path outside this root -- is kept.
_PYTEST_RUN_NAME = re.compile(
    re.escape(PYTEST_TMP)
    + r"(?P<head>/(?:[^/\s:'\"),\]]+/)*)"
    + _PYTEST_RUN
    + r"(?:\.json)?(?=[/\\\s:'\")\],]|$|\.\.\.|(?<=\.json)\.)"
)


def normalise(text: str, roots: Iterable[str] = ()) -> str:
    """``text`` with each tree root blanked to ``<tree>``: the named ``roots`` (longest first,
    then by name, so the result never depends on set order and a nested root is not
    half-replaced) and the roots ddflow's own scratch trees and worktrees have. A root matches
    whole path components only. A path outside any tree is left alone."""
    named = sorted(
        {str(r).rstrip("/") for r in roots if str(r).strip("/")}, key=lambda r: (-len(r), r)
    )
    if named:  # one pass over every root: a replacement never opens a boundary for the next
        pattern = "|".join(re.escape(r) for r in named)
        text = re.sub(_START + "(?:" + pattern + ")" + _END, TREE, text)
    text = _WORKTREE.sub(TREE, _SCRATCH.sub(TREE, text))
    text = re.sub(
        "(?:" + re.escape(TREE) + "){2,}", TREE, text
    )  # a scratch tree holding a worktree: one root
    text = _SCOPED_PYTEST.sub(PYTEST_TMP, text)
    text = _PYTEST.sub(PYTEST_TMP, text)  # last: a pytest temp may sit inside a tree
    text = _PYTEST_WORKER.sub(PYTEST_TMP, text)
    text = _PYTEST_TAIL.sub(lambda m: PYTEST_TMP + re.sub(r"[/\\]{1,2}", "/", m["tail"]), text)
    return _PYTEST_RUN_NAME.sub(lambda m: PYTEST_TMP + m["head"] + "<run>", text)


def digest(text: str, roots: Iterable[str] = ()) -> str:
    """The comparison key of ``text``: equal for the same failure from two trees."""
    return content_digest(normalise(text, roots))[:16]
