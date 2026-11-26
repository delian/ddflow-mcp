"""SJ-when-wiring: the condition language (SJ-when-grammar) wired into the job definition, the echo of a
write and of `schedule preview`, and the tick, which decides BEFORE it claims an occurrence.

* a definition's `when` is text-compiled at definition time (`{expr = "..."}`, or the table form against
  the registered facts): a misspelt fact is refused with its column or its path;
* `schedule preview when "<condition>"`, `schedule add`/`edit` and `list`/`show` print the canonical text;
* a false condition fires nothing and records nothing (the occurrence stays due, so it fires once the
  condition holds); a condition that cannot be decided records `skipped` once per key and NEVER fires.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.api import schedule as A
from ddflow.config import Config
from ddflow.core import schedule_fields as CORE
from ddflow.core import schedule_fire as SF
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import jobfacts as JF
from ddflow.services import schedule as SV
from ddflow.services import schedule_tick as ST

NOTE = {"kind": "note", "text": "audit the queue"}


@pytest.fixture
def proj(repo: Path) -> Path:
    assert run_cli(repo, "init")[0] == 0
    return repo


@pytest.fixture
def runs():
    seen: list[str] = []

    def runner(ctx: ST.FireCtx) -> ST.FireResult:
        seen.append(ctx.key)
        return ST.FireResult(SF.RAN, "did it")

    ST.RUNNERS.register(runner, "note")
    yield seen
    ST.RUNNERS.unregister("note")


def define(repo: Path, when, jid: str = "audit") -> None:
    out = A.schedule_define(
        repo,
        jid,
        {"cadence": {"every_days": 1}, "action": NOTE, "misfire": "run_once", "when": when},
    )
    assert out.exit == 0, out.reason


def env_for(repo: Path, clk: FakeClock, **kw) -> ST.TickEnv:
    return ST.TickEnv(repo, Config.load(repo), EventLog(repo, "s1"), clk, **kw)


def clock_now() -> FakeClock:
    return FakeClock(wall=time.time() + 5)


def fires(repo: Path, job: str = "audit") -> list[dict]:
    return fold(EventLog(repo, "r").read_all(), strict=False).schedule_fires.get(job, [])


def count_events(repo: Path) -> int:
    return len(EventLog(repo, "r").read_all())


# -- definition time --------------------------------------------------------------------------------


def test_a_stored_expression_is_compiled_at_definition_time():
    job, errors = SV.build(
        "j", {"cadence": {"every_days": 1}, "when": {"expr": "facts.open_bugs >= 3"}}
    )
    assert errors == [] and job is not None
    assert job.when == {"expr": "facts.open_bugs >= 3"}


def test_a_misspelt_fact_is_refused_with_its_column_and_the_nearest_name():
    _, errors = SV.build(
        "j", {"cadence": {"every_days": 1}, "when": {"expr": "facts.open_bug >= 3"}}
    )
    assert errors and "open_bugs" in errors[0] and "column" in errors[0]


def test_the_table_form_is_checked_against_the_registered_facts_with_its_path():
    _, errors = SV.build(
        "j",
        {
            "cadence": {"every_days": 1},
            "when": {
                "all": [
                    {"fact": "main_red", "op": "==", "value": False},
                    {"fact": "nope", "op": ">", "value": 1},
                ]
            },
        },
    )
    assert errors and "when.all[1]" in " ".join(errors)


def test_the_pure_core_checks_the_expression_shape_without_the_catalog():
    errors: list[str] = []
    assert CORE.check_when({"expr": "facts.anything > 1"}, errors) == {"expr": "facts.anything > 1"}
    assert errors == []
    for bad in ({"expr": 3}, {"expr": ""}, {"expr": "x" * 600}, {"expr": "a", "all": []}):
        errors = []
        assert CORE.check_when(bad, errors) == {}
        assert errors, bad


# -- the echo ---------------------------------------------------------------------------------------


def test_preview_echoes_a_condition_as_it_was_understood():
    out = A.schedule_preview("when", "facts.main_red == false && facts.open_bugs >= 3")
    assert out.exit == 0, out.reason
    assert out.data["when"]["canonical"] == "facts.main_red == false and facts.open_bugs >= 3"
    assert out.data["when"]["facts"] == ["main_red", "open_bugs"]
    bad = A.schedule_preview("when", "facts.mian_red == false")
    assert bad.exit == 1
    assert "column 7" in bad.reason and "did you mean 'main_red'" in bad.reason


def test_define_update_list_and_show_carry_the_canonical_condition(proj):
    out = A.schedule_define(
        proj,
        "audit",
        {"cadence": {"every_days": 1}, "action": NOTE, "when": {"expr": "facts.open_bugs>=3"}},
    )
    assert out.exit == 0, out.reason
    assert out.data["when"]["canonical"] == "facts.open_bugs >= 3"
    up = A.schedule_update(proj, "audit", {"when": {"expr": "facts.queue_idle"}})
    assert up.exit == 0, up.reason
    assert up.data["when"]["canonical"] == "facts.queue_idle"
    assert A.schedule_show(proj, "audit").data["condition"] == "facts.queue_idle"
    rows = A.schedule_list(proj).data["rows"]
    assert [r["condition"] for r in rows if r["id"] == "audit"] == ["facts.queue_idle"]


def test_the_cli_previews_a_condition_and_shows_it(proj):
    code, out, err = run_cli(proj, "schedule", "preview", "when", "facts.open_bugs >= 3")
    assert code == 0, err
    assert "facts.open_bugs >= 3" in out
    define(proj, {"expr": "facts.open_bugs >= 3"})
    code, out, _ = run_cli(proj, "schedule", "show", "audit")
    assert code == 0 and "when      facts.open_bugs >= 3" in out


def test_the_cli_json_of_a_condition_preview_is_the_whole_echo(proj):
    code, out, err = run_cli(proj, "--json", "schedule", "preview", "when", "facts.open_bugs >= 3")
    assert code == 0, err
    body = json.loads(out)
    assert "facts.open_bugs >= 3" in json.dumps(body)
    assert "open_bugs" in json.dumps(body)


@pytest.mark.parametrize(
    "module",
    ["ddflow.services.schedule_tick", "ddflow.services.watches", "ddflow.services.jobfacts"],
)
def test_each_tick_module_imports_first_in_a_fresh_interpreter(module):
    """Pytest's collection order can mask an import cycle; a fresh interpreter cannot."""
    got = subprocess.run(
        [sys.executable, "-B", "-c", f"import {module}"], capture_output=True, text=True
    )
    assert got.returncode == 0, got.stderr[-600:]


