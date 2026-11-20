"""The suite's sys.path stays small enough to hand to a child process (E2BIG, forkserver)."""

import sys

from conftest import dedupe_sys_path

ARG_STRLEN_MAX = 128 * 1024  # Linux MAX_ARG_STRLEN: one argv or environment string


def test_repeated_entries_are_dropped_keeping_the_first_of_each_in_order():
    path = ["/a", "/b", "/a", "/c", "/b"]
    assert dedupe_sys_path(path) == 2
    assert path == ["/a", "/b", "/c"]


def test_the_collected_sys_path_has_no_repeats_and_fits_one_argument():
    assert len(sys.path) == len(set(sys.path)), "tests/conftest.py dedupes at collection"
    assert len(repr(sys.path)) < ARG_STRLEN_MAX
