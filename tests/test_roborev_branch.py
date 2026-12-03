"""B37468487fb: the standards gate's roborev run reviews the COMBINED branch diff with a
bounded, configurable wait, and says why when it gives nothing."""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path

from ddflow.services import roborev_branch as RB
from ddflow.surfaces import cli

FAKE = r"""#!/bin/sh
echo "$@" >> "$FAKE_LOG"
case "$1" in
  review) echo "Enqueued job 7 for range" ;;
  wait) [ -n "$FAKE_HANG" ] && sleep 30; exit "${FAKE_WAIT_EXIT:-0}" ;;
  list) [ -n "$FAKE_LIST_EMPTY" ] && { echo "[]"; exit 0; }; echo "[{\"id\": 7, \"status\": \"${FAKE_STATUS-done}\", \"git_ref\": \"x..abcdef0\", \"agent\": \"${FAKE_AGENT-}\", \"model\": \"${FAKE_MODEL-}\"}]" ;;
  show) [ -n "$FAKE_SHOW_FAIL" ] && exit 1; echo "Review for job 7: ${FAKE_VERDICT:-no issues}" ;;
esac
"""


def _git(d: Path, *a: str) -> None:
    subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True)


def _setup(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "a@b")
    _git(repo, "config", "user.name", "a")
    (repo / "f").write_text("1")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-qb", "work")
    for i in range(2):
        (repo / "f").write_text(str(i + 2))
        _git(repo, "commit", "-qam", f"c{i}")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    exe = bin_ / "roborev"
    exe.write_text(FAKE)
    exe.chmod(0o755)
    log = tmp_path / "log"
    monkeypatch.setenv("PATH", f"{bin_}:{__import__('os').environ['PATH']}")
    monkeypatch.setenv("FAKE_LOG", str(log))
    return repo, log


def test_one_range_job_covers_the_whole_branch(tmp_path, monkeypatch):
    repo, log = _setup(tmp_path, monkeypatch)
    r = RB.run(repo, "main", 20)
    assert r.outcome == "clean" and r.job == 7 and r.exit == 0
    calls = log.read_text().splitlines()
    base = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "main", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    assert [c for c in calls if c.startswith("review")] == [
        f"review --since {base}"
    ]  # one combined job, no --branch/--local
    assert "wait --job 7" in calls


def test_no_result_in_time_is_unavailable_with_the_job_and_the_reason(tmp_path, monkeypatch):
    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_HANG", "1")
    r = RB.run(repo, "main", 1)
    assert r.outcome == "unavailable" and r.exit == 2 and r.job == 7
    assert "gave no verdict" in r.reason and "timed out" in r.reason
    assert "roborev wait --job 7" in r.reason


def test_a_fail_verdict_is_findings_not_unavailable(tmp_path, monkeypatch):
    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_WAIT_EXIT", "1")
    monkeypatch.setenv("FAKE_VERDICT", "a bug")
    r = RB.run(repo, "main", 20)
    assert r.outcome == "findings" and r.exit == 1 and "a bug" in r.text


def test_a_job_that_errored_is_unavailable_not_findings(tmp_path, monkeypatch):
    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_WAIT_EXIT", "1")
    monkeypatch.setenv("FAKE_STATUS", "failed")
    monkeypatch.setenv("FAKE_VERDICT", "worker error")  # show prints the job record anyway
    r = RB.run(repo, "main", 20)
    assert r.outcome == "unavailable" and r.exit == 2 and "ended failed" in r.reason


def test_a_fail_verdict_whose_show_gives_nothing_is_still_findings(tmp_path, monkeypatch):
    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_WAIT_EXIT", "1")
    monkeypatch.setenv("FAKE_SHOW_FAIL", "1")  # `roborev show` exits 1 and prints nothing
    r = RB.run(repo, "main", 20)
    assert r.outcome == "findings" and r.exit == 1


def test_the_wait_is_a_knob():
    from ddflow.config import Config

    assert Config().gates.standards_wait_s == 900


def test_a_job_missing_from_the_list_is_unavailable_and_never_findings(tmp_path, monkeypatch):
    """A job the list no longer has is VANISHED, never `findings` on the strength of printed
    text alone: the verdict asks are not even made for it."""
    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_WAIT_EXIT", "1")
    monkeypatch.setenv("FAKE_LIST_EMPTY", "1")  # `roborev list` no longer names the job
    monkeypatch.setenv("FAKE_VERDICT", "a bug")
    r = RB.run(repo, "main", 20)
    assert r.outcome == "unavailable" and "hold no job 7" in r.reason and r.text == ""


