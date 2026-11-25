"""D-failed-review-gate (bug B85841c0846): `merge` and `complete` refuse a review gate whose
latest outcome is failed unless every confirmed finding is followed by a later delta round
that did not raise it again; `--force` does not lift it, and the override is the operator's
`gate skip --reason`, which an agent identity cannot grant."""

from __future__ import annotations

import re
import stat
import sys
from pathlib import Path

import pytest
from test_flow import pr_repo  # noqa: F401  (fixture)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import git as _git

import ddflow.api.review as api
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

BLOCKER = "failed with findings not re-reviewed"
CONFIRMED_BLOCKER = "confirmed review finding(s) not fixed, filed or waived"


def _setup(repo: Path, tmp_path: Path) -> None:
    """T1 on branch `feat`; the reviewer flags FINDME (x.py) and, first, FINDME-B (y.py)."""
    cli = tmp_path / "fake-reviewer"
    cli.write_text(
        "#!/bin/sh\nin=$(cat | grep '^+')\n"
        'case "$in" in *FINDME-H*) printf \'FINDING HIGH z.py:1\\nnew high problem\\n\\n'
        "STATUS: FINDINGS 1\\n';; "
        "*FINDME-B*) printf 'FINDING MEDIUM y.py:1\\nsecond problem\\n\\nSTATUS: FINDINGS 1\\n';; "
        "*FINDME*) printf 'FINDING HIGH x.py:1\\nbad\\n\\nSTATUS: FINDINGS 1\\n';; "
        "*) echo 'STATUS: NO FINDINGS';; esac\n"
    )
    cli.chmod(cli.stat().st_mode | stat.S_IXUSR)
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        "[worktree]\nenabled = false\n[review]\ndelta_default = true\nmax_rounds = 0\n"
        f'[[reviewer]]\nname = "fake"\nkind = "command"\ncommand = "{cli}"\n'
        'model = "gemini-2.5-pro"\ngates = ["critic", "rubber_duck"]\n'
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "add files", "--globs", "*.py")
    _git(repo, "checkout", "-q", "-b", "feat")
    (repo / "big.py").write_text("".join(f"line_{n} = {n}\n" for n in range(400)))
    (repo / "x.py").write_text("x = 1  # FINDME\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "work")


def _commit(repo: Path, name: str, text: str) -> None:
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", f"change {name}")


def _failed_and_confirmed(repo: Path) -> None:
    out = api.review(repo, gate="critic", item="T1", branch="feat")
    assert out.data["outcome"] == "failed", out.data
    t = api.triage(repo, "T1", gate="critic", finding=1, verdict="confirmed", probe="fixed in x.py")
    assert t.exit == 0, t.reason


def _complete(repo: Path, *extra: str) -> tuple[int, str]:
    code, out, err = run_cli(repo, "complete", "T1", "--model", "claude-opus-4", *extra)
    return code, out + err


def _clean_pass_after_the_fix(repo: Path, tmp_path: Path, *, confirmed: bool = True) -> None:
    """Two rounds: a finding at R1, then a clean full review of the head carrying its fix."""
    _setup(repo, tmp_path)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text().replace("max_rounds = 0", "max_rounds = 2"))
    if confirmed:
        _failed_and_confirmed(repo)
    else:
        assert api.review(repo, gate="critic", item="T1", branch="feat").data["outcome"] == "failed"
    _commit(repo, "x.py", "x = 1\n")
    out = api.review(repo, gate="critic", item="T1", branch="feat", full=True)
    assert out.data["outcome"] == "passed", out.data


def _answer_force_request(repo: Path, out) -> str:
    ask_id = re.search(r"approval (Q[0-9a-f]+)", out.reason).group(1)
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    digest = asks_of(state)[ask_id]["digest"]
    code, _out, err = run_cli(repo, "approvals", "approve", ask_id, "--digest", digest[:12])
    assert code == 0, err
    return ask_id


