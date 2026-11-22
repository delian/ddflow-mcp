"""Preparing a review run for read-only reviewer agents (RR-prepare, D-roadmap-review-modes).

The split of the open work into bounded slices (pure), then the run directory against a real
repository: one data file and one rendered brief per slice, the decisions and the bugs, a manifest,
a `findings/` directory and nothing else writable, and the queue left exactly as it was.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_roadmap_review_check import item, queue

from ddflow.api import roadmap as R
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as APV
from ddflow.services.roadmap_review import prepare as PP


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *APV.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


def phases_with(**counts: int) -> dict:
    """A queue with phases (oldest first as named) holding that many open tasks each."""
    items = []
    for n, (pid, k) in enumerate(counts.items()):
        items.append(
            item(
                pid, kind="phase", globs=[], parent="", created_at=f"2026-10-{n + 1:02d}T00:00:00Z"
            )
        )
        items += [item(f"{pid}-t{i:02d}", parent=pid) for i in range(k)]
    snap = {i["id"]: i for i in items}
    return snap


# -- the split --------------------------------------------------------------------------------


def test_phases_are_packed_oldest_first_until_a_slice_would_pass_the_bound():
    snap = phases_with(PA=3, PB=4, PC=2, PD=5)
    doms = PP.split_tasks(snap, by="phase", per_domain=6)
    assert [d.name for d in doms] == ["d01", "d02", "d03"]
    assert [d.phases for d in doms] == [["PA"], ["PB", "PC"], ["PD"]]
    assert [len(d.ids) for d in doms] == [3, 6, 5]
    assert not any(d.chunk for d in doms)


def test_a_phase_larger_than_the_bound_is_cut_into_chunks_and_never_mixed_with_others():
    snap = phases_with(PA=2, PB=9, PC=1)
    doms = PP.split_tasks(snap, by="phase", per_domain=4)
    assert [len(d.ids) for d in doms] == [2, 4, 4, 1, 1]
    assert [d.chunk for d in doms] == [False, True, True, True, False]
    assert doms[1].phases == ["PB"] and doms[3].phases == ["PB"]
    every = [t for d in doms for t in d.ids]
    assert sorted(every) == sorted(
        i for i in snap if snap[i]["kind"] != "phase"
    )  # none lost, none twice


def test_by_all_ignores_phases_and_every_slice_respects_the_bound():
    snap = phases_with(PA=3, PB=4)
    doms = PP.split_tasks(snap, by="all", per_domain=3)
    assert [len(d.ids) for d in doms] == [3, 3, 1]
    assert all(len(d.ids) <= 3 for d in doms)


def test_settled_items_phases_and_unphased_work_are_handled():
    snap = phases_with(PA=2)
    snap["gone"] = item("gone", state="done", parent="PA")
    snap["loose"] = item("loose", parent="")
    doms = PP.split_tasks(snap, by="phase", per_domain=10)
    ids = [t for d in doms for t in d.ids]
    assert "gone" not in ids and "loose" in ids and "PA" not in ids
    assert PP.split_tasks({}, by="phase", per_domain=5) == []


def test_a_bound_of_one_still_terminates_and_covers_everything():
    snap = phases_with(PA=3)
    assert [len(d.ids) for d in PP.split_tasks(snap, by="phase", per_domain=1)] == [1, 1, 1]


# -- the data files ---------------------------------------------------------------------------


def test_a_task_doc_carries_bodies_cut_at_the_bound_and_the_state_of_what_lies_outside():
    snap = queue(
        item("A", body="x" * 50, needs=["B", "DONE1", "GHOST"]),
        item("B", parent="Q"),
        item("DONE1", state="done"),
    )
    (dom,) = [d for d in PP.split_tasks(snap, by="phase", per_domain=1) if d.ids == ["A"]]
    doc = PP.task_doc(snap, dom, body_max=10, run="r1")
    (t,) = doc["tasks"]
    assert t["body"] == "x" * 10 and t["body_cut_at"] == 10 and doc["bodies_cut"] == 1
    outside = doc["needs_outside_this_domain"]
    assert outside["DONE1"]["state"] == "done" and outside["GHOST"] == {"state": "missing"}
    assert "B" in outside
    uncut = PP.task_doc(snap, dom, body_max=0, run="r1")["tasks"][0]
    assert len(uncut["body"]) == 50 and "body_cut_at" not in uncut


def test_a_phase_body_cut_is_marked_and_counted_like_a_task_body():
    snap = queue(item("A"))
    snap["P"] = {**snap["P"], "body": "p" * 30}
    (dom,) = PP.split_tasks(snap, by="phase", per_domain=5)
    doc = PP.task_doc(snap, dom, body_max=10, run="r")
    assert doc["phases"][0]["body_cut_at"] == 10 and doc["bodies_cut"] == 1


def test_the_reviewer_instructions_allow_the_commands_they_tell_the_reviewer_to_run():
    text = (
        Path(PP.__file__).parents[2] / "templates" / "prompts" / "roadmap_review.md"
    ).read_text()
    allowed = text.split("read-only commands", 1)[1].split("Do not run", 1)[0]
    assert "git ls-tree -r main" in text and "ls-tree" in allowed


def test_the_index_lists_every_open_work_item_and_no_phase_or_settled_one():
    snap = phases_with(PA=2)
    snap["gone"] = item("gone", state="done", parent="PA")
    ids = [row[0] for row in PP.index_doc(snap)]
    assert ids == ["PA-t00", "PA-t01"]


def test_decisions_and_bugs_texts_are_cut_and_say_so():
    doc = PP.decisions_doc(
        [{"id": "D1", "text": "y" * 30}], [{"id": "r1", "text": "z"}], run="r", body_max=5
    )
    assert doc["decisions"][0]["text"] == "yyyyy" and doc["decisions"][0]["text_cut_at"] == 5
    assert "text_cut_at" not in doc["rules"][0]
    bugs = PP.bugs_doc([{"id": "B1", "summary": "s" * 9}], run="r", body_max=4)
    assert bugs["bugs"][0]["summary"] == "ssss" and bugs["bugs"][0]["summary_cut_at"] == 4


def test_the_brief_variables_name_the_slice_and_its_one_writable_file():
    dom = PP.Domain("d02", "bugs", [], ["B1", "B2"])
    v = PP.brief_vars(dom, run="r9", max_findings=7, body_max=0)
    assert v["findings_file"] == "findings/d02.json" and v["data_file"] == "bugs.json"
    assert v["records"] == "2" and v["body_max_chars"] == "no cut" and v["max_findings"] == "7"
    assert set(PP.SCOPE_TEXT) == set(PP.KINDS)


# -- the run directory ------------------------------------------------------------------------


def _seed(repo):
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P1", "--title", "first phase")
    run_cli(repo, "phase", "add", "P2", "--title", "second phase")
    for tid, phase in (("A", "P1"), ("B", "P1"), ("C", "P2")):
        run_cli(repo, "task", "add", tid, "--phase", phase, "--title", f"task {tid}",
                "--globs", f"{tid.lower()}.py", "--body", "does " + tid + " " * 3 + "things")  # fmt: skip
    run_cli(repo, "decision", "add", "--id", "D-one", "--title", "one", "--decision", "do it this way",
            "--context", "because", "--consequences", "none")  # fmt: skip
    run_cli(repo, "bug", "found", "--id", "Bx1", "--summary", "something breaks", "--no-task")


def _events(repo) -> int:
    return len(EventLog(repo, "probe").read_all())


def _api(repo, **args):
    return R.review(repo, {"action": "prepare", **args})


def test_a_run_holds_a_slice_file_and_a_brief_each_the_decisions_the_bugs_and_a_manifest(repo):
    _seed(repo)
    before = _events(repo)
    out = _api(repo, id="run1")
    assert out.exit == 0, out.reason
    root = Path(out.data["dir"])
    assert root == repo / ".ddflow" / "local" / "reviews" / "run1"
    assert (root / ".gitignore").read_text().strip().endswith("*")  # never committed
    manifest = json.loads((root / "manifest.json").read_text())
    kinds = [d["kind"] for d in manifest["domains"]]
    assert kinds == ["tasks", "decisions", "bugs"]
    assert manifest["schema"] == "roadmap-review-run@1" and manifest["queue_digest"]
    for d in manifest["domains"]:
        assert (root / d["data"]).is_file() and (root / d["brief"]).is_file()
    assert (root / "findings").is_dir() and list((root / "findings").iterdir()) == []
    tasks = json.loads((root / manifest["domains"][0]["data"]).read_text())
    assert sorted(t["id"] for t in tasks["tasks"]) == ["A", "B", "C"]
    assert [p["id"] for p in tasks["phases"]] == ["P1", "P2"]
    assert any(
        d["id"] == "D-one" for d in json.loads((root / "decisions.json").read_text())["decisions"]
    )
    assert json.loads((root / "bugs.json").read_text())["bugs"][0]["id"] == "Bx1"
    assert {r[0] for r in json.loads((root / "index.json").read_text())} >= {"A", "B", "C"}
    assert _events(repo) == before  # a preparation changes nothing in the queue


def test_the_briefs_are_rendered_name_the_findings_file_and_forbid_a_mechanical_claim(repo):
    _seed(repo)
    root = Path(_api(repo, id="run2").data["dir"])
    brief = (root / "briefs" / "d01.md").read_text()
    assert "{{" not in brief and "}}" not in brief  # nothing left unrendered
    assert "findings/d01.json" in brief and "domains/d01.json" in brief
    assert "READ-ONLY" in brief and "`class` is ALWAYS `proposal`" in brief
    assert "at most 80 findings" in brief and "run2" in brief
    assert "CONTRADICTIONS" in (root / "briefs" / "d02.md").read_text()
    assert "already fixed on main" in (root / "briefs" / "d03.md").read_text()


def test_findings_written_to_the_documented_shape_pass_the_check(repo, tmp_path):
    _seed(repo)
    root = Path(_api(repo, id="run3").data["dir"])
    findings = [
        {"kind": "missing_need", "class": "proposal", "ids": ["B", "A"],
         "detail": "B uses what A builds", "evidence": "b.py imports a.py",
         "op": {"op": "needs_add", "id": "B", "dep": "A"}},
        {"kind": "redescribe", "class": "proposal", "ids": ["C"], "detail": "thin body",
         "evidence": "", "op": None},
    ]  # fmt: skip
    path = root / "findings" / "d01.json"
    path.write_text(json.dumps(findings))
    code, out, err = run_cli(repo, "--json", "roadmap", "review", "check", str(path))
    assert code == 0, (out, err)
    assert json.loads(out)["clean"] is True


def test_a_reviewer_cannot_make_its_finding_mechanical(repo):
    _seed(repo)
    root = Path(_api(repo, id="run4").data["dir"])
    bad = [{"kind": "overlap", "class": "mechanical", "ids": ["A", "B"], "detail": "x",
            "evidence": "", "op": {"op": "needs_add", "id": "B", "dep": "A"}}]  # fmt: skip
    path = root / "findings" / "d01.json"
    path.write_text(json.dumps(bad))
    code, out, _err = run_cli(repo, "--json", "roadmap", "review", "check", str(path))
    d = json.loads(out)
    assert code == 1 and d["by_code"].get("not_mechanical") == 1
    assert d["downgraded"][0]["class"] == "proposal"  # kept as a proposal, never applied


def test_a_name_in_use_a_path_in_the_name_and_an_empty_queue_are_refused_or_nothing(repo):
    run_cli(repo, "init")
    assert _api(repo).exit == 2  # nothing to review
    _seed(repo)
    assert _api(repo, id="dup").exit == 0
    again = _api(repo, id="dup")
    assert again.exit == 3 and "already exists" in again.reason
    assert _api(repo, id="../escape").exit == 1 and _api(repo, id=".hidden").exit == 1
    assert not (repo / ".ddflow" / "local" / "escape").exists()


def test_the_run_id_defaults_to_a_new_one_each_time(repo):
    _seed(repo)
    a, b = _api(repo).data["run"], _api(repo).data["run"]
    assert a.startswith("rp-") and a != b


def test_the_knobs_bound_the_slices_and_move_the_directory(repo):
    _seed(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text('[roadmap]\ndomain_tasks = 1\ndomain_by = "all"\nreviews_dir = "out/reviews"\n'
                   "max_findings = 3\nbody_max_chars = 4\n")  # fmt: skip
    out = _api(repo, id="run5")
    assert out.exit == 0, out.reason
    root = repo / "out" / "reviews" / "run5"
    assert root.is_dir()
    task_slices = [d for d in out.data["domains"] if d["kind"] == "tasks"]
    assert len(task_slices) == 3 and all(d["records"] == 1 for d in task_slices)
    data = json.loads((root / task_slices[0]["data"]).read_text())
    assert (
        data["tasks"][0]["body_cut_at"] == 4
        and "at most 3 findings" in (root / task_slices[0]["brief"]).read_text()
    )


def test_the_knobs_refuse_a_path_out_of_the_repository_and_a_zero_bound():
    from ddflow.config_sections import roadmap as RC

    check = {f.name: f.default for f in RC.RoadmapConfig.__dataclass_fields__.values()}
    assert check["domain_by"] == "phase" and check["domain_tasks"] == 80
    from ddflow.config_sections._docs import DECLARED

    dirs, tasks = DECLARED["roadmap.reviews_dir"], DECLARED["roadmap.domain_tasks"]
    assert dirs.check("/etc") and dirs.check("a/../b") and not dirs.check(".ddflow/local/reviews")
    assert tasks.check(0) and not tasks.check(5)


def test_the_reviewer_instructions_are_a_registered_overridable_template(repo):
    from ddflow.services import prompts as P

    assert "roadmap_review" in P.TEMPLATE_NAMES
    _seed(repo)
    override = repo / ".ddflow" / "prompts"
    override.mkdir(parents=True)
    (override / "roadmap_review.md").write_text(
        "MINE {{ run }} {{ findings_file }} {{ scope_text }}"
    )
    root = Path(_api(repo, id="run6").data["dir"])
    assert (root / "briefs" / "d01.md").read_text().startswith("MINE run6 findings/d01.json")


def test_the_cli_prepares_a_run_and_lists_its_slices(repo):
    _seed(repo)
    code, out, err = run_cli(repo, "roadmap", "review", "prepare", "cliRun")
    assert code == 0, err
    assert "cliRun" in out and "d01" in out
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    assert not state.cadences  # preparing records no pass: only a run of the pass does


def test_a_reviews_dir_that_is_a_file_is_a_failure_not_a_traceback(repo):
    _seed(repo)
    cfg = repo / ".ddflow" / "config.toml"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text('[roadmap]\nreviews_dir = "blocker"\n')
    (repo / "blocker").write_text("a file where the directory should be")
    out = _api(repo, id="x1")
    assert out.exit == 1 and "cannot write the run directory" in out.reason
