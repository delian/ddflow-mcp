"""Main as a first-class state: green | red | unknown (DX-main-red-state).

The state is derived, never stored: from the post-merge `ci.result` events, the recorded
whole-suite baselines (`baseline_store`) and the bugs filed from them. Known-red ids are the
earlier record's failures; a red main needs a NEW id or a failed post-merge check.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace

from conftest import run_cli
from helpers import git as _git
from helpers import state as _state

from ddflow.api import main_state as MS
from ddflow.config import Config
from ddflow.core.model import State
from ddflow.core.records import Bug, Item
from ddflow.services import baseline_store as BS
from ddflow.services import ci as CI
from ddflow.services import mainwatch as MW

CMD = "pytest -q"
LM = importlib.import_module("ddflow.api.lifecycle.merge_mainred")


def _proof_ready(monkeypatch) -> None:
    monkeypatch.setattr(LM, "_source_checkout", lambda *args, **kwargs: True)
    monkeypatch.setattr(LM.W, "git", lambda *args, **kwargs: SimpleNamespace(ok=True))
    monkeypatch.setattr(
        LM.TS, "_listed", lambda *args, **kwargs: ["components/a.py", "tests/test_red.py"]
    )
    monkeypatch.setattr(LM, "_dynamic_execution", lambda *args, **kwargs: False)
    monkeypatch.setattr(LM, "_import_reach", lambda *args, **kwargs: set())


def _shas(n: int) -> list[str]:
    return [f"{i:040x}" for i in range(1, n + 1)]


def _loader(records: dict[str, dict[str, str]], *, incomplete: tuple[str, ...] = ()):
    def load(sha: str):
        if sha not in records:
            return None
        return BS.Baseline(sha, sha not in incomplete, 1.0, dict(records[sha]), True)

    return load


def _eval(st: State, cfg: Config, history: list[str], records, **kw) -> MW.MainState:
    return MW.evaluate(
        st, cfg, head=history[0], history=history, load=_loader(records, **kw), branch="main"
    )


def _bad(sha: str, *checks: str, at: str = "2026-11-22T10:00:00+00:00", subject: str = "T1"):
    return {
        "stage": "merge", "ok": False, "status": "failed", "sha": sha, "at": at,
        "subject": subject, "checks": [{"id": c, "ok": False, "detail": ""} for c in checks],
    }  # fmt: skip


def _good(sha: str, at: str = "2026-11-22T09:00:00+00:00"):
    return {
        "stage": "merge", "ok": True, "status": "passed", "sha": sha, "at": at,
        "subject": "T0", "checks": [],
    }  # fmt: skip


def _legacy_bad(sha: str, *checks: str, **kw) -> dict:
    """A failed result from legacy history with no commit attribution, explicitly so."""
    return {**_bad(sha, *checks, **kw), "sha": ""}


def _legacy_good(sha: str) -> dict:
    """A passed result from legacy history with no commit attribution, explicitly so."""
    return {**_good(sha), "sha": ""}


# ---- the suite evidence: known-red against new --------------------------------------------


def test_a_new_failing_id_is_red_and_the_known_red_ones_are_named_apart() -> None:
    h = _shas(4)  # newest first: h[0] is main's head
    records = {h[0]: {"t::a": "x", "t::new": "y"}, h[2]: {"t::a": "x"}}
    got = _eval(State(), Config(), h, records)
    assert got.state == MW.RED
    assert got.known_red == ("t::a",) and got.new == ("t::new",)
    assert got.record == h[0] and got.reference == h[2]


def test_only_known_red_ids_leave_main_green_and_listed() -> None:
    h = _shas(3)
    records = {h[0]: {"t::a": "x"}, h[1]: {"t::a": "x"}}
    got = _eval(State(), Config(), h, records)
    assert got.state == MW.GREEN and got.new == () and got.known_red == ("t::a",)
    assert got.verified == h[0]


def test_a_record_with_no_earlier_record_is_the_baseline_itself() -> None:
    h = _shas(2)
    got = _eval(State(), Config(), h, {h[0]: {"t::a": "x"}})
    assert got.state == MW.GREEN and got.known_red == ("t::a",) and got.reference == ""


def test_no_record_is_unknown_never_green() -> None:
    h = _shas(3)
    got = _eval(State(), Config(), h, {})
    assert got.state == MW.UNKNOWN and got.verified == "" and "whole-suite" in got.why


def test_an_incomplete_record_is_never_evidence() -> None:
    h = _shas(2)
    got = _eval(State(), Config(), h, {h[0]: {}}, incomplete=(h[0],))
    assert got.state == MW.UNKNOWN


def test_a_record_further_behind_than_max_behind_does_not_speak_for_head() -> None:
    cfg = Config()
    cfg.baseline.max_behind = 2
    h = _shas(8)
    assert _eval(State(), cfg, h, {h[2]: {}}).state == MW.GREEN  # 2 behind: within
    assert _eval(State(), cfg, h, {h[3]: {}}).state == MW.UNKNOWN  # 3 behind: too old


def test_max_behind_zero_reads_the_exact_head_only() -> None:
    cfg = Config()
    cfg.baseline.max_behind = 0
    h = _shas(3)
    assert _eval(State(), cfg, h, {h[1]: {}}).state == MW.UNKNOWN
    assert _eval(State(), cfg, h, {h[0]: {}}).state == MW.GREEN


def test_the_reference_record_is_at_most_max_behind_commits_behind_the_evidence() -> None:
    cfg = Config()
    cfg.baseline.max_behind = 1
    h = _shas(7)
    near = _eval(State(), cfg, h, {h[0]: {"t::new": "y"}, h[1]: {}})  # 1 behind: within
    assert near.state == MW.RED and near.reference == h[1]
    far = _eval(State(), cfg, h, {h[0]: {"t::new": "y"}, h[2]: {}})  # 2 behind: too old
    assert far.reference == "" and far.new == () and far.known_red == ("t::new",)


def test_max_behind_zero_reads_no_reference_record_either() -> None:
    cfg = Config()
    cfg.baseline.max_behind = 0
    h = _shas(4)
    got = _eval(State(), cfg, h, {h[0]: {"t::new": "y"}, h[1]: {}})
    assert got.reference == "" and got.new == ()


def test_the_last_verified_sha_reads_its_reference_within_max_behind_too() -> None:
    cfg = Config()
    cfg.baseline.max_behind = 1
    h = _shas(7)
    records = {h[0]: {"t::new": "y"}, h[1]: {"t::x": "z"}, h[3]: {}}
    got = _eval(State(), cfg, h, records)
    assert got.state == MW.RED and got.reference == h[1]
    # h[1]'s own reference would be h[3], two commits back: out of bound, so h[1] is a baseline
    assert got.verified == h[1]


def test_the_last_verified_sha_is_the_newest_clean_record_behind_a_red_head() -> None:
    h = _shas(6)
    records = {h[0]: {"t::new": "y"}, h[2]: {}, h[4]: {"t::old": "z"}}
    got = _eval(State(), Config(), h, records)
    assert got.state == MW.RED and got.new == ("t::new",)
    assert got.verified == h[2]


def test_the_suspects_are_the_items_merged_between_the_two_records() -> None:
    h = _shas(6)
    st = State()
    for iid, sha in (("A", h[1]), ("B", h[2]), ("OLD", h[5]), ("NEW", "f" * 40)):
        st.items[iid] = Item(id=iid, kind="task", merged_sha=sha)
    records = {h[0]: {"t::new": "y"}, h[4]: {}}
    got = _eval(st, Config(), h, records)
    assert got.suspects == ("A", "B") and got.owner == ""  # two suspects: no single owner
    one = _eval(st, Config(), h, {h[0]: {"t::new": "y"}, h[2]: {}})
    assert one.suspects == ("A",) and one.owner == "A"


# ---- the post-merge check evidence ---------------------------------------------------------


def test_a_failed_post_merge_check_is_red_with_its_owner_and_first_failure() -> None:
    st = State()
    st.ci_results += [
        _legacy_good("a"),
        _legacy_bad("b", "ruff check", subject="T9"),
        _legacy_bad("c", "ruff check"),
    ]
    got = _eval(st, Config(), _shas(2), {})
    assert got.state == MW.RED and got.checks == ("ruff check",)
    assert got.owner == "T9" and got.since == "2026-11-22T10:00:00+00:00"


def test_a_later_pass_ends_the_red_streak() -> None:
    st = State()
    st.ci_results += [_legacy_bad("b", "ruff check"), _legacy_good("c")]
    assert _eval(st, Config(), _shas(2), {}).state != MW.RED


def test_a_later_gate_result_does_not_resurrect_cleared_legacy_red() -> None:
    st = State()
    st.ci_results += [_legacy_bad("b", "ruff check"), _legacy_good("c")]
    st.ci_results.append({**_bad("f" * 40, "ruff check"), "stage": "gate"})
    assert _eval(st, Config(), _shas(2), {}).state != MW.RED


def test_newest_pass_stops_historical_attribution_work() -> None:
    history = _shas(2)
    st = State()
    st.ci_results.extend([_bad(history[0]), _good(history[1])])
    calls: list[str] = []

    def scope(sha: str) -> bool:
        calls.append(sha)
        return True

    failures, passed = MW._streak(st, scope)
    assert not failures and passed and calls == [history[1]]


def test_a_check_run_by_a_gate_is_not_main() -> None:
    st = State()
    st.ci_results.append({**_legacy_bad("b", "ruff check"), "stage": "gate"})
    assert _eval(st, Config(), _shas(2), {}).state == MW.UNKNOWN


def test_the_bug_and_fix_task_of_the_failed_check_are_named() -> None:
    cfg = Config()
    st = State()
    st.ci_results.append(_legacy_bad("b", "ruff check"))
    bid = CI.bug_id("ruff check", cfg)
    st.bugs[bid] = Bug(id=bid, fix_task="fix-x")
    got = _eval(st, cfg, _shas(2), {})
    assert got.bugs == (bid,) and got.fix_tasks == ("fix-x",)


def test_once_every_bug_of_the_failed_check_is_fixed_main_is_not_red_any_more() -> None:
    cfg = Config()
    st = State()
    st.ci_results.append(_legacy_bad("b", "ruff check"))
    bid = CI.bug_id("ruff check", cfg)
    st.bugs[bid] = Bug(id=bid, fixed_at="2026-11-22T11:00:00+00:00")
    assert _eval(st, cfg, _shas(2), {}).state != MW.RED


def test_a_passed_check_proves_green_only_when_the_post_merge_check_runs_the_tests() -> None:
    h = _shas(2)
    st = State()
    st.ci_results.append(_good(h[0]))
    cfg = Config()
    cfg.ci.on_merge = "fast"
    fast = _eval(st, cfg, h, {})
    assert fast.state == MW.UNKNOWN and "tests" in fast.why
    cfg.ci.on_merge = "full"
    full = _eval(st, cfg, h, {})
    assert full.state == MW.GREEN and full.verified == h[0] and full.evidence == "check"


# ---- what the merge does about a red main --------------------------------------------------


def test_the_fix_task_the_owner_and_nobody_else_may_merge_while_main_is_red() -> None:
    cfg = Config()
    st = State()
    st.ci_results.append(_legacy_bad("b", "ruff check", subject="T9"))
    bid = CI.bug_id("ruff check", cfg)
    st.bugs[bid] = Bug(id=bid, fix_task="fix-x")
    red = _eval(st, cfg, _shas(2), {})
    assert MW.fixes_main(red, "fix-x") and MW.fixes_main(red, "T9")
    assert not MW.fixes_main(red, "T5")


def test_hold_refuses_an_unrelated_merge_and_warn_only_says_so() -> None:
    cfg = Config()
    st = State()
    st.ci_results.append(_legacy_bad("b", "ruff check", subject="T9"))
    red = _eval(st, cfg, _shas(2), {})
    cfg.merge.when_main_red = "hold"
    refuse, warn = MW.merge_verdict(cfg, red, "T5")
    assert "main is red" in refuse.lower() and "T5" in refuse
    assert "when_main_red" in refuse and not warn
    cfg.merge.when_main_red = "warn"
    refuse, warn = MW.merge_verdict(cfg, red, "T5")
    assert not refuse and "main is red" in warn.lower()
    cfg.merge.when_main_red = "allow"
    refuse, evidence = MW.merge_verdict(cfg, red, "T5")
    assert not refuse and "explicit operator policy" in evidence and "allow" in evidence
    assert MW.merge_verdict(cfg, red, "T9") == ("", "")
    green = _eval(State(), cfg, _shas(2), {})
    assert MW.merge_verdict(cfg, green, "T5") == ("", "")


def test_promiscuous_uses_changed_files_and_failed_test_reach(tmp_path, monkeypatch) -> None:
    state = MW.MainState(MW.RED, branch="main", new=("tests/test_red.py::test_red",), checks=())
    _proof_ready(monkeypatch)
    monkeypatch.setattr(LM.CH, "changed_paths", lambda *args, **kwargs: ["components/unrelated.py"])
    monkeypatch.setattr(LM.TS, "select", lambda *args, **kwargs: LM.TS.Selection(base="main"))
    assert LM._proven_unrelated(tmp_path, tmp_path, Config(), state, "main", "feature") is True

    reached = LM.TS.Selection(
        base="main", tests=[LM.TS.Selected("tests/test_red.py", "imports components.reached")]
    )
    monkeypatch.setattr(LM.TS, "select", lambda *args, **kwargs: reached)
    assert LM._proven_unrelated(tmp_path, tmp_path, Config(), state, "main", "feature") is False


def test_promiscuous_never_treats_unknown_reach_as_unrelated(tmp_path, monkeypatch) -> None:
    state = MW.MainState(MW.RED, branch="main", new=("tests/test_red.py::test_red",), checks=())
    _proof_ready(monkeypatch)
    monkeypatch.setattr(LM.CH, "changed_paths", lambda *args, **kwargs: ["components/unrelated.py"])
    for selection in (
        None,
        LM.TS.Selection(base="main", full="a hub changed"),
        LM.TS.Selection(base="main", unparsed=["components/unparsed.py"]),
        LM.TS.Selection(base="main", cut=[LM.TS.Selected("tests/test_cut.py", "budget")]),
        LM.TS.Selection(base="main", cut_at=["components.hub"]),
    ):
        monkeypatch.setattr(
            LM.TS, "select", lambda *args, _selection=selection, **kwargs: _selection
        )
        assert LM._proven_unrelated(tmp_path, tmp_path, Config(), state, "main", "feature") is None
    monkeypatch.setattr(LM.CH, "changed_paths", lambda *args, **kwargs: None)
    assert LM._proven_unrelated(tmp_path, tmp_path, Config(), state, "main", "feature") is None


def test_promiscuous_holds_whole_suite_scope_and_unreached_always_guards(
    tmp_path, monkeypatch
) -> None:
    state = MW.MainState(MW.RED, branch="main", new=("tests/test_red.py::test_red",), checks=())
    _proof_ready(monkeypatch)
    monkeypatch.setattr(LM.TS, "select", lambda *args, **kwargs: LM.TS.Selection(base="main"))
    monkeypatch.setattr(LM.CH, "changed_paths", lambda *args, **kwargs: ["uv.lock"])
    assert LM._proven_unrelated(tmp_path, tmp_path, Config(), state, "main", "feature") is None

    monkeypatch.setattr(LM.CH, "changed_paths", lambda *args, **kwargs: ["components/unrelated.py"])
    monkeypatch.setattr(LM.CS, "always_tests", lambda *args, **kwargs: ["tests/test_red.py"])
    assert LM._proven_unrelated(tmp_path, tmp_path, Config(), state, "main", "feature") is None

    reached = LM.TS.Selection(
        base="main", tests=[LM.TS.Selected("tests/test_red.py", "imports components.reached")]
    )
    monkeypatch.setattr(LM.TS, "select", lambda *args, **kwargs: reached)
    assert LM._proven_unrelated(tmp_path, tmp_path, Config(), state, "main", "feature") is False


def test_promiscuous_reach_is_exhaustive_not_hop_limited(tmp_path, monkeypatch) -> None:
    state = MW.MainState(MW.RED, branch="main", new=("tests/test_red.py::test_red",), checks=())
    _proof_ready(monkeypatch)
    files = ["components/a.py", "components/b.py", "components/c.py", "tests/test_red.py"]
    monkeypatch.setattr(LM.CH, "changed_paths", lambda *args, **kwargs: ["components/a.py"])
    monkeypatch.setattr(LM.TS, "_listed", lambda *args, **kwargs: files)
    seen: dict = {}

    def select(*args, **kwargs):
        seen.update(kwargs)
        reached = [LM.TS.Selected("tests/test_red.py", "imports components.c")]
        return LM.TS.Selection(base="main", tests=reached if kwargs["max_hops"] >= 3 else [])

    monkeypatch.setattr(LM.TS, "select", select)
    cfg = Config()
    cfg.gates.unit_tests_max_hops = 1
    assert LM._proven_unrelated(tmp_path, tmp_path, cfg, state, "main", "feature") is False
    assert seen["max_hops"] >= 3 and seen["hub_importers"] == 0
    assert seen["max_files"] == 0 and seen["name_max_tests"] > len(files) and seen["reads"]


def test_promiscuous_requires_the_actual_source_checkout(repo: Path) -> None:
    _init(repo)
    assert LM._source_checkout(repo, repo, "main")
    _git(repo, "branch", "feature")
    assert not LM._source_checkout(repo, repo, "feature")


def test_red_state_and_post_merge_checks_are_relative_to_the_working_branch() -> None:
    cfg = Config()
    foreign = State()
    foreign.ci_results.append(_bad("f" * 40, "ruff check", subject="main-fix"))
    history = _shas(2)
    got = MW.evaluate(
        foreign, cfg, head=history[0], history=history, load=_loader({}), branch="release/2.x"
    )
    assert got.state == MW.UNKNOWN and got.branch == "release/2.x"
    assert got.as_dict()["branch"] == got.compact()["branch"] == "release/2.x"
    assert "release/2.x" in got.line()

    local = State()
    local.ci_results.append(_bad(history[0], "ruff check", subject="release-fix"))
    got = MW.evaluate(
        local, cfg, head=history[0], history=history, load=_loader({}), branch="release/2.x"
    )
    assert got.red and got.owner == "release-fix"


def test_indeterminate_pass_never_clears_a_same_branch_failure() -> None:
    history = _shas(2)
    st = State()
    st.ci_results.extend([_legacy_bad(history[0], "ruff check"), _good(history[1])])
    st.ci_results[0]["sha"] = history[0]

    def scope(sha: str) -> bool | None:
        return None if sha == history[1] else True

    got = MW.evaluate(
        st,
        Config(),
        head=history[1],
        history=history,
        load=_loader({}),
        branch="main",
        check_scope=scope,
    )
    assert got.red and got.checks == ("ruff check",)
    refuse, _ = MW.merge_verdict(Config(), got, "T5")
    assert "cannot merge T5" in refuse

    mixed = State()
    mixed.ci_results.extend(
        [
            _bad(history[0], "ruff check"),
            _bad("f" * 40, "ruff check"),
            _legacy_good(history[1]),
        ]
    )
    scoped = MW.evaluate(
        mixed,
        Config(),
        head=history[1],
        history=history,
        load=_loader({}),
        branch="main",
        check_scope=lambda sha: sha in history,
    )
    assert scoped.red and scoped.checks == ("ruff check",)


def test_unresolved_or_unscoped_branch_never_becomes_a_green_default() -> None:
    cfg = Config()
    st = State()
    st.ci_results.append(_bad("f" * 40, "ruff check"))
    unresolved = MW.evaluate(st, cfg, head="", history=[], load=_loader({}), branch="release/2.x")
    assert unresolved.state == MW.UNKNOWN and not unresolved.head
    for mode in MW.WHEN_MAIN_RED:
        cfg.merge.when_main_red = mode
        refuse, evidence = MW.merge_verdict(cfg, unresolved, "T5")
        assert "does not resolve" in refuse and "unknown" in refuse and not evidence, mode

    implicit = MW.evaluate(st, Config(), head="", history=[], load=_loader({}))
    assert implicit.branch == "" and implicit.red
    assert "working branch" in implicit.line() and "main is RED" not in implicit.line()
    assert implicit.as_dict()["branch"] == "unknown"

    unscoped = MW.MainState(MW.RED)
    assert "working branch" in unscoped.line() and "main is RED" not in unscoped.line()
    assert unscoped.as_dict()["branch"] == unscoped.compact()["branch"] == "unknown"


def test_lack_of_red_evidence_is_not_an_unresolved_target() -> None:
    cfg = Config()
    st = MW.evaluate(
        State(), cfg, head="a" * 40, history=["a" * 40], load=_loader({}), branch="release/2.x"
    )
    assert st.state == MW.UNKNOWN and st.head and "no whole-suite record" in st.why
    for mode in MW.WHEN_MAIN_RED:
        cfg.merge.when_main_red = mode
        assert MW.merge_verdict(cfg, st, "first-change") == ("", ""), mode


def test_existing_hold_warn_and_new_policy_values_remain_configurable(repo: Path) -> None:
    _init(repo)
    for mode in ("hold", "warn", "allow", "promiscuous"):
        run_cli(repo, "config", "merge.when_main_red", mode)
        assert Config.load(repo).merge.when_main_red == mode


def test_promiscuous_holds_a_source_that_predates_the_red_target_test(repo: Path) -> None:
    _init(repo)
    (repo / "components").mkdir()
    (repo / "components/reached.py").write_text("VALUE = 1\n")
    _git(repo, "add", "components/reached.py")
    _git(repo, "commit", "-qm", "source")
    first = _git(repo, "rev-parse", "HEAD")
    _record(repo, first, {})
    run_cli(
        repo, "task", "add", "T8", "--title", "older change", "--globs", "components/reached.py"
    )
    code, out, err = run_cli(repo, "claim", "T8")
    assert code == 0, out + err
    tree = repo / ".ddflow/worktrees/T8"
    (tree / "components/reached.py").write_text("VALUE = 2\n")
    _git(tree, "add", "components/reached.py")
    _git(tree, "commit", "-qm", "older feature")

    (repo / "tests").mkdir()
    (repo / "tests/test_red.py").write_text(
        "import components.reached\n\ndef test_red():\n    assert True\n"
    )
    _git(repo, "add", "tests/test_red.py")
    _git(repo, "commit", "-qm", "target gains red test")
    second = _git(repo, "rev-parse", "HEAD")
    _record(repo, second, {"tests/test_red.py::test_red": "bang"})

    code, out, err = run_cli(repo, "merge", "T8")
    assert code == 3 and "could not prove" in (out + err).lower()
    assert "proven unrelated" not in out + err


def test_promiscuous_holds_subprocess_only_test_reach(repo: Path) -> None:
    _init(repo)
    (repo / "components").mkdir()
    (repo / "tests").mkdir()
    (repo / "components/runner.py").write_text("VALUE = 1\n")
    (repo / "tests/test_red.py").write_text(
        "import subprocess\n\n"
        "def test_red():\n"
        "    subprocess.run(['python', '-m', 'components.runner'], check=True)\n"
    )
    _git(repo, "add", "components/runner.py", "tests/test_red.py")
    _git(repo, "commit", "-qm", "subprocess sources")
    first = _git(repo, "rev-parse", "HEAD")
    _record(repo, first, {})
    second = _commit(repo, "base")
    _record(repo, second, {"tests/test_red.py::test_red": "bang"})

    code, out, err = _merge_new_file(repo, "T9", "components/runner.py", "VALUE = 2\n")
    assert code == 3 and "could not prove" in (out + err).lower()
    assert "proven unrelated" not in out + err


def test_promiscuous_holds_dynamic_execution_in_a_test_helper(repo: Path) -> None:
    _init(repo)
    (repo / "components").mkdir()
    (repo / "tests").mkdir()
    (repo / "components/runner.py").write_text("VALUE = 1\n")
    (repo / "tests/conftest.py").write_text(
        "import os as o\n\ndef launch():\n    o.system('python -m components.runner')\n"
    )
    (repo / "tests/test_red.py").write_text(
        "import conftest\n\ndef test_red():\n    conftest.launch()\n"
    )
    _git(repo, "add", "components/runner.py", "tests/conftest.py", "tests/test_red.py")
    _git(repo, "commit", "-qm", "dynamic helper sources")
    first = _git(repo, "rev-parse", "HEAD")
    _record(repo, first, {})
    second = _commit(repo, "base")
    _record(repo, second, {"tests/test_red.py::test_red": "bang"})

    code, out, err = _merge_new_file(repo, "T10", "components/runner.py", "VALUE = 2\n")
    assert code == 3 and "could not prove" in (out + err).lower()
    assert "proven unrelated" not in out + err


def test_promiscuous_merges_only_the_source_sha_it_proved(repo: Path, monkeypatch) -> None:
    from ddflow import api

    _init(repo)
    (repo / "components").mkdir()
    (repo / "tests").mkdir()
    (repo / "components/unrelated.py").write_text("VALUE = 1\n")
    (repo / "components/reached.py").write_text("VALUE = 1\n")
    (repo / "tests/test_red.py").write_text(
        "import components.reached\n\ndef test_red():\n    assert True\n"
    )
    _git(repo, "add", "components/unrelated.py", "components/reached.py", "tests/test_red.py")
    _git(repo, "commit", "-qm", "race sources")
    first = _git(repo, "rev-parse", "HEAD")
    _record(repo, first, {})
    second = _commit(repo, "base")
    _record(repo, second, {"tests/test_red.py::test_red": "bang"})
    run_cli(repo, "config", "flow.model", "gitflow")
    _git(repo, "branch", "develop")
    run_cli(
        repo,
        "task",
        "add",
        "T11",
        "--title",
        "immutable",
        "--tags",
        "hotfix",
        "--globs",
        "components/*.py",
    )
    code, out, err = run_cli(repo, "claim", "T11")
    assert code == 0, out + err
    tree = repo / ".ddflow/worktrees/T11"
    (tree / "components/unrelated.py").write_text("VALUE = 2\n")
    _git(tree, "add", "components/unrelated.py")
    _git(tree, "commit", "-qm", "approved commit")

    original_select = LM.TS.select
    advanced = False

    def advance_during_selection(*args, **kwargs):
        nonlocal advanced
        if not advanced:
            advanced = True
            (tree / "components/reached.py").write_text("VALUE = 3\n")
            _git(tree, "add", "components/reached.py")
            _git(tree, "commit", "-qm", "unapproved later commit")
        return original_select(*args, **kwargs)

    monkeypatch.setattr(LM.TS, "select", advance_during_selection)
    holder = _state(repo).items["T11"].lease.holder
    source_name = _state(repo).items["T11"].branch
    result = api.merge_item(repo, "T11", agent=holder)
    assert result.exit == 0, getattr(result, "reason", "")
    assert advanced
    for target in ("main", "develop"):
        assert _git(repo, "show", f"{target}:components/unrelated.py") == "VALUE = 2"
        assert _git(repo, "show", f"{target}:components/reached.py") == "VALUE = 1"
    assert _git(repo, "show", f"{source_name}:components/reached.py") == "VALUE = 3"


def test_promiscuous_proof_uses_the_original_snapshot(repo: Path, monkeypatch) -> None:
    from ddflow import api

    _init(repo)
    (repo / "components").mkdir()
    (repo / "tests").mkdir()
    (repo / "components/reached.py").write_text("VALUE = 1\n")
    (repo / "tests/test_red.py").write_text(
        "import components.reached\n\ndef test_red():\n    assert True\n"
    )
    _git(repo, "add", "components/reached.py", "tests/test_red.py")
    _git(repo, "commit", "-qm", "immutable graph")
    first = _git(repo, "rev-parse", "HEAD")
    _record(repo, first, {})
    second = _commit(repo, "base")
    _record(repo, second, {"tests/test_red.py::test_red": "bang"})
    run_cli(repo, "task", "add", "T12", "--title", "old graph", "--globs", "components/*.py")
    code, out, err = run_cli(repo, "claim", "T12")
    assert code == 0, out + err
    tree = repo / ".ddflow/worktrees/T12"
    (tree / "components/reached.py").write_text("VALUE = 2\n")
    _git(tree, "add", "components/reached.py")
    _git(tree, "commit", "-qm", "original overlapping commit")

    original_build = LM.TR.build
    advanced = False

    def remove_the_import(*args, **kwargs):
        graph = original_build(*args, **kwargs)
        nonlocal advanced
        if not advanced:
            advanced = True
            (tree / "tests/test_red.py").write_text("def test_red():\n    assert True\n")
            _git(tree, "add", "tests/test_red.py")
            _git(tree, "commit", "-qm", "later graph change")
        return graph

    monkeypatch.setattr(LM.TR, "build", remove_the_import)
    holder = _state(repo).items["T12"].lease.holder
    result = api.merge_item(repo, "T12", agent=holder)
    assert result.exit == 3 and advanced
    assert "could not prove" in result.reason or "overlaps" in result.reason
    assert _git(repo, "show", "main:components/reached.py") == "VALUE = 1"


def test_promiscuous_holds_reexport_import_reach(repo: Path) -> None:
    _init(repo)
    (repo / "pkg").mkdir()
    (repo / "tests").mkdir()
    (repo / "pkg/a.py").write_text("VALUE = 1\n")
    (repo / "pkg/__init__.py").write_text("from .a import VALUE\n")
    (repo / "worker.py").write_text("from pkg import VALUE\n")
    (repo / "tests/test_red.py").write_text("import worker\n\ndef test_red():\n    assert True\n")
    _git(repo, "add", "pkg/a.py", "pkg/__init__.py", "worker.py", "tests/test_red.py")
    _git(repo, "commit", "-qm", "facade sources")
    first = _git(repo, "rev-parse", "HEAD")
    _record(repo, first, {})
    second = _commit(repo, "base")
    _record(repo, second, {"tests/test_red.py::test_red": "bang"})

    code, out, err = _merge_new_file(repo, "T13", "pkg/a.py", "VALUE = 2\n")
    assert code == 3 and "overlaps" in (out + err).lower()
    assert "proven unrelated" not in out + err


def test_promiscuous_holds_async_subprocess_reach(repo: Path) -> None:
    _init(repo)
    (repo / "components").mkdir()
    (repo / "tests").mkdir()
    (repo / "components/runner.py").write_text("VALUE = 1\n")
    (repo / "tests/test_red.py").write_text(
        "import asyncio\n\n"
        "def test_red():\n"
        "    asyncio.create_subprocess_exec('python', '-m', 'components.runner')\n"
    )
    _git(repo, "add", "components/runner.py", "tests/test_red.py")
    _git(repo, "commit", "-qm", "async sources")
    first = _git(repo, "rev-parse", "HEAD")
    _record(repo, first, {})
    second = _commit(repo, "base")
    _record(repo, second, {"tests/test_red.py::test_red": "bang"})

    code, out, err = _merge_new_file(repo, "T14", "components/runner.py", "VALUE = 2\n")
    assert code == 3 and "could not prove" in (out + err).lower()
    assert "proven unrelated" not in out + err


def test_promiscuous_holds_pytest_runtime_import_reach(repo: Path) -> None:
    _init(repo)
    (repo / "components").mkdir()
    (repo / "tests").mkdir()
    (repo / "components/reached.py").write_text("VALUE = 1\n")
    (repo / "tests/test_red.py").write_text(
        "import pytest\n\ndef test_red():\n    pytest.importorskip('components.' + 'reached')\n"
    )
    _git(repo, "add", "components/reached.py", "tests/test_red.py")
    _git(repo, "commit", "-qm", "runtime import source")
    first = _git(repo, "rev-parse", "HEAD")
    _record(repo, first, {})
    second = _commit(repo, "base")
    _record(repo, second, {"tests/test_red.py::test_red": "bang"})

    code, out, err = _merge_new_file(repo, "T15", "components/reached.py", "VALUE = 2\n")
    assert code == 3 and "could not prove" in (out + err).lower()
    assert "proven unrelated" not in out + err


def test_promiscuous_is_the_default_and_only_lands_proven_unrelated_changes() -> None:
    cfg = Config()
    st = State()
    st.ci_results.append(_legacy_bad("b", "ruff check", subject="T9"))
    red = _eval(st, cfg, _shas(2), {})
    assert cfg.merge.when_main_red == "promiscuous"
    refuse, warn = MW.merge_verdict(cfg, red, "T5", unrelated=True)
    assert not refuse and "unrelated" in warn.lower()
    refuse, warn = MW.merge_verdict(cfg, red, "T5", unrelated=False)
    assert "overlaps" in refuse.lower() and not warn
    refuse, warn = MW.merge_verdict(cfg, red, "T5", unrelated=None)
    assert "could not prove" in refuse.lower() and not warn


def test_working_branch_is_configurable_not_always_main(repo: Path) -> None:
    _init(repo)
    _git(repo, "branch", "-m", "release/2.x")
    cfg = Config.load(repo)
    assert not cfg.worktree.base_ref
    assert MW.base_branch(repo, cfg) == "release/2.x"
    assert MW.current(repo, cfg, _state(repo)).branch == "release/2.x"
    cfg.worktree.base_ref = "maintenance/3.x"
    assert MW.base_branch(repo, cfg) == "maintenance/3.x"


def test_the_wire_form_is_bounded_and_says_how_many_it_left_out() -> None:
    cfg = Config()
    cfg.output.max_rows = 3
    h = _shas(3)
    ids = {f"t::n{i:02d}": "x" for i in range(10)}
    got = _eval(State(), cfg, h, {h[0]: ids, h[1]: {}})
    wire = got.as_dict(cfg)
    assert wire["state"] == "red" and len(wire["new"]) == 3 and wire["new_more"] == 7
    assert got.as_dict(cfg, full=True)["new_more"] == 0


# ---- the repository, the store and the commands --------------------------------------------


def _init(repo: Path) -> None:
    run_cli(repo, "init")
    run_cli(repo, "config", "gate.unit_tests.command", CMD)


def _record(repo: Path, sha: str, failing: dict[str, str]) -> None:
    cfg = Config.load(repo)
    BS.baseline_for(
        repo, sha, MW.suite_command(repo, cfg),
        lambda: BS.Measured(dict(failing)), keep_days=14,
    )  # fmt: skip


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", name)
    return _git(repo, "rev-parse", "HEAD")


def _red_repo(repo: Path) -> str:
    """A project whose head has one new failing test; returns head's sha."""
    _init(repo)
    _record(repo, _git(repo, "rev-parse", "HEAD"), {})
    second = _commit(repo, "x")
    _record(repo, second, {"t::b": "bang"})
    return second


