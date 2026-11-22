"""The agent half of a roadmap review pass (RR-run, D-roadmap-review-modes).

The pure parts first (the launcher template's closed placeholders, the dispatch plan under the pass
budget and the kill switch, the findings intake), then a whole pass against a real repository with
a fake launcher: reviewers are started read-only per slice, their findings are checked together and
filed as PROPOSALS (never applied), the pass is recorded only when every slice has answered, and the
launcher is read only from the machine-local layer.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import roadmap as R
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as APV
from ddflow.services.roadmap_review import run as RUN
from ddflow.services.roadmap_review import runs as RN

MAN = {
    "domains": [
        {
            "domain": f"d0{i}",
            "kind": "tasks",
            "brief": f"briefs/d0{i}.md",
            "findings": f"findings/d0{i}.json",
        }
        for i in range(1, 5)
    ]
}


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *APV.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


# -- the pure parts ---------------------------------------------------------------------------


def test_the_launcher_template_has_a_closed_set_of_placeholders():
    RUN.check_template("agent --brief {brief} --out {findings} {slice} {run} {dir} {stop}")
    for bad in ("{secret}", "{brief.__class__}", "{0}", "{brief!r}", "{brief:>5}", "{unclosed"):
        with pytest.raises(RUN.TemplateProblem):
            RUN.check_template(bad)


def test_the_launch_command_quotes_every_value_and_runs_under_timeout():
    cmd = RUN.launch_command("go {brief}", {"brief": "/tmp/a b; rm -rf x"})
    assert cmd == "go '/tmp/a b; rm -rf x'"
    wrapped = RUN.launch_command("go {slice}", {"slice": "d01"}, timeout_s=90)
    assert wrapped.startswith("timeout 90 sh -c ") and "go d01" in wrapped


def test_the_dispatch_plan_respects_the_budget_the_launcher_and_the_stop_file():
    plan = RUN.dispatch_plan(MAN, can_launch=True, max_reviewers=2, stopped=False)
    assert [s.launch for s in plan] == [True, True, False, False] and "budget of 2" in plan[2].why
    none = RUN.dispatch_plan(MAN, can_launch=False, max_reviewers=9, stopped=False)
    assert not any(s.launch for s in none) and "no launcher" in none[0].why
    stopped = RUN.dispatch_plan(MAN, can_launch=True, max_reviewers=9, stopped=True)
    assert not any(s.launch for s in stopped) and "STOP" in stopped[0].why
    assert not any(
        s.launch for s in RUN.dispatch_plan(MAN, can_launch=True, max_reviewers=0, stopped=False)
    )


def test_findings_are_cut_at_the_cap_and_a_bad_file_says_why():
    kept, over = RUN.parse_findings(json.dumps([{"a": i} for i in range(5)]), max_findings=3)
    assert len(kept) == 3 and over == 2
    assert RUN.parse_findings("[]", max_findings=0) == ([], 0)
    assert isinstance(RUN.parse_findings("{not json", max_findings=3), str)
    assert isinstance(RUN.parse_findings('"a string"', max_findings=3), str)
    assert (
        RUN.slice_of(0, [("d01", 2), ("d02", 3)]) == "d01"
        and RUN.slice_of(2, [("d01", 2), ("d02", 3)]) == "d02"
    )


# -- a whole pass -----------------------------------------------------------------------------


def _seed(repo):
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P1", "--title", "first")
    for tid in ("A", "B", "C"):
        run_cli(
            repo,
            "task",
            "add",
            tid,
            "--phase",
            "P1",
            "--title",
            f"task {tid}",
            "--globs",
            f"{tid.lower()}.py",
        )


def _api(repo, op, **args):
    return R.review(repo, {"action": op, **args})


def _state(repo):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def _local(repo, launcher: str, **more):
    """A machine-local config layer with the launcher (the only layer that may supply it)."""
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    lines = [f"reviewer_launch = {json.dumps(launcher)}"] + [f"{k} = {v}" for k, v in more.items()]
    (local / "config.toml").write_text("[roadmap]\n" + "\n".join(lines) + "\n")


def _small(repo):
    cfg = repo / ".ddflow" / "config.toml"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text("[roadmap]\ndomain_tasks = 2\n")  # slices: d01 (A,B), d02 (C), decisions, bugs


def test_without_a_launcher_the_pass_prepares_and_names_each_brief_for_the_lead(repo):
    _seed(repo)
    out = _api(repo, "full", id="r1")
    assert out.exit == 0, out.reason
    assert out.data["launched"] == [] and out.data["not_launched"]
    assert all("no launcher" in x["why"] for x in out.data["not_launched"])
    assert (repo / ".ddflow/local/reviews/r1/dispatch.json").is_file()
    assert "collect r1" in out.reason


def test_a_launcher_from_the_committed_config_is_refused_and_starts_nothing(repo):
    _seed(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text('[roadmap]\nreviewer_launch = "touch /tmp/pwned-by-config {slice}"\n')
    out = _api(repo, "full", id="r2")
    assert out.exit == 3 and "machine-local" in out.reason
    assert not (repo / ".ddflow/local/reviews/r2").exists()


def test_a_bad_placeholder_in_the_local_launcher_is_refused(repo):
    _seed(repo)
    _local(repo, "agent {secret}")
    out = _api(repo, "full", id="r3")
    assert out.exit == 3 and "placeholder" in out.reason


def _fake_reviewer(tmp_path) -> str:
    """A launcher that behaves as a reviewer: it writes one finding into its findings file."""
    script = tmp_path / "fake-reviewer.sh"
    script.write_text(
        '#!/bin/sh\nbrief="$1"; out="$2"; slice="$3"\n'
        'test -f "$brief" || exit 3\n'
        'printf \'[{"kind":"missing_need","class":"proposal","ids":["B","A"],"detail":"B uses A",'
        '"evidence":"b.py","op":{"op":"needs_add","id":"B","dep":"A"}}]\' > "$out"\n'
    )
    script.chmod(0o755)
    return f"{script} {{brief}} {{findings}} {{slice}}"


def _wait_for(paths, seconds=60):
    import time

    end = time.time() + seconds
    while time.time() < end:
        if all(p.is_file() for p in paths):
            return True
        time.sleep(0.2)
    return False


def test_reviewers_are_started_per_slice_within_the_budget_and_collected_as_proposals(
    repo, tmp_path
):
    _seed(repo)
    _small(repo)
    _local(repo, _fake_reviewer(tmp_path), max_reviewers=1, reviewer_timeout_s=30)
    before = len(EventLog(repo, "probe").read_all())
    out = _api(repo, "full", id="r4")
    assert out.exit == 0, out.reason
    assert [x["slice"] for x in out.data["launched"]] == ["d01"]
    assert any("budget of 1" in x["why"] for x in out.data["not_launched"])
    root = repo / ".ddflow/local/reviews/r4"
    assert _wait_for([root / "findings" / "d01.json"])
    # slices d02.. have not answered: collect files what is there but does not record the pass
    got = _api(repo, "collect", id="r4")
    assert got.exit == 0, got.reason
    assert got.data["missing"] and got.data["recorded"] is False
    assert len(got.data["proposals_filed"]) == 1 and got.data["proposals_filed"][0].startswith(
        "RRP-"
    )
    assert not any(r["subject"] == RN.FULL for r in RN.runs(_state(repo)))  # the pass stays due
    # nothing was applied: the only writes were proposal records (and the ran-less collect)
    assert (
        "B" not in " ".join(_state(repo).items["A"].needs) and _state(repo).items["B"].needs == []
    )
    assert len(EventLog(repo, "probe").read_all()) > before  # the proposal record
    again = _api(
        repo, "collect", id="r4", yes=True
    )  # an operator accepts the gaps: the pass is recorded
    assert again.exit == 0 and again.data["recorded"] is True and again.data["proposals_known"] >= 1
    assert any(r["subject"] == RN.FULL and r["run"] == "r4" for r in RN.runs(_state(repo)))
    assert _api(repo, "collect", id="r4").exit == 2  # already collected


def test_collect_checks_all_findings_together_and_refuses_what_the_check_refuses(repo):
    _seed(repo)
    _api(repo, "prepare", id="r5")
    root = repo / ".ddflow/local/reviews/r5"
    cyc = [
        {"kind": "missing_need", "class": "proposal", "ids": ["A", "B"], "detail": "x", "evidence": "",
         "op": {"op": "needs_add", "id": "A", "dep": "B"}},
        {"kind": "missing_need", "class": "proposal", "ids": ["B", "A"], "detail": "y", "evidence": "",
         "op": {"op": "needs_add", "id": "B", "dep": "A"}},
        {"kind": "overlap", "class": "mechanical", "ids": ["B", "C"], "detail": "claims mechanical",
         "evidence": "", "op": {"op": "needs_add", "id": "C", "dep": "B"}},
        {"kind": "ghost", "class": "proposal", "ids": ["NOPE"], "detail": "unknown", "evidence": "", "op": None},
    ]  # fmt: skip
    (root / "findings" / "d01.json").write_text(json.dumps(cyc))
    got = _api(repo, "collect", id="r5", yes=True)
    codes = {p["code"] for p in got.data["problems"]}
    assert {"cycle", "unknown_id", "not_mechanical"} <= codes  # the second edge closes the cycle
    kinds = sorted(p["kind"] for p in got.data["proposals"])
    assert (
        "overlap" in kinds and "ghost" not in kinds
    )  # a mechanical claim is kept as a PROPOSAL only
    assert all(p["slice"] == "d01" for p in got.data["problems"])
    for it in ("A", "B", "C"):
        assert _state(repo).items[it].needs == []  # nothing applied


def test_a_findings_file_over_the_cap_is_cut_and_an_unreadable_one_is_named(repo):
    _seed(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text("[roadmap]\nmax_findings = 1\n")
    _api(repo, "prepare", id="r6")
    root = repo / ".ddflow/local/reviews/r6"
    one = {
        "kind": "redescribe",
        "class": "proposal",
        "ids": ["A"],
        "detail": "thin",
        "evidence": "",
        "op": None,
    }
    (root / "findings" / "d01.json").write_text(
        json.dumps([one, {**one, "ids": ["B"]}, {**one, "ids": ["C"]}])
    )
    got = _api(repo, "collect", id="r6", dry_run=True)
    s1 = got.data["slices"][0]
    assert s1["state"] == "read" and s1["findings"] == 1 and s1["dropped_over_cap"] == 2
    (root / "findings" / "d01.json").write_text("{broken")
    bad = _api(repo, "collect", id="r6", dry_run=True)
    assert bad.data["slices"][0]["state"].startswith("invalid")
    assert not any(
        r["subject"] == RN.FULL for r in RN.runs(_state(repo))
    )  # a dry run records nothing


def test_stop_starts_nothing_more_and_off_does_nothing(repo, tmp_path):
    _seed(repo)
    _api(repo, "prepare", id="r7")
    assert (s := _api(repo, "stop", id="r7")).exit == 0 and (
        repo / ".ddflow/local/reviews/r7/STOP"
    ).is_file()
    assert s.data["running"] == []
    assert _api(repo, "stop", id="nope").exit == 3
    cfg = repo / ".ddflow" / "config.toml"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text('[roadmap]\nmode = "off"\n')
    off = _api(repo, "full", id="r8")
    assert off.exit == 2 and not (repo / ".ddflow/local/reviews/r8").exists()


def test_the_dry_run_of_full_prepares_but_starts_nothing(repo, tmp_path):
    _seed(repo)
    _local(repo, _fake_reviewer(tmp_path))
    out = _api(repo, "full", id="r9", dry_run=True)
    assert out.data["launched"] == [] and out.exit == 0
    assert not (repo / ".ddflow/local/reviews/r9/findings/d01.json").exists()


def test_collect_needs_a_prepared_run(repo):
    _seed(repo)
    assert _api(repo, "collect").exit == 1
    assert _api(repo, "collect", id="ghost").exit == 3


def test_the_cadence_names_the_commands_that_run_each_pass():
    from ddflow.services.roadmap_review import due

    runs = dict(due.PASSES)
    assert "roadmap review run" in runs["roadmap_review"]
    assert (
        "roadmap review full" in runs["roadmap_full_review"]
        and "collect" in runs["roadmap_full_review"]
    )


def test_the_cli_runs_the_agent_half_end_to_end(repo):
    _seed(repo)
    code, out, err = run_cli(repo, "roadmap", "review", "full", "cli1")
    assert code == 0 and "cli1" in out, (out, err)
    code, out, err = run_cli(repo, "roadmap", "review", "collect", "cli1", "--yes")
    assert code == 0 and "the pass is recorded" in out, (out, err)
    code, out, err = run_cli(repo, "roadmap", "review", "list")
    assert code == 0 and "roadmap_full_review" in out


def test_a_findings_file_is_read_only_up_to_the_cap(repo, monkeypatch):
    """A reviewer cannot make `collect` load an unbounded file: no whole-file read is made."""
    _seed(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text("[roadmap]\ncheck_max_bytes = 100\n")
    _api(repo, "prepare", id="r10")
    big = repo / ".ddflow/local/reviews/r10/findings/d01.json"
    big.write_text("[" + " " * 10_000 + "]")

    real = Path.read_bytes

    def whole(self):
        if self == big:
            raise AssertionError("the whole findings file was read")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", whole)
    got = _api(repo, "collect", id="r10", dry_run=True)
    assert got.data["slices"][0]["state"].startswith("invalid: larger than")
