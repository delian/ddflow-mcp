"""The standards gate records the agent roborev actually reviewed with (B03437a6b45).

Jobs enqueued as `agent: kilo` were reviewed by roborev's backup agent, claude-code, when
kilo failed (`roborev show N`: "(by claude-code)"), and `gate record standards --model
kilo` recorded kilo: a same-family reviewer passed as cross-family. With
`--reviewed-sha`, ddflow now reads roborev's job record for that commit and records the
agent that ran as the reviewer. Tested against a fake `roborev` on PATH.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest
from conftest import run_cli
from helpers import git as _git

from ddflow.api import gates as AG
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.infra.log import _eventlog as EL
from ddflow.services import gates as G
from ddflow.services import roborev as RR


def _item(repo: Path) -> str:
    """T1 claimed, one commit in its worktree; returns the branch head."""
    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "add a", "--globs", "a.py")
    code, out, err = run_cli(repo, "claim", "T1", agent="impl")
    assert code == 0, out + err
    st = fold(EventLog(repo).read_all(), strict=False)
    tree = (repo / st.items["T1"].worktree).resolve()
    (tree / "a.py").write_text("A = 1\n")
    _git(tree, "add", "a.py")
    _git(tree, "commit", "-qm", "add a")
    return _git(tree, "rev-parse", "HEAD")


@pytest.fixture
def fake_roborev(tmp_path, monkeypatch):
    """A `roborev` whose `list --json` prints the jobs written to ``jobs.json``."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    jobs = tmp_path / "jobs.json"
    script = bin_dir / "roborev"
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:3] != ['list', '--json']:\n"
        "    sys.exit(2)\n"
        f"print(open({str(jobs)!r}).read())\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    def write(rows: list[dict]) -> None:
        jobs.write_text(json.dumps(rows))

    store = tmp_path / "rrstore"
    store.mkdir()
    (store / "config.toml").write_text(
        "default_agent = 'kilo'\ndefault_backup_agent = 'claude-code'\n"
    )
    monkeypatch.setenv("ROBOREV_DATA_DIR", str(store))
    write([])
    return write


def _record(repo: Path, head: str, model: str = "kilo"):
    return run_cli(
        repo, "gate", "record", "T1", "standards", "--outcome", "passed",
        "--evidence", "roborev: no findings", "--model", model,
        "--reviewed-sha", head, agent="impl",
    )  # fmt: skip


def _gate(repo: Path):
    return fold(EventLog(repo).read_all(), strict=False).items["T1"].gates["standards"]


def _job(id_: int, ref: str, agent: str, model: str = "", status: str = "done") -> dict:
    return {"id": id_, "git_ref": ref, "agent": agent, "model": model, "status": status,
            "job_type": "review"}  # fmt: skip


def test_the_agent_that_ran_is_recorded_not_the_one_typed(repo, fake_roborev):
    head = _item(repo)
    fake_roborev([_job(7, head, "claude-code")])
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    rec = _gate(repo)
    assert rec.evidence["model"] == "claude-code", rec.evidence
    assert rec.evidence["roborev"] == {
        "verified": True, "job": 7, "agent": "claude-code", "model": "", "family": "anthropic"
    }  # fmt: skip
    assert "roborev job 7 was reviewed by claude-code" in out + err
    # ...so reviewer independence sees an anthropic reviewer, not an unknown 'kilo'.
    assert G.family_of(rec.evidence["model"], Config()) == "anthropic"


def test_a_range_review_ending_at_the_head_counts_and_the_newest_wins(repo, fake_roborev):
    head = _item(repo)
    fake_roborev([
        _job(7, head, "claude-code"),
        _job(9, f"abc123..{head}", "kilo", "elmdeepseek/deepseek-ai/DeepSeek-V4.1-Flash"),
        _job(11, head, "claude-code", status="running"),
    ])  # fmt: skip
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    rec = _gate(repo)
    assert rec.evidence["model"] == "elmdeepseek/deepseek-ai/DeepSeek-V4.1-Flash"
    assert rec.evidence["roborev"]["job"] == 9
    assert "was reviewed by" not in out + err, "kilo ran as asked: nothing to say"


def test_an_unfinished_job_is_named_as_unfinished_not_as_missing(repo, fake_roborev):
    """B08da521f70: a job still running made the gate say roborev held no review, which read
    as a job that vanished; it names the job, its status and `roborev wait`."""
    head = _item(repo)
    fake_roborev([_job(7, head, "kilo", status="running")])
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    why = _gate(repo).evidence["roborev"]["why"]
    assert "job 7" in why and "running" in why and "roborev wait --job 7" in why, why
    assert "no finished review" not in why


def test_a_running_review_is_not_masked_by_a_newer_non_review_job(repo, fake_roborev):
    head = _item(repo)
    fake_roborev(
        [_job(7, head, "kilo", status="running"), {**_job(9, head, "kilo"), "job_type": "fix"}]
    )
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    why = _gate(repo).evidence["roborev"]["why"]
    assert "job 7" in why and "roborev wait --job 7" in why, why