def test_current_reads_head_history_and_the_store_of_a_real_repository(repo: Path) -> None:
    _init(repo)
    first = _git(repo, "rev-parse", "HEAD")
    _record(repo, first, {"t::a": "boom"})
    second = _commit(repo, "x")
    _record(repo, second, {"t::a": "boom", "t::b": "bang"})
    got = MW.current(repo, Config.load(repo), _state(repo))
    assert got.state == MW.RED and got.head == second
    assert got.new == ("t::b",) and got.known_red == ("t::a",) and got.reference == first


def test_old_same_branch_failure_stays_red_beyond_the_suite_window(repo: Path) -> None:
    _init(repo)
    old = _git(repo, "rev-parse", "HEAD")
    cfg = Config.load(repo)
    cfg.baseline.max_behind = 0
    _commit(repo, "one")
    _commit(repo, "two")
    st = _state(repo)
    st.ci_results.append(_bad(old, "ruff check", subject="old-red"))
    got = MW.current(repo, cfg, st)
    assert got.red and got.owner == "old-red" and got.checks == ("ruff check",)


def test_current_uses_the_configured_release_branch_not_literal_main(repo: Path) -> None:
    _init(repo)
    first = _git(repo, "rev-parse", "HEAD")
    _record(repo, first, {})
    _git(repo, "branch", "release/2.x")
    second = _commit(repo, "x")
    _record(repo, second, {"tests/test_red.py::test_red": "bang"})
    run_cli(repo, "config", "worktree.base_ref", "release/2.x")
    cfg = Config.load(repo)
    got = MW.current(repo, cfg, _state(repo))
    assert got.branch == "release/2.x" and got.head == first and got.state == MW.GREEN
    main = MW.current(repo, cfg, _state(repo), branch="main")
    assert main.branch == "main" and main.head == second and main.red