def test_the_job_id_is_the_number_after_the_word_job_not_any_digit(tmp_path, monkeypatch):
    repo, _log = _setup(tmp_path, monkeypatch)
    assert RB._find_job([], repo, "a" * 40, "queued review job for 3 commits as job #9") == 9


def test_a_job_missing_from_the_list_and_no_review_is_unavailable(tmp_path, monkeypatch):
    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_WAIT_EXIT", "1")
    monkeypatch.setenv("FAKE_LIST_EMPTY", "1")
    monkeypatch.setenv("FAKE_SHOW_FAIL", "1")
    r = RB.run(repo, "main", 20)
    assert r.outcome == "unavailable" and "hold no job 7" in r.reason


def test_every_wait_hint_names_the_job_flag(tmp_path, monkeypatch):
    """B-baedb82a4c5: `roborev wait 3023` reads the number as a sha prefix ("No job found");
    the hints must say `--job`."""
    repo, _log = _setup(tmp_path, monkeypatch)
    r = RB.run(repo, "main", 0)
    assert "roborev wait --job 7" in r.reason
    from ddflow.services import roborev as RR

    sha = "a" * 40
    other = {"id": 13, "git_ref": "b" * 40, "status": "running"}  # newer, another commit
    note = RR._unfinished_note([{"id": 12, "git_ref": sha, "status": "running"}, other], sha)
    assert "`roborev wait --job 12`" in note and "job 13" not in note
    assert RR._unfinished_note([other], sha) == ""


# --- DX-roborev-speed: queue-aware wait, dedupe by sha, re-run path ----------------------

QFAKE = r"""#!/bin/sh
echo "$@" >> "$FAKE_LOG"
HEAD=$(git rev-parse HEAD)
MB=$(git merge-base main HEAD)
case "$1" in
  review) echo "Enqueued job 9 for range" ;;
  status) echo "Workers: 1/2 active" ;;
  wait) [ -n "$FAKE_HANG" ] && sleep 30; exit "${FAKE_WAIT_EXIT:-0}" ;;
  show) echo "Review for job 7: no issues" ;;
  list) cat <<JSON
[{"id": 8, "status": "queued", "job_type": "range", "git_ref": "zzzzzzzz..ffffffff"},
 {"id": 7, "status": "${FAKE_STATE:-queued}", "job_type": "range", "git_ref": "$MB..$HEAD"},
 {"id": 6, "status": "running", "job_type": "review", "git_ref": "eeeeeeee"},
 {"id": 5, "status": "done", "job_type": "review", "git_ref": "dddddddd",
  "started_at": "2026-10-19T09:00:00Z", "finished_at": "2026-10-19T09:10:00Z"}]
JSON
  ;;
esac
"""


def _qsetup(tmp_path, monkeypatch):
    repo, log = _setup(tmp_path, monkeypatch)
    exe = tmp_path / "bin" / "roborev"
    exe.write_text(QFAKE)
    return repo, log


def test_a_timeout_reports_the_queue_position_and_a_pending_rerun_marker(tmp_path, monkeypatch):
    repo, _log = _qsetup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_HANG", "1")
    r = RB.run(repo, "main", 1)
    assert r.outcome == "unavailable" and r.job == 7 and r.pending_rerun
    assert "position 1 of 2 queued, 1 running" in r.reason and "ETA" in r.reason
    assert "PENDING-RERUN job 7" in r.reason and "--job 7" in r.reason


def test_a_sha_with_a_live_or_done_job_is_not_enqueued_again(tmp_path, monkeypatch):
    for state in ("queued", "running", "done"):
        repo, log = _qsetup_in(tmp_path, state, monkeypatch)
        r = RB.run(repo, "main", 5)
        assert r.job == 7, state
        assert not any(c.startswith("review") for c in log.read_text().splitlines()), state


def _qsetup_in(tmp_path, state, monkeypatch):
    d = tmp_path / state
    d.mkdir()
    monkeypatch.setenv("FAKE_STATE", state)
    return _qsetup(d, monkeypatch)


