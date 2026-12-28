"""The guard tier: every cheap contract test runs in EVERY selected ci (GM-guard-tier).

The always-run list was hand-kept, and each red main added one test to it afterwards. The tier is
derived instead: a module that declares itself a guard (`ALWAYS = True`, `[ci].always_tests`) is in;
a module that reads a generated or shared file (the README, docs, templates, goldens, fixtures) and
is measured cheap joins by itself, in the order of its cost, until the tier's budget is used up.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from _cli_helpers import one_parser, run_cli, run_cli_here
from _templates import installed_project

from ddflow.config import Config
from ddflow.services import ci_scope as CS
from ddflow.services import identity as ID
from ddflow.services.ci import guards as GD
from ddflow.services.ci import tree_guards as TG
from ddflow.services.testselect import Selection

ROOT = Path(__file__).resolve().parents[1]


def _write(tmp: Path, rel: str, text: str) -> str:
    path = tmp / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return rel


def _reader(tmp: Path, name: str, shared: str = "docs/guide/x.md") -> str:
    return _write(
        tmp,
        f"tests/{name}.py",
        f"from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
        f'def test_a():\n    (ROOT / "{shared}").read_text()\n',
    )


def _times(tmp: Path, per_test: dict[str, float]) -> None:
    """A durations store: ``{"tests/test_x.py": seconds of its one test}``."""
    tests, files = {}, {}
    for path, s in per_test.items():
        module = path.removesuffix(".py").replace("/", ".")
        tests[f"{module}.test_a"] = {"s": [s], "at": 1}
        files[path] = {"s": [s], "at": 1}
    store = tmp / ".ddflow" / "local" / "durations.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(
        json.dumps({"schema": "durations@1", "run": 1, "tests": tests, "files": files})
    )


def _cfg(**ci) -> Config:
    cfg = Config()
    cfg.ci.always_tests = []
    for key, value in ci.items():
        setattr(cfg.ci, key, value)
    return cfg


# ---- what joins -----------------------------------------------------------------------------


def test_a_new_module_declaring_always_joins_with_no_list_edit(tmp_path):
    marked = _write(tmp_path, "tests/test_new_guard.py", "ALWAYS = True\ndef test_a():\n    pass\n")
    _write(tmp_path, "tests/test_other.py", "def test_b():\n    pass\n")
    got = GD.tier(_cfg(), tmp_path)
    assert [g.path for g in got.guards] == [marked]
    assert got.guards[0].why == "declares ALWAYS = True"


def test_a_cheap_module_that_reads_a_shared_file_joins_by_itself(tmp_path):
    reader = _reader(tmp_path, "test_reads_the_guide")
    _write(tmp_path, "tests/test_plain.py", "def test_b():\n    pass\n")
    _times(tmp_path, {reader: 0.2, "tests/test_plain.py": 0.1})
    got = GD.tier(_cfg(), tmp_path)
    assert [g.path for g in got.guards] == [reader]
    assert got.guards[0].why.startswith("reads docs/guide/x.md")


def test_a_module_that_reads_no_shared_file_never_joins_however_cheap(tmp_path):
    plain = _reader(tmp_path, "test_reads_a_source_file", shared="ddflow/api/x.py")
    _times(tmp_path, {plain: 0.01})
    assert GD.tier(_cfg(), tmp_path).guards == []


def test_an_unmeasured_module_never_joins_a_missing_time_is_not_a_zero(tmp_path):
    _reader(tmp_path, "test_never_measured")
    assert GD.tier(_cfg(), tmp_path).guards == []


def test_a_module_with_a_test_over_the_per_test_cap_is_left_out_with_the_message(tmp_path):
    slow = _reader(tmp_path, "test_slow_reader")
    _times(tmp_path, {slow: 3.0})
    got = GD.tier(_cfg(), tmp_path)
    assert got.guards == []
    assert [(p, m) for p, m in got.left_out if p == slow] == [
        (slow, "a test takes 3.0 s, over [ci].guard_test_max_s = 1.0: it belongs to the slow tier")
    ]


def test_the_auto_joiners_stop_at_the_budget_cheapest_first_and_say_what_is_over(tmp_path):
    cheap = _reader(tmp_path, "test_cheap")
    mid = _reader(tmp_path, "test_mid")
    dear = _reader(tmp_path, "test_dear")
    _times(tmp_path, {cheap: 0.2, mid: 0.5, dear: 0.9})
    got = GD.tier(_cfg(guard_budget_s=1), tmp_path)
    assert [g.path for g in got.guards] == [cheap, mid]
    assert got.left_out == [(dear, "over the tier budget ([ci].guard_budget_s = 1 s)")]
    assert GD.tier(_cfg(guard_budget_s=0), tmp_path).guards == []  # 0: declared guards only


def test_a_marked_module_costing_more_than_the_whole_budget_is_excluded_with_a_message(tmp_path):
    big = _write(tmp_path, "tests/test_big.py", "ALWAYS = True\ndef test_a():\n    pass\n")
    small = _write(tmp_path, "tests/test_small.py", "ALWAYS = True\ndef test_a():\n    pass\n")
    _times(tmp_path, {big: 500.0, small: 1.0})
    got = GD.tier(_cfg(guard_budget_s=100), tmp_path)
    assert [g.path for g in got.guards] == [small]
    assert got.left_out == [
        (big, "500 s on its own is over the tier budget ([ci].guard_budget_s = 100 s): slow tier")
    ]


def test_declared_guards_using_the_whole_budget_leave_one_message_not_one_per_candidate(tmp_path):
    marked = _write(tmp_path, "tests/test_marked.py", "ALWAYS = True\ndef test_a():\n    pass\n")
    readers = [_reader(tmp_path, f"test_reads_{i}") for i in range(3)]
    _times(tmp_path, {marked: 50.0, **dict.fromkeys(readers, 0.1)})
    got = GD.tier(_cfg(guard_budget_s=50), tmp_path)
    assert [g.path for g in got.guards] == [marked]
    assert [p for p, _ in got.left_out] == ["(automatic joiners)"]


def test_a_declared_guard_that_is_a_tree_guard_is_not_charged_to_the_tier_budget(tmp_path):
    """A tree guard runs in its own stage, held to no budget (ci_scope runs it once); declaring it
    ALWAYS too still charged its cost to the tier budget (B-guard-tier-budget-1331)."""
    both = _write(tmp_path, "tests/test_both.py", "ALWAYS = True\ndef test_a():\n    pass\n")
    plain = _write(tmp_path, "tests/test_plain.py", "ALWAYS = True\ndef test_a():\n    pass\n")
    _times(tmp_path, {both: 500.0, plain: 5.0})
    got = GD.tier(_cfg(guard_budget_s=100), tmp_path, tree_files=[both])
    assert [g.path for g in got.guards] == [plain] and got.serial_s == 5.0
    assert got.left_out == [] and both not in got.unmeasured


def test_the_cost_is_the_median_of_the_recorded_runs_one_spike_does_not_inflate_it(tmp_path):
    reader = _reader(tmp_path, "test_reader")
    store = tmp_path / ".ddflow" / "local" / "durations.json"
    store.parent.mkdir(parents=True)
    module = reader.removesuffix(".py").replace("/", ".")
    store.write_text(
        json.dumps(
            {
                "schema": "durations@1",
                "run": 3,
                "tests": {f"{module}.test_a": {"s": [0.2, 4.0, 0.3], "at": 3}},
                "files": {reader: {"s": [0.2, 4.0, 0.3], "at": 3}},
            }
        )
    )
    got = GD.tier(_cfg(), tmp_path)
    assert [g.path for g in got.guards] == [reader] and got.serial_s == 0.3


def test_a_declared_guard_no_run_measured_is_named_unmeasured_and_listed(tmp_path):
    fresh = _write(tmp_path, "tests/test_fresh.py", "ALWAYS = True\ndef test_a():\n    pass\n")
    got = GD.tier(_cfg(), tmp_path)
    assert got.unmeasured == [fresh] and not got.measured
    assert any("unmeasured (1)" in line and fresh in line for line in GD.listing(got))


def test_the_tier_totals_what_it_measured(tmp_path):
    reader = _reader(tmp_path, "test_reader")
    marked = _write(tmp_path, "tests/test_marked.py", "ALWAYS = True\ndef test_a():\n    pass\n")
    _times(tmp_path, {reader: 0.5, marked: 0.25})
    got = GD.tier(_cfg(), tmp_path)
    assert got.serial_s == 0.75 and got.budget_s == Config().ci.guard_budget_s


# ---- the selected ci takes the tier ---------------------------------------------------------


def test_a_new_guard_module_is_selected_for_a_change_to_an_unrelated_file(tmp_path, monkeypatch):
    _write(
        tmp_path,
        ".pre-commit-config.yaml",
        "repos:\n- repo: local\n  hooks:\n  - id: tests\n    entry: pytest -q tests/\n",
    )
    marked = _write(tmp_path, "tests/test_new_guard.py", "ALWAYS = True\ndef test_a():\n    pass\n")
    _write(tmp_path, "tests/test_other.py", "def test_b():\n    pass\n")
    _write(tmp_path, "docs/unrelated.md", "x\n")
    monkeypatch.setattr(CS, "changed_files", lambda tree, base: ["docs/unrelated.md"])
    monkeypatch.setattr(
        CS, "select", lambda tree, base, **kw: Selection(base, ["docs/unrelated.md"])
    )
    cfg = _cfg()
    cfg.ci.command = ""
    plan = CS.plan(cfg, tmp_path, "main", requested="selected", tier=GD.tier(cfg, tmp_path))
    assert plan.scope == "selected" and plan.always == [marked]
    assert plan.evidence()["guard_tier"]["guards"] == 1


# ---- this repository ------------------------------------------------------------------------


def test_the_repository_tier_has_every_declared_guard_and_reports_its_cost():
    got = GD.tier(Config(), ROOT, repo=ROOT)
    declared = set(CS.always_tests(Config(), ROOT)) - set(TG.files(Config(), ROOT))
    assert declared - {p for p, _ in got.left_out} <= {g.path for g in got.guards}
    assert all(g.path.startswith("tests/") for g in got.guards)


def _durations_home() -> Path:
    """The checkout whose `.ddflow/local/durations.json` has the measurements: this tree, else
    the primary checkout a linked worktree belongs to."""
    if (ROOT / ".ddflow" / "local" / "durations.json").is_file():
        return ROOT
    common = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "--git-common-dir"], capture_output=True, text=True
    )
    home = Path(common.stdout.strip()).resolve().parent if common.returncode == 0 else ROOT
    return home if (home / ".ddflow" / "local" / "durations.json").is_file() else ROOT


def test_the_over_budget_failure_text_is_the_same_whatever_the_run_measured(tmp_path):
    """The baseline comparator keys a failure by its text: a message carrying this run's seconds,
    or the modules ranked by them, made main's old red read as a new offender on every run
    (B-guard-tier-budget-1331). More modules than MOVE_SHOWN, and the ranking swaps."""
    names = [_write(tmp_path, f"tests/test_g{n}.py", "ALWAYS = True\n") for n in range(8)]
    texts = set()
    for order in (names, names[::-1]):
        _times(tmp_path, {p: 100.0 + 10.0 * i for i, p in enumerate(order)})
        got = GD.tier(_cfg(guard_budget_s=500), tmp_path)
        assert got.serial_s > 500
        texts.add(GD.move_advice(got, timings=False))
    assert len(texts) == 1, texts
    assert "[ci].guard_budget_s = 500" in next(iter(texts))


def _judge_budget(got: GD.Tier, declared: set[str]) -> None:
    """Fail when the declared guards measured so far are over the budget; skip, naming them, while
    any has no time yet: that is nothing measured, never a guard that costs nothing."""
    spent = sum(g.seconds or 0.0 for g in got.guards if g.path in declared)
    if spent > got.budget_s:
        pytest.fail(GD.move_advice(got, timings=False), pytrace=False)
    if untimed := sorted(declared.intersection(got.unmeasured)):
        pytest.skip(f"no run has timed these declared guards yet: {', '.join(untimed)}")


@pytest.mark.parametrize(
    ("times", "outcome"),
    [
        ({"a": 40.0, "b": 50.0}, "passed"),
        ({"a": 40.0}, "skipped"),
        ({}, "skipped"),
        ({"a": 90.0, "b": 50.0}, "failed"),
        ({"a": 60.0, "c": 70.0}, "failed"),
    ],
    ids=["all timed", "one untimed", "none timed", "over", "over with one untimed"],
)
def test_a_declared_guard_nobody_timed_never_reads_as_within_the_budget(tmp_path, times, outcome):
    """It counted as nothing while any other guard was measured (Bbfa0913ba4)."""
    names = {n: _write(tmp_path, f"tests/test_{n}.py", "ALWAYS = True\n") for n in "abc"}
    if outcome != "failed":
        (tmp_path / names.pop("c")).unlink()
    _times(tmp_path, {names[n]: s for n, s in times.items()})
    got, said = GD.tier(_cfg(guard_budget_s=100), tmp_path), "passed"
    try:
        _judge_budget(got, set(names.values()))
    except pytest.skip.Exception as exc:
        said = "skipped"
        assert all((path in str(exc)) is (n not in times) for n, path in names.items()), exc
    except pytest.fail.Exception:
        said = "failed"
    assert said == outcome


@pytest.mark.reads_shared_timings
def test_the_declared_tier_is_under_its_budget_or_names_what_to_move():
    """Fails when the DECLARED tier outgrows `[ci].guard_budget_s` on this machine's measured
    durations, and names the modules to move to the slow tier. Skipped while a declared guard was
    never measured (a fresh clone has no durations store): a missing time is not a pass."""
    got = GD.tier(Config(), ROOT, repo=_durations_home())
    _judge_budget(got, set(CS.always_tests(Config(), ROOT)) - set(TG.files(Config(), ROOT)))


# ---- the dearest guards stay cheap (Bae3366fc63) --------------------------------------------


def test_the_flag_parity_guard_starts_no_process_per_command(monkeypatch):
    """One interpreter per command was 330 serial s of the tier: the help is read in process."""
    import test_mcp_parity as parity

    def no_process(*args, **kwargs):
        raise AssertionError(f"the flag ratchet started a process: {args[0]}")

    monkeypatch.setattr(subprocess, "Popen", no_process)
    assert {"--title", "--globs", "--needs"} <= parity._cli_flags(["task", "add"])


def test_the_wire_guard_builds_its_repository_once_and_copies_it(tmp_path, monkeypatch):
    """Eight CLI starts of the same setup per wire case were most of the tier's cost."""
    import test_api_layer_wire as wire

    built: list[tuple[str, ...]] = []

    def run(repo, *argv, **kwargs):
        built.append(argv)
        (repo / ".ddflow").mkdir(exist_ok=True)
        (repo / ".ddflow" / f"step{len(built)}").write_text(argv[0], encoding="utf-8")
        return 0, "", ""

    monkeypatch.setattr(wire, "run_cli", run)
    template = tmp_path / "template"
    first, second = tmp_path / "a" / "proj", tmp_path / "b" / "proj"
    for repo in (first, second):
        repo.mkdir(parents=True)
        wire._seeded_repo(repo, template)
    steps = len(built)
    assert steps and ("init",) == built[0], built
    assert sum(1 for argv in built if argv == ("init",)) == 1, "the second case seeded again"
    names = sorted(p.name for p in (second / ".ddflow").iterdir())
    assert names == sorted(p.name for p in (first / ".ddflow").iterdir()) and len(names) == steps