def test_a_repository_with_nothing_recorded_is_unknown(repo: Path) -> None:
    _init(repo)
    got = MW.current(repo, Config.load(repo), _state(repo))
    assert got.state == MW.UNKNOWN and got.head == _git(repo, "rev-parse", "HEAD")


def test_ddflow_main_prints_the_state_and_exits_by_it(repo: Path) -> None:
    _init(repo)
    code, out, _ = run_cli(repo, "main")
    assert code == 2 and "unknown" in out
    _record(repo, _git(repo, "rev-parse", "HEAD"), {})
    code, out, _ = run_cli(repo, "main")
    assert code == 0 and "green" in out
    second = _commit(repo, "x")
    _record(repo, second, {"t::b": "bang"})
    code, out, _ = run_cli(repo, "main", "--json")
    assert code == 1
    body = json.loads(out)
    assert body["state"] == "red" and body["new"] == ["t::b"] and body["head"] == second


def test_main_file_files_one_bug_and_its_fix_task_once(repo: Path) -> None:
    _red_repo(repo)
    out = MS.file_red(repo, agent="")
    assert len(out["bugs"]) == 1 and out["fix_tasks"]
    bug = _state(repo).bugs[out["bugs"][0]]
    assert bug.open and bug.fix_task in _state(repo).items and "t::b" in bug.summary
    assert MS.file_red(repo, agent="")["bugs"] == []  # open already: one bug while open
    got = MW.current(repo, Config.load(repo), _state(repo))
    assert got.bugs == (out["bugs"][0],) and got.fix_tasks == (bug.fix_task,)


