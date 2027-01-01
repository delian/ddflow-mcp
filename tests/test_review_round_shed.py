"""A review round stops spending time on reviewers that cannot answer
(B-review-retry-exceeds-request-cut-and-truncates-2026-12-09, B1c3df6ced6, B88ff361f4c).

Measured on this project's review job logs, 2026-12-03..10 (434 logs, 592 gate passes):
264 h of reviewer time, 240 h of it spent on reviewers called AFTER a reviewer outside the
author's family had already reviewed every chunk; a reviewer whose first pass answered
none of its chunks recovered 6% of them on the halving retry, for 20 h. So:

* the round ends once `[review].enough_reviews` cross-family reviewers reviewed every chunk;
* a reviewer that answered too few chunks on its first pass is not retried
  (`[review].retry_min_answered`), a retry round that recovers nothing ends the retries,
  and a chunk that does not split is never resent unchanged;
* an unauthorised or unpaid account (HTTP 401/402) is shed like a quota wall.

Honesty is unchanged: a chunk nobody answered is NOT reviewed, never clean.
Fake reviewers only: command scripts and a patched `_race`, no model call.
"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git

import ddflow.api.review as api
import ddflow.services.review as R
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.review import PARTIAL, Reviewer, classify_exhaustion

# -- the round ends once enough independent reviews are in -----------------------------


def _logger(tmp_path: Path, name: str, stdout: str, exit_code: int = 0) -> Path:
    """A command reviewer that counts its calls in ``<name>.seen`` and prints ``stdout``."""
    seen = tmp_path / f"{name}.seen"
    seen.write_text("")
    cli = tmp_path / f"{name}.sh"
    cli.write_text(
        "#!/bin/sh\nin=$(cat)\n"
        f'echo call >> "{seen}"\n'
        f'printf "%s\\n" "{stdout}"\n'
        f"exit {exit_code}\n"
    )
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    return cli


def _calls(tmp_path: Path, name: str) -> int:
    return (tmp_path / f"{name}.seen").read_text().count("call")


CLEAN = "STATUS: NO FINDINGS"


def _setup(repo: Path, tmp_path: Path, panel: list[tuple[str, str, str, str]], extra: str = ""):
    """``panel`` rows: (name, family, stdout, model) in run order (priority = position)."""
    blocks = []
    for pos, (name, family, stdout, model) in enumerate(panel):
        cli = _logger(tmp_path, name, stdout, 0 if "STATUS" in stdout else 1)
        blocks.append(
            f'[[reviewer]]\nname = "{name}"\nkind = "command"\ncommand = "{cli}"\n'
            f'model = "{model}"\nfamily = "{family}"\nhedge = 1\npriority = {pos + 1}\n'
            'gates = ["critic"]\n'
        )
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        '[worktree]\nenabled = false\n[agent]\nfamily = "anthropic"\n' + extra + "".join(blocks)
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "add x", "--globs", "*.py")
    _git(repo, "checkout", "-q", "-b", "feat")
    (repo / "x.py").write_text("x = 1\n")
    _git(repo, "add", "x.py")
    _git(repo, "commit", "-qm", "work")


def _gate(repo: Path):
    return fold(EventLog(repo).read_all(), strict=False).items["T1"].gates["critic"]


def test_the_round_ends_once_a_cross_family_reviewer_reviewed_every_chunk(repo, tmp_path):
    _setup(
        repo,
        tmp_path,
        [
            ("first", "google", CLEAN, "gemini-2.5-pro"),
            ("second", "deepseek", CLEAN, "deepseek-chat"),
            ("third", "moonshot", CLEAN, "kimi-k2"),
        ],
    )
    out = api.review(repo, gate="critic", item="T1", branch="feat")
    assert out.data["outcome"] == "passed", out.data["text"]
    assert _calls(tmp_path, "first") == 1
    assert (_calls(tmp_path, "second"), _calls(tmp_path, "third")) == (0, 0), out.data["text"]
    assert "not run: second, third" in out.data["text"], out.data["text"]
    stop = _gate(repo).evidence["round_stopped"]
    assert stop["after"] == ["first"] and stop["not_run"] == ["second", "third"], stop


def test_a_reviewer_that_could_not_answer_does_not_end_the_round(repo, tmp_path):
    _setup(
        repo,
        tmp_path,
        [
            ("walled", "google", "HTTP 429: rate limit exceeded", "gemini-2.5-pro"),
            ("same", "anthropic", CLEAN, "claude-sonnet-4"),
            ("cross", "deepseek", CLEAN, "deepseek-chat"),
            ("spare", "moonshot", CLEAN, "kimi-k2"),
        ],
    )
    out = api.review(repo, gate="critic", item="T1", branch="feat")
    assert out.data["outcome"] == "passed", out.data["text"]
    # the walled one answered nothing, the author's own family establishes nothing: the
    # round goes on to the first cross-family reviewer that reviewed, then stops
    assert [_calls(tmp_path, n) for n in ("walled", "cross", "spare")] == [1, 1, 0]


def test_enough_reviews_zero_runs_every_reviewer(repo, tmp_path):
    _setup(
        repo,
        tmp_path,
        [
            ("first", "google", CLEAN, "gemini-2.5-pro"),
            ("second", "deepseek", CLEAN, "deepseek-chat"),
        ],
        extra="[review]\nenough_reviews = 0\n",
    )
    out = api.review(repo, gate="critic", item="T1", branch="feat")
    assert out.data["outcome"] == "passed", out.data["text"]
    assert (_calls(tmp_path, "first"), _calls(tmp_path, "second")) == (1, 1)
    assert "round_stopped" not in _gate(repo).evidence


def test_two_enough_reviews_wait_for_the_second_cross_family_review(repo, tmp_path):
    _setup(
        repo,
        tmp_path,
        [
            ("first", "google", CLEAN, "gemini-2.5-pro"),
            ("second", "deepseek", CLEAN, "deepseek-chat"),
            ("third", "moonshot", CLEAN, "kimi-k2"),
        ],
        extra="[review]\nenough_reviews = 2\n",
    )
    api.review(repo, gate="critic", item="T1", branch="feat")
    assert [_calls(tmp_path, n) for n in ("first", "second", "third")] == [1, 1, 0]


# -- a reviewer that cannot answer is not retried ----------------------------------------


def _files(n: int) -> str:
    return "".join(
        f"diff --git a/f{i}.py b/f{i}.py\n--- a/f{i}.py\n+++ b/f{i}.py\n@@ -0,0 +1,2 @@\n"
        f"+a = {i}  # {'p' * 60}\n+b = {i}  # {'q' * 60}\n"
        for i in range(1, n + 1)
    )


def _fake_race(monkeypatch, answers):
    """Patch `_race`: call k gets ``answers[k](users)``; returns the list of calls' sizes."""
    calls: list[int] = []

    def race(rev, system, users, started, **kw):
        calls.append(len(users))
        return answers[min(len(calls), len(answers)) - 1](users)

    monkeypatch.setattr(R, "_race", race)
    return calls