def _approved_forced_delta(repo: Path) -> str:
    """File and answer a real review.force request for T1.critic, then return its id.

    The request needs a real delta after the no-spend fix. Restore the reviewed tree before the
    approved call: the old path spends the approval even though that executed delta is now empty.
    """
    reviewed = (repo / "x.py").read_text()
    _commit(repo, "x.py", reviewed + "pending = True\n")
    try:
        out = api.review(
            repo,
            gate="critic",
            item="T1",
            branch="feat",
            delta=True,
            force=True,
            reason="prove unchanged-delta settlement",
            agent="bot",
            approval="request",
        )
    finally:
        # Two commits net to the reviewed content, so the diff is empty without rewriting history.
        _commit(repo, "x.py", reviewed)
    assert out.exit == 3, out.reason
    return _answer_force_request(repo, out)


def _forced_delta(repo: Path, approval: str):
    return api.review(
        repo,
        gate="critic",
        item="T1",
        branch="feat",
        delta=True,
        force=True,
        reason="prove unchanged-delta settlement",
        agent="bot",
        approval=approval,
    )


def test_failed_gate_with_confirmed_findings_and_no_delta_round_is_refused(repo, tmp_path):
    """The DX-worktree-claim-ready case: failed, 1 confirmed finding, 0 delta rounds."""
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    code, text = _complete(repo)
    assert code == 3 and BLOCKER in text and "critic" in text, text
    code, text = _complete(repo, "--force")
    assert code == 3 and BLOCKER in text and "does not lift" in text, text
    code, out, err = run_cli(repo, "merge", "T1", "--branch", "feat")
    assert code == 3 and BLOCKER in out + err, out + err


def test_a_delta_round_that_did_not_raise_the_finding_again_clears_it(repo, tmp_path):
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    # fix #1, and the next change draws a NEW HIGH finding: the gate stays failed, #1 is answered
    _commit(repo, "x.py", "x = 1\n")
    _commit(repo, "z.py", "z = 1  # FINDME-H\n")
    out = api.review(repo, gate="critic", item="T1", branch="feat")
    assert out.data["outcome"] == "failed", out.data
    ev = fold(EventLog(repo).read_all(), strict=False).items["T1"].gates["critic"].evidence
    assert len(ev["delta_raised"]) == 1 and ev["findings"] == 2, ev
    t = api.triage(repo, "T1", gate="critic", finding=2, verdict="confirmed", probe="z.py is wrong")
    assert t.exit == 0, t.reason
    _, text = _complete(repo)
    assert BLOCKER in text and "confirmed finding(s) " in text, text
    # the second finding gets its own delta round that does not raise it
    _commit(repo, "z.py", "z = 1\n")
    api.review(repo, gate="critic", item="T1", branch="feat")
    _, text = _complete(repo)
    assert BLOCKER not in text, text


def test_untriaged_findings_and_a_hand_recorded_failure_are_refused(repo, tmp_path):
    _setup(repo, tmp_path)
    assert api.review(repo, gate="critic", item="T1", branch="feat").data["outcome"] == "failed"
    assert BLOCKER in _complete(repo)[1]
    run_cli(repo, "gate", "record", "T1", "rubber_duck", "--outcome", "failed", "--reason", "x")
    assert "rubber_duck" in _complete(repo)[1]


def test_the_operator_override_is_recorded_and_an_agent_cannot_grant_it(
    repo, tmp_path, monkeypatch
):
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    code, out, err = run_cli(
        repo, "gate", "skip", "T1", "critic", "--reason", "operator accepts", agent="coder"
    )
    assert code == 3 and "operator" in out + err, out + err
    assert BLOCKER in _complete(repo)[1]
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    code, out, err = run_cli(repo, "gate", "skip", "T1", "critic", "--reason", "operator accepts")
    assert code == 0, out + err
    rec = fold(EventLog(repo).read_all(), strict=False).items["T1"].gates["critic"]
    assert rec.outcome == "skipped" and "operator accepts" in (rec.reason or ""), rec
    assert BLOCKER not in _complete(repo)[1]


@pytest.mark.parametrize("verdict", ["refuted"])
def test_a_gate_whose_findings_were_all_refuted_is_not_blocked(repo, tmp_path, verdict):
    _setup(repo, tmp_path)
    assert api.review(repo, gate="critic", item="T1", branch="feat").data["outcome"] == "failed"
    t = api.triage(repo, "T1", gate="critic", finding=1, verdict=verdict, probe="ran it: fine")
    assert t.exit == 0, t.reason
    assert BLOCKER not in _complete(repo)[1]