def test_the_cli_flag_file_files_the_bug_through_the_one_run_parameter(repo: Path) -> None:
    _red_repo(repo)
    code, out, _ = run_cli(repo, "main", "--file", "--json")
    body = json.loads(out)
    assert code == 1 and len(body["filed"]) == 1 and body["filed"][0].startswith("Bci-main-red")


def test_the_post_merge_check_files_the_bug_of_a_red_suite_record(repo: Path) -> None:
    _red_repo(repo)
    assert Config.load(repo).ci.on_merge == "fast"
    out = LM._with_main_bug({}, repo, Config.load(repo), "")
    assert [b for b in out["bugs"] if b.startswith("Bci-main-red")] and out["fix_tasks"]
    assert LM._with_main_bug({}, repo, Config.load(repo), "") == {}  # open already: once
    assert out["status"] == "nothing to check"  # the merge's text view reads a status


def test_status_brief_and_digest_show_a_red_main(repo: Path) -> None:
    _red_repo(repo)
    for verb in ("status", "brief", "digest"):
        _code, out, _err = run_cli(repo, verb)
        assert "main is red" in out.lower(), verb
    status = json.loads(run_cli(repo, "status", "--json")[1])
    assert status["main"]["state"] == "red" and status["main"]["new"] == ["t::b"]
    assert "head" not in status["main"]  # a sha would change the pinned status fixture each run


