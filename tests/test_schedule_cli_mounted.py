"""`ddflow schedule` is a command (Bf2ffe4a026, B-schedule-cli-not-registered).

`add_schedule_parser` was built for the human surface of `api.schedule` and imported only by tests,
so the CLI answered "'schedule' is not a command" while the docs and about 40 queue tasks assume it.
The parser is now mounted (`surfaces/parsers/schedule.py`), `jobs` is its alias, and `schedule due`
reads the periodic passes that are due over the existing cadence data."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

VERBS = ("list", "show", "search", "trigger", "due", "preview")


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


# -- schedule preview (SJ-time-spec): a read, and what every write echoes ------------------------------------


def test_preview_lists_the_next_five_in_the_zone_and_in_utc_with_the_or_warning(repo):
    pytest.importorskip("zoneinfo")
    code, out, err = run_cli(
        repo, "--json", "schedule", "preview", "cron", "0 9 1,15 * fri", "--tz", "Europe/Berlin"
    )
    assert code == 0, (out, err)
    rows = json.loads(out)
    assert len(rows) == 5 and all(r["utc"].endswith("Z") and "+0" in r["local"] for r in rows)
    code, text, _ = run_cli(
        repo, "schedule", "preview", "cron", "0 9 1,15 * fri", "--tz", "Europe/Berlin"
    )
    assert code == 0 and "EITHER" in text, "the OR semantics of both day fields is said"


def test_preview_refuses_text_outside_the_grammar_and_a_zone_the_host_lacks(repo):
    code, out, err = run_cli(repo, "schedule", "preview", "cron", "not a cron")
    assert code == 1 and "cron" in err + out
    code, out, err = run_cli(
        repo, "schedule", "preview", "calendar", "daily 09:00", "--tz", "Mars/Olympus"
    )
    assert code == 1 and "unavailable" in err + out, "a missing zone is unavailable, never UTC"


def test_a_write_echoes_the_next_fire_times_in_the_job_zone_and_utc(repo):
    pytest.importorskip("zoneinfo")
    from ddflow.api import schedule as A

    run_cli(repo, "init")
    spec = {
        "triggers": [{"kind": "time", "calendar": "weekly mon,thu 18:30"}],
        "tz": "Europe/Sofia",
        "action": {"kind": "note", "text": "x"},
    }
    out = A.schedule_define(repo, "echo", spec)
    assert out.exit == 0, out.reason
    fires = out.data["next_fires"]
    assert len(fires) == 5 and fires[0]["local"][11:16] == "18:30" and fires[0]["utc"].endswith("Z")
    changed = A.schedule_update(repo, "echo", {"triggers": [{"kind": "time", "cron": "0 8 * * *"}]})
    assert changed.exit == 0 and changed.data["next_fires"][0]["local"][11:16] == "08:00"