def test_the_mcp_action_previews_a_condition_holding_equals_and_spaces(proj):
    from ddflow.surfaces.commands import schedule_args as SX

    out = SX.run_args(proj, ["preview", "when", "facts.open_bugs >= 3"], agent="a")
    assert out.exit == 0, out.reason
    assert out.data["when"]["canonical"] == "facts.open_bugs >= 3"
    split = SX.run_args(proj, ["preview", "when", "facts.open_bugs", ">=", "3"], agent="a")
    assert split.exit == 0 and split.data["when"]["canonical"] == "facts.open_bugs >= 3"
    timed = SX.run_args(proj, ["preview", "cron", "0 9 * * mon", "@count=2"], agent="a")
    assert timed.exit == 0 and len(timed.data["next_fires"]) == 2


def test_a_condition_that_no_longer_compiles_is_shown_with_its_problem(proj, monkeypatch):
    define(proj, {"expr": "facts.open_bugs == 0"})
    assert "open_bugs" in JF.FACTS
    monkeypatch.delitem(JF.FACTS.table, "open_bugs")
    row = A.schedule_show(proj, "audit").data
    assert row["condition"] == "facts.open_bugs == 0"
    assert "open_bugs" in row["condition_problem"]
    listed = next(r for r in A.schedule_list(proj).data["rows"] if r["id"] == "audit")
    assert listed["condition_problem"] == row["condition_problem"]


