"""`globs.overlap` is the literal-prefix rule alone: the `fnmatch` pair it once also asked is
implied by it, and was most of the cost of a scheduling pass (B-perf-brief-status-warm)."""

from __future__ import annotations

import random
from fnmatch import fnmatch

import pytest

from ddflow.core import globs
from ddflow.core.globs import _literal_prefix, _name_disjoint, overlap


def _with_fnmatch(a: str, b: str) -> bool:
    """The rule as it was written, `fnmatch` pair first."""
    a, b = a.lstrip("/"), b.lstrip("/")
    if a == b or fnmatch(a, b) or fnmatch(b, a):
        return True
    pa, pb = _literal_prefix(a), _literal_prefix(b)
    if not pa or not pb:
        return True
    # The one refinement of the prefix rule (Bc7c00293d8): a literal name beside a pattern
    # that cannot match it, in the same directory, share no file.
    if _name_disjoint(a, b) or _name_disjoint(b, a):
        return False
    return pa.startswith(pb) or pb.startswith(pa)


def test_it_answers_as_the_fnmatch_form_did_on_random_globs():
    alphabet = ["a", "b", "x", "/", ".", "*", "?", "[", "]", "!", "-", "**", "a/", "/b"]
    rng = random.Random(1)

    def one() -> str:
        return "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 7)))

    for _ in range(40000):
        a, b = one(), one()
        assert overlap(a, b) == _with_fnmatch(a, b), (a, b)


@pytest.mark.parametrize(
    ("a", "b", "want"),
    [
        ("src/a.py", "src/*.py", True),
        ("src/**", "src/x/y.py", True),
        ("docs/*.md", "src/*.py", False),
        ("*.py", "src/a.py", True),
        ("src/a[bc].py", "src/ab.py", True),
        ("/src/a.py", "src/a.py", True),
    ],
)
def test_known_pairs(a, b, want):
    assert overlap(a, b) is want


def test_overlap_does_not_ask_fnmatch(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("fnmatch per glob pair")

    monkeypatch.setattr(globs, "fnmatch", boom)
    overlap.cache_clear()
    assert overlap("src/a.py", "src/*.py")
