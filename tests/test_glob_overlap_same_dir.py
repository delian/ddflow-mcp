"""Two globs in one directory, the wildcard in the file name only, overlap only when the
literal name matches it (Bc7c00293d8).

`update --add-globs .../unreleased/feature.main-state.toml` was refused as queued behind a
waiter for `.../unreleased/*lane_io*`: the literal-prefix rule read the shared directory as a
common file, though a new file that the waiter's pattern cannot match is nobody's.
"""

from __future__ import annotations

import pytest

from ddflow.core.admission import conflicts
from ddflow.core.globs import overlap

D = "ddflow/templates/upgrade/unreleased"


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (f"{D}/feature.main-state.toml", f"{D}/*lane_io*"),
        (f"{D}/*lane_io*", f"{D}/feature.main-state.toml"),
        ("src/a.py", "src/b*.py"),
        ("src/a.py", "src/[bc].py"),
        ("src/a", "src/b?"),
    ],
)
def test_a_literal_name_the_pattern_cannot_match_is_disjoint(a, b):
    assert not overlap(a, b)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (f"{D}/knob_added.lane_io.toml", f"{D}/*lane_io*"),
        ("src/a.py", "src/*.py"),
        ("src/a", "src/a*"),
        ("src/a", "src/a/x*.py"),  # `src/a` may be a directory: the pattern sits inside it
        ("src/a/", "src/a*"),  # a trailing slash names a directory: left to the prefix rule
        ("src/a.py", "src/**"),
        ("src/a.py", "*.py"),
        ("src/a.py", "src/*/b*.py"),  # wildcard outside the name: still the prefix rule
    ],
)
def test_everything_else_keeps_the_prefix_rule(a, b):
    assert overlap(a, b)


def test_a_waiters_pattern_does_not_name_a_new_file_in_the_refusal():
    pairs = conflicts([f"{D}/feature.main-state.toml"], [f"{D}/*lane_io*"])
    assert pairs == []