def test_the_stored_text_key_is_defined_once():
    from ddflow.core import jobwhen as JW
    from ddflow.services import jobwhen_grammar as G

    assert CORE.WHEN_EXPR == JW.EXPR_KEY == G.EXPR_KEY == "expr"
    root = Path(__file__).resolve().parents[1] / "ddflow"
    for rel in ("core/schedule_fields.py", "services/jobwhen_grammar.py"):
        tree = ast.parse((root / rel).read_text(encoding="utf-8"))
        again = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign | ast.AnnAssign)
            and isinstance(node.value, ast.Constant)
            and node.value.value == JW.EXPR_KEY
        ]
        assert not again, f"{rel} assigns the stored-text key literal again at line(s) {again}"


@pytest.mark.parametrize(
    "stored",
    [
        {"expr": "facts.nope > 1"},
        "facts.nope > 1",
        {"all": [{"fact": "nope", "op": ">", "value": 1}]},
        5,
    ],
)
def test_canonical_of_a_condition_that_does_not_compile_never_raises(stored):
    from ddflow.services import jobwhen_grammar as G

    text, problem = G.canonical_of(stored)
    assert problem and text


def test_the_preview_printer_hides_no_part_of_a_reply():
    from ddflow.surfaces.commands import schedule as CMD

    reply = {
        "when": {"canonical": "facts.queue_idle", "facts": ["queue_idle"], "nodes": 1, "depth": 1},
        "next_fires": [{"local": "2030-01-07T09:00+00:00", "utc": "2030-01-07T09:00Z"}],
        "warnings": ["a warning"],
    }
    lines = CMD._preview_lines(reply)
    assert lines[0] == "when: facts.queue_idle"
    assert any("2030-01-07T09:00Z" in x for x in lines) and "warning: a warning" in lines


def test_an_add_with_a_trigger_and_a_condition_echoes_both(proj):
    code, out, err = run_cli(
        proj,
        "schedule",
        "add",
        "weekly",
        "--cron",
        "30 4 * * mon",
        "--tz",
        "UTC",
        "--action",
        '{"kind":"note","text":"audit"}',
        "--set",
        'when={"expr":"facts.open_bugs >= 3"}',
    )
    assert code == 0, err
    assert out.count("  next: ") == 5  # the five fire times are still there
    assert "  when: facts.open_bugs >= 3" in out


# -- the tick ---------------------------------------------------------------------------------------


def test_a_true_condition_fires(proj, runs):
    define(proj, {"expr": "facts.open_bugs == 0"})
    rep = ST.run(env_for(proj, clock_now()))
    assert [r.state for r in rep.rows] == ["ran"]
    assert len(runs) == 1


def test_a_false_condition_fires_nothing_records_nothing_and_fires_once_it_holds(proj, runs):
    define(proj, {"expr": "facts.open_bugs >= 1"})
    clk = clock_now()
    before = count_events(proj)
    rep = ST.run(env_for(proj, clk))
    assert [r.state for r in rep.rows] == [ST.CONDITION_FALSE]
    assert not runs and not rep.wrote()
    assert count_events(proj) == before  # nothing claimed, nothing skipped: still due
    assert run_cli(proj, "bug", "found", "--summary", "a thing is broken", "--no-task")[0] == 0
    rep = ST.run(env_for(proj, clk))
    assert [r.state for r in rep.rows] == ["ran"] and len(runs) == 1


def _no_main(env, st, job, now):
    return JF.FactCtx(repo=env.repo, cfg=env.cfg, st=st, now=now, main=None, job=job)


def test_an_undecidable_condition_is_recorded_once_and_never_fires(proj, runs):
    define(proj, {"expr": "facts.main_red == false"})
    clk = clock_now()
    rep = ST.run(env_for(proj, clk, fact_ctx=_no_main))
    assert [r.state for r in rep.rows] == [SF.SKIPPED]
    assert "unavailable" in rep.rows[0].reason and "main" in rep.rows[0].reason
    assert not runs
    done = fires(proj)
    assert len(done) == 1 and done[0]["state"] == SF.SKIPPED
    again = ST.run(env_for(proj, clk, fact_ctx=_no_main))
    assert not again.rows and not runs and len(fires(proj)) == 1


