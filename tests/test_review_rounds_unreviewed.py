"""B-review-rounds-wasted-on-truncated-output: a round that did not review its diff is not a
round of the budget.

Reviewers that spend every token reasoning (TRUNCATED), are out of quota or are killed left
chunks "NOT reviewed", and each such round still used one of `[review].max_rounds`. Now:

* a PARTIAL round that reviewed under `[review].partial_min_share` of its chunks is recorded
  (`round_uncharged`) and charges no round; a round that reviewed none is unavailable already;
* the chunks one reviewer could not review are retried ONCE on another reviewer of the gate's
  chain (`[review].retry_unreviewed`) before the round ends, and the record says why each
  chunk was lost and what the retry made of it.
"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from helpers import git as _git
from test_review_partial_delta_chunk import _commit, _gate, _review, _setup

from ddflow.core.records import GateRun, Item
from ddflow.services.gates.rounds import rounds_used

#: One chunk of four reviews; three come back off contract while `flaky` exists.
THIN = {
    "a.py": "x = 1  # BADCHUNK",
    "b.py": "y = 2  # BADCHUNK",
    "c.py": "z = 3  # BADCHUNK",
}


def _it(*runs: GateRun) -> Item:
    return Item(id="T1", kind="task", gate_history=list(runs))


def _run(evidence: dict, outcome: str = "partial") -> GateRun:
    return GateRun(gate="critic", outcome=outcome, evidence=evidence)


def _config(repo: Path, review: str) -> None:
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(
        cfg.read_text().replace(
            "[review]\ndelta_default = true\nmax_rounds = 0", f"[review]\n{review}"
        )
    )


# -- the fold: what a record charges --------------------------------------------------


def test_an_uncharged_partial_round_is_no_round_of_the_budget():
    it = _it(
        _run({"review_kind": "full", "status": "PARTIAL", "round_uncharged": {"share": 0.25}}),
        _run({"review_kind": "delta", "status": "PARTIAL", "round_uncharged": {"share": 0.0}}),
    )
    assert rounds_used(it, "critic") == 0


def test_a_charged_partial_round_still_counts():
    it = _it(_run({"review_kind": "full", "status": "PARTIAL"}))
    assert rounds_used(it, "critic") == 1


def test_the_share_below_which_a_partial_round_is_uncharged():
    from ddflow.services.review import retry as RT

    low = {"status": "PARTIAL", "chunks_total": 4, "reviewed": [1]}
    assert RT.uncharged(low, 0.5)["share"] == 0.25
    assert RT.uncharged({**low, "reviewed": [1, 2]}, 0.5) is None  # exactly the share: charged
    assert RT.uncharged(low, 0.0) is None  # 0 = every partial round is charged, as before
    assert RT.uncharged({**low, "status": "REVIEWED"}, 0.5) is None
    assert RT.uncharged({"status": "PARTIAL"}, 0.5) is None  # no coverage on record: charged


# -- the run: a thin round is free, and the record says why ---------------------------


def test_a_round_that_reviewed_a_quarter_of_its_chunks_charges_no_round(repo, tmp_path):
    _setup(repo, tmp_path, base={"base.py": "x = 0"})
    _config(repo, "delta_default = false\nmax_rounds = 1\npartial_min_share = 0.9")
    _commit(repo, THIN)
    out = _review(repo)
    assert out.data["outcome"] == "partial", out.reason
    ev = _gate(repo).evidence
    assert ev["round_uncharged"]["share"] < 0.9, ev
    reasons = [u["reason"] for u in ev["unreviewed"]]
    assert len(reasons) == 3 and all(reasons), ev  # WHY each chunk was not reviewed
    # the budget is untouched: the next round is not refused at max_rounds = 1 ...
    _commit(repo, {"d.py": "w = 4"})
    again = _review(repo)
    assert again.data["outcome"] == "partial" and "review rounds" not in again.reason
    assert (
        "round_uncharged" not in _gate(repo).evidence
    )  # ... but only max_rounds thin rounds are free
    _commit(repo, {"e.py": "w = 5"})
    assert _review(repo).data["outcome"] == "partial"  # the one free retry of that charged round
    _commit(repo, {"f.py": "w = 6"})
    assert "review rounds" in _review(repo).reason


def test_a_zero_share_charges_every_partial_round_as_before(repo, tmp_path):
    _setup(repo, tmp_path, base={"base.py": "x = 0"})
    _config(repo, "delta_default = false\nmax_rounds = 1\npartial_min_share = 0.0")
    _commit(repo, THIN)
    assert _review(repo).data["outcome"] == "partial"
    assert "round_uncharged" not in _gate(repo).evidence
    _commit(repo, {"d.py": "w = 4"})
    assert _review(repo).data["outcome"] == "partial"  # the one free retry
    _commit(repo, {"e.py": "w = 5"})
    out = _review(repo)
    assert out.exit == 3 and "review rounds" in out.reason, out.reason


# -- the retry of the unreviewed chunks on a second reviewer --------------------------


def _second(repo: Path, tmp_path: Path, body: str) -> None:
    cli = tmp_path / "second-reviewer"
    cli.write_text("#!/bin/sh\nin=$(cat)\n" + body)
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(
        cfg.read_text() + f'[[reviewer]]\nname = "second"\nkind = "command"\ncommand = "{cli}"\n'
        'model = "gemini-2.5-flash"\ngates = ["critic"]\nhedge = 1\nmax_chunk_chars = 150\n'
    )


_CLEAN = "echo 'STATUS: NO FINDINGS'\n"


def _chain(repo: Path, extra: str = "") -> None:
    _config(
        repo,
        'delta_default = false\nmax_rounds = 0\npriority_default = ["fake", "second"]\n' + extra,
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "config")


def test_unreviewed_chunks_are_retried_once_on_another_reviewer(repo, tmp_path):
    _setup(repo, tmp_path, base={"base.py": "x = 0"})
    _second(repo, tmp_path, _CLEAN)
    _chain(repo)
    _commit(repo, {"a.py": "x = 1", "b.py": "y = 2", "c.py": "z = 3  # BADCHUNK"})
    out = _review(repo)
    assert out.data["outcome"] == "passed", out.reason
    ev = _gate(repo).evidence
    assert ev["unreviewed"] == [] and ev["status"] == "REVIEWED", ev
    (retry,) = ev["chunk_retry"]
    assert retry["reviewer"] == "second" and retry["recovered"], retry
    assert retry["first_try"] and all(t["reason"] for t in retry["first_try"]), retry


def test_a_finding_of_the_retry_is_numbered_in_the_first_cut(repo, tmp_path):
    _setup(repo, tmp_path, base={"base.py": "x = 0"})
    _second(repo, tmp_path, "printf 'FINDING HIGH c.py:1\\nbad\\n\\nSTATUS: FINDINGS 1\\n'\n")
    _chain(repo)
    _commit(repo, {"a.py": "x = 1", "b.py": "y = 2", "c.py": "z = 3  # BADCHUNK"})
    out = _review(repo)
    assert out.data["outcome"] == "failed", out.reason
    ev = _gate(repo).evidence
    (bad,) = (r["recovered"] for r in ev["chunk_retry"])
    (f,) = ev["chunk_findings"]
    assert f["chunk"] in bad and f["reviewer"] == "second", ev


def test_a_retry_that_fails_too_leaves_the_round_partial_with_both_reasons(repo, tmp_path):
    _setup(repo, tmp_path, base={"base.py": "x = 0"})
    _second(repo, tmp_path, "echo thinking\n")  # no STATUS block: off contract
    _chain(repo)
    _commit(repo, {"a.py": "x = 1", "b.py": "y = 2", "c.py": "z = 3  # BADCHUNK"})
    assert _review(repo).data["outcome"] == "partial"
    ev = _gate(repo).evidence
    (u,) = ev["unreviewed"]
    assert "second" in u["reason"], u  # the retry's own reason is on the chunk
    assert ev["chunk_retry"][0]["recovered"] == []


def test_the_retry_is_off_when_the_knob_is_off(repo, tmp_path):
    _setup(repo, tmp_path, base={"base.py": "x = 0"})
    _second(repo, tmp_path, _CLEAN)
    _chain(repo, "retry_unreviewed = false\n")
    _commit(repo, {"a.py": "x = 1", "b.py": "y = 2", "c.py": "z = 3  # BADCHUNK"})
    assert _review(repo).data["outcome"] == "partial"
    assert "chunk_retry" not in _gate(repo).evidence


def test_files_diff_keeps_only_the_named_files():
    from ddflow.services.review import retry as RT

    diff = "diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+a\ndiff --git a/b.py b/b.py\n+++ b/b.py\n@@ -0,0 +1 @@\n+b\n"
    kept = RT.files_diff(diff, ["b.py"])
    assert "b.py" in kept and "a.py" not in kept


def test_fold_numbers_a_finding_in_the_chunk_of_its_file_even_if_that_chunk_stayed_lost():
    from ddflow.services.review import retry as RT
    from ddflow.services.review.model import Finding, ReviewResult

    first = ReviewResult(reviewer="a", model="m", family="f", chunks_total=3, chunks_reviewed=1)
    first.reviewed = [1]
    first.unreviewed = [
        {"chunk": 2, "files": ["a.py"], "reason": "TRUNCATED"},
        {"chunk": 3, "files": ["b.py"], "reason": "TRUNCATED"},
    ]
    second = ReviewResult(reviewer="b", model="m", family="g", chunks_total=2, chunks_reviewed=1)
    second.unreviewed = [{"chunk": 2, "files": ["b.py"], "reason": "TRUNCATED"}]
    second.findings = [Finding(severity="HIGH", title="t", location="b.py:5")]
    RT.fold(first, second)
    assert first.reviewed == [1, 2] and [u["chunk"] for u in first.unreviewed] == [3]
    assert first.findings[0].chunk == 3


def test_fold_keeps_the_findings_of_a_retry_that_recovered_no_whole_chunk():
    from ddflow.services.review import retry as RT
    from ddflow.services.review.model import Finding, ReviewResult

    first = ReviewResult(reviewer="a", model="m", family="f", chunks_total=2, chunks_reviewed=1)
    first.reviewed = [1]
    first.unreviewed = [{"chunk": 2, "files": ["a.py", "b.py"], "reason": "TRUNCATED"}]
    second = ReviewResult(reviewer="b", model="m", family="g", chunks_total=1, chunks_reviewed=1)
    second.unreviewed = [{"chunk": 1, "files": ["b.py"], "reason": "TRUNCATED"}]
    second.findings = [Finding(severity="HIGH", title="t", location="a.py:1")]
    RT.fold(first, second)
    assert [f.chunk for f in first.findings] == [2] and first.reviewed == [1]


def test_fold_names_each_chunks_own_retry_reason():
    from ddflow.services.review import retry as RT
    from ddflow.services.review.model import ReviewResult

    first = ReviewResult(reviewer="a", model="m", family="f", chunks_total=3, chunks_reviewed=1)
    first.reviewed = [1]
    first.unreviewed = [
        {"chunk": 2, "files": ["a.py"], "reason": "TRUNCATED"},
        {"chunk": 3, "files": ["b.py"], "reason": "TRUNCATED"},
    ]
    second = ReviewResult(reviewer="b", model="m", family="g", chunks_total=2, chunks_reviewed=0)
    second.unreviewed = [
        {"chunk": 1, "files": ["a.py"], "reason": "QUOTA"},
        {"chunk": 2, "files": ["b.py"], "reason": "TIMEOUT"},
    ]
    RT.fold(first, second)
    assert [u["reason"].rsplit(": ", 1)[1] for u in first.unreviewed] == ["QUOTA", "TIMEOUT"]


def test_a_killed_round_that_reviewed_under_the_share_charges_no_round(repo, tmp_path):
    import os

    import pytest

    if os.name != "posix":
        pytest.skip("signals are POSIX")
    from test_review_checkpoint_kill import _gate as _gate_json
    from test_review_checkpoint_kill import _kill_when_slow_chunk_starts
    from test_review_checkpoint_kill import _setup as _setup_kill

    began, pidfile = _setup_kill(repo, tmp_path)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(
        cfg.read_text().replace("max_rounds = 0", "max_rounds = 4\npartial_min_share = 0.9")
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "cfg")
    _kill_when_slow_chunk_starts(repo, began, pidfile, tmp_path)
    ev = _gate_json(repo)["evidence"]
    assert ev["status"] == "PARTIAL" and ev["terminated_by"] == "SIGTERM", ev
    assert ev["round_uncharged"]["share"] < 0.9, ev
