"""The suite's sys.path stays small enough to hand to a child process (E2BIG, forkserver)."""

import sys

from conftest import COLLECTED_SYS_PATH, dedupe_sys_path


def test_repeated_entries_are_dropped_keeping_the_first_of_each_in_order():
    path = ["/a", "/b", "/a", "/c", "/b"]
    assert dedupe_sys_path(path) == 2
    assert path == ["/a", "/b", "/c"]


def test_the_collected_sys_path_has_no_repeats():
    """Judged on the snapshot taken when collection finished, not on the live ``sys.path``:
    a later test in the same worker may legitimately insert a directory again."""
    assert COLLECTED_SYS_PATH, "tests/conftest.py snapshots sys.path after collection"
    assert len(COLLECTED_SYS_PATH) == len(set(COLLECTED_SYS_PATH)), "collection dedupes"
    assert len(COLLECTED_SYS_PATH) < 200, "small enough to hand to a child process"


def test_the_live_sys_path_stays_small_enough_to_hand_to_a_child_process():
    """A coarse live bound: the path's own text stays well under the kernel's 128 KB limit for
    one argv/environment string (the rest of the environment is not counted). Repeats are not
    checked live, since later tests may insert a directory again."""
    assert sum(len(p) + 1 for p in sys.path) < 64 * 1024
