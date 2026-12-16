"""`ddflow plan request "<text>"`: one read for a request that has no item yet (PRQ-pack-core).

What exists, what is planned, what governs and where new work would sit, from ONE load and
ONE fold, in bounded, index-first sections, with nothing appended.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.core import textsim
from ddflow.core.model import fold
from ddflow.infra.log import EventLog, read_memo

REQUEST = "refund a card payment partially through the gateway"
#: Every section the pack owns, in the order it prints them.
SECTIONS = (
    "done",
    "open",
    "guidance",
    "direction",
    "bugs",
    "code",
    "gaps",
    "placement",
    "milestone",
    "ids",
    "agent_part",
)
REFUSED = 3


def _events(repo):
    return EventLog(repo, "reader").read_all()


def _task(log, iid, title, **data):
    log.append("task.added", iid, {"title": title, **data})


@pytest.fixture
def project(repo):
    """Two phases, payments work in three states, one bug, one lesson, one live claim."""
    log = EventLog(repo, "agent-test")
    log.append("phase.added", "P-pay", {"title": "Card payments through the gateway"})
    log.append("phase.added", "P-ui", {"title": "Settings pages and themes"})
    _task(
        log,
        "PAY-capture",
        "Capture a card payment through the gateway",
        parent="P-pay",
        globs=["src/pay/capture.py"],
        tags=["payments", "wave:0"],
    )
    log.append("item.completed", "PAY-capture", {})
    _task(
        log,
        "PAY-refund",
        "Refund a card payment through the gateway",
        parent="P-pay",
        globs=["src/pay/refund.py"],
        tags=["payments", "wave:0"],
        priority=20,
    )
    _task(
        log,
        "PAY-ledger",
        "Ledger entry for every card payment refund",
        parent="P-pay",
        needs=["PAY-refund"],
        globs=["src/pay/ledger.py"],
        tags=["payments", "wave:1"],
        priority=30,
    )
    _task(log, "UI-theme", "Dark theme for the settings page", parent="P-ui", globs=["web/**"])
    log.append(
        "bug.found",
        "B1",
        {"item": "PAY-refund", "summary": "refund of a card payment is rounded wrong"},
    )
    log.append(
        "lesson.recorded",
        "L1",
        {
            "title": "Card payment amounts are integers",
            "rule": "a refund of a card payment is in minor units",
        },
    )
    log.append(
        "lease.acquired", "PAY-refund", {"holder": "alice", "ttl_s": 3600, "at": time.time()}
    )
    return repo


def _pack(repo, text=REQUEST, **kw):
    from ddflow.api.plan_request import plan_request_pack

    return plan_request_pack(repo, text, **kw)


def _section(out, name):
    return next(s for s in out.data["sections"] if s["name"] == name)


def _ids(out, name):
    return [r["id"] for r in _section(out, name)["rows"]]


# ------------------------------------------------------------------ each section


def test_the_pack_returns_every_section_in_order(project):
    out = _pack(project)
    assert out.ok, out
    assert [s["name"] for s in out.data["sections"]] == list(SECTIONS)
    assert out.data["depth"] == "standard"
    assert out.data["request"]["hash"]


def test_done_lists_finished_work_that_overlaps(project):
    out = _pack(project)
    assert _ids(out, "done") == ["PAY-capture"]
    row = _section(out, "done")["rows"][0]
    assert row["state"] == "done" and row["score"] > 0 and row["why"]


def test_open_lists_overlapping_open_work_with_phase_holder_and_relation(project):
    out = _pack(project)
    rows = {r["id"]: r for r in _section(out, "open")["rows"]}
    assert set(rows) >= {"PAY-refund", "PAY-ledger"} and "UI-theme" not in rows
    refund = rows["PAY-refund"]
    assert refund["phase"] == "P-pay" and refund["wave"] == "wave:0"
    assert refund["holder"] == "alice"
    assert refund["relation"] in ("duplicate?", "extend?", "depend-on?")
    assert rows["PAY-ledger"]["relation"] in ("extend?", "neighbour", "duplicate?")
    assert next(iter(rows)) == "PAY-refund", "best score first"


def test_guidance_is_the_one_retrieval_call(project, monkeypatch):
    from ddflow.services.guidance import retrieve as RT

    calls = []
    real = RT.retrieve

    def spy(*a, **kw):
        calls.append(kw)
        return real(*a, **kw)

    monkeypatch.setattr(RT, "retrieve", spy)
    out = _pack(project)
    assert len(calls) == 1 and calls[0]["text"] == REQUEST
    assert "src/pay/refund.py" in calls[0]["globs"], "the neighbours' globs stand in for the item's"
    assert "L1" in _ids(out, "guidance")


def test_bugs_lists_bugs_on_the_text_or_on_a_neighbour(project):
    out = _pack(project)
    row = _section(out, "bugs")["rows"][0]
    assert row["id"] == "B1" and row["state"] == "open"


def test_code_groups_the_neighbours_globs_and_names_live_holders(project):
    out = _pack(project)
    rows = {r["id"]: r for r in _section(out, "code")["rows"]}
    assert "src/pay" in rows, rows
    assert "alice" in rows["src/pay"]["holders"]
    assert "PAY-refund" in rows["src/pay"]["in_flight"]


def test_gaps_reports_lint_findings_of_the_neighbours_and_the_freeze_state(project):
    log = EventLog(project, "agent-test")
    _task(
        log,
        "PAY-partial",
        "Partial refund of a card payment",
        parent="P-pay",
        globs=["src/pay/refund.py"],
    )
    out = _pack(project)
    sec = _section(out, "gaps")
    overlap = [r for r in sec["rows"] if r["kind"] == "overlap"]
    assert overlap and {"PAY-partial", "PAY-refund"} <= set(overlap[0]["ids"])
    assert not any(set(r["ids"]) == {"PAY-ledger", "PAY-refund"} for r in overlap), (
        "ordered by needs"
    )
    assert "UI-theme" not in json.dumps(sec["rows"]), "only the neighbours are linted"
    assert sec["intake"]["freeze"] == "warn" and sec["intake"]["open_tasks"] == 4


def test_placement_proposes_an_existing_phase_first(project):
    out = _pack(project)
    sec = _section(out, "placement")
    phase = sec["phases"][0]
    assert phase["id"] == "P-pay" and phase["existing"] is True and phase["score"] > 0
    assert "P-ui" not in [p["id"] for p in sec["phases"]]
    assert sec["needs"] and sec["needs"][0]["id"] == "PAY-refund"
    assert sec["wave"] == "wave:1", "one after the wave of the proposed need"
    assert "payments" in sec["tags"] and not any(t.startswith("wave:") for t in sec["tags"])
    assert sec["priority"]["phase_median"] == 25
    assert sec["milestone"].startswith("unavailable")


def test_placement_marks_a_new_phase_as_a_proposal_when_nothing_overlaps(project):
    out = _pack(project, "quantum teleportation of zebra herds")
    sec = _section(out, "placement")
    assert [p for p in sec["phases"] if p["existing"]] == []
    assert sec["new_phase"]["proposal"] is True
    assert sec["new_phase"]["freeze"] == "warn"
    assert "no-deps" in sec["tags"]
    assert sec["wave"] == "wave:0"


def test_ids_names_the_prefixes_in_use_and_a_free_one(project):
    out = _pack(project)
    sec = _section(out, "ids")
    assert sec["rows"][0]["id"] == "PAY"
    st = fold(_events(project), strict=False)
    used = {i.split("-", 1)[0] for i in st.items}
    assert sec["free"] and sec["free"] not in used


def test_direction_and_milestone_are_unavailable_until_their_records_exist(project):
    out = _pack(project)
    for name in ("direction", "milestone"):
        sec = _section(out, name)
        assert sec["status"] == "unavailable" and sec["reason"], sec
        assert f"{name}: unavailable" in out.data["text"]


def test_agent_part_names_what_the_pack_did_not_do(project):
    out = _pack(project)
    sec = _section(out, "agent_part")
    said = " ".join(r["id"] for r in sec["rows"])
    for part in ("research", "architecture", "acceptance", "estimates", "decisions"):
        assert part in said
    assert str(Config.load(project).intake.deep_at_tasks) in sec["deep"]


# ------------------------------------------------------------------ caps and floors


def _many(repo, n):
    log = EventLog(repo, "agent-test")
    for i in range(n):
        _task(
            log,
            f"PAY-r{i:02d}",
            f"Refund a card payment case {i}",
            parent="P-pay",
            globs=[f"src/pay/r{i}.py"],
        )


def test_every_section_is_capped_and_says_what_it_left_out(project):
    _many(project, 30)
    out = _pack(project)
    cap = Config.load(project).intake.section_rows
    sec = _section(out, "open")
    assert len(sec["rows"]) <= cap
    assert sec["left_out"] == 32 - len(sec["rows"])
    assert f"left out: {sec['left_out']}" in out.data["text"]
    assert len(out.data["text"]) <= Config.load(project).intake.max_chars


def test_max_chars_bounds_the_whole_pack(project):
    _many(project, 30)
    out = _pack(project, max_chars=900)
    assert len(out.data["text"]) <= 900, len(out.data["text"])
    assert out.data["left_out"] > 0 and "left out:" in out.data["text"]
    assert [s["name"] for s in out.data["sections"]] == list(SECTIONS), "a cut pack keeps its shape"


def test_rows_and_sections_are_settable_per_call(project):
    _many(project, 30)
    out = _pack(project, rows=2, sections="open,placement")
    assert [s["name"] for s in out.data["sections"]] == ["open", "placement"]
    assert len(_section(out, "open")["rows"]) == 2


def test_an_unknown_section_is_refused_with_the_known_ones(project):
    out = _pack(project, sections="open,nonsense")
    assert out.exit == REFUSED and "nonsense" in out.reason and "placement" in out.reason


def test_relevance_uses_its_own_floor_not_the_duplicate_floor(project):
    (project / ".ddflow").mkdir(exist_ok=True)
    cfg = project / ".ddflow" / "config.toml"
    cfg.write_text("[dedupe]\nshow_floor = 0.99\nask_threshold = 0.99\n")
    assert "PAY-refund" in _ids(_pack(project), "open"), (
        "the duplicate floor must not hide a neighbour"
    )
    cfg.write_text("[intake]\nrelevance_floor = 0.99\n")
    assert _ids(_pack(project), "open") == []
    assert "PAY-refund" in _ids(_pack(project, floor=0.05), "open"), "the call overrides the knob"


def test_a_section_that_cannot_run_is_unavailable_with_the_reason(project, monkeypatch):
    from ddflow.services.intake import sections as S

    def boom(ctx):
        raise RuntimeError("the lint fell over")

    monkeypatch.setitem(S.BUILDERS, "gaps", boom)
    out = _pack(project)
    assert out.ok
    sec = _section(out, "gaps")
    assert sec["status"] == "unavailable" and "the lint fell over" in sec["reason"]
    assert "gaps: unavailable" in out.data["text"]
    assert _ids(out, "open"), "the other sections still answer"
    assert out.data["unavailable"] == ["direction", "gaps", "milestone"]


def test_the_phase_and_tag_filters_narrow_the_overlap(project):
    assert _ids(_pack(project, phase="P-ui"), "open") == []
    assert _ids(_pack(project, tag="wave:1"), "open") == ["PAY-ledger"]


def test_quick_depth_keeps_overlap_guidance_and_placement(project):
    out = _pack(project, depth="quick")
    assert [s["name"] for s in out.data["sections"]] == [
        "done",
        "open",
        "guidance",
        "placement",
        "agent_part",
    ]
    assert _pack(project, depth="deep").exit == REFUSED, (
        "deep is the agent's part, not a pack depth"
    )


# ------------------------------------------------------------------ read-only, one fold


def test_the_pack_appends_no_event(project):
    before = len(_events(project))
    assert _pack(project).ok
    assert len(_events(project)) == before


def test_one_load_and_one_fold_answer_every_section(project, monkeypatch):
    """The timing bound, counted: wall clock is no gate on a shared host, so the pack's cost
    is stated in the expensive operations it may perform beside a bare load and fold."""
    _many(project, 30)
    from ddflow.api import _base

    folds, reads, toks = [], [], []
    real_fold, real_read, real_tokens = _base.fold, EventLog.read_all, textsim.tokens
    monkeypatch.setattr(
        _base, "fold", lambda ev, **kw: folds.append(len(ev)) or real_fold(ev, **kw)
    )
    monkeypatch.setattr(EventLog, "read_all", lambda self: reads.append(1) or real_read(self))
    with read_memo():
        bare = _base._load_fresh(project)
        base_folds, base_reads = len(folds), len(reads)
        monkeypatch.setattr(textsim, "tokens", lambda *a: toks.append(1) or real_tokens(*a))
        out = _pack(project)
    assert out.ok
    assert len(folds) - base_folds == 1, folds
    assert len(reads) - base_reads <= base_reads, reads
    records = len(bare[2].items) + len(bare[2].bugs) + len(bare[2].lessons)
    # Each record is tokenised at most once for the pack's index and once by the retrieval
    # call; a row shown adds one more. Linear, with no pass per section.
    assert len(toks) <= 2 * records + 6 * Config.load(project).intake.section_rows + 8, len(toks)


def test_a_ten_item_project_gets_a_short_pack(repo):
    log = EventLog(repo, "agent-test")
    log.append("phase.added", "P1", {"title": "Reports"})
    for i in range(9):
        _task(
            log,
            f"R-{i}",
            f"Monthly report number {i} as a PDF export",
            parent="P1",
            globs=[f"r/{i}.py"],
        )
    out = _pack(repo, "export the monthly report as a spreadsheet")
    assert out.ok
    assert len(out.data["text"]) < 1500, (len(out.data["text"]), out.data["text"])
    assert [s["name"] for s in out.data["sections"]] == list(SECTIONS)


def test_an_empty_request_is_a_failure_not_an_empty_pack(project):
    out = _pack(project, "   ")
    assert out.exit == 1 and "request" in out.reason


# ------------------------------------------------------------------ knobs and the surface


def test_every_number_is_a_knob_with_the_shipped_default():
    cfg = Config().intake
    assert cfg.request_pack == "on"
    assert cfg.depth == "auto"
    assert cfg.max_chars == 6000
    assert cfg.relevance_floor == 0.2
    assert cfg.deep_at_tasks == 8
    assert cfg.sections == list(SECTIONS)
    assert (cfg.section_rows, cfg.neighbours, cfg.line_chars) == (5, 24, 72)
    assert (cfg.recent_days, cfg.lint_items) == (30, 2000)
    assert (cfg.why_words, cfg.prefix_chars) == (2, 3)


def test_the_knobs_are_settable_and_checked_from_the_cli(repo):
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "config", "--set", "intake.section_rows", "3")[0] == 0
    assert Config.load(repo).intake.section_rows == 3
    code, _out, err = run_cli(repo, "config", "--set", "intake.sections", "open,nonsense")
    assert code != 0 and "nonsense" in err
    assert run_cli(repo, "config", "--set", "intake.relevance_floor", "7")[0] != 0


def test_request_pack_off_refuses_and_says_how_to_turn_it_on(project):
    (project / ".ddflow").mkdir(exist_ok=True)
    (project / ".ddflow" / "config.toml").write_text('[intake]\nrequest_pack = "off"\n')
    out = _pack(project)
    assert out.exit == REFUSED and "intake.request_pack" in out.reason


def test_the_cli_prints_the_pack_and_appends_nothing(project):
    before = len(_events(project))
    code, out, err = run_cli(project, "plan", "request", REQUEST, "--rows", "2")
    assert code == 0, err
    for name in SECTIONS:
        assert f"{name}:" in out or f"## {name}" in out, (name, out)
    assert "PAY-refund" in out and "P-pay" in out
    assert len(_events(project)) == before, "a read verb is read-only"
    code, out, err = run_cli(project, "plan", "request", REQUEST, "--depth", "quick", "--json")
    assert code == 0, err
    data = json.loads(out)
    assert data["depth"] == "quick" and "bugs" not in [s["name"] for s in data["sections"]]


def test_plan_request_is_no_mcp_tool():
    from ddflow.surfaces.declared import plan

    cmd = next(c for c in plan.COMMANDS if c.path == ("plan", "request"))
    assert cmd.tool == "" and cmd.reason


def test_cut_never_exceeds_its_limit():
    from ddflow.services.intake.context import cut

    assert [len(cut("abcdef", n)) for n in (0, 1, 2, 6, 9)] == [0, 1, 2, 6, 6]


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
