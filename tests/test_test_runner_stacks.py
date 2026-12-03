"""A promiscuous proof, a member bisect and the ratchet, over runners that are not pytest."""

from __future__ import annotations

import re
import stat
import subprocess
from pathlib import Path

import pytest

from ddflow.services.ci import member_probe as MP
from ddflow.services.testrunner import config_for, resolve

ROOT = Path(__file__).resolve().parent.parent

#: Modules that may name no test runner: the adapters hold every runner's own words.
NEUTRAL = {
    "ddflow/services/red_proof.py": 0,
    "ddflow/services/ci/member_probe.py": 0,
    "ddflow/api/gates/_execute.py": 0,
}
#: The import-graph selector is Python's: its pytest words may not grow (stays until TestSelector).
SELECTOR_BASELINE = {"ddflow/services/testselect.py": 40}


def _words(rel: str) -> int:
    return len(re.findall(r"pytest", (ROOT / rel).read_text(encoding="utf-8"), re.I))


@pytest.mark.parametrize("rel", sorted(NEUTRAL))
def test_no_pytest_word_outside_the_pytest_adapter(rel):
    assert _words(rel) <= NEUTRAL[rel], f"{rel} names pytest: read it through the TestRunner port"


@pytest.mark.parametrize("rel", sorted(SELECTOR_BASELINE))
def test_the_selector_does_not_grow_more_pytest_words(rel):
    assert _words(rel) <= SELECTOR_BASELINE[rel]


def _repo(tmp_path: Path) -> Path:
    """A repo whose suite is a shell script that prints JUnit XML: no Python test runner."""
    repo = tmp_path / "repo"
    (repo / ".ddflow").mkdir(parents=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[test_runner]\nkind = "junit"\nmatch = "run-suite"\n'
        'narrow_command = "{command} {ids}"\n'
        'collect_command = "{command} --list {ids}"\n'
        "pass_regex = '<testcase [^>]*/>$'\n"
    )
    script = repo / "run-suite"
    script.write_text(
        "#!/bin/sh\n"
        'want=" $* "\n'
        'echo "<testsuite>"\n'
        "rc=0\n"
        "for t in a b; do\n"
        '  case "$want" in *" s.$t "*|"  ") ;; *) continue ;; esac\n'
        '  if [ -f "broken-$t" ]; then\n'
        '    echo "<testcase classname=\\"s\\" name=\\"$t\\"><failure message=\\"x\\"/></testcase>"; rc=1\n'
        "  else\n"
        '    echo "<testcase classname=\\"s\\" name=\\"$t\\"/>"\n'
        "  fi\n"
        "done\n"
        'echo "</testsuite>"\n'
        "exit $rc\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    return repo


def test_a_declared_junit_runner_is_read_from_the_project_config(tmp_path):
    repo = _repo(tmp_path)
    cfg = config_for(repo)
    runner = resolve("./run-suite", cfg)
    assert runner is not None and runner.name == "junit"
    assert runner.narrow("./run-suite", ["s.a"], repo) == "./run-suite s.a"
    assert runner.appendable("./run-suite") and not runner.stops_early("./run-suite")
    out = subprocess.run(["./run-suite"], cwd=repo, capture_output=True, text=True).stdout
    assert runner.failures(out) == []
    (repo / "broken-b").write_text("")
    out = subprocess.run(["./run-suite"], cwd=repo, capture_output=True, text=True).stdout
    assert [r["id"] for r in runner.failures(out)] == ["s.b"]


def test_a_member_run_through_a_declared_runner_reports_the_failing_id(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    (repo / "broken-a").write_text("")
    cfg = config_for(repo)
    run = MP.command_runner("./run-suite", cfg)
    assert run(repo, ["s.a"]) is False  # the wanted test is among the failures
    (repo / "broken-b").write_text("")
    assert run(repo, ["s.b"]) is False and run(repo, ["s.a", "s.b"]) is False
    (repo / "broken-b").unlink()
    (repo / "broken-a").unlink()
    assert run(repo, ["s.a"]) is True


def test_a_command_no_runner_reads_is_never_run(tmp_path):
    repo = _repo(tmp_path)
    run = MP.command_runner("make check", config_for(repo))
    assert run(repo, ["s.a"]) is None


def test_a_whole_suite_proof_over_a_declared_runner_tolerates_only_a_known_red(tmp_path):
    from ddflow.services import baseline_store as BS
    from ddflow.services import red_proof as RP
    from ddflow.services.gates.defs import GateDef

    repo = _repo(tmp_path)
    (repo / "broken-b").write_text("")
    cfg = config_for(repo)
    gdef = GateDef(id="unit_tests", command="./run-suite")
    run = {"cfg": cfg, "runner": resolve("./run-suite", cfg), "red_digests": {}}
    # b is red on the target, with the failure text the run prints: the proof tolerates it
    run["red_digests"] = {"s.b": BS.digest_of("x")}
    got = RP._run_suite(repo, gdef, [], {"s.b"}, run)
    assert got["result"] == RP.PASSED and got["tolerated"] == ("s.b",), got
    # a failure the target does not have is the change's: it holds
    (repo / "broken-a").write_text("")
    got = RP._run_suite(repo, gdef, [], {"s.b"}, run)
    assert got["result"] == RP.FAILED and "s.a" in got["failing"], got


def test_a_narrowed_run_that_ran_nothing_is_not_a_pass(tmp_path):
    repo = _repo(tmp_path)
    run = MP.command_runner("./run-suite", config_for(repo))
    assert run(repo, ["s.zzz"]) is None  # the script ran no test: could not tell