def test_a_clearing_delta_before_a_full_round_that_raises_the_finding_again_clears_nothing(
    repo, tmp_path
):
    """The rubber_duck's finding on this fix: R1 raises #1, R2 (delta) does not, R3 (full)
    raises it again -- the latest failure is unanswered."""
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    _commit(repo, "z.py", "z = 1\n")  # a delta round that does not raise #1 (still failed: held)
    api.review(repo, gate="critic", item="T1", branch="feat")
    out = api.review(repo, gate="critic", item="T1", branch="feat", full=True)
    assert out.data["outcome"] == "failed", out.data
    assert BLOCKER in _complete(repo)[1]


def test_a_missing_gate_definition_does_not_excuse_a_failed_built_in_review_gate(repo, tmp_path):
    """rubber_duck's finding on the delta: no definitions supplied must not fail open."""
    from ddflow.config import Config
    from ddflow.services.gates import failed_review_blockers

    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    st = fold(EventLog(repo).read_all(), strict=False)
    assert failed_review_blockers(st, Config.load(repo), "T1", None), "fail-open without defs"


def test_a_confirmed_finding_a_later_full_round_dropped_still_needs_a_delta(repo, tmp_path):
    """The critic's finding: the check looked only at the latest record's findings."""
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)  # R1 raises #1, confirmed
    _commit(repo, "x.py", "x = 1\n")
    _commit(repo, "y.py", "y = 1  # FINDME-B\n")
    out = api.review(repo, gate="critic", item="T1", branch="feat", full=True)  # R2: only #B
    assert out.data["outcome"] == "failed", out.data
    t = api.triage(repo, "T1", gate="critic", finding=1, verdict="refuted", probe="y.py is fine")
    assert t.exit == 0, t.reason
    assert BLOCKER in _complete(repo)[1]


def test_a_delta_that_is_empty_because_the_fix_is_at_the_reviewed_head_settles_it(repo, tmp_path):
    """Bug B-tk-delta-round-empty: the fix for a confirmed finding IS the reviewed head
    (R2, a full re-review, reviewed the tip that already carries the fix), so a `--delta`
    re-checks nothing (`_unchanged_delta`). It used to answer "stays failed" and merge
    refused forever: a delta round that would re-check the fix is impossible because the
    delta is empty. The reviewed head already covers the tip, so the finding is settled."""
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)  # R1 raises #1, confirmed
    _commit(repo, "x.py", "x = 1\n")  # the fix
    _commit(repo, "y.py", "y = 1  # FINDME-B\n")  # a MEDIUM nit: below the HIGH floor
    out = api.review(
        repo, gate="critic", item="T1", branch="feat", full=True
    )  # R2: reviewed head = fix
    assert out.data["outcome"] == "failed", out.data  # confirmed #1 still has no delta round
    t = api.triage(repo, "T1", gate="critic", finding=1, verdict="refuted", probe="the nit is fine")
    assert t.exit == 0, t.reason
    assert BLOCKER in _complete(repo)[1]
    out2 = api.review(repo, gate="critic", item="T1", branch="feat")  # delta_default -> empty delta
    assert BLOCKER not in _complete(repo)[1], out2.data


def test_a_forced_empty_delta_settles_a_clean_pass_without_spending_approval(repo, tmp_path):
    """Reopened B-tk-delta-round-empty: the real review.force route on DX's clean-pass shape.

    The historical confirmed finding was dropped by R2's clean full review of the fix. An unchanged
    delta resolves exactly that digest at R2's reviewed head; it neither runs a reviewer nor spends
    the answered approval, and the later confirmed-finding merge guard accepts only that resolution.
    """
    _clean_pass_after_the_fix(repo, tmp_path)
    assert CONFIRMED_BLOCKER in _complete(repo)[1]
    ask_id = _approved_forced_delta(repo)

    out = _forced_delta(repo, ask_id)

    assert out.exit == 0, out.reason
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    item = state.items["T1"]
    evidence = item.gates["critic"].evidence
    resolution = evidence["unchanged_delta_fixed"]
    assert set(resolution["digests"]) == set(item.triage["critic"])
    assert resolution["reviewed_head"] == evidence["reviewed_head"]
    assert evidence["review_kind"] == "full" and evidence["rounds"] == 2
    assert evidence.get("delta_rounds", 0) == 0 and "delta_raised" not in evidence
    assert asks_of(state)[ask_id]["used"] == 0, "an unchanged delta spends no approval"
    from ddflow.services.gates.rounds import rounds_used

    assert rounds_used(item, "critic") == 2, "an unchanged delta is not another full round"
    from ddflow.config import Config
    from ddflow.services.gates import failed_review_blockers

    assert failed_review_blockers(state, Config.load(repo), "T1", None) == []
    assert CONFIRMED_BLOCKER not in _complete(repo)[1]