def test_a_dry_run_decides_and_writes_nothing(proj, runs):
    define(proj, {"expr": "facts.main_red == false"})
    before = count_events(proj)
    rep = ST.run(env_for(proj, clock_now(), fact_ctx=_no_main, dry_run=True))
    assert [r.state for r in rep.rows] == [SF.SKIPPED]
    assert count_events(proj) == before and not runs


def test_a_stored_condition_that_no_longer_compiles_never_fires(proj, runs, monkeypatch):
    define(proj, {"expr": "facts.open_bugs == 0"})
    assert "open_bugs" in JF.FACTS  # the registry filled before one entry is taken away
    monkeypatch.delitem(JF.FACTS.table, "open_bugs")
    rep = ST.run(env_for(proj, clock_now()))
    assert [r.state for r in rep.rows] == [SF.SKIPPED]
    assert "unavailable" in rep.rows[0].reason
    assert not runs


def test_the_log_and_main_are_read_once_per_tick_however_many_jobs_have_a_condition(
    proj, runs, monkeypatch
):
    for jid in ("a", "b", "c"):
        define(
            proj,
            {"expr": "facts.main_red == false and (facts.idle_for_minutes >= 0 or true)"},
            jid=jid,
        )
    calls = {"main": 0}

    def main(_repo, _cfg, _st):
        calls["main"] += 1
        return type("Main", (), {"state": "green", "red": False})()

    monkeypatch.setattr(ST.MW, "current", main)
    event_reads = {"n": 0}

    class Counted(ST.SharedReads):
        def events(self):
            if self._events is None:
                event_reads["n"] += 1
            return super().events()

    monkeypatch.setattr(ST, "SharedReads", Counted)
    rep = ST.run(env_for(proj, clock_now()))
    assert sorted(r.job for r in rep.rows if r.state == "ran") == ["a", "b", "c"], [
        r.data() for r in rep.rows
    ]
    # main once for three jobs; the events come from the stage's own read, never a fresh one
    assert calls["main"] == 1 and event_reads["n"] == 0


def _log_reads_of_one_tick(repo: Path, monkeypatch) -> int:
    env = env_for(repo, clock_now())
    real, count = env.log.read_all, {"n": 0}

    def counted(*a, **k):
        count["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(env.log, "read_all", counted)
    rep = ST.run(env, stages=["jobs"])
    assert sorted(r.state for r in rep.rows) == ["ran", "ran"], [r.data() for r in rep.rows]
    return count["n"]


def test_an_event_reading_condition_adds_no_read_of_the_log(repo, monkeypatch, runs):
    plain = repo / "plain"
    gated = repo / "gated"
    for root in (plain, gated):
        root.mkdir()
        assert run_cli(root, "init")[0] == 0
    for jid in ("a", "b"):
        assert (
            A.schedule_define(
                plain, jid, {"cadence": {"every_days": 1}, "action": NOTE, "misfire": "run_once"}
            ).exit
            == 0
        )
        define(gated, {"expr": "facts.idle_for_minutes >= 0 or true"}, jid=jid)
    assert _log_reads_of_one_tick(gated, monkeypatch) == _log_reads_of_one_tick(plain, monkeypatch)


def test_a_manual_run_does_not_consult_the_condition(proj, runs):
    define(proj, {"expr": "facts.open_bugs >= 1"})
    st = fold(EventLog(proj, "r").read_all(), strict=False)
    env = env_for(proj, clock_now())
    defs = SV.definitions(proj, env.cfg, st)
    row = ST.fire_now(env, defs.jobs["audit"], st, defs, ST.RUNNERS["note"])
    assert row.state == SF.RAN and len(runs) == 1


def test_a_job_without_a_condition_reads_no_fact(proj, runs):
    out = A.schedule_define(
        proj, "audit", {"cadence": {"every_days": 1}, "action": NOTE, "misfire": "run_once"}
    )
    assert out.exit == 0

    def boom(*_a):
        raise AssertionError("no fact context for a job without a condition")

    rep = ST.run(env_for(proj, clock_now(), fact_ctx=boom))
    assert [r.state for r in rep.rows] == ["ran"]