TRUNC = ("", R.TRUNCATED + ": the model consumed all 32000 tokens (32000 of them reasoning)")
OK = ("STATUS: NO FINDINGS", "")


def test_a_reviewer_that_answered_too_few_chunks_is_not_retried(monkeypatch):
    calls = _fake_race(monkeypatch, [lambda users: [OK] + [TRUNC] * (len(users) - 1)])
    rev = Reviewer(
        name="r", base_url="http://127.0.0.1:9/v1", model="m", max_chunk_chars=300, halve_up_to=0
    )  # above the limit of a few (Bcdd1c57842)
    res = R.review(rev, _files(4), "i", retry_min_answered=0.5)
    assert calls == [4], f"the first pass answered 1 of 4: no retry round, got {calls}"
    assert res.status == PARTIAL and res.chunks_reviewed == 1, res.reason
    assert all("not retried" in u["reason"] for u in res.unreviewed), res.unreviewed
    assert all(u["reason"].startswith("TRUNCATED") for u in res.unreviewed), res.unreviewed


def test_a_reviewer_that_answered_enough_chunks_is_still_retried(monkeypatch):
    calls = _fake_race(
        monkeypatch,
        [lambda users: [OK, OK, OK, TRUNC], lambda users: [OK] * len(users)],
    )
    rev = Reviewer(name="r", base_url="http://127.0.0.1:9/v1", model="m", max_chunk_chars=300)
    res = R.review(rev, _files(4), "i", retry_min_answered=0.5)
    assert len(calls) == 2 and res.chunks_reviewed == 4, (calls, res.reason)


def test_a_retry_round_that_recovers_nothing_ends_the_retries(monkeypatch):
    calls = _fake_race(
        monkeypatch,
        [lambda users: [OK, OK, TRUNC], lambda users: [TRUNC] * len(users)],
    )
    rev = Reviewer(name="r", base_url="http://127.0.0.1:9/v1", model="m", max_chunk_chars=300)
    res = R.review(rev, _files(3), "i", split_rounds=3)
    assert len(calls) == 2, f"one halving round recovered nothing: no second, got {calls}"
    assert res.chunks_reviewed == 2 and len(res.unreviewed) == 1, res.reason


def test_a_truncated_chunk_that_does_not_split_is_not_resent_unchanged(monkeypatch):
    calls = _fake_race(monkeypatch, [lambda users: [TRUNC] * len(users)])
    one = "diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n@@ -0,0 +1 @@\n+x = 1\n"
    rev = Reviewer(name="r", base_url="http://127.0.0.1:9/v1", model="m")
    res = R.review(rev, one, "i")
    assert calls == [1], f"the same request was sent again: {calls}"
    assert res.chunks_reviewed == 0 and "not retried" in res.reason, res.reason