def test_a_nonempty_forced_delta_spends_approval_and_counts_one_round(repo, tmp_path):
    """The no-op preflight never turns a real forced reviewer round into a free one."""
    _clean_pass_after_the_fix(repo, tmp_path)
    _commit(repo, "z.py", "z = 1\n")
    request = _forced_delta(repo, "request")
    assert request.exit == 3, request.reason
    ask_id = _answer_force_request(repo, request)

    out = _forced_delta(repo, ask_id)

    assert out.exit == 0, out.reason
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    evidence = state.items["T1"].gates["critic"].evidence
    assert evidence["review_kind"] == "delta" and evidence["delta_rounds"] == 1
    assert evidence["rounds"] == 2 and evidence["delta_raised"] == []
    from ddflow.services.gates.rounds import rounds_used

    assert rounds_used(state.items["T1"], "critic") == 3
    assert asks_of(state)[ask_id]["used"] == 1

    again = _forced_delta(repo, ask_id)
    assert again.exit == 3 and "stays passed" in again.reason, again.reason
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    evidence = state.items["T1"].gates["critic"].evidence
    assert evidence["delta_rounds"] == 1 and asks_of(state)[ask_id]["used"] == 1


@pytest.mark.parametrize("key,total", [("passed_on_refutation", "refuted"), ("findings_fixed", "confirmed")])
@pytest.mark.parametrize(
    "value,valid",
    [
        (None, False),
        (False, False),
        ("", False),
        ([], False),
        ({"rounds": 0, "max_rounds": 4}, False),
        ({"rounds": 0, "max_rounds": 4, "TOTAL": 1}, True),
    ],
)
def test_settled_pass_requires_a_structured_verdict_marker(key, total, value, valid):
    """A key mentioned by a real round never erases it unless the full settlement shape is valid."""
    from types import SimpleNamespace

    from ddflow.services.gates.rounds import settled_pass

    if isinstance(value, dict):
        value = dict(value)
        if "TOTAL" in value:
            value[total] = value.pop("TOTAL")
    run = SimpleNamespace(outcome="passed", evidence={key: value})

    assert settled_pass(run) is valid


def test_a_delta_preflight_error_is_not_overwritten_by_budget(repo, tmp_path, monkeypatch):
    """Review finding: an unreadable delta must fail closed, not become an empty-diff review."""
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)

    def unreadable(*_args, **_kwargs):
        raise RuntimeError("injected unreadable delta")

    monkeypatch.setattr("ddflow.api.review.delta._delta_diff", unreadable)
    out = api.review(repo, gate="critic", item="T1", branch="feat", delta=True)

    assert out.exit == 3, out.reason
    assert "delta could not be produced (injected unreadable delta)" in out.reason
    assert out.data["outcome"] == ""


def test_an_untriaged_empty_delta_neither_settles_nor_spends_approval(repo, tmp_path):
    """The unchanged-delta no-op stays fail-closed before triage and keeps the approval reusable."""
    _clean_pass_after_the_fix(repo, tmp_path, confirmed=False)
    ask_id = _approved_forced_delta(repo)

    out = _forced_delta(repo, ask_id)

    assert out.exit == 3 and "stays passed" in out.reason, out.reason
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    evidence = state.items["T1"].gates["critic"].evidence
    assert "unchanged_delta_fixed" not in evidence
    assert evidence["review_kind"] == "full" and evidence["rounds"] == 2
    assert evidence.get("delta_rounds", 0) == 0
    assert asks_of(state)[ask_id]["used"] == 0


