"""B70792e9e7e: a ci run keeps the COMPLETE output of its command in a durable, redacted,
bounded log whose path is in the failure message and the record, and the tail of the output
is `[ci].tail_chars` long (it was a fixed 4000 characters, so the step that failed first in a
multi-step command left no trace once 4000 characters of later output had followed it)."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import run_cli

from ddflow.api import ci as AC
from ddflow.api import cirun
from ddflow.services.gates.runner import KEEP_RUN_LOGS

MARKER = "STEP1-FAILED-HERE"
#: the marker first, then far more output than any tail keeps, then a failure
FAILING = f'sh -c "echo {MARKER}; seq 1 5000; exit 1"'
PASSING = f'sh -c "echo {MARKER}; seq 1 50"'


def _config(repo: Path, body: str) -> None:
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(body)


def _log(repo: Path, out) -> Path:
    rel = out.data.get("output_log")
    assert rel, f"no output_log in the result: {sorted(out.data)}"
    return repo / rel


def test_the_marker_a_failed_run_printed_first_is_recoverable_from_the_recorded_path(repo):
    out = cirun.run(repo, ref="HEAD", command=FAILING)
    assert out.exit == 1
    assert MARKER not in out.data["output_tail"], "the premise: the tail has lost the marker"
    log = _log(repo, out)
    assert log.is_file()
    text = log.read_text()
    assert MARKER in text and text.rstrip().endswith("5000")


def test_the_failure_message_of_the_cli_names_the_log(repo):
    code, _out, err = run_cli(repo, "ci", "run", "--command", FAILING)
    assert code == 1
    rel = next(w for w in err.split() if w.startswith(".ddflow/runs/") and w.endswith(".log"))
    assert MARKER in (repo / rel).read_text()


def test_a_passing_run_keeps_no_log_by_default_and_one_when_asked(repo):
    assert "output_log" not in cirun.run(repo, ref="HEAD", command=PASSING).data
    _config(repo, '[ci]\nkeep_log = "always"\n')
    assert MARKER in _log(repo, cirun.run(repo, ref="HEAD", command=PASSING)).read_text()


def test_keep_log_off_keeps_nothing(repo):
    _config(repo, '[ci]\nkeep_log = "off"\n')
    assert "output_log" not in cirun.run(repo, ref="HEAD", command=FAILING).data


def test_the_log_is_redacted_like_the_other_logs(repo):
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    out = cirun.run(repo, ref="HEAD", command=f'sh -c "echo token={secret}; exit 1"')
    assert secret not in _log(repo, out).read_text()


def test_the_log_is_bounded_by_the_knob_and_keeps_both_ends(repo):
    _config(repo, "[ci]\nlog_max_bytes = 2000\n")
    out = cirun.run(repo, ref="HEAD", command=FAILING)
    text = _log(repo, out).read_text()
    assert len(text.encode()) <= 2000, len(text.encode())
    assert MARKER in text and text.rstrip().endswith("5000") and "omitted" in text


def test_the_tail_is_tail_chars_long(repo):
    assert len(cirun.run(repo, ref="HEAD", command=FAILING).data["output_tail"]) == 4000
    _config(repo, "[ci]\ntail_chars = 100\n")
    assert len(cirun.run(repo, ref="HEAD", command=FAILING).data["output_tail"]) == 100


def test_a_knob_set_with_ddflow_config_is_read(repo):
    code, out, err = run_cli(repo, "config", "--set", "ci.tail_chars", "150")
    assert code == 0, out + err
    assert len(cirun.run(repo, ref="HEAD", command=FAILING).data["output_tail"]) == 150


def test_only_the_newest_logs_are_kept_like_the_gate_run_logs(repo):
    for _ in range(KEEP_RUN_LOGS + 3):
        cirun.run(repo, ref="HEAD", command="sh -c 'echo x; exit 1'")
    kept = list((repo / ".ddflow" / "runs" / "_ci").glob("ci-output-*.log"))
    assert len(kept) == KEEP_RUN_LOGS


def test_the_post_merge_check_keeps_its_output_and_records_the_path(repo):
    _config(repo, f'[ci]\non_merge = "full"\ncommand = {json.dumps(FAILING)}\n')
    res = AC.check_after_merge(repo, sha="HEAD", agent="t")
    assert res["status"] == "failed"
    log = repo / res["output_log"]
    assert MARKER in log.read_text()
    events = [
        json.loads(line)
        for f in (repo / ".ddflow" / "events").glob("*.jsonl")
        for line in f.read_text().splitlines()
    ]
    recorded = [e for e in events if e["kind"] == "ci.result"]
    assert recorded and recorded[-1]["data"]["output_log"] == res["output_log"]


def test_the_ci_tool_log_action_names_the_newest_log(repo):
    out = cirun.run(repo, ref="HEAD", command=FAILING)
    shown = cirun.ci_tool(repo, action="log")
    assert shown.exit == 0, shown.reason
    assert shown.data["logs"][0]["path"] == out.data["output_log"]
    assert shown.data["logs"][0]["bytes"] > 4000


def test_the_queue_log_is_redacted_and_named(repo):
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    log = repo / "q" / "entry.log"
    out = cirun.run(repo, ref="HEAD", command=f'sh -c "echo {MARKER} {secret}; exit 1"', log_to=log)
    assert out.data["output_log"] == "q/entry.log"
    assert MARKER in log.read_text() and secret not in log.read_text()


def test_a_size_knob_has_an_upper_bound(repo):
    for key in ("ci.tail_chars", "ci.log_max_bytes"):
        code, out, err = run_cli(repo, "config", "--set", key, "9223372036854775807")
        assert code != 0 and "must be an integer from" in out + err, (key, out + err)


def test_the_bound_holds_at_its_smallest(repo):
    from ddflow.config import Config
    from ddflow.services.ci import outlog

    cfg = Config.load(repo)
    cfg.ci.log_max_bytes = 1000
    assert len(outlog.prepare("x" * 1001, cfg).encode()) <= 1000
    assert len(outlog.prepare("é" * 5000, cfg).encode()) <= 1000


def test_the_environment_override_of_a_knob_is_read(repo, monkeypatch):
    """The docs say `DDFLOW_CI_KEEP_LOG=always` works per run: a passing run then keeps a log."""
    monkeypatch.setenv("DDFLOW_CI_KEEP_LOG", "always")
    assert MARKER in _log(repo, cirun.run(repo, ref="HEAD", command=PASSING)).read_text()