def test_merge_of_an_unrelated_item_is_held_while_main_is_red(repo: Path) -> None:
    _red_repo(repo)
    run_cli(repo, "config", "merge.when_main_red", "hold")
    run_cli(repo, "task", "add", "T5", "--title", "t")
    code, out, err = run_cli(repo, "merge", "T5")
    assert code == 3 and "main is red" in (out + err).lower()
    run_cli(repo, "config", "merge.when_main_red", "warn")
    code, out, err = run_cli(repo, "merge", "T5")
    assert "landing T5 anyway" in out + err and "cannot merge T5: main is RED" not in out + err


def test_red_fix_items_skip_the_proof_they_do_not_use(tmp_path, monkeypatch) -> None:
    state = MW.MainState(
        MW.RED, branch="main", new=("tests/test_red.py::test_red",), fix_tasks=("T9",)
    )
    monkeypatch.setattr(LM.MW, "current", lambda *args, **kwargs: state)

    def unexpected_proof(*args, **kwargs):
        raise AssertionError("proof should be skipped for the red fix item")

    monkeypatch.setattr(LM, "_proven_unrelated", unexpected_proof)
    assert (
        LM._main_red_gate(tmp_path, Config(), object(), "T9", "main", None, "feature", None) is None
    )


def test_the_brief_says_merges_are_held_only_when_the_knob_holds_them(repo: Path) -> None:
    _red_repo(repo)
    _code, held, _ = run_cli(repo, "brief")
    assert "Working branch is red" in held and "promiscuous" in held
    run_cli(repo, "config", "merge.when_main_red", "hold")
    _code, held, _ = run_cli(repo, "brief")
    assert "Working branch is red" in held and "are held" in held
    run_cli(repo, "config", "merge.when_main_red", "warn")
    _code, warned, _ = run_cli(repo, "brief")
    assert (
        "Working branch is red" in warned
        and "are held" not in warned
        and "with a warning" in warned
    )


