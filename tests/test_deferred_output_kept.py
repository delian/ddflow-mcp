"""The deferred whole-suite run keeps what its suite printed (B7867ff2a79).

It used to hold the output only long enough to read the failing ids: the bugs it filed named
tests with no failure text, so a load flake could not be told from a real red. A shell suite is
driven here (nothing is Python): the run keeps the whole output in a durable log, names it, and
puts the failure text on the bug it files.
"""

from __future__ import annotations

import subprocess

import pytest

from ddflow.api import cirun
from ddflow.api._base import _load
from ddflow.services import deferred as D

FAILING = (
    "echo 'ok 1 - a'\n"
    "echo 'not ok 2 - broken'\n"
    "echo '# AssertionError: expected 7 marker-line-of-the-failure'\n"
    "echo 'token=ghp_0123456789abcdefghijklmnopqrstuvwxyz'\n"
    "exit 1\n"
)


def _repo(repo, body: str, extra: str = "") -> str:
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[gate.unit_tests]\ncommand = "sh suite.sh"\n\n'
        '[test_runner]\nkind = "custom"\nmatch = \'suite\\.sh\'\nresult_format = "tap"\n'
        'narrow_command = "{command} {ids}"\nunlimited_failures = "--all"\n\n'
        f"[ci]\nfull_suite_interval_s = 60\n{extra}",
        "utf-8",
    )
    (repo / "suite.sh").write_text(body, "utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "suite"], check=True)
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(D.Request("T1", sha, 1.0))
    return sha


def _logs(repo):
    return sorted((repo / ".ddflow" / "runs" / "_ci").glob("ci-deferred-output-*.log"))


def _bugs(repo):
    return list(_load(repo, "")[2].bugs.values())


def test_a_failed_run_keeps_its_whole_output_and_the_bug_carries_the_failure(repo):
    head = _repo(repo, FAILING)
    out = cirun.deferred(repo, run=True)
    assert out.data["state"] == "failed", out.data

    (log,) = _logs(repo)
    assert "marker-line-of-the-failure" in log.read_text("utf-8")
    rel = log.relative_to(repo).as_posix()
    assert out.data["output_log"] == rel

    (bug,) = _bugs(repo)
    assert rel in bug.found_evidence
    assert "marker-line-of-the-failure" in bug.found_evidence
    assert head[:12] in bug.found_evidence
    assert "ghp_0123456789" not in bug.found_evidence  # the committed log is redacted


def test_the_bug_carries_no_repro_bundle_of_the_filing_process(repo):
    """The bundle would describe whatever this process ran last, never the failed suite."""
    _repo(repo, FAILING)
    cirun.deferred(repo, run=True)
    (bug,) = _bugs(repo)
    assert not bug.repro


def test_keep_log_off_keeps_no_file_but_the_bug_still_says_why(repo):
    _repo(repo, FAILING, 'keep_log = "off"\n')
    out = cirun.deferred(repo, run=True)
    assert out.data["output_log"] == "" and not _logs(repo)
    (bug,) = _bugs(repo)
    assert "marker-line-of-the-failure" in bug.found_evidence


def test_a_run_that_could_not_tell_keeps_its_output_too(repo):
    """Red with no test the runner can name: unavailable, and the only trace is the output."""
    _repo(repo, "echo 'segfault marker-of-the-crash'\nexit 1\n")
    out = cirun.deferred(repo, run=True)
    assert out.data["state"] == "unavailable", out.data
    (log,) = _logs(repo)
    assert "marker-of-the-crash" in log.read_text("utf-8")
    assert out.data["output_log"] == log.relative_to(repo).as_posix()
    results = [e for e in _load(repo, "")[0].read_all() if e.kind == "ci.result"]
    assert out.data["output_log"] in results[-1].data["checks"][0]["detail"]


def test_a_passing_run_keeps_no_log_by_default(repo):
    _repo(repo, "echo 'ok 1 - a'\n")
    out = cirun.deferred(repo, run=True)
    assert out.data["state"] == "passed" and out.data["output_log"] == ""
    assert not _logs(repo)


def test_the_excerpt_is_this_files_failure_section_and_is_bounded():
    from ddflow.config import Config
    from ddflow.services.ci import deferred_report as R

    text = (
        "=================================== FAILURES ===================================\n"
        "______________________________ test_one ______________________________\n"
        "E   assert 1 == 2  first-marker\n"
        "______________________________ TestK.test_two ______________________________\n"
        "E   assert 3 == 4  second-marker\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_a.py::test_one - assert 1 == 2\n"
        "FAILED tests/test_b.py::TestK::test_two - assert 3 == 4\n"
    )
    cfg = Config()
    got = R.excerpt(text, ["tests/test_b.py::TestK::test_two"], cfg)
    assert "second-marker" in got and "first-marker" not in got
    long = R.excerpt("x" * 100_000, ["nothing::here"], cfg)
    assert 0 < len(long) <= cfg.ci.tail_chars


def test_the_excerpt_keeps_the_reasons_and_takes_its_own_files_section():
    from ddflow.config import Config
    from ddflow.services.ci import deferred_report as R

    text = (
        "=================================== FAILURES ===================================\n"
        "______________________________ test_run ______________________________\n"
        + "filler\n"
        * 30
        + "tests/test_a.py:3: AssertionError: marker-of-file-a\n"
        "______________________________ test_run ______________________________\n"
        "tests/test_b.py:4: AssertionError: marker-of-file-b\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_a.py::test_run - the-reason-of-a\n"
    )
    cfg = Config()
    got = R.excerpt(text, ["tests/test_a.py::test_run"], cfg)
    assert "marker-of-file-a" in got and "marker-of-file-b" not in got
    cfg.ci.tail_chars = 150
    short = R.excerpt(text, ["tests/test_a.py::test_run"], cfg)
    assert "the-reason-of-a" in short and len(short) <= 150


@pytest.mark.parametrize(
    "other",
    [
        "my_tests/test_run.py:3",
        "vendor/tests/test_run.py:3",
        "tests/test_run.py.orig:3",
        "tests/test_run.py~:3",
        "see tests/test_run.py:3",  # named in passing: no location line
    ],
)
def test_a_longer_path_that_holds_the_wanted_file_is_not_that_file(other):
    from ddflow.config import Config
    from ddflow.services.ci import deferred_report as R

    text = (
        "=================================== FAILURES ===================================\n"
        "______________________________ test_x ______________________________\n"
        "E   assert 1 == 2  real-failure\n"
        "______________________________ test_x ______________________________\n"
        f"{other}  other-failure\n"
    )
    got = R.excerpt(text, ["tests/test_run.py::test_x"], Config())
    assert "real-failure" in got  # no section names the wanted file, so none is dropped


@pytest.mark.parametrize("here", ["tests/test_run.py:4:", "./tests/test_run.py:4:"])
def test_the_section_located_in_the_wanted_file_wins_over_its_namesake(here):
    from ddflow.config import Config
    from ddflow.services.ci import deferred_report as R

    text = (
        "=================================== FAILURES ===================================\n"
        "______________________________ test_x ______________________________\n"
        "E   assert 3 == 4  other-failure\n"
        "______________________________ test_x ______________________________\n"
        "E   assert 1 == 2  real-failure\n"
        f"{here} AssertionError\n"
    )
    got = R.excerpt(text, ["tests/test_run.py::test_x"], Config())
    assert "real-failure" in got and "other-failure" not in got