# ---- the same answers without a process per command (Bc3fb3813e5) ----------------------------


@pytest.mark.parametrize(
    "words",
    [
        ("next",),
        ("--json", "status"),
        ("show", "nosuch"),
        ("task", "add", "T1"),  # argparse's own refusal
        ("nosuchcommand",),
        ("--json", "bug", "found", "--summary", "s", "--no-task"),
        ("session", "prompt"),  # reads stdin
        ("help", "nosuchtopic"),
    ],
    ids=" ".join,
)
def test_a_command_run_here_answers_as_one_in_its_own_process(tmp_path, words):
    """The dearest guards were cut by running their commands in process: only while it is the same."""

    def answer(run, name):
        proj = tmp_path / name / "proj"
        installed_project(proj)
        code, *said = run(proj, *words, agent="a1")
        # only what differs between any two runs is masked: a new bug's id and the time of day
        ids_and_times = r"\bB[0-9a-f]{10}\b|\d{4}-\d\d-\d\dT[\d:.]+Z?"
        return code, *(re.sub(ids_and_times, "<n>", s.replace(str(proj), "<proj>")) for s in said)

    assert answer(run_cli_here, "here") == answer(run_cli, "own")


@pytest.mark.parametrize(
    "words", [("next",), ("session", "prompt"), ("nosuchcommand",)], ids=" ".join
)
def test_a_command_run_here_leaves_nothing_of_itself_behind(repo, words):
    def around():
        streams = (sys.stdin, sys.stdout, sys.stderr)
        return Path.cwd(), streams, dict(os.environ), ID._CLI_ASKED.get()

    installed_project(repo)
    before = around()
    run_cli_here(repo, *words, agent="somebody")
    assert before == around()
    assert ID.agent_marker() == "", "the next test is a person's"