def test_allow_lands_an_item_without_a_red_warning(repo: Path) -> None:
    _red_repo(repo)
    run_cli(repo, "config", "merge.when_main_red", "allow")
    run_cli(repo, "task", "add", "T5", "--title", "t", "--globs", "t5.txt")
    code, out, err = run_cli(repo, "claim", "T5")
    assert code == 0, out + err
    tree = repo / ".ddflow" / "worktrees" / "T5"
    (tree / "t5.txt").write_text("five")
    _git(tree, "add", "t5.txt")
    _git(tree, "commit", "-qm", "T5: five")
    code, out, err = run_cli(repo, "merge", "T5")
    assert code == 0, out + err
    assert "landing T5 anyway" not in out + err
    assert "explicit operator policy" in out + err and "when_main_red = allow" in out + err


def _merge_new_file(repo: Path, item: str, path: str, content: str) -> tuple[int, str, str]:
    run_cli(repo, "task", "add", item, "--title", "t", "--globs", path)
    code, out, err = run_cli(repo, "claim", item)
    assert code == 0, out + err
    tree = repo / ".ddflow" / "worktrees" / item
    target = tree / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    _git(tree, "add", path)
    _git(tree, "commit", "-qm", f"{item}: change")
    return run_cli(repo, "merge", item)