def test_a_failed_job_is_not_told_to_wait(repo, fake_roborev):
    head = _item(repo)
    fake_roborev([_job(7, head, "kilo", status="failed")])
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    why = _gate(repo).evidence["roborev"]["why"]
    assert "job 7" in why and "ended failed" in why and "roborev review" in why, why
    assert "roborev wait" not in why


def test_no_review_of_the_sha_keeps_the_typed_model_with_a_note(repo, fake_roborev):
    head = _item(repo)
    fake_roborev([_job(7, "0" * 40, "claude-code")])
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    ev = _gate(repo).evidence
    assert ev["model"] == "kilo" and ev["roborev"]["verified"] is False, ev
    assert "no finished review" in ev["roborev"]["why"] and "no finished review" in out + err


def test_without_roborev_the_typed_model_stands(repo, monkeypatch):
    head = _item(repo)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    code, out, err = run_cli(
        repo, "gate", "record", "T1", "standards", "--outcome", "passed",
        "--evidence", "linters", "--model", "kilo", "--reviewed-sha", head, agent="impl",
    )  # fmt: skip
    assert code == 0, out + err
    ev = _gate(repo).evidence
    assert ev["model"] == "kilo" and ev["roborev"]["verified"] is False, ev
    assert "not on PATH" in ev["roborev"]["why"] and "not on PATH" in out + err


def test_a_null_job_list_is_no_review_not_a_crash(repo, fake_roborev, tmp_path):
    """`roborev list --json` prints `null` for a repository it has no jobs for."""
    head = _item(repo)
    (tmp_path / "jobs.json").write_text("null")
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    assert "no finished review" in out + err


def test_a_failed_job_is_ignored_and_an_older_done_one_is_used(repo, fake_roborev):
    head = _item(repo)
    fake_roborev([_job(7, head, "claude-code"), _job(9, head, "kilo", status="failed")])
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    assert _gate(repo).evidence["roborev"]["job"] == 7


def test_a_row_with_no_numeric_id_is_skipped_not_a_crash(repo, fake_roborev):
    head = _item(repo)
    fake_roborev([{**_job(7, head, "claude-code"), "id": "x"}])
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    assert _gate(repo).evidence["model"] == "kilo"