def test_a_pending_job_is_collected_by_id_without_enqueueing(tmp_path, monkeypatch):
    repo, log = _qsetup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_STATE", "done")
    r = RB.run_job(repo, 7, 5)
    assert r.outcome == "clean" and r.job == 7 and not r.pending_rerun
    assert not any(c.startswith("review") for c in log.read_text().splitlines())
    assert RB.run_job(repo, 99, 5).outcome == "unavailable"
    assert RB.main(["--repo", str(repo), "--base", "main", "--job", "7", "--wait-s", "5"]) == 0


def test_a_reused_done_job_with_a_fail_verdict_is_findings_not_clean(tmp_path, monkeypatch):
    repo, _log = _qsetup_in(tmp_path, "done", monkeypatch)
    monkeypatch.setenv("FAKE_WAIT_EXIT", "1")
    r = RB.run(repo, "main", 5)
    assert r.job == 7 and r.outcome == "findings"


def test_a_single_commit_job_of_head_is_not_the_branch_review(tmp_path, monkeypatch):
    repo, log = _setup(tmp_path, monkeypatch)
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    jobs = [{"id": 3, "status": "done", "job_type": "review", "git_ref": head}]
    assert RB._reusable_job(jobs, head, "0" * 40) is None
    r = RB.run(repo, "main", 5)
    assert any(c.startswith("review --since") for c in log.read_text().splitlines())
    assert r.job == 7


def test_a_three_dot_range_from_the_merge_base_is_reused():
    mb, head = "a" * 40, "b" * 40
    jobs = [{"id": 4, "status": "queued", "job_type": "range", "git_ref": f"{mb}...{head}"}]
    assert RB._reusable_job(jobs, head, mb) == 4


