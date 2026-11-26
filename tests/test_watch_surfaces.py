"""P-schedule.watch-surfaces: the verbs that list and check watches, the MCP action, the prompt example and
the doctor note for a watch that has been silent for N reads.

The verb lives under `ddflow schedule watch list|check [ID] [--dry-run]`, beside `schedule trigger`: a watch
is a stage of the schedule tick, and `ddflow watch` is the wait command. The MCP twin is the existing
schedule action (`ddflow_task action=schedule args=["watch", ...]`), so no new tool or action is added."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import watches as AW
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import schedule_doctor as SD
from ddflow.surfaces.commands import schedule_args as SX
from ddflow.surfaces.declared import schedule_words as WORDS

NOW = 1_800_000_000.0


@pytest.fixture
def proj(repo: Path) -> Path:
    assert run_cli(repo, "init")[0] == 0
    return repo


def define(repo: Path, wid: str = "ver", path: str = "VERSION", **extra) -> None:
    d = repo / ".ddflow" / "watches"
    d.mkdir(parents=True, exist_ok=True)
    lines = [f"{k} = {json.dumps(v)}" for k, v in {"interval_s": 3600, **extra}.items()]
    (d / f"{wid}.toml").write_text(
        "\n".join(lines) + f'\n[source]\nkind = "file"\npath = "{path}"\n', encoding="utf-8"
    )


def state(repo: Path):
    return fold(EventLog(repo, "r").read_all(), strict=False)


# -- list ---------------------------------------------------------------------------------------------


def test_list_says_nothing_when_there_is_no_watch(proj):
    out = AW.watch_list(proj)
    assert out.exit == 2 and out.data["rows"] == []


def test_list_shows_each_watch_with_what_it_last_saw(proj):
    define(proj)
    define(proj, "off", enabled=False)
    (proj / "VERSION").write_text("1.0.0\n")
    assert AW.watch_check(proj, "ver", now=NOW).exit == 0
    out = AW.watch_list(proj)
    assert out.exit == 0
    rows = {r["id"]: r for r in out.data["rows"]}
    assert set(rows) == {"ver", "off"}
    assert rows["ver"]["value"] == "1.0.0" and rows["ver"]["failures"] == 0
    assert rows["ver"]["source"] == "file VERSION" and rows["ver"]["enabled"] is True
    assert rows["ver"]["next_read"]  # the throttle says when it is read again
    assert rows["off"]["enabled"] is False and rows["off"]["value"] is None


def test_a_broken_watch_file_is_reported_not_hidden(proj):
    define(proj)
    (proj / ".ddflow" / "watches" / "bad.toml").write_text('surprise = 1\n[source]\nkind = "ftp"\n')
    out = AW.watch_list(proj)
    assert [r["id"] for r in out.data["rows"]] == ["ver"]
    assert any("bad" in e for e in out.data["errors"])


# -- check --------------------------------------------------------------------------------------------


def test_check_reads_one_watch_now_whatever_its_throttle(proj):
    define(proj)
    (proj / "VERSION").write_text("1.0.0\n")
    first = AW.watch_check(proj, "ver", now=NOW)
    assert [r["state"] for r in first.data["results"]] == ["baseline"]
    (proj / "VERSION").write_text("1.1.0\n")
    again = AW.watch_check(proj, "ver", now=NOW + 1)  # inside interval_s: an explicit check reads
    (res,) = again.data["results"]
    assert res["state"] == "changed" and res["item"].startswith("watch-ver-")
    assert res["item"] in state(proj).items


def test_check_without_an_id_reads_every_enabled_watch_within_the_per_tick_cap(proj):
    for wid in ("a", "b", "c"):
        define(proj, wid)
    define(proj, "off", enabled=False)
    (proj / "VERSION").write_text("1\n")
    out = AW.watch_check(proj, now=NOW)
    assert sorted(r["watch"] for r in out.data["results"]) == ["a", "b", "c"]
    assert run_cli(proj, "config", "--set", "watch.max_per_tick", "1")[0] == 0
    capped = AW.watch_check(proj, now=NOW + 1)
    assert len(capped.data["results"]) == 1 and capped.data["stopped"]


def test_a_dry_run_check_reads_and_writes_nothing(proj):
    define(proj)
    (proj / "VERSION").write_text("1.0.0\n")
    before = len(EventLog(proj, "r").read_all())
    out = AW.watch_check(proj, "ver", dry_run=True, now=NOW)
    assert [r["state"] for r in out.data["results"]] == ["would-read"]
    assert len(EventLog(proj, "r").read_all()) == before


def test_checking_a_watch_whose_file_cannot_be_loaded_says_so_and_exits_2(proj):
    define(proj)
    (proj / ".ddflow" / "watches" / "bad.toml").write_text('[source]\nkind = "ftp"\n')
    out = AW.watch_check(proj, "bad", now=NOW)
    assert out.exit == 2 and "cannot be loaded" in out.reason and "bad.toml" in out.reason
    code, text, _ = run_cli(proj, "schedule", "watch", "check", "bad")
    assert code == 2 and "cannot be loaded" in text


def test_checking_an_unknown_watch_fails_and_names_the_known_ones(proj):
    define(proj)
    out = AW.watch_check(proj, "nope", now=NOW)
    assert out.exit == 1 and "ver" in out.reason


# -- the surfaces ---------------------------------------------------------------------------------------


def test_the_cli_lists_and_checks_under_schedule_watch(proj):
    define(proj)
    (proj / "VERSION").write_text("2.0\n")
    code, out, err = run_cli(proj, "schedule", "watch", "check", "ver")
    assert code == 0, err
    assert "baseline" in out and "ver" in out
    code, out, err = run_cli(proj, "schedule", "watch", "list")
    assert code == 0, err
    assert "ver" in out and "2.0" in out
    code, out, _ = run_cli(proj, "--json", "schedule", "watch", "list")
    assert code == 0 and json.loads(out)["rows"][0]["id"] == "ver"


def test_the_json_keeps_errors_and_why_a_check_stopped(proj):
    define(proj, "a")
    define(proj, "b")
    (proj / ".ddflow" / "watches" / "bad.toml").write_text('[source]\nkind = "ftp"\n')
    (proj / "VERSION").write_text("1\n")
    assert run_cli(proj, "config", "--set", "watch.max_per_tick", "1")[0] == 0
    code, out, _ = run_cli(proj, "--json", "schedule", "watch", "check")
    body = json.loads(out)
    assert code == 0 and len(body["results"]) == 1 and body["stopped"]
    assert any("bad" in e for e in body["errors"])
    code, out, _ = run_cli(proj, "--json", "schedule", "watch", "list")
    assert any("bad" in e for e in json.loads(out)["errors"])


def test_a_read_that_could_not_be_made_or_a_cap_of_zero_is_not_a_success(proj):
    define(proj, path="MISSING")
    out = AW.watch_check(proj, "ver", now=NOW)
    assert out.exit == 2 and out.data["results"][0]["state"] == "unavailable"
    code, text, _ = run_cli(proj, "schedule", "watch", "check", "ver")
    assert code == 2 and "unavailable" in text
    (proj / "MISSING").write_text("1\n")
    assert run_cli(proj, "config", "--set", "watch.max_per_tick", "0")[0] == 0
    capped = AW.watch_check(proj, "ver", now=NOW + 1)
    assert capped.exit == 2 and capped.data["results"] == [] and capped.data["stopped"]


def test_the_mcp_action_is_the_schedule_action_with_the_same_verbs(proj):
    assert "watch" in WORDS.VERBS
    assert ("watch", "list") in WORDS.LEAVES and ("watch", "check") in WORDS.LEAVES
    define(proj)
    (proj / "VERSION").write_text("3\n")
    out = SX.run_args(proj, ["watch", "check", "ver", "@dry_run=true"], agent="a")
    assert out.exit == 0 and out.data["results"][0]["state"] == "would-read"
    listed = SX.run_args(proj, ["watch", "list"], agent="a")
    assert listed.exit == 0 and listed.data["rows"][0]["id"] == "ver"


def test_the_help_prompt_shows_the_watch_verbs():
    text = (
        Path(__file__).resolve().parents[1] / "ddflow/templates/prompts/help/schedule.md"
    ).read_text(encoding="utf-8")
    assert "ddflow schedule watch list" in text and "ddflow schedule watch check" in text
    assert '["watch","check"' in text  # the MCP example


# -- the doctor -------------------------------------------------------------------------------------------


def _silent(proj: Path, reads: int) -> None:
    define(proj, path="MISSING")
    for i in range(reads):
        got = AW.watch_check(proj, "ver", now=NOW + i)
        assert got.exit == 2 and got.data["results"][0]["state"] == "unavailable"


def test_a_watch_silent_for_n_reads_is_a_doctor_note_with_owner_next_call_and_key(proj):
    _silent(proj, 3)
    cfg = Config.load(proj)
    assert cfg.watch.silent_after_reads == 3
    found = [f for f in SD.findings(proj, cfg, state(proj), NOW + 10) if f.code == "watch-silent"]
    assert len(found) == 1
    f = found[0]
    assert f.job == "ver" and f.severity == SD.NOTE
    assert f.owner and f.next_call == "ddflow schedule watch check ver"
    assert f.key.startswith("schedule:watch-silent:ver")
    assert "3 read" in f.detail
    _problems, notes = SD.doctor_findings(proj, cfg, state(proj), NOW + 10)
    assert any("watch-silent" in n for n in notes)


def test_fewer_reads_than_the_knob_or_the_knob_at_zero_say_nothing(proj):
    _silent(proj, 2)
    cfg = Config.load(proj)
    assert not [f for f in SD.findings(proj, cfg, state(proj), NOW) if f.code == "watch-silent"]
    AW.watch_check(proj, "ver", now=NOW + 5)
    cfg.watch.silent_after_reads = 0
    assert not [f for f in SD.findings(proj, cfg, state(proj), NOW) if f.code == "watch-silent"]


def test_the_key_is_stable_for_one_silence_and_new_after_a_recovery(proj):
    _silent(proj, 3)
    cfg = Config.load(proj)

    def key():
        got = [f for f in SD.findings(proj, cfg, state(proj), NOW) if f.code == "watch-silent"]
        return got[0].key if got else ""

    first = key()
    AW.watch_check(proj, "ver", now=NOW + 20)
    assert key() == first  # a fourth silent read is the same fault
    (proj / "MISSING").write_text("1\n")
    AW.watch_check(proj, "ver", now=NOW + 30)
    assert key() == ""  # recovered
    (proj / "MISSING").unlink()
    for i in range(3):
        AW.watch_check(proj, "ver", now=NOW + 40 + i)
    assert key() and key() != first  # a new silence is a new fault
    detail = next(f for f in SD.findings(proj, cfg, state(proj), NOW) if f.code == "watch-silent")
    assert "never" not in detail.detail  # the row's `now` is the last GOOD read (set only on ok)
