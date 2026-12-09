"""One `review triage --batch` call records many verdicts (bug B-review-triage-slow-per-finding).

Every CLI call loads and folds the whole event log, so triaging N findings one call at a time pays
that N times. A batch file names many findings in one process and reports each entry on its own
line; an entry that is refused is named loudly and fails the call, the others stay recorded.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_review_triage_combined_numbers import _setup_two_gates, _triaged

import ddflow.api.review as api

OK = 0


def _entries():
    return [
        {
            "finding": "dddd4444dddd4444",
            "verdict": "confirmed",
            "probe": "fixed d1.py:5 in abc1234",
        },
        {
            "finding": "eeee5555eeee5555",
            "verdict": "confirmed",
            "probe": "fixed pkg/d2.py:12 in abc1234",
        },
    ]


def test_batch_records_every_entry(repo):
    _setup_two_gates(repo)
    out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=_entries())
    assert out.exit == OK, out
    assert len(_triaged(repo)) == 2
    assert out.data["recorded"] == 2


def test_batch_names_a_refused_entry_and_keeps_the_rest(repo):
    _setup_two_gates(repo)
    entries = _entries()
    entries.insert(1, {"finding": "nosuchdigest0000", "verdict": "confirmed", "probe": "abc1234"})
    out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=entries)
    assert out.exit != OK
    assert "nosuchdigest0000" in out.reason + out.data.get("text", "")
    assert len(_triaged(repo)) == 2


def test_batch_refuses_a_malformed_entry_before_recording_anything(repo):
    _setup_two_gates(repo)
    out = api.triage_batch(
        repo, "T1", gate="rubber_duck", entries=[_entries()[0], {"finding": "x"}]
    )
    assert out.exit != OK
    assert _triaged(repo) == []


def test_cli_batch_file(repo, tmp_path):
    _setup_two_gates(repo)
    f = tmp_path / "batch.json"
    f.write_text(json.dumps(_entries()))
    code, out, err = run_cli(
        repo, "review", "triage", "T1", "--gate", "rubber_duck", "--batch", str(f)
    )
    assert code == 0, out + err
    assert len(_triaged(repo)) == 2
    assert "finding #1" in out and "finding #2" in out


def test_cli_batch_refused_entry_exits_nonzero(repo, tmp_path):
    _setup_two_gates(repo)
    bad = [*_entries(), {"finding": "nosuchdigest0000", "verdict": "refuted", "probe": "abc1234"}]
    f = tmp_path / "batch.json"
    f.write_text(json.dumps(bad))
    code, out, err = run_cli(
        repo, "review", "triage", "T1", "--gate", "rubber_duck", "--batch", str(f)
    )
    assert code != 0
    assert "nosuchdigest0000" in out + err
    assert len(_triaged(repo)) == 2


def test_cli_batch_refuses_the_single_verdict_replace_flag(repo, tmp_path):
    _setup_two_gates(repo)
    f = tmp_path / "batch.json"
    f.write_text(json.dumps(_entries()))
    code, out, err = run_cli(
        repo, "review", "triage", "T1", "--gate", "rubber_duck", "--batch", str(f), "--replace"
    )
    assert code != 0
    assert "replace" in out + err
    assert _triaged(repo) == []


def test_batch_refuses_wrong_typed_entries_before_recording_anything(repo):
    _setup_two_gates(repo)
    for bad in (
        {"finding": [], "verdict": "confirmed", "probe": "abc1234"},
        {**_entries()[1], "replace": "false"},
    ):
        out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=[_entries()[0], bad])
        assert out.exit != OK
        assert _triaged(repo) == []


def test_batch_over_the_cap_is_refused(repo):
    _setup_two_gates(repo)
    many = [_entries()[0]] * (api.triaging_batch.MAX_BATCH + 1)
    out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=many)
    assert out.exit != OK
    assert "cap" in out.reason + out.data.get("text", "")
    assert _triaged(repo) == []


def test_batch_limit_is_raisable_and_whitespace_finding_is_refused(repo):
    _setup_two_gates(repo)
    out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=_entries(), limit=1)
    assert out.exit != OK and "--batch-limit" in out.reason + out.data.get("text", "")
    blank = {"finding": " ", "verdict": "confirmed", "probe": "abc1234"}
    out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=[_entries()[0], blank])
    assert out.exit != OK
    assert _triaged(repo) == []
    assert api.triage_batch(repo, "T1", gate="rubber_duck", entries=_entries(), limit=2).exit == OK


def test_cli_batch_limit_flag(repo, tmp_path):
    _setup_two_gates(repo)
    f = tmp_path / "batch.json"
    f.write_text(json.dumps(_entries()))
    base = ("review", "triage", "T1", "--gate", "rubber_duck", "--batch", str(f))
    code, out, err = run_cli(repo, *base, "--batch-limit", "1")
    assert code != 0 and "--batch-limit" in out + err
    assert _triaged(repo) == []
    code, out, err = run_cli(repo, *base, "--batch-limit", "2")
    assert code == 0, out + err


def test_batch_limit_below_one_is_refused_not_defaulted(repo):
    _setup_two_gates(repo)
    out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=_entries(), limit=0)
    assert out.exit != OK and "at least 1" in out.reason + out.data.get("text", "")
    assert _triaged(repo) == []


def test_cli_batch_limit_zero_is_refused(repo, tmp_path):
    _setup_two_gates(repo)
    f = tmp_path / "batch.json"
    f.write_text(json.dumps(_entries()))
    code, out, err = run_cli(
        repo,
        "review",
        "triage",
        "T1",
        "--gate",
        "rubber_duck",
        "--batch",
        str(f),
        "--batch-limit",
        "0",
    )
    assert code != 0 and "at least 1" in out + err
    assert _triaged(repo) == []


def test_batch_refuses_a_zero_finding_string_before_recording(repo):
    _setup_two_gates(repo)
    zero = {"finding": "0", "verdict": "confirmed", "probe": "abc1234"}
    out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=[_entries()[0], zero])
    assert out.exit != OK
    assert _triaged(repo) == []


def test_cli_batch_from_stdin_reads_utf8(repo):
    import os
    import subprocess

    _setup_two_gates(repo)
    entries = _entries()
    entries[0]["probe"] = "fixed d1.py:5 na\u00efve in abc1234"
    env = {**os.environ, "PYTHONIOENCODING": "ascii", "LC_ALL": "C"}
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "ddflow",
            "--repo",
            str(repo),
            "review",
            "triage",
            "T1",
            "--gate",
            "rubber_duck",
            "--batch",
            "-",
        ],
        input=json.dumps(entries, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        env=env,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(_triaged(repo)) == 2


def test_batch_handles_a_non_ascii_digit_without_raising(repo):
    """isdigit accepts characters int does not: the validator must still return an Outcome."""
    _setup_two_gates(repo)
    entry = {"finding": "²", "verdict": "confirmed", "probe": "abc1234"}
    out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=[entry])
    assert out.exit != OK
    assert "²" in out.reason + out.data.get("text", "")


def test_batch_refuses_unicode_decimal_zero_before_recording(repo):
    """int accepts Unicode decimal zero: no ASCII-only escape from the missing-id refusal."""
    _setup_two_gates(repo)
    for identifier in ("\u0660", "\u0660" * 6):
        zero = {"finding": identifier, "verdict": "confirmed", "probe": "abc1234"}
        out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=[_entries()[0], zero])
        assert out.exit != OK
    assert _triaged(repo) == []


def test_batch_handles_a_decimal_string_above_the_int_limit(repo):
    """The numeric zero test must not int-convert an attacker-sized identifier."""
    _setup_two_gates(repo)
    entry = {"finding": "1" * 5000, "verdict": "confirmed", "probe": "abc1234"}
    out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=[entry])
    assert out.exit != OK


def test_cli_batch_accepts_a_text_stream_without_a_buffer(repo, monkeypatch):
    """A real in-process command keeps io.StringIO stdin support while bytes stay UTF-8."""
    import io
    from types import SimpleNamespace

    from ddflow.surfaces.commands.review import _triage_batch

    _setup_two_gates(repo)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_entries())))
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    args = SimpleNamespace(
        finding=None,
        refuted=False,
        confirmed=False,
        probe="",
        replace=False,
        batch="-",
        batch_limit=None,
        gate="rubber_duck",
    )
    context = SimpleNamespace(repo=repo, requested_agent="batch-test")
    assert _triage_batch(args, context, "T1") == OK
    assert len(_triaged(repo)) == 2


def test_batch_keeps_an_all_zero_digest_prefix(repo):
    """Six zeroes can name a hexadecimal digest; the missing-id guard is for short zeroes."""
    _setup_two_gates(repo)
    from ddflow.config import Config
    from ddflow.infra.log import EventLog
    from ddflow.services import gates as GD

    GD.record(
        EventLog(repo),
        Config.load(repo),
        "T1",
        "rubber_duck",
        "failed",
        reason="prefix fixture",
        evidence={
            "chunk_findings": [{"digest": "000000abcdef", "severity": "LOW", "title": "prefix"}]
        },
    )
    entry = {"finding": "000000", "verdict": "confirmed", "probe": "abc1234"}
    out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=[entry])
    assert out.exit == OK, out


def test_batch_refuses_a_hash_zero_before_recording(repo):
    """The resolver's optional # marker must not bypass the missing-id prevalidation."""
    _setup_two_gates(repo)
    zero = {"finding": "#0", "verdict": "confirmed", "probe": "abc1234"}
    out = api.triage_batch(repo, "T1", gate="rubber_duck", entries=[_entries()[0], zero])
    assert out.exit != OK
    assert _triaged(repo) == []
