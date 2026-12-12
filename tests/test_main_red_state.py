"""Main as a first-class state: green | red | unknown (DX-main-red-state).

The state is derived, never stored: from the post-merge `ci.result` events, the recorded
whole-suite baselines (`baseline_store`) and the bugs filed from them. Known-red ids are the
earlier record's failures; a red main needs a NEW id or a failed post-merge check.
"""

from __future__ import annotations

import importlib

from ddflow.config import Config
from ddflow.core.model import State
from ddflow.core.records import Bug, Item
from ddflow.services import baseline_store as BS
from ddflow.services import ci as CI
from ddflow.services import mainwatch as MW

CMD = "pytest -q"
LM = importlib.import_module("ddflow.api.lifecycle.merge_mainred")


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


def test_the_wire_form_is_bounded_and_says_how_many_it_left_out() -> None:
    cfg = Config()
    cfg.output.max_rows = 3
    h = _shas(3)
    ids = {f"t::n{i:02d}": "x" for i in range(10)}
    got = _eval(State(), cfg, h, {h[0]: ids, h[1]: {}})
    wire = got.as_dict(cfg)
    assert wire["state"] == "red" and len(wire["new"]) == 3 and wire["new_more"] == 7
    assert got.as_dict(cfg, full=True)["new_more"] == 0