def test_the_retry_tick_names_the_round_budget_not_only_the_request_cut():
    lines: list[str] = []
    progress = R._Progress([["a.py"]], 0.0, 900, lines.append, reviewer="r", total_s=3600)
    progress.tick([0], " on retry")
    assert "cut at 900s" in lines[0] and "3600s" in lines[0], lines


# -- an unauthorised or unpaid account is shed like a quota wall ------------------------


def test_unauthorised_and_unpaid_accounts_are_account_walls():
    assert classify_exhaustion("HTTP 401: invalid api key") == "HTTP 401"
    assert classify_exhaustion('HTTP 402: {"status": "RESOURCE_EXHAUSTED"}') == "HTTP 402"
    assert classify_exhaustion("command exited 1: Authentication required") == (
        "authentication required"
    )
    # the status shapes clients and CLIs print besides `HTTP 401` (critic, round 1)
    assert classify_exhaustion("HTTP/2 401 Unauthorized") == "HTTP/2 401"
    assert classify_exhaustion("command exited 1: Error code: 402 - balance") == "error code: 402"
    assert classify_exhaustion("command exited 1: 401 Unauthorized") == "401 unauthorized"
    # a bare number in a diff or a size is not an account wall
    assert classify_exhaustion("line 401 of x.py") == ""
    assert classify_exhaustion("402 files changed") == ""
    assert classify_exhaustion("HTTP/1.1 402 Payment Required") == "HTTP/1.1 402"
    assert classify_exhaustion("command exited 1: 402 Payment Required") == "402 payment required"
    assert classify_exhaustion("processed 402 payment records") == ""
    assert classify_exhaustion("TRUNCATED: the model consumed all 4020 tokens") == ""


def test_a_review_body_that_talks_about_authentication_marks_nothing(monkeypatch):
    """Only the reasons of unreviewed chunks are classified, never what a reviewer wrote."""
    body = (
        "FINDING HIGH x.py:1\nthe endpoint must answer HTTP 401 authentication required, "
        "not 404\n\nSTATUS: FINDINGS 1"
    )
    _fake_race(monkeypatch, [lambda users: [(body, "")] * len(users)])
    rev = Reviewer(name="r", base_url="http://127.0.0.1:9/v1", model="m", max_chunk_chars=300)
    res = R.review(rev, _files(2), "i")
    assert res.status == R.REVIEWED and res.degraded == "", (res.status, res.degraded)


def test_chunks_lost_to_quota_count_as_unanswered_for_the_retry_share(monkeypatch):
    quota = ("", "HTTP 429: rate limit exceeded")
    calls = _fake_race(monkeypatch, [lambda users: [OK] * 2 + [TRUNC] * 4 + [quota] * 4])
    rev = Reviewer(
        name="r", base_url="http://127.0.0.1:9/v1", model="m", max_chunk_chars=300, halve_up_to=0
    )  # above the limit of a few (Bcdd1c57842)
    R.review(rev, _files(10), "i", retry_min_answered=0.5)
    assert calls == [10], f"2 of 10 answered is below 0.5: no retry, got {calls}"


# -- what counts towards the stop, and who is named as not run (roborev 7325) ----------


def _stop_cfg(repo: Path):
    from ddflow.config import Config

    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text('[agent]\nfamily = "anthropic"\n')
    return Config.load(repo)


def _done(name: str, family: str, model: str, **kw) -> R.ReviewResult:
    res = R.ReviewResult(reviewer=name, model=model, family=family, **kw)
    res.status, res.chunks_total, res.chunks_reviewed = R.REVIEWED, 2, 2
    return res


def test_a_review_another_reviewer_completed_does_not_end_the_round(repo):
    from ddflow.api.review.run_reviewers import _round_stop

    cfg = _stop_cfg(repo)
    revs = [
        Reviewer(name=n, model=m) for n, m in (("cross", "gemini-2.5-pro"), ("later", "kimi-k2"))
    ]
    folded = _done("cross", "google", "gemini-2.5-pro")
    folded.retried = [{"reviewer": "same", "family": "anthropic", "recovered": [2]}]
    evidence: dict = {}
    enough = _round_stop(cfg, "anthropic", revs, lambda _l: None, evidence)
    assert not enough(folded, [folded]) and "round_stopped" not in evidence


def test_not_run_leaves_out_the_chain_attempts_and_retry_reviewers(repo):
    from ddflow.api.review.run_reviewers import _round_stop

    cfg = _stop_cfg(repo)
    names = ("walled", "clean", "helper", "spare")
    revs = [Reviewer(name=n, model="gemini-2.5-pro") for n in names]
    evidence: dict = {"failover": {"attempts": [{"reviewer": "walled"}, {"reviewer": "clean"}]}}
    clean = _done("clean", "google", "gemini-2.5-pro")
    side = _done("helper", "anthropic", "claude-sonnet-4")
    enough = _round_stop(cfg, "anthropic", revs, lambda _l: None, evidence)
    assert enough(clean, [side, clean])
    assert evidence["round_stopped"]["not_run"] == ["spare"], evidence