@pytest.mark.parametrize(
    ("body", "said"),
    [("not json", "no JSON"), ("import sys; sys.exit(1)", "could not ask roborev")],
)
def test_roborev_that_cannot_answer_leaves_the_typed_model_marked_unverified(
    repo, tmp_path, monkeypatch, body, said
):
    head = _item(repo)
    bin_dir = tmp_path / "badbin"
    bin_dir.mkdir()
    script = bin_dir / "roborev"
    code_ = f"print({body!r})" if body == "not json" else body
    script.write_text(f"#!{sys.executable}\n{code_}\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    ev = _gate(repo).evidence
    assert ev["model"] == "kilo" and ev["roborev"]["verified"] is False, ev
    assert said in ev["roborev"]["why"], ev


def test_an_abbreviated_ref_in_roborevs_record_still_matches(repo, fake_roborev):
    head = _item(repo)
    fake_roborev([_job(7, f"abc1234..{head[:12]}", "claude-code")])
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    assert _gate(repo).evidence["roborev"]["job"] == 7


def test_a_roborev_that_hangs_is_could_not_ask(tmp_path, monkeypatch):
    from ddflow.services import roborev as RR

    bin_dir = tmp_path / "slowbin"
    bin_dir.mkdir()
    script = bin_dir / "roborev"
    script.write_text(f"#!{sys.executable}\nimport time; time.sleep(30)\n")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(RR, "_TIMEOUT_S", 0.5)
    rv, note = RR.review_of(tmp_path, "a" * 40)
    assert rv is None and "could not ask roborev" in note, note


@pytest.mark.parametrize(("agent", "model", "independent"), [
    ("claude-code", "", False),
    ("kilo", "elmdeepseek/deepseek-ai/DeepSeek-V4.1-Flash", True),
])  # fmt: skip
def test_completion_judges_independence_by_the_agent_that_ran(
    repo, fake_roborev, agent, model, independent
):
    """The point of the fix: a claude-code fallback is an anthropic reviewer for an
    anthropic author, whatever --model said."""
    head = _item(repo)
    fake_roborev([_job(7, head, agent, model)])
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    st = fold(EventLog(repo).read_all(), strict=False)
    cfg = Config()
    cfg.agent.reviewer_independence = "family"
    ok, why = G.reviewer_independence(st, cfg, "T1", "claude-opus-5-5")
    assert ok is independent, why


def test_a_job_that_names_no_agent_is_unverified(repo, fake_roborev):
    head = _item(repo)
    fake_roborev([_job(7, head, "")])
    code, out, err = _record(repo, head)
    assert code == 3, "a finished job that names no agent clears nothing: " + out + err
    assert "job 7 names no agent" in out + err
    code, out, err = run_cli(
        repo, "gate", "record", "T1", "standards", "--outcome", "failed", "--reason", "r",
        "--evidence", "roborev", "--model", "kilo", "--reviewed-sha", head, agent="impl",
    )  # fmt: skip
    assert code == 0, out + err
    ev = _gate(repo).evidence
    assert ev["model"] == "kilo" and ev["roborev"] == {
        "verified": False, "why": "roborev job 7 names no agent", "job": 7
    }, ev  # fmt: skip


def test_an_unanswered_lookup_still_records_a_reason(tmp_path, monkeypatch):
    """critic round 4: whatever `review_of` returns, `why` is a string."""
    from ddflow.api import gates as AG
    from ddflow.services import roborev as RR

    monkeypatch.setattr(RR, "review_of", lambda where, sha: (None, ""))
    ev = {"reviewed_sha": "a" * 40}
    by, note = AG._roborev_reviewer(
        tmp_path, None, "standards", ev, "kilo", skip=False, cfg=Config()
    )
    assert by == "kilo" and ev["roborev"] == {"verified": False, "why": "roborev gave no answer"}
    assert note == "NOTE: roborev gave no answer."


def test_a_range_job_as_roborev_records_it_is_found(repo, fake_roborev):
    """Bf4a6ce1b06: `roborev review --since <base>` records job_type 'range', and the
    lookup kept only 'review' -- so the usual whole-branch review was never found."""
    head = _item(repo)
    fake_roborev([{**_job(9, f"abc1234..{head}", "claude-code"), "job_type": "range"}])
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    ev = _gate(repo).evidence
    assert ev["model"] == "claude-code" and ev["roborev"]["job"] == 9, ev


@pytest.mark.parametrize("job_type", ["fix", "refine", "task"])
def test_a_job_that_is_not_a_review_is_not_taken_for_one(repo, fake_roborev, job_type):
    head = _item(repo)
    fake_roborev([{**_job(9, head, "claude-code"), "job_type": job_type}])
    code, out, err = _record(repo, head)
    assert code == 0, out + err
    assert _gate(repo).evidence["roborev"]["verified"] is False


def _independent_receipt(by: str, evidence: dict, cfg: Config) -> tuple[bool, str]:
    """Judge the receipt representation the record reader actually receives."""
    state = SimpleNamespace(
        reviewer_writes={},
        reviewer_approvals=set(),
        items={
            "receipt": SimpleNamespace(
                gates={"standards": SimpleNamespace(outcome="passed", by=by, evidence=evidence)}
            )
        },
    )
    return G.reviewer_independence(state, cfg, "receipt", "claude-author")


def test_B_standards_qualified_model_receipt_survives_redaction(tmp_path, monkeypatch):
    """B-standards-qualified-model-receipt: masking a local model name must retain the
    normalized family of the SAME verified receipt, not the unverifiable unknown agent."""
    model = "public-provider.invalid/private-model"
    cfg = Config()
    cfg.agent.families = {
        "private-model": "independent-family",
        "claude-author": "writing-family",
    }
    rv = RR.Review(job=47, agent="unknown-agent", model=model)
    monkeypatch.setattr(RR, "review_of", lambda where, sha: (rv, ""))
    evidence = {"reviewed_sha": "f" * 40}
    by, _ = AG._roborev_reviewer(tmp_path, None, "standards", evidence, "kilo", skip=False, cfg=cfg)
    assert _independent_receipt(by, evidence, cfg)[0]

    def local_model_name(_root, models=None):
        if models is not None:
            models.add("private-model")
        return ["private-model"]

    monkeypatch.setattr(EL, "_reviewer_redact_names", local_model_name)
    masked = EventLog(tmp_path, "receipt-regression").redact_data(
        "gate.recorded",
        {
            "item": "receipt",
            "gate": "standards",
            "outcome": "passed",
            "by": by,
            "evidence": evidence,
        },
    )
    assert "[REDACTED:name]" in masked["by"]
    assert "[REDACTED:name]" in masked["evidence"]["model"]
    ok, why = _independent_receipt(masked["by"], masked["evidence"], cfg)
    assert ok, why


def test_qualified_receipt_fallback_needs_verified_provenance():
    """The same masked display cannot turn an unidentified agent into proof."""
    cfg = Config()
    cfg.agent.families = {
        "private-model": "independent-family",
        "claude-author": "writing-family",
    }
    evidence = {
        "model": "public-provider.invalid/[REDACTED:name]",
        "roborev": {"verified": True, "agent": "unknown-agent"},
    }
    assert not _independent_receipt(evidence["model"], evidence, cfg)[0]


def test_qualified_receipt_fallback_ignores_an_unverified_receipt_family():
    """An unverified roborev receipt carrying a family never proves independence."""
    cfg = Config()
    cfg.agent.families = {
        "private-model": "independent-family",
        "claude-author": "writing-family",
    }
    evidence = {
        "model": "public-provider.invalid/[REDACTED:name]",
        "roborev": {"verified": False, "agent": "unknown-agent", "family": "independent-family"},
    }
    assert not _independent_receipt(evidence["model"], evidence, cfg)[0]