def test_a_mix_of_one_dropped_and_one_carried_confirmed_finding_releases_nothing(repo, tmp_path):
    """The robustness the reviewers found on B-tk-delta-round-empty: `_dropped_unrechecked`
    must release the gate only when EVERY unrechecked confirmed finding was dropped by the
    latest record; a mix (one dropped, another still carried) releases nothing or an unfixed
    defect would merge."""
    import ddflow.api.review.triaging as TR

    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)  # R1 raises #1, confirmed at x.py
    _commit(repo, "x.py", "x = 1\n")  # fixes #1
    _commit(repo, "y.py", "y = 1  # FINDME-B\n")  # a new MEDIUM below the HIGH floor
    out = api.review(
        repo, gate="critic", item="T1", branch="feat", full=True
    )  # drops #1, raises #B
    assert out.data["outcome"] == "failed", out.data
    # the new finding is confirmed too (its fix is not made): still carried by the latest record
    t = api.triage(repo, "T1", gate="critic", finding=1, verdict="confirmed", probe="to fix y.py")
    assert t.exit == 0, t.reason
    st = fold(EventLog(repo).read_all(), strict=False)
    assert TR._dropped_unrechecked(st.items["T1"], "critic") == [], (
        "one confirmed dropped, another still carried: nothing releases"
    )


def test_an_unchanged_delta_does_not_settle_an_unavailable_review(repo, tmp_path):
    """No reviewer response is no resolution evidence, even when earlier findings were confirmed."""
    _clean_pass_after_the_fix(repo, tmp_path)
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    evidence = state.items["T1"].gates["critic"].evidence
    EventLog(repo).append(
        "gate.unavailable",
        "T1",
        {"gate": "critic", "outcome": "unavailable", "reason": "no response", "evidence": evidence},
    )

    out = api.review(repo, gate="critic", item="T1", branch="feat", delta=True)

    assert out.exit == 3 and "stays unavailable" in out.reason, out.reason
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    assert "unchanged_delta_fixed" not in state.items["T1"].gates["critic"].evidence
    assert CONFIRMED_BLOCKER in _complete(repo)[1]


def test_unchanged_delta_with_null_full_findings_creates_no_resolution(repo, tmp_path):
    """A missing clean verdict is not an explicit empty findings list and never settles a defect."""
    _clean_pass_after_the_fix(repo, tmp_path)
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    evidence = {**state.items["T1"].gates["critic"].evidence, "chunk_findings": None}
    EventLog(repo).append(
        "gate.passed", "T1", {"gate": "critic", "outcome": "passed", "evidence": evidence}
    )

    out = api.review(repo, gate="critic", item="T1", branch="feat", delta=True)

    assert out.exit == 3 and "stays passed" in out.reason, out.reason
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    assert "unchanged_delta_fixed" not in state.items["T1"].gates["critic"].evidence
    assert CONFIRMED_BLOCKER in _complete(repo)[1]


@pytest.mark.parametrize("shape", ["null", "absent", "malformed", "unreadable"])
def test_unchanged_delta_clearance_requires_readable_full_findings(shape):
    """The merge-side corroboration independently rejects missing or unreadable verdict payloads."""
    from ddflow.core import blobref as B
    from ddflow.services.gates.failed_review import _cleared_by_unchanged_delta

    evidence = {
        "review_kind": "full",
        "status": "REVIEWED",
        "reviewed_head": "a" * 40,
        "unchanged_delta_fixed": {"reviewed_head": "a" * 40, "digests": ["finding-digest"]},
    }
    if shape == "null":
        evidence["chunk_findings"] = None
    elif shape == "malformed":
        evidence["chunk_findings"] = {"not": "a findings list"}
    elif shape == "unreadable":
        evidence["chunk_findings"] = B.Unavailable("abc123", "blob is missing")

    assert not _cleared_by_unchanged_delta(evidence, "finding-digest")


