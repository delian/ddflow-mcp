"""The request pack's sections on inputs two reviews named (PRQ-pack-core): exact cuts,
counted needs, directory grouping, the add-time duplicate policy in `gaps`, the nearest
phase, scoped bugs, an item and a bug sharing an id, a word that is also an item id.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_plan_request_pack as T

from ddflow.config import Config
from ddflow.infra.log import EventLog

project = T.project  # the fixture project of the pack's own tests
REQUEST, SECTIONS = T.REQUEST, T.SECTIONS
_ids, _pack, _section, _task = T._ids, T._pack, T._section, T._task


def test_cut_never_exceeds_its_limit():
    from ddflow.services.intake.context import cut

    assert [len(cut("abcdef", n)) for n in (0, 1, 2, 6, 9)] == [0, 1, 2, 6, 6]


def test_cut_never_ends_inside_a_redaction_mark():
    from ddflow.services.intake.context import cut

    assert cut("see [REDACTED:key] and the rest of it", 18) == "see…"


def test_an_empty_section_filter_is_no_section_not_every_section():
    from ddflow.services.intake import pack as PK

    cfg = Config()
    assert PK.wanted(cfg, "standard", []) == []
    assert PK.wanted(cfg, "standard", None) == list(SECTIONS)


def test_a_glob_or_path_is_grouped_under_its_directory():
    from ddflow.services.intake.sections import _dir

    assert [_dir(g) for g in ("src/pay/*.py", "src/pay/refund.py", "src/**")] == [
        "src/pay",
        "src/pay",
        "src",
    ]
    assert [_dir(g) for g in ("test_*.py", "Makefile", "*.py", "setup.py")] == [".", ".", ".", "."]


def test_needs_past_the_row_cap_are_counted_and_still_set_the_wave(project):
    log = EventLog(project, "agent-test")
    _task(log, "PAY-late", "Chargeback of a refund", parent="P-pay", tags=["wave:6"])
    out = _pack(project, REQUEST + " after PAY-ledger and PAY-late", rows=1)
    sec = _section(out, "placement")
    assert len(sec["needs"]) == 1 and sec["needs_left_out"] >= 1
    assert sec["wave"] == "wave:7", "every proposed need counts, shown or not"
    assert "left out:" in out.data["text"].split("needs:")[1].splitlines()[0]


def test_the_request_text_in_the_data_is_bounded_too(project):
    out = _pack(project, REQUEST + " and more" * 2000, max_chars=400)
    assert len(out.data["request"]["text"]) <= 400


def test_the_code_section_counts_every_done_hit_it_does_not_show(project):
    log = EventLog(project, "agent-test")
    for i in range(6):
        _task(
            log,
            f"PAY-d{i}",
            f"Refund a card payment variant {i}",
            parent="P-pay",
            globs=[f"lib{i}/x.py"],
        )
        log.append("item.completed", f"PAY-d{i}", {})
    (project / ".ddflow").mkdir(exist_ok=True)
    (project / ".ddflow" / "config.toml").write_text("[intake]\nneighbours = 1\n")
    sec = _section(_pack(project, rows=2), "code")
    assert len(sec["rows"]) == 2 and sec["left_out"] >= 5


def test_gaps_reports_two_neighbours_that_read_like_each_other(project, monkeypatch):
    monkeypatch.delenv("DDFLOW_DEDUPE_ON_MATCH", raising=False)
    log = EventLog(project, "agent-test")
    for iid, path in (("PAY-twin-a", "a/x.py"), ("PAY-twin-b", "b/x.py")):
        _task(
            log, iid, "Refund a card payment twice over", parent="P-pay", globs=[path], priority=40
        )
    (project / ".ddflow").mkdir(exist_ok=True)
    cfg = project / ".ddflow" / "config.toml"
    cfg.write_text('[dedupe]\non_match = "ask"\n')
    sec = _section(_pack(project, rows=20), "gaps")
    assert ["PAY-twin-a", "PAY-twin-b"] in [
        r["ids"] for r in sec["rows"] if r["kind"] == "duplicate"
    ]
    cfg.write_text('[dedupe]\non_match = "off"\n')
    out = _pack(project, rows=20)
    assert not [r for r in _section(out, "gaps")["rows"] if r["kind"] == "duplicate"]
    assert "duplicates not checked" in out.data["text"], (
        "a skipped check is said, never a clean result"
    )


def test_a_sub_task_names_its_phase_not_its_parent_task(project):
    log = EventLog(project, "agent-test")
    _task(log, "PAY-refund.1", "Refund a card payment in two currencies", parent="PAY-refund")
    out = _pack(project, rows=20)
    row = next(r for r in _section(out, "open")["rows"] if r["id"] == "PAY-refund.1")
    assert row["phase"] == "P-pay"
    assert _section(out, "placement")["phases"][0]["id"] == "P-pay"


def test_the_phase_and_tag_filters_narrow_the_bugs_too(project):
    assert _ids(_pack(project), "bugs") == ["B1"]
    assert _ids(_pack(project, phase="P-ui"), "bugs") == []
    assert _ids(_pack(project, tag="wave:1"), "bugs") == []
    assert _ids(_pack(project, phase="P-pay"), "bugs") == ["B1"]


def test_the_duplicate_hunt_is_the_add_time_policy(project, monkeypatch):
    monkeypatch.delenv("DDFLOW_DEDUPE_ON_MATCH", raising=False)  # the suite turns it off
    log = EventLog(project, "agent-test")
    for iid, path in (("PAY-twin-a", "a/x.py"), ("PAY-twin-b", "b/x.py")):
        _task(
            log, iid, "Refund a card payment twice over", parent="P-pay", globs=[path], priority=40
        )
    (project / ".ddflow").mkdir(exist_ok=True)
    (project / ".ddflow" / "config.toml").write_text(
        '[dedupe]\non_match = "ask"\nkinds = ["bug"]\n'
    )
    out = _pack(project, rows=20)
    rows = _section(out, "gaps")["rows"]
    assert not [r for r in rows if r["kind"] == "duplicate"], "tasks are not checked on add here"
    assert "duplicates not checked for task ([dedupe].kinds)" in out.data["text"], (
        "a kind the check leaves out is said, never a clean result"
    )


def test_an_item_and_a_bug_sharing_an_id_are_each_shown_once(project):
    log = EventLog(project, "agent-test")
    log.append(
        "bug.found",
        "PAY-refund",
        {"item": "", "summary": "refund a card payment through the gateway fails"},
    )
    out = _pack(project, rows=20)
    assert _ids(out, "open").count("PAY-refund") == 1
    assert _ids(out, "bugs").count("PAY-refund") == 1


def test_an_ordinary_word_that_is_an_item_id_is_not_a_named_need(project):
    log = EventLog(project, "agent-test")
    _task(log, "gateway", "Rotate the signing keys", tags=["wave:9"])
    sec = _section(_pack(project), "placement")
    assert "gateway" not in [n["id"] for n in sec["needs"]] and sec["wave"] == "wave:1"


def _knobs(repo, text):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(f"[intake]\n{text}\n")


def test_no_knob_is_dead(project):
    """Each `[intake]` knob of the pack, set in the config FILE, changes what one call returns."""
    _knobs(project, "lint_items = 1")
    gaps = _section(_pack(project), "gaps")
    assert gaps["status"] == "unavailable" and "lint_items" in gaps["reason"]
    assert gaps["intake"]["open_tasks"] == 3, "the freeze state survives an unavailable lint"
    _knobs(project, "line_chars = 20\nwhy_words = 1\nprefix_chars = 2")
    out = _pack(project)
    rows = _section(out, "open")["rows"]
    assert all(len(r["title"]) <= 20 and len(r["why"]) == 1 for r in rows)
    assert len(_section(out, "ids")["free"]) == 2
    _knobs(project, 'depth = "quick"')
    assert "bugs" not in [s["name"] for s in _pack(project).data["sections"]]
    assert "bugs" in [s["name"] for s in _pack(project, depth="standard").data["sections"]]
    _knobs(project, 'sections = ["open", "ids"]')
    assert [s["name"] for s in _pack(project).data["sections"]] == ["open", "ids"]
    _knobs(project, "max_chars = 300\nsection_rows = 1")
    out = _pack(project)
    assert len(out.data["text"]) <= 300 and len(_section(out, "open")["rows"]) <= 1


def test_a_fixed_bug_stays_for_recent_days_only(project):
    EventLog(project, "agent-test").append("bug.fixed", "B1", {"regression_test": "t"})
    assert _section(_pack(project), "bugs")["rows"][0]["state"] == "fixed"
    _knobs(project, "recent_days = 0")
    assert _ids(_pack(project), "bugs") == []


def test_an_empty_project_gets_a_pack_of_empty_sections(repo):
    out = _pack(repo, "anything at all")
    assert out.ok and out.data["unavailable"] == ["direction", "milestone"]
    assert _section(out, "placement")["new_phase"]["proposal"] is True
    assert _section(out, "gaps")["status"] == "empty"


def test_equal_text_neighbours_of_two_kinds_are_each_assessed(project, monkeypatch):
    """A doc with a task's exact text must not decide the duplicate policy for that task."""
    monkeypatch.delenv("DDFLOW_DEDUPE_ON_MATCH", raising=False)
    log = EventLog(project, "agent-test")
    text = "Refund a card payment twice over"
    for iid, kind in (("PAY-twin-a", "task"), ("PAY-twin-b", "task"), ("PAY-twin-doc", "doc")):
        for n in ("", "2") if kind == "doc" else ("",):
            _task(log, iid + n, text, parent="P-pay", globs=[f"{iid}{n}/x.py"], kind=kind)
    (project / ".ddflow").mkdir(exist_ok=True)
    (project / ".ddflow" / "config.toml").write_text(
        '[dedupe]\non_match = "ask"\nkinds = ["task"]\n'
    )
    out = _pack(project, rows=20)
    pairs = [r["ids"] for r in _section(out, "gaps")["rows"] if r["kind"] == "duplicate"]
    assert pairs == [["PAY-twin-a", "PAY-twin-b"]]
    assert "duplicates not checked for doc ([dedupe].kinds)" in out.data["text"]


def test_a_tight_budget_cuts_placement_line_by_line_and_says_how_to_get_it_back(project):
    full = _pack(project, sections="placement")
    whole = full.data["text"]
    body = whole.splitlines()[2:]
    assert len(body) == 3, body  # one phase row, then the needs line and the wave line
    tight = _pack(project, sections="placement", max_chars=len(whole) - 1)
    text, sec = tight.data["text"], _section(tight, "placement")
    kept = text.splitlines()[2:]
    assert len(text) < len(whole) and kept, "one character over costs a line or two, not all"
    assert sec["cut_lines"] == len(body) - len(kept)
    head = text.splitlines()[1]
    assert f"{sec['cut_lines']} line(s) cut to fit --max-chars" in head and "--rows" not in head
    tighter = _pack(project, sections="placement", max_chars=len(whole) - len(body[0]) - 10)
    assert tighter.data["text"].splitlines()[2:] == [body[1]], "the tail goes a line at a time"
    assert _section(tighter, "placement")["cut_lines"] == 2
    again = _pack(project, sections="placement", max_chars=len(whole))
    assert again.data["text"] == whole, "the stated recovery restores it"
