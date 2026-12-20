"""Bca2a2be7be: a command reviewer that needs a login (a vendor CLI the person signed in to) says
how to tell, `login_probe`; where that probe fails (a lane's private HOME holds no login) the
reviewer is UNAVAILABLE with the reason, BEFORE anything is sent and in the lane preflight,
instead of the tool asking for a login at the gate. No login is copied or read: only the probe's
exit code and its last words are used. The probes here are `true`/`false`: nothing is reached."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path

from ddflow.services import gateroutes as GR
from ddflow.services.review import runner as RN
from ddflow.services.review.model import UNAVAILABLE, Reviewer, ReviewResult


def reviewer(tmp_path: Path, probe: str, **kw) -> Reviewer:
    marker = tmp_path / "ran"
    return Reviewer(name="cli", kind="command", command=f"touch {marker}", login_probe=probe, **kw)


def preflight(rev: Reviewer, tmp_path: Path):
    res = ReviewResult(reviewer=rev.name, model=rev.model, family="")
    with ExitStack() as stack:
        return RN._preflight(rev, "diff --git a/x b/x\n+x\n", res, tmp_path, stack)


def test_a_failing_login_probe_makes_the_reviewer_unavailable_before_it_runs(tmp_path):
    out = preflight(reviewer(tmp_path, "false"), tmp_path)
    assert out is not None and out.status == UNAVAILABLE
    assert "login probe" in out.reason and "false" in out.reason, out.reason
    assert not (tmp_path / "ran").exists()  # the reviewer's own command was never started


def test_a_passing_or_absent_login_probe_lets_the_review_go_on(tmp_path):
    assert preflight(reviewer(tmp_path, "true"), tmp_path) is None
    assert preflight(reviewer(tmp_path, ""), tmp_path) is None


def test_the_probe_runs_under_the_reviewers_own_variables(tmp_path):
    rev = reviewer(tmp_path, 'test "$LANE_HOME_MARK" = yes', env={"LANE_HOME_MARK": "yes"})
    assert preflight(rev, tmp_path) is None
    rev = reviewer(tmp_path, 'test "$LANE_HOME_MARK" = yes', env={"LANE_HOME_MARK": "no"})
    assert preflight(rev, tmp_path).status == UNAVAILABLE


def test_the_lane_preflight_route_is_unavailable_where_the_probe_fails(tmp_path):
    cfg_env = {"PATH": "/usr/bin:/bin"}
    ctx = GR.Context(env=cfg_env, cwd=tmp_path, author="claude-sonnet-4")
    from ddflow.config import Config

    down = GR._reviewer_route(
        reviewer(tmp_path, "false"), False, Config(), ctx, GR.Probes(run_timeout_s=10)
    )
    assert down.status == GR.UNAVAILABLE and "login probe" in down.why, down
    up = GR._reviewer_route(
        reviewer(tmp_path, "true"), False, Config(), ctx, GR.Probes(run_timeout_s=10)
    )
    assert up.status == GR.OK, up


def test_the_probe_timeout_is_the_reviewers_own_in_review_and_preflight(tmp_path):
    """one configuration, one answer: a probe slower than the reviewer's limit is a gap in both."""
    rev = reviewer(tmp_path, "sleep 5", login_probe_timeout_s=0.3)
    out = preflight(rev, tmp_path)
    assert out is not None and out.status == UNAVAILABLE
    ctx = GR.Context(env={"PATH": "/usr/bin:/bin"}, cwd=tmp_path, author="claude-sonnet-4")
    from ddflow.config import Config

    down = GR._reviewer_route(rev, False, Config(), ctx, GR.Probes(run_timeout_s=60))
    assert down.status == GR.UNAVAILABLE and "login probe" in down.why, down