@pytest.mark.parametrize("shape", ["malformed", "null"])
def test_an_unreadable_later_round_revokes_delta_clearance(shape):
    """An unreadable later full round cannot silently preserve an earlier delta's clearance."""
    from types import SimpleNamespace

    from ddflow.services.gates.failed_review import _cleared_after_delta

    malformed = [{"digest": "finding-digest"}, {"title": "no digest"}]
    runs = [
        SimpleNamespace(evidence={"chunk_findings": [{"digest": "finding-digest"}]}),
        SimpleNamespace(
            evidence={
                "review_kind": "delta",
                "status": "REVIEWED",
                "chunk_findings": [],
                "delta_raised": [],
            }
        ),
        SimpleNamespace(
            evidence={
                "review_kind": "full",
                "status": "REVIEWED",
                "chunk_findings": malformed if shape == "malformed" else None,
            }
        ),
    ]

    assert not _cleared_after_delta(runs, "finding-digest")


def test_a_settlement_with_a_mismatched_reviewed_head_clears_nothing(repo, tmp_path):
    """The merge guard refuses a digest resolution bound to another tree, not just its claim."""
    _clean_pass_after_the_fix(repo, tmp_path)
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    item = state.items["T1"]
    evidence = item.gates["critic"].evidence
    digest = next(iter(item.triage["critic"]))
    EventLog(repo).append(
        "gate.passed",
        "T1",
        {
            "gate": "critic",
            "outcome": "passed",
            "evidence": {
                **evidence,
                "unchanged_delta_fixed": {"reviewed_head": "0" * 40, "digests": [digest]},
            },
        },
    )

    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    from ddflow.config import Config
    from ddflow.services.gates import failed_review_blockers

    assert any(
        CONFIRMED_BLOCKER in row
        for row in failed_review_blockers(state, Config.load(repo), "T1", None)
    )


def test_any_gate_with_a_reviewer_counts_not_only_different_family_ones(repo, tmp_path):
    """The critic's finding on the skip guard: same_family_ok review gates were left out."""
    from dataclasses import replace

    from ddflow.config import Config
    from ddflow.services.gates import failed_review_blockers
    from ddflow.services.gates.defs import DEFAULT_GATES

    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    st = fold(EventLog(repo).read_all(), strict=False)
    own = {"critic": replace(DEFAULT_GATES["critic"], reviewer="same_family_ok")}
    assert failed_review_blockers(st, Config.load(repo), "T1", own)


def test_an_agent_cannot_skip_through_gate_record_either(repo, tmp_path):
    """roborev on this fix: `gate record --outcome skipped` was a second way past the guard."""
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    code, out, err = run_cli(
        repo,
        "gate",
        "record",
        "T1",
        "critic",
        "--outcome",
        "skipped",
        "--reason",
        "timed out",
        agent="coder",
    )
    assert code == 3 and "operator" in out + err, out + err
    assert BLOCKER in _complete(repo)[1]


@pytest.mark.parametrize("outcome", ["unavailable", "partial", "passed"])
def test_an_agent_cannot_replace_the_failure_by_a_hand_record_either(repo, tmp_path, outcome):
    """roborev, three times over: any other outcome recorded over a failed review gate whose
    confirmed findings no delta re-checked would clear the blocker."""
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    extra = ["--evidence", "reviewed by hand"] if outcome == "passed" else []
    code, out, err = run_cli(
        repo,
        "gate",
        "record",
        "T1",
        "critic",
        "--outcome",
        outcome,
        "--reason",
        "x",
        *extra,
        agent="coder",
    )
    assert code == 3 and "operator" in out + err, out + err
    assert BLOCKER in _complete(repo)[1]
    assert "--force does not lift" in _complete(repo)[1]


def test_an_honest_unavailable_over_untriaged_findings_is_still_recorded(repo, tmp_path):
    """The reviewer being down is recorded as such (tests/test_gate_status_latest_round.py);
    only a CONFIRMED defect nobody re-checked needs the operator to be set aside."""
    _setup(repo, tmp_path)
    assert api.review(repo, gate="critic", item="T1", branch="feat").data["outcome"] == "failed"
    code, out, err = run_cli(
        repo, "gate", "record", "T1", "critic", "--outcome", "unavailable", "--reason", "down",
        agent="coder",
    )  # fmt: skip
    assert code == 0, out + err


def test_recording_failed_again_over_a_failed_gate_is_not_refused(repo, tmp_path):
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    code, out, err = run_cli(
        repo,
        "gate",
        "record",
        "T1",
        "critic",
        "--outcome",
        "failed",
        "--reason",
        "x",
        agent="coder",
    )
    assert code in (0, 1), out + err
    assert "operator" not in out + err, out + err


