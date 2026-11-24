"""`ddflow schedule` is a command (Bf2ffe4a026, B-schedule-cli-not-registered).

`add_schedule_parser` was built for the human surface of `api.schedule` and imported only by tests,
so the CLI answered "'schedule' is not a command" while the docs and about 40 queue tasks assume it.
The parser is now mounted (`surfaces/parsers/schedule.py`), `jobs` is its alias, and `schedule due`
reads the periodic passes that are due over the existing cadence data."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

VERBS = ("list", "show", "search", "trigger", "due")


def test_schedule_help_exits_zero_and_lists_the_verbs(repo):
    """Fails on the unfixed code: `schedule` is not a command (exit 2, invalid choice)."""
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "schedule", "--help")
    assert code == 0, (out, err)
    for verb in VERBS:
        assert verb in out, (verb, out)


def test_jobs_is_an_alias_of_schedule(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "jobs", "--help")
    assert code == 0, (out, err)
    for verb in VERBS:
        assert verb in out, (verb, out)


def test_schedule_list_reaches_the_api(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "schedule", "list")
    assert code in (0, 2), (code, out, err)  # 2: nothing defined yet; never "not a command"
    assert "not a command" not in err and "invalid choice" not in err, err


def test_schedule_due_json_lists_the_due_passes(repo):
    """`due` is the cadence data under the schedule name: a pass never run is due."""
    run_cli(repo, "init")
    assert run_cli(repo, "config", "cadence.every_days", '["weekly_probe=7"]')[0] == 0
    code, out, err = run_cli(repo, "--json", "schedule", "due")
    assert code == 0, (out, err)
    names = [d["cadence"] for d in json.loads(out)]
    assert "weekly_probe" in names, out


def test_schedule_due_says_so_when_nothing_is_due(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "schedule", "due")
    assert code in (0, 2), (out, err)
    assert "not a command" not in err


def test_trigger_evaluate_is_reachable(repo):
    """Fails on the unfixed code: nothing could call `api.schedule.trigger_evaluate`."""
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "schedule", "trigger", "evaluate", "--dry-run")
    assert code in (0, 2), (code, out, err)
    assert "not a command" not in err and "invalid choice" not in err, err
