"""Approval, idempotence and fail-closed verdict cases for unchanged review deltas."""

import re
from pathlib import Path

import pytest
from conftest import run_cli
from test_complete_failed_review_gate import _commit, _complete, _failed_and_confirmed, _setup

import ddflow.api.review as api
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

CONFIRMED_BLOCKER = "confirmed review finding(s) not fixed, filed or waived"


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


def test_a_forced_empty_delta_settles_a_clean_pass_without_spending_approval(repo, tmp_path):
    """Reopened B-tk-delta-round-empty: the real review.force route on DX's clean-pass shape."""
    _clean_pass_after_the_fix(repo, tmp_path)
    assert CONFIRMED_BLOCKER not in _complete(repo)[1]
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    item = state.items["T1"]
    evidence = item.gates["critic"].evidence
    assert "unchanged_delta_fixed" not in evidence
    assert evidence["review_kind"] == "full" and evidence["rounds"] == 2
    assert evidence.get("delta_rounds", 0) == 0 and "delta_raised" not in evidence
    from ddflow.services.gates.rounds import rounds_used

    assert rounds_used(item, "critic") == 2, "an unchanged delta is not another full round"
    from ddflow.config import Config
    from ddflow.services.gates import failed_review_blockers

    assert failed_review_blockers(state, Config.load(repo), "T1", None) == []
    assert CONFIRMED_BLOCKER not in _complete(repo)[1]


def test_an_explicit_delta_chunk_request_also_settles_an_unchanged_delta(repo, tmp_path):
    """B-tk delta preflight must cover the supported `--delta --chunk N` combination."""
    _clean_pass_after_the_fix(repo, tmp_path)
    before = fold(EventLog(repo, "probe").read_all(), strict=False).items["T1"]

    out = api.review(
        repo,
        gate="critic",
        item="T1",
        branch="feat",
        delta=True,
        chunks=[1],
    )

    assert out.exit == 3
    assert "nothing changed" in out.reason
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    item = state.items["T1"]
    evidence = item.gates["critic"].evidence
    assert "unchanged_delta_fixed" not in evidence
    from ddflow.services.gates.rounds import rounds_used

    assert rounds_used(item, "critic") == rounds_used(before, "critic") == 2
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


@pytest.mark.parametrize(
    "key,total", [("passed_on_refutation", "refuted"), ("findings_fixed", "confirmed")]
)
@pytest.mark.parametrize(
    "value,valid",
    [
        (None, False),
        (False, False),
        ("", False),
        ("false", False),
        ([], False),
        (["f-unresolved"], False),
        ({"rounds": 0, "max_rounds": 4}, False),
        ({"rounds": 0, "max_rounds": 4, "TOTAL": 1}, True),
    ],
)
def test_settled_pass_requires_a_structured_verdict_marker(key, total, value, valid):
    """A key on a real round never erases it unless the full settlement shape is valid."""
    from types import SimpleNamespace

    from ddflow.services.gates.rounds import settled_pass

    if isinstance(value, dict):
        value = dict(value)
        if "TOTAL" in value:
            value[total] = value.pop("TOTAL")
    run = SimpleNamespace(outcome="passed", evidence={key: value})

    assert settled_pass(run) is valid


def test_legacy_scalar_refutation_marker_still_settles_a_pass():
    """Pre-structured refutation history (`passed_on_refutation: 1`) remains compatible."""
    from types import SimpleNamespace

    from ddflow.services.gates.rounds import settled_pass

    run = SimpleNamespace(outcome="passed", evidence={"passed_on_refutation": 1})
    assert settled_pass(run)