def test_concurrent_callers_enqueue_one_job_for_one_sha(tmp_path, monkeypatch):
    import threading

    repo, log = _setup(tmp_path, monkeypatch)
    exe = tmp_path / "bin" / "roborev"
    # a stateful fake: `review` records a job file, `list` shows it, with a slow enqueue
    exe.write_text(
        '#!/bin/sh\necho "$@" >> "$FAKE_LOG"\nS="$FAKE_LOG.job"\ncase "$1" in\n'
        '  review) sleep 1; echo "$2 $3" > "$S"; echo "Enqueued job 7" ;;\n'
        "  status) ;;\n  wait) exit 0 ;;\n  show) echo ok ;;\n"
        '  list) if [ -f "$S" ]; then H=$(git rev-parse HEAD); M=$(git merge-base main HEAD);'
        ' echo "[{\\"id\\":7,\\"status\\":\\"done\\",\\"job_type\\":\\"range\\",\\"git_ref\\":\\"$M..$H\\"}]";'
        ' else echo "[]"; fi ;;\nesac\n'
    )
    out = []
    ts = [threading.Thread(target=lambda: out.append(RB.run(repo, "main", 5))) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert [r.job for r in out] == [7, 7]
    assert sum(c.startswith("review") for c in log.read_text().splitlines()) == 1


def test_the_output_prints_the_gate_record_line_with_the_agent_roborev_ran(
    tmp_path, monkeypatch, capsys
):
    """B-standards-gate-model-label-not-printed: dec-finisher typed --model kimi although
    roborev ran kilo; the exact line to record comes from the job's own agent field."""
    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGENT", "kilo")
    assert RB.main(["--repo", str(repo), "--base", "main", "--wait-s", "5"]) == 0
    out = capsys.readouterr().out
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    assert (
        f"ddflow gate record <id> standards --outcome passed --reviewed-sha {head} --model kilo"
        in out
    )


def test_the_recorded_model_is_the_jobs_model_when_it_names_one(tmp_path, monkeypatch, capsys):
    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGENT", "kilo")
    monkeypatch.setenv("FAKE_MODEL", "glm-5")
    RB.main(["--repo", str(repo), "--base", "main", "--wait-s", "5"])
    assert "--model glm-5" in capsys.readouterr().out


def test_findings_print_a_failed_record_line_and_an_unknown_agent_none(
    tmp_path, monkeypatch, capsys
):
    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGENT", "kilo")
    monkeypatch.setenv("FAKE_WAIT_EXIT", "1")
    RB.main(["--repo", str(repo), "--base", "main", "--wait-s", "5"])
    out = capsys.readouterr().out
    assert "--outcome passed" not in out
    assert "standards --outcome failed" in out and "--model kilo" in out
    monkeypatch.setenv("FAKE_WAIT_EXIT", "0")
    monkeypatch.setenv("FAKE_AGENT", "")
    RB.main(["--repo", str(repo), "--base", "main", "--wait-s", "5"])
    assert "standards --outcome" not in capsys.readouterr().out


def test_a_failed_record_line_carries_a_reason_the_gate_record_accepts(
    tmp_path, monkeypatch, capsys
):
    """B0724593ecf: the line printed for a findings verdict omitted --reason, which
    `ddflow gate record` refuses on a failed outcome, so the copied line could never
    record the gate."""
    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGENT", "kilo")
    monkeypatch.setenv("FAKE_WAIT_EXIT", "1")
    monkeypatch.setenv("FAKE_VERDICT", "a bug")
    assert RB.main(["--repo", str(repo), "--base", "main", "--wait-s", "5"]) == 1
    record_line = next(
        ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("record: ddflow ")
    )
    args = cli.build_parser().parse_args(
        shlex.split(re.sub(r"<[^>]*>", "x", record_line))[2:]  # drop "record:", "ddflow"
    )
    assert args.outcome == "failed"
    assert args.reason, "a failed outcome must carry --reason or gate record refuses it"


def test_a_dash_led_first_finding_line_is_still_the_reason_value(tmp_path, monkeypatch, capsys):
    """The review round on B0724593ecf: a space-separated `--reason --bug` would be read
    as another flag; the attached --reason=<value> form keeps it the value."""
    repo, _log = _setup(tmp_path, monkeypatch)
    exe = tmp_path / "bin" / "roborev"
    exe.write_text(
        "#!/bin/sh\n"
        'case "$1" in\n'
        '  review) echo "Enqueued job 7 for range" ;;\n'
        "  wait) exit 1 ;;\n"
        '  show) echo "  -- dangerously over-broad glob" ;;\n'
        '  list) echo \'[{"id": 7, "status": "done", "git_ref": "x..abcdef0", "agent": "kilo"}]\' ;;\n'
        "esac\n"
    )
    monkeypatch.setenv("FAKE_WAIT_EXIT", "1")
    assert RB.main(["--repo", str(repo), "--base", "main", "--wait-s", "5"]) == 1
    record_line = next(
        ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("record: ddflow ")
    )
    args = cli.build_parser().parse_args(shlex.split(re.sub(r"<[^>]*>", "x", record_line))[2:])
    assert args.outcome == "failed"
    assert args.reason == "-- dangerously over-broad glob"


def test_the_printed_label_is_the_one_the_family_check_judges_by(tmp_path, monkeypatch):
    from ddflow.services import roborev as RR

    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGENT", "kilo")
    monkeypatch.setenv("FAKE_MODEL", "glm-5")
    assert RB.run(repo, "main", 5).reviewer == RR.Review(7, "kilo", "glm-5").reviewer


def test_an_unrecognised_reviewer_name_prints_how_to_declare_its_family(
    tmp_path, monkeypatch, capsys
):
    """B23fcf77608: a provider-aliased model name printed as `--model` has no family, so the
    gate record was refused later with no hint; the output names the `[agent].families` route."""
    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGENT", "kilo")
    monkeypatch.setenv("FAKE_MODEL", "elmkimi/model-x")
    RB.main(["--repo", str(repo), "--base", "main", "--wait-s", "5"])
    out = capsys.readouterr().out
    assert "family: unrecognised" in out and "[agent].families" in out
    monkeypatch.setenv("FAKE_MODEL", "glm-5")
    RB.main(["--repo", str(repo), "--base", "main", "--wait-s", "5"])
    assert "family: unrecognised" not in capsys.readouterr().out


def test_a_bare_configured_family_value_prints_no_unrecognised_hint(tmp_path, monkeypatch, capsys):
    """B024d9c5487: the gate accepts a bare `[agent].families` VALUE (family_name_of) as a
    reviewer identity, so the label `alibaba` must not print the 'unrecognised' hint."""
    repo, _log = _setup(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGENT", "alibaba")
    monkeypatch.setenv("FAKE_MODEL", "")
    RB.main(["--repo", str(repo), "--base", "main", "--wait-s", "5"])
    out = capsys.readouterr().out
    assert "reviewer: alibaba " in out, out
    assert "family: unrecognised" not in out, out
