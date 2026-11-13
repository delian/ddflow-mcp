"""Per-test and per-file durations recorded after a test run (SEG-durations-record).

A run's junit report feeds ``.ddflow/local/durations.json``: seconds per test id and per file, the
newest N kept, the file bounded by ``[suites].durations_max_mb``. No report, or one that cannot be
read, records ``unavailable`` and leaves the store alone: a missing time is never a zero.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time

from test_ci_scratch_merge_hooks import _diverged, passing_precommit  # noqa: F401 -- fixture

from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services import durations as D

JUNIT = """<?xml version="1.0"?>
<testsuites><testsuite name="pytest" tests="3">
<testcase classname="tests.test_a" name="test_one" time="1.5"/>
<testcase classname="tests.test_a" name="test_two[x]" time="0.5"/>
<testcase classname="tests.test_a" name="test_two[y]" time="0.25"/>
<testcase classname="tests.test_b" name="test_three" time="3.0"/>
</testsuite></testsuites>"""


def cfg(**kw) -> Config:
    c = Config()
    for k, v in kw.items():
        setattr(c.suites, k, v)
    return c


def test_junit_yields_the_store_per_test_and_per_file(tmp_path):
    got = D.record_junit(tmp_path, JUNIT, gate="ci", cfg=cfg())
    assert got["status"] == "recorded"
    data = D.load(tmp_path)
    assert (tmp_path / ".ddflow" / "local" / "durations.json").is_file()
    assert data["tests"]["tests.test_a.test_one"]["s"] == [1.5]
    # a parametrized test is one id: its cases add up within the run
    assert data["tests"]["tests.test_a.test_two"]["s"] == [0.75]
    assert data["files"]["tests/test_a.py"]["s"] == [2.25]
    assert data["files"]["tests/test_b.py"]["s"] == [3.0]


def test_no_report_is_unavailable_and_writes_nothing(tmp_path):
    got = D.record_report(tmp_path, tmp_path / "missing.xml", gate="ci", cfg=cfg())
    assert got["status"] == "unavailable"
    assert got["reason"]
    assert not D.path(tmp_path).exists()


def test_unreadable_report_is_unavailable_not_zero(tmp_path):
    D.record_junit(tmp_path, JUNIT, gate="ci", cfg=cfg())
    before = D.path(tmp_path).read_text()
    got = D.record_junit(tmp_path, "<not xml", gate="ci", cfg=cfg())
    assert got["status"] == "unavailable"
    assert D.path(tmp_path).read_text() == before


def test_a_case_without_time_is_not_a_zero_sample(tmp_path):
    xml = '<testsuite><testcase classname="tests.test_a" name="test_x"/></testsuite>'
    got = D.record_junit(tmp_path, xml, gate="ci", cfg=cfg())
    assert got["status"] == "unavailable"
    assert "tests.test_a.test_x" not in D.load(tmp_path)["tests"]


def test_newest_n_samples_are_kept(tmp_path):
    c = cfg(durations_keep=3)
    for t in ("1.0", "2.0", "3.0", "4.0", "5.0"):
        D.record_junit(
            tmp_path,
            f'<testsuite><testcase classname="tests.test_a" name="test_x" time="{t}"/></testsuite>',
            gate="ci",
            cfg=c,
        )
    assert D.load(tmp_path)["tests"]["tests.test_a.test_x"]["s"] == [3.0, 4.0, 5.0]
    assert D.file_seconds(tmp_path)["tests/test_a.py"] == 4.0  # the median of what is kept


def test_the_store_is_bounded_by_max_mb_oldest_first(tmp_path):
    c = cfg(durations_max_mb=0.01)  # ~10 kB
    for run in range(20):
        cases = "".join(
            f'<testcase classname="tests.test_m{run}" name="test_{i}" time="0.1"/>'
            for i in range(30)
        )
        D.record_junit(tmp_path, f"<testsuite>{cases}</testsuite>", gate="ci", cfg=c)
    assert D.path(tmp_path).stat().st_size <= 0.01 * 1024 * 1024
    ids = set(D.load(tmp_path)["tests"])
    assert "tests.test_m19.test_0" in ids  # the newest survive
    assert "tests.test_m0.test_0" not in ids  # the oldest went first


def test_a_non_utf8_report_is_unavailable_and_off_never_reads_it(tmp_path):
    bad = tmp_path / "bad.xml"
    bad.write_bytes(b"\xff\xfe\x00<")
    assert D.record_report(tmp_path, bad, gate="ci", cfg=cfg())["status"] == "unavailable"
    assert (
        D.record_report(tmp_path, bad, gate="ci", cfg=cfg(record_durations=False))["status"]
        == "off"
    )


def test_malformed_store_rows_are_dropped_not_fatal(tmp_path):
    D.path(tmp_path).parent.mkdir(parents=True)
    D.path(tmp_path).write_text(
        '{"schema":"durations@1","run":null,"tests":{"a":5,"b":{"s":"x"},"c":{"s":[1.0],"at":2}},"files":{}}'
    )
    assert D.record_junit(tmp_path, JUNIT, gate="ci", cfg=cfg())["status"] == "recorded"
    tests = D.load(tmp_path)["tests"]
    assert "a" not in tests and "b" not in tests and tests["c"]["s"] == [1.0]


def test_a_boolean_counter_is_not_an_integer_counter(tmp_path):
    D.path(tmp_path).parent.mkdir(parents=True)
    D.path(tmp_path).write_text(
        '{"schema":"durations@1","run":1,"tests":{"a":{"s":[1],"at":true}},"files":{}}'
    )
    assert D.load(tmp_path)["tests"]["a"]["at"] == 0
    assert D.load(tmp_path)["tests"]["a"]["at"] is not True


def test_a_stage_without_a_report_is_counted_not_hidden(tmp_path):
    with D.capturing(tmp_path, cfg(), gate="ci") as cap:
        first, _second = D.stage_env(), D.stage_env()
        report = shlex.split(first["PYTEST_ADDOPTS"])[-1].split("=", 1)[1]
        with open(report, "w") as fh:
            fh.write(JUNIT)
    assert cap.status["status"] == "recorded"
    assert cap.status["reports_missing"] == 1


def test_recording_can_be_switched_off(tmp_path):
    got = D.record_junit(tmp_path, JUNIT, gate="ci", cfg=cfg(record_durations=False))
    assert got["status"] == "off"
    assert not D.path(tmp_path).exists()


def test_corrupt_store_is_replaced_not_fatal(tmp_path):
    D.path(tmp_path).parent.mkdir(parents=True)
    D.path(tmp_path).write_text("{not json")
    assert D.record_junit(tmp_path, JUNIT, gate="ci", cfg=cfg())["status"] == "recorded"
    assert D.load(tmp_path)["tests"]["tests.test_b.test_three"]["s"] == [3.0]


def test_capture_runs_a_fake_runner_and_records_its_junit(tmp_path, monkeypatch):
    """The env the capture hands a stage makes the runner write junit; leaving the block records."""
    script = tmp_path / "fake_pytest.py"
    script.write_text(
        "import os, shlex, sys\n"
        "opts = shlex.split(os.environ['PYTEST_ADDOPTS'])\n"
        "path = [o.split('=', 1)[1] for o in opts if o.startswith('--junitxml=')][-1]\n"
        f"open(path, 'w').write({JUNIT!r})\n"
    )
    with D.capturing(tmp_path, cfg(), gate="ci") as cap:
        monkeypatch.setenv("PYTEST_ADDOPTS", "-q")
        env = {**os.environ, **D.stage_env()}
        assert env["PYTEST_ADDOPTS"].startswith("-q ")  # an existing value is kept
        subprocess.run([sys.executable, str(script)], env=env, check=True)
    assert cap.status["status"] == "recorded"
    assert D.load(tmp_path)["files"]["tests/test_b.py"]["s"] == [3.0]


def test_capture_without_a_report_is_unavailable(tmp_path):
    with D.capturing(tmp_path, cfg(), gate="ci") as cap:
        D.stage_env()  # a stage was configured, but the runner never wrote junit
    assert cap.status["status"] == "unavailable"
    assert not D.path(tmp_path).exists()


def test_stage_env_outside_a_capture_is_empty():
    assert D.stage_env() == {}


def test_two_stages_get_two_reports_and_both_are_recorded(tmp_path):
    with D.capturing(tmp_path, cfg(), gate="ci") as cap:
        a, b = D.stage_env(), D.stage_env()
        pa = shlex.split(a["PYTEST_ADDOPTS"])[-1].split("=", 1)[1]
        pb = shlex.split(b["PYTEST_ADDOPTS"])[-1].split("=", 1)[1]
        assert pa != pb
        for p, name in ((pa, "test_a"), (pb, "test_b")):
            open(p, "w").write(
                f'<testsuite><testcase classname="tests.{name}" name="t" time="1"/></testsuite>'
            )
    assert set(D.load(tmp_path)["files"]) == {"tests/test_a.py", "tests/test_b.py"}
    assert cap.status["status"] == "recorded"


def test_recording_adds_under_two_percent_to_a_run(tmp_path):
    """Falsifier: the fold of a full-size report (22 000 cases) costs under 2 percent of a
    27 minute run, i.e. under 30 s; the measured bound here is far lower, and asserted."""
    cases = "".join(
        f'<testcase classname="tests.test_f{i % 1300}" name="test_{i}" time="0.05"/>'
        for i in range(22000)
    )
    xml = f"<testsuite>{cases}</testsuite>"
    t0 = time.perf_counter()
    got = D.record_junit(tmp_path, xml, gate="ci", cfg=cfg())
    spent = time.perf_counter() - t0
    assert got["status"] == "recorded"
    assert spent < 0.02 * 1656, spent  # 2 percent of the measured 1656 s full run


def test_a_ci_run_records_the_durations_of_its_command(repo, passing_precommit):  # noqa: F811
    """End to end: `ci run` with a fake pytest as its command leaves durations.json behind."""
    default = _diverged(repo)
    script = repo.parent / f"{repo.name}_fake_pytest.py"
    script.write_text(
        "import os, shlex\n"
        "opts = shlex.split(os.environ['PYTEST_ADDOPTS'])\n"
        "path = [o.split('=', 1)[1] for o in opts if o.startswith('--junitxml=')][-1]\n"
        f"open(path, 'w').write({JUNIT!r})\n"
    )
    res = CI.run(
        repo,
        Config.load(repo),
        base=default,
        command=f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}",
    )
    assert res.status == "passed", res
    assert D.load(repo)["files"]["tests/test_b.py"]["s"] == [3.0]


def test_a_ci_run_with_recording_off_adds_nothing_to_the_environment(
    repo,
    passing_precommit,  # noqa: F811
    monkeypatch,
):
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)  # the ambient value is not ours to judge
    default = _diverged(repo)
    c = Config.load(repo)
    c.suites.record_durations = False
    res = CI.run(repo, c, base=default, command='test -z "$PYTEST_ADDOPTS"')
    assert res.status == "passed", res
    assert not D.path(repo).exists()
