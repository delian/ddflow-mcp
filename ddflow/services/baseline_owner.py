"""Can an open bug be about this failure of the test it names (Bf3ccd61521)?

A bug `api.gate_baseline` files names the tests it was measured on and owns them. One somebody wrote may
name a test for another reason: linked all the same, it hid what turned the base red. The one difference
told here is time: a test that ran out of it, and a test that gave a wrong answer. PURE: text in, bool out.
"""

from __future__ import annotations

import re

#: Text about a test that ran out of time, in the words of the common runners and of people.
_TIME = re.compile(
    r"\b(?:time[ds]?[ -]?outs?|timeout(?:error|exception|expired)s?|time limit|deadline exceeded|too slow)\b",
    re.I,
)

#: A test's id or name, a file: it may hold any word.
_ID = re.compile(r"\S*::\S*|\S*/\S*|\b\w+\.\w{1,4}\b|\b\w*_\w+")

#: A failure that says so first compared two values: whatever it quotes, the test gave a wrong answer.
_COMPARED = re.compile(r"\s*(?:E\s+)?(?:\w*Assertion\w*|assert)\b", re.I)
#: Quoted text is a value, in a failure and in a bug: a bug that quotes its own word for a timeout costs
#: one bug more, never a failure nobody is told of.
_QUOTED = re.compile(r"""'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*"|`[^`\n]*`""")


def _of_time(text: str) -> bool:
    return bool(_TIME.search(_ID.sub(" ", _QUOTED.sub(" ", text))))


def another_kind(bug_text: str, failure: str) -> bool:
    """Is exactly one of the two about running out of time? An unknown ``failure`` ("") is no other kind."""
    if not failure:
        return False
    timed = not _COMPARED.match(failure) and _of_time(failure)
    return _of_time(bug_text) != timed
