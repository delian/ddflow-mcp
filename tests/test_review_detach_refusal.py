"""B48e878f20c: `ddflow review --detach` printed only the log path; a review that REFUSED at once
(the round budget spent, a forced round needing an approval) left its refusal only in the job log
and the launcher exited 0, so it looked as if the review had started.

The launcher now watches the run it launched until it STARTED reviewing (its first reviewer's
progress line), ENDED (an at-once refusal: printed with its exit code, and as the JSON body under
--json) or DIED without an exit mark (a failure, never a success); a bound stops the watch for a
run still preparing. The watch takes its clock and liveness probe as ports."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import run_cli
from test_review_detach import _setup

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.api import jobs as AJ
from ddflow.services import jobs as J
from ddflow.surfaces.commands.review import REVIEW_STARTED

posix = pytest.mark.skipif(
    os.name != "posix" or not Path("/proc").exists(), reason="setsid and /proc are Linux"
)


#: The launcher's watch bound in these end-to-end runs. The shipped 15 s is what a loaded host
#: can spend just starting the launched process; past it the launcher rightly says `waiting`,
#: which is not what these tests are about (Bc8ead22998).
WATCH_S = 150.0
_LAUNCHER = (
    "from ddflow.api import jobs\n"
    f"jobs.watch_detached.__kwdefaults__['watch_s'] = {WATCH_S}\n"
    "from ddflow.surfaces.startup import main\n"
    "raise SystemExit(main())\n"
)


def _launch(
    repo: Path, *extra: str, detach: bool = True, pythonpath: Path | None = None
) -> subprocess.CompletedProcess:
    paths = [str(p) for p in (pythonpath, Path(__file__).resolve().parents[1]) if p]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(paths)}
    env.pop("DDFLOW_AGENT", None)
    return subprocess.run(
        [sys.executable, "-c", _LAUNCHER, *extra, "--repo", str(repo), "review", "T1", "--gate",
         "critic", "--branch", "feat", *(["--detach"] if detach else [])],
        capture_output=True, text=True, env=env, timeout=180,
    )  # fmt: skip


def _spend_the_budget(repo: Path) -> None:
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text().replace("max_rounds = 0", "max_rounds = 1"))
    code, out, err = run_cli(repo, "review", "T1", "--gate", "critic", "--branch", "feat")
    assert code == 0, (out, err)


# --- the launcher, end to end (fake reviewer) ----------------------------------------------------


@posix
def test_an_at_once_refusal_is_printed_with_the_reviews_own_exit_code(repo, tmp_path):
    _setup(repo, tmp_path)
    _spend_the_budget(repo)
    foreground = _launch(repo, detach=False)
    assert foreground.returncode == 3  # the review refuses a round past the budget
    p = _launch(repo)
    assert p.returncode == foreground.returncode, (p.stdout, p.stderr)
    assert "review rounds" in p.stderr and "max_rounds" in p.stderr, p.stderr
    assert ".ddflow/local/jobs/" in p.stderr and "before it started reviewing" in p.stderr


@posix
def test_under_json_an_at_once_refusal_is_the_json_body(repo, tmp_path):
    _setup(repo, tmp_path)
    _spend_the_budget(repo)
    p = _launch(repo, "--json")
    body = json.loads(p.stdout)
    assert body["exit"] == p.returncode == 3  # a spent round budget is a refusal (exit 3)
    assert body["refused"] is True and body["outcome"] == "refused"
    assert body["state"] == "exited" and "max_rounds" in body["tail"] and body["log"]


@posix
def test_a_review_that_starts_returns_once_it_started_not_when_it_ends(repo, tmp_path):
    _setup(repo, tmp_path)
    # Longer than the launch's own 180 s timeout: a launcher that joined the review fails there.
    (tmp_path / "slow").write_text("600")
    p = _launch(repo, "--json")
    assert p.returncode == 0, (p.stdout, p.stderr)
    body = json.loads(p.stdout)
    assert body["state"] == "started", body
    assert J.alive(body["pid"]), "the launcher waited for the review to end: it joined it"
    os.killpg(body["pid"], 15)


@posix
def test_a_startup_slower_than_the_shipped_watch_bound_is_still_seen_to_start(repo, tmp_path):
    """Bc8ead22998: on a loaded host the launched run took longer than DETACH_WATCH_S to reach
    its first reviewer, and the end-to-end tests read the honest 'waiting' as a failure."""
    _setup(repo, tmp_path)
    (tmp_path / "slow").write_text("600")
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(
        "import time\n"
        "argv = open('/proc/self/cmdline', 'rb').read().split(b'\\0')\n"
        "if b'review' in argv and b'--detach' not in argv:\n"
        f"    time.sleep({AJ.DETACH_WATCH_S + 3})\n"
    )
    p = _launch(repo, "--json", pythonpath=hook)
    body = json.loads(p.stdout)
    os.killpg(body["pid"], 15)
    assert body["state"] == "started", body


# --- the watch, with a fake clock and a fake liveness probe ---------------------------------------


def test_the_started_marker_matches_the_reviews_progress_line():
    line = "→ lan-x (deepseek) reviewing 4793 chars from delta review of 2 commits since abc"
    assert REVIEW_STARTED.search("noise\n" + line + "\n")
    assert not REVIEW_STARTED.search("→ order (cross-family first, then priority): a, b\n")
    assert REVIEW_STARTED.search(
        "→ lan box (deepseek) reviewing 10 chars from main..HEAD\n"
    )  # spaced name


def _log(tmp_path, text: str) -> str:
    p = tmp_path / "job.log"
    p.write_text(text)
    return str(p)


def test_an_exit_mark_is_an_end_with_its_code(tmp_path):
    log = _log(tmp_path, f"refusing: budget spent\n{J.EXIT_MARK} 3\n")
    w = AJ.watch_detached(1, log, REVIEW_STARTED, clock=FakeClock(), alive=lambda pid: True)
    assert (w.state, w.code) == ("exited", 3)
    assert "refusing" in AJ.log_tail(log) and J.EXIT_MARK not in AJ.log_tail(log)


def test_a_dead_run_without_an_exit_mark_died_never_succeeded(tmp_path):
    log = _log(tmp_path, "starting\n")
    w = AJ.watch_detached(1, log, REVIEW_STARTED, clock=FakeClock(), alive=lambda pid: False)
    assert (w.state, w.code) == ("died", None)


def test_the_started_marker_returns_at_once(tmp_path):
    clock = FakeClock()
    log = _log(tmp_path, "→ r (google) reviewing 10 chars from main..HEAD\n")
    w = AJ.watch_detached(1, log, REVIEW_STARTED, clock=clock, alive=lambda pid: True)
    assert w.state == "started" and clock.slept == []


def test_the_watch_is_bounded_and_waits_on_the_injected_clock(tmp_path):
    clock = FakeClock()
    log = _log(tmp_path, "preparing a large diff\n")
    w = AJ.watch_detached(1, log, REVIEW_STARTED, watch_s=3.0, clock=clock, alive=lambda pid: True)
    assert w.state == "waiting" and w.waited_s >= 3.0
    assert 0 < len(clock.slept) <= 3.0 / 0.2 + 1  # bounded polls, no real sleep


def test_a_marker_far_into_a_large_log_is_still_found(tmp_path):
    """Pre-review output larger than one read must not hide the marker (the probe reads forward)."""
    clock = FakeClock()
    noise = "x" * 100 + "\n"
    log = _log(
        tmp_path, noise * 30_000 + "→ lan box (deepseek) reviewing 9 chars from main..HEAD\n"
    )
    w = AJ.watch_detached(1, log, REVIEW_STARTED, clock=clock, alive=lambda pid: True)
    assert w.state == "started"


def test_a_marker_not_yet_newline_ended_is_found(tmp_path):
    """A block-buffered flush can end inside the marker line: the probe still sees it."""
    log = _log(tmp_path, "prep\n→ r (google) reviewing 10 chars from main..HEAD")
    w = AJ.watch_detached(1, log, REVIEW_STARTED, clock=FakeClock(), alive=lambda pid: True)
    assert w.state == "started"