@pytest.mark.parametrize(
    "module", ["test_uc_surf_setup_ops_transcript", "test_uc_surf_loop_transcript"]
)
def test_a_transcript_builds_the_parser_once(module):
    """Half of each transcript's time was the same parser, built for each of its 168 commands."""
    text = (ROOT / "tests" / f"{module}.py").read_text("utf-8")
    assert text.count("one_parser(monkeypatch)") == 1


def test_one_parser_is_built_once_and_only_for_the_test(repo, monkeypatch):
    from ddflow.surfaces import cli

    built, real = [], cli.build_parser
    monkeypatch.setattr(cli, "build_parser", lambda: built.append(1) or real())
    with monkeypatch.context() as m:
        one_parser(m)
        for _ in range(3):
            with pytest.raises(SystemExit):
                cli.main(["--repo", str(repo), "nosuchcommand"])
    assert len(built) == 1


def test_help_does_not_read_the_log(repo, monkeypatch):
    """`ddflow help` read a whole event log to name a caller it never asks about: 18 s on ours."""
    from ddflow.infra.log import EventLog

    installed_project(repo)
    monkeypatch.setattr(EventLog, "read_all", lambda *a, **k: pytest.fail("help read the log"))
    code, out, _err = run_cli_here(repo, "help", "verify")
    assert code == 0 and "A `done` mark is a claim" in out