def test_findings_that_cannot_be_read_back_are_not_no_findings(repo, tmp_path, monkeypatch):
    """roborev: a lost findings blob must not let a hand record clear the blocker."""
    from ddflow.core import blobref as B
    from ddflow.services.gates import failed_review as FR

    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    it = fold(EventLog(repo).read_all(), strict=False).items["T1"]
    monkeypatch.setattr(
        FR.LB, "full", lambda ev: {"chunk_findings": B.Unavailable("abc", "is missing")}
    )
    assert "cannot be read back" in FR.unresolved_review_failure(it, "critic", confirmed_only=True)


def test_the_merge_refusal_does_not_promise_a_free_fix_round_when_the_knob_is_off(repo, tmp_path):
    """B-merge-refusal-says-delta-is-free-of-max-rounds: `review.fix_round_free = false`
    counts a fix round like any round, so the refusal must not call a fix round
    "free of max_rounds"."""
    from ddflow.config import Config
    from ddflow.services.gates import failed_review_blockers

    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    cfg_path = repo / ".ddflow" / "config.toml"
    cfg_path.write_text(
        cfg_path.read_text().replace(
            "delta_default = true", "fix_round_free = false\ndelta_default = true", 1
        )
    )
    st = fold(EventLog(repo).read_all(), strict=False)
    blocks = failed_review_blockers(st, Config.load(repo), "T1", None)
    assert blocks, "a confirmed finding with no clearing delta must still block"
    assert not any("free of max_rounds" in b for b in blocks), blocks
    assert any("--force --reason" in b for b in blocks), blocks


def test_the_merge_refusal_names_a_fix_round_free_when_the_knob_is_on(repo, tmp_path):
    """The default `review.fix_round_free = true` keeps the fix-round hint, and the re-run it
    names is the forced one (`--force --reason`), never the plain re-run review refuses past
    the cap."""
    from ddflow.config import Config
    from ddflow.services.gates import failed_review_blockers

    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    st = fold(EventLog(repo).read_all(), strict=False)
    blocks = failed_review_blockers(st, Config.load(repo), "T1", None)
    assert any(
        "a fix round that addresses every finding is free of max_rounds" in b for b in blocks
    ), blocks
    assert any("--force --reason" in b for b in blocks), blocks


def test_no_unresolved_failure_returns_no_blocker(repo, tmp_path):
    """B-merge-refusal-says-delta-is-free-of-max-rounds review: with no unresolved review
    failure the function must return no blocker (the ``rows == []`` guard)."""
    from ddflow.config import Config
    from ddflow.services.gates import failed_review_blockers

    _setup(repo, tmp_path)
    assert api.review(repo, gate="critic", item="T1", branch="feat").data["outcome"] == "failed"
    api.triage(repo, "T1", gate="critic", finding=1, verdict="refuted", probe="ran it: fine")
    st = fold(EventLog(repo).read_all(), strict=False)
    assert failed_review_blockers(st, Config.load(repo), "T1", None) == []


def test_a_request_merged_by_a_person_over_a_failed_review_gate_is_not_completed(
    pr_repo,  # noqa: F811
):
    """The PR-settle path (`pr sync`) judged completion without the failed-review check, so a
    gate that failed after the request opened still let the merge complete the item."""
    from test_flow import AUTHOR, _state, _work

    repo, forge, _remote = pr_repo
    _work(repo, "T1", "a.py", "a\n")
    code, out, err = run_cli(repo, "merge", "T1", "--model", AUTHOR)
    assert code == 0, out + err
    code, out, err = run_cli(
        repo, "gate", "record", "T1", "critic", "--outcome", "failed", "--reason", "broken"
    )
    assert code == 0, out + err
    forge.merge_as_human(1)
    run_cli(repo, "pr", "sync")
    it = _state(repo).items["T1"]
    assert it.state == "blocked", f"completed past a failed review gate: {it.state}"
    why = [e.data["reason"] for e in EventLog(repo).read_all() if e.kind == "item.blocked"]
    assert why and BLOCKER in why[-1], why