def test_a_delta_preflight_error_is_not_overwritten_by_budget(repo, tmp_path, monkeypatch):
    """Review finding: an unreadable delta must fail closed, not become an empty-diff review."""
    _setup(repo, tmp_path)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.write_text(cfg.read_text().replace("max_rounds = 0", "max_rounds = 1"))
    _failed_and_confirmed(repo)

    def unreadable(*_args, **_kwargs):
        raise RuntimeError("injected unreadable delta")

    monkeypatch.setattr("ddflow.api.review.delta._delta_diff", unreadable)
    out = api.review(repo, gate="critic", item="T1", branch="feat", delta=True)

    assert out.exit == 3, out.reason
    assert "delta could not be produced (injected unreadable delta)" in out.reason
    assert out.data["outcome"] == ""


def test_an_untriaged_empty_delta_neither_settles_nor_spends_approval(repo, tmp_path):
    """The unchanged-delta no-op stays fail-closed before triage and keeps approval reusable."""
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
    assert CONFIRMED_BLOCKER not in _complete(repo)[1]


def test_unavailable_after_an_uncleared_confirmed_finding_still_blocks(repo, tmp_path):
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    evidence = state.items["T1"].gates["critic"].evidence
    EventLog(repo).append(
        "gate.unavailable",
        "T1",
        {"gate": "critic", "outcome": "unavailable", "reason": "no response", "evidence": evidence},
    )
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


def test_one_mismatched_settlement_does_not_unclear_other_digests():
    from types import SimpleNamespace

    from ddflow.services.gates.failed_review import _cleared_after_delta

    runs = [
        SimpleNamespace(evidence={"chunk_findings": [{"digest": "D1"}, {"digest": "D2"}]}),
        SimpleNamespace(
            evidence={
                "review_kind": "full",
                "status": "REVIEWED",
                "reviewed_head": "h2",
                "chunk_findings": [{"digest": "D2"}],
            }
        ),
        SimpleNamespace(
            evidence={
                "unchanged_delta_fixed": {
                    "reviewed_head": "h3",
                    "digests": ["D2"],
                }
            }
        ),
    ]
    assert _cleared_after_delta(runs, "D1")


def test_unavailable_with_no_confirmed_findings_is_not_a_confirmed_blocker():
    from types import SimpleNamespace

    from ddflow.services.gates import failed_review as FR

    it = SimpleNamespace(
        triage={"critic": {}},
        gates={
            "critic": SimpleNamespace(outcome="unavailable"),
        },
        runs_of=lambda _gate: [],
    )
    assert FR._confirmed_left(it, "critic", set(), lambda found: True) == []


def test_partial_reraising_a_digest_revokes_prior_full_clearance():
    from types import SimpleNamespace

    from ddflow.services.gates.failed_review import _cleared_after_delta

    runs = [
        SimpleNamespace(evidence={"chunk_findings": [{"digest": "D1"}]}),
        SimpleNamespace(
            evidence={
                "review_kind": "full",
                "status": "REVIEWED",
                "reviewed_head": "h2",
                "chunk_findings": [],
            }
        ),
        SimpleNamespace(
            evidence={
                "status": "PARTIAL",
                "chunk_findings": [{"digest": "D1"}],
            }
        ),
    ]
    assert not _cleared_after_delta(runs, "D1")


def test_unavailable_or_error_run_does_not_unclear_a_clean_full_round():
    from types import SimpleNamespace

    from ddflow.services.gates.failed_review import _cleared_after_delta

    runs = [
        SimpleNamespace(evidence={"chunk_findings": [{"digest": "D1"}]}),
        SimpleNamespace(
            evidence={
                "review_kind": "full",
                "status": "REVIEWED",
                "reviewed_head": "h2",
                "chunk_findings": [],
            }
        ),
    ]
    unavailable = [*runs, SimpleNamespace(evidence={"status": "UNAVAILABLE"})]
    errored = [*runs, SimpleNamespace(evidence={"status": "ERROR"})]
    assert _cleared_after_delta(unavailable, "D1")
    assert _cleared_after_delta(errored, "D1")


def test_a_settlement_with_a_mismatched_reviewed_head_clears_nothing(repo, tmp_path):
    """The merge guard refuses a digest resolution bound to another tree, not just to its claim."""
    _setup(repo, tmp_path)
    _failed_and_confirmed(repo)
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