def test_promiscuous_lands_unrelated_code_and_holds_failed_test_reach(repo: Path) -> None:
    _init(repo)
    (repo / "components").mkdir()
    (repo / "tests").mkdir()
    (repo / "components/unrelated.py").write_text("VALUE = 1\n")
    (repo / "components/reached.py").write_text("VALUE = 1\n")
    (repo / "tests/test_red.py").write_text(
        "import components.reached\n\ndef test_red():\n    assert True\n"
    )
    _git(repo, "add", "components/unrelated.py", "components/reached.py", "tests/test_red.py")
    _git(repo, "commit", "-qm", "sources")
    first = _git(repo, "rev-parse", "HEAD")
    _record(repo, first, {})
    second = _commit(repo, "base")
    _record(repo, second, {"tests/test_red.py::test_red": "bang"})

    code, out, err = _merge_new_file(repo, "T5", "components/unrelated.py", "VALUE = 2\n")
    assert code == 0, out + err
    assert "proven unrelated" in out + err and "test reach" in out + err

    code, out, err = _merge_new_file(repo, "T6", "components/reached.py", "VALUE = 2\n")
    assert code == 3
    assert "overlaps" in (out + err).lower() and "test_red.py" in out + err


def test_warn_lets_an_unrelated_item_land_while_main_is_red(repo: Path) -> None:
    _red_repo(repo)
    run_cli(repo, "config", "merge.when_main_red", "hold")
    _commit(repo, "base.txt")  # claim from a head after the red records
    run_cli(repo, "task", "add", "T5", "--title", "t", "--globs", "t5.txt")
    code, out, err = run_cli(repo, "claim", "T5")
    assert code == 0, out + err
    tree = repo / ".ddflow" / "worktrees" / "T5"
    (tree / "t5.txt").write_text("five")
    _git(tree, "add", "t5.txt")
    _git(tree, "commit", "-qm", "T5: five")
    held, hout, herr = run_cli(repo, "merge", "T5")
    assert held == 3 and "main is red" in (hout + herr).lower()
    run_cli(repo, "config", "merge.when_main_red", "warn")
    code, out, err = run_cli(repo, "merge", "T5")
    assert code == 0 and "landing T5 anyway" in out + err, out + err
    assert (repo / "t5.txt").read_text() == "five"
