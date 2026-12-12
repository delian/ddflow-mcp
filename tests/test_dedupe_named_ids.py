"""Bug Bf29855c414: an add that merely NAMES existing ids is not a duplicate of them.
A [named] candidate is listed for information; only a score at the threshold refuses."""

from __future__ import annotations

import subprocess

import pytest

import ddflow.api._dedupe as DD
from ddflow import api as A
from ddflow.infra.log import EventLog

ACP = "agent client protocol transport framing, handshake and capability negotiation over stdio"
SPAWN = "process spawning supervisor restarts crashed workers with exponential backoff timers"
TEXT = "Render the quarterly burndown chart from sprint velocity and publish it to the dashboard"


@pytest.fixture(autouse=True)
def _ask(monkeypatch):
    monkeypatch.setenv("DDFLOW_DEDUPE_ON_MATCH", "ask")
    monkeypatch.setenv("DDFLOW_DEDUPE_SHOW_FLOOR", "0.5")


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    log = EventLog(tmp_path, "seed")
    for pid, body in (("P-acp", ACP), ("P-spawn", SPAWN), ("P-view", TEXT)):
        log.append("phase.added", pid, {"title": pid, "body": body, "needs": [], "globs": []})
    return tmp_path


def test_a_body_citing_three_existing_ids_is_not_refused(repo):
    body = "Reuses P-acp, P-spawn and P-view for plumbing; the new work is unrelated to them."
    out = A.phase_add(repo, "P-new", title="Telemetry export", body=body, agent="a")
    assert out.exit == 0, out
    cands = {c["id"]: c for c in out.data.get("candidates", [])}
    assert {"P-acp", "P-spawn", "P-view"} <= set(cands), "named ids stay listed as information"
    assert all("named" in c["flags"] for c in cands.values())


def test_a_real_near_duplicate_is_still_refused_even_when_it_names_ids(repo):
    body = TEXT + " (see P-acp)"
    out = A.phase_add(repo, "P-dup", title="P-view", body=body, agent="a")
    assert out.exit == 3 and "possible duplicate" in out.reason, out
    assert out.data["candidates"][0]["id"] == "P-view"


def test_a_refusal_says_the_item_was_not_added(repo):
    """Bug Bffe85a63a5: the refusal printed candidate hints but never said the item was
    NOT created, so a script tailing the output read it as success. Say 'not added'."""
    body = TEXT + " (see P-acp)"
    out = A.phase_add(repo, "P-dup", title="P-view", body=body, agent="a")
    assert out.exit == 3
    assert "not added" in out.reason, out.reason


def test_a_refusal_lists_named_ids_apart_from_the_near_match(repo):
    body = TEXT + " (reuses P-acp and P-spawn)"
    out = A.phase_add(repo, "P-dup", title="P-view", body=body, agent="a")
    lines = out.reason.splitlines()
    split = next(i for i, ln in enumerate(lines) if ln.startswith("Also named"))
    assert any("P-view" in ln for ln in lines[:split])
    assert [ln for ln in lines[split + 1 :] if "P-acp" in ln or "P-spawn" in ln]
    assert not any("P-acp" in ln for ln in lines[:split])


def test_reason_keeps_a_below_floor_named_row_out_of_the_cause():
    from ddflow.api._dedupe_reason import reason

    near = {
        "id": "P-view",
        "kind": "phase",
        "state": "open",
        "score": 0.9,
        "title": "t",
        "shared": [],
        "flags": [],
    }
    cited = {**near, "id": "P-acp", "score": 0.2, "flags": ["named"]}
    lines = reason([near, cited], 0.5).splitlines()
    assert "P-view" in lines[1] and lines[2].startswith("Also named") and "P-acp" in lines[3]
    assert "Also named" not in reason([near], 0.5)


def test_the_ask_threshold_doc_agrees_with_what_a_named_id_does(repo):
    """Bug B243613aae0: the knob doc claimed naming an id asks whatever the score."""
    from ddflow.config_sections._docs import KNOB_DOCS

    doc = KNOB_DOCS["dedupe.ask_threshold"]
    low = A.phase_add(
        repo, "P-low", title="Telemetry", body="Uses P-acp for plumbing, nothing else.", agent="a"
    )
    assert low.exit == 0, low  # a named id below the threshold does not ask
    assert "naming an existing id, asks" not in doc
    assert "never refuses" in doc


def test_a_task_that_names_the_bug_it_tracks_is_related_not_duplicate(repo):
    """B7744f0e9b3: a feature task whose body cites the bug it implements is
    intentionally related to that bug, never refused as a duplicate."""
    summary = "the export drops duplicate sprint velocity rows"
    found = A.bug_found(repo, id="B-feature", summary=summary, no_task=True, agent="seed")
    assert found.exit == 0, found.reason
    body = "Fix B-feature: " + summary
    out = A.task_add(
        repo, "T-feature", title="Fix the sprint velocity export", body=body, agent="a"
    )
    assert out.exit == 0, out.reason
    assert out.data["related"] == "B-feature", out.data


def test_a_named_bug_does_not_hide_a_same_kind_near_duplicate(repo):
    found = A.bug_found(
        repo,
        id="B-feature",
        summary="the export drops duplicate sprint velocity rows",
        no_task=True,
        agent="seed",
    )
    assert found.exit == 0
    first = A.task_add(
        repo,
        "T-export",
        title="Fix sprint velocity export",
        body="drop duplicate sprint velocity rows in the export",
        agent="a",
        answer=DD.Answer("new"),
    )
    assert first.exit == 0
    out = A.task_add(
        repo,
        "T-near",
        title="Fix sprint velocity export",
        body="Fix B-feature: drop duplicate sprint velocity rows in the export",
        agent="b",
    )
    assert out.exit == 3, out
    assert out.data["candidates"][0]["id"] == "T-export"


def test_one_named_bug_is_linked_when_the_answer_targets_another_candidate(repo):
    """A task naming exactly one bug still links it when the caller answers related
    to a different candidate."""
    assert (
        A.bug_found(
            repo,
            id="B-feature",
            summary="the export drops duplicate sprint velocity rows",
            no_task=True,
            agent="seed",
        ).exit
        == 0
    )
    assert (
        A.task_add(
            repo,
            "T-export",
            title="Fix sprint velocity export",
            body="drop duplicate sprint velocity rows in the export",
            agent="a",
            answer=DD.Answer("new"),
        ).exit
        == 0
    )
    out = A.task_add(
        repo,
        "T-near",
        title="Fix sprint velocity export",
        body="Fix B-feature: drop duplicate sprint velocity rows in the export",
        agent="b",
        answer=DD.Answer("related", "T-export"),
    )
    assert out.exit == 0, out.reason
    links = [
        e
        for e in EventLog(repo, "seed").read_all()
        if e.kind == "link.recorded"
        and e.subject == "B-feature"
        and e.data.get("target") == "T-near"
    ]
    assert links, "the one named bug was not linked to the new task"


def test_task_bug_relation_can_be_disabled(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_DEDUPE_TASK_NAMES_BUG_RELATED", "false")
    found = A.bug_found(
        repo,
        id="B-feature",
        summary="the export drops duplicate sprint velocity rows",
        no_task=True,
        agent="seed",
    )
    assert found.exit == 0
    out = A.task_add(
        repo,
        "T-feature",
        title="Fix the sprint velocity export",
        body="Fix B-feature: the export drops duplicate sprint velocity rows",
        agent="a",
    )
    assert out.exit == 3, out


def test_a_named_bug_does_not_hide_another_high_score_bug(repo):
    named = A.bug_found(
        repo,
        id="B-tracked",
        summary="the export drops duplicate sprint velocity rows",
        no_task=True,
        agent="seed",
    )
    other = A.bug_found(
        repo,
        id="B-other",
        summary="Fix sprint velocity export: drop duplicate export rows",
        no_task=True,
        agent="seed",
        answer=DD.Answer("new"),
    )
    assert named.exit == 0 and other.exit == 0
    out = A.task_add(
        repo,
        "T-feature",
        title="Fix sprint velocity export",
        body="Fix B-tracked: this export code drops duplicate sprint velocity rows during generation and must be corrected",
        agent="a",
    )
    assert out.exit == 3, out
    rows = {c["id"]: c for c in out.data["candidates"]}
    assert rows["B-other"]["score"] >= 0.6 and "named" not in rows["B-other"]["flags"], rows
    assert "named" in rows["B-tracked"]["flags"], rows  # listed for information, not the cause


def test_identical_cross_kind_text_still_asks(repo):
    summary = "Fix sprint velocity export: drop duplicate export rows"
    found = A.bug_found(
        repo,
        id="B-feature",
        summary=summary,
        no_task=True,
        agent="seed",
    )
    assert found.exit == 0
    out = A.task_add(
        repo,
        "T-feature",
        title=summary,
        body=summary,
        agent="a",
    )
    assert out.exit == 3, out


def test_named_bug_own_id_verbatim_text_still_asks(repo):
    summary = "B-feature: Fix sprint velocity export: drop duplicate export rows"
    found = A.bug_found(
        repo,
        id="B-feature",
        summary=summary,
        no_task=True,
        agent="seed",
    )
    assert found.exit == 0
    out = A.task_add(
        repo,
        "T-feature",
        title=summary,
        body=summary,
        agent="a",
    )
    assert out.exit == 3, out
    assert out.data["candidates"][0]["id"] == "B-feature", out.data["candidates"]
    assert {"relation": "related", "target": "B-feature"} in out.data["options"], out.data[
        "options"
    ]


def test_named_identical_bug_against_its_task_is_related(repo):
    summary = "B-feature: Fix sprint velocity export: drop duplicate export rows"
    parent = A.task_add(
        repo,
        "T-parent",
        title="Sprint velocity export",
        agent="seed",
    )
    assert parent.exit == 0
    found = A.bug_found(
        repo,
        id="B-feature",
        summary=summary,
        item="T-parent",
        no_task=True,
        agent="seed",
    )
    assert found.exit == 0
    out = A.task_add(
        repo,
        "T-feature",
        title=summary,
        body=summary,
        parent="T-parent",
        agent="a",
    )
    assert out.exit == 0, out.reason
    assert out.data["related"] == "B-feature", out.data


def test_task_names_bug_related_holds_with_research_task_asks():
    """The named-bug exemption is independent of [dedupe].research_task_asks, while
    identical text still asks."""
    from types import SimpleNamespace

    from ddflow.services.similar import Candidate, related_only

    dd = SimpleNamespace(research_task_asks=True, task_names_bug_related=True)
    named = Candidate(id="B1", kind="bug", score=0.6, flags=("named",))
    assert related_only(named, "task", dd)
    ident = Candidate(id="B1", kind="bug", score=1.0, flags=("named", "identical"))
    assert not related_only(ident, "task", dd)
    off = SimpleNamespace(research_task_asks=True, task_names_bug_related=False)
    assert not related_only(named, "task", off)
    # Independent of research_task_asks both ways: the exemption holds with it False too.
    dd_false = SimpleNamespace(research_task_asks=False, task_names_bug_related=True)
    assert related_only(named, "task", dd_false)
    assert not related_only(
        named, "task", SimpleNamespace(research_task_asks=False, task_names_bug_related=False)
    )


def test_same_item_unquoted_bug_candidate_does_not_refuse(repo):
    parent = A.task_add(
        repo,
        "T-parent",
        title="Sprint velocity export",
        agent="seed",
    )
    assert parent.exit == 0
    found = A.bug_found(
        repo,
        id="B-feature",
        summary="Fix sprint velocity export: drop duplicate export rows",
        item="T-parent",
        no_task=True,
        agent="seed",
    )
    assert found.exit == 0
    out = A.task_add(
        repo,
        "T-feature",
        title="Fix sprint velocity export: drop duplicate export rows",
        body="Fix sprint velocity export: drop duplicate export rows",
        parent="T-parent",
        agent="a",
    )
    assert out.exit == 0, out.reason
    assert out.data["id"] == "T-feature"
    assert "B-feature" in [c["id"] for c in out.data["candidates"]], out.data["candidates"]
    assert any(
        e.kind == "task.added" and e.subject == "T-feature"
        for e in EventLog(repo, "seed").read_all()
    )


def test_a_task_sharing_only_the_bug_title_is_not_refused_as_its_duplicate(repo):
    """B5de55f0f64: equal titles are not duplication; only identical text refuses."""
    title = "Fix sprint velocity export"
    found = A.bug_found(
        repo,
        id="B-feature",
        summary=title,
        no_task=True,
        agent="seed",
    )
    assert found.exit == 0
    out = A.task_add(
        repo,
        "T-feature",
        title=title,
        body="Tracks B-feature: a unique tracker with entirely different wording about orchids",
        agent="a",
    )
    assert out.exit == 0, out.reason


def test_named_cross_kind_relates_an_identical_same_item_or_filed_against_bug():
    """B5de55f0f64: an identical named bug filed against / on the same item is related."""
    from types import SimpleNamespace

    cfg = SimpleNamespace(dedupe=SimpleNamespace(task_names_bug_related=True))
    rec = SimpleNamespace(kind="task", item="")
    for flag in ("same_item", "filed_against"):
        shown = [{"id": "B1", "kind": "bug", "flags": ["named", "identical", flag]}]
        assert DD._named_cross_kind(shown, rec, cfg).target == "B1", flag
    plain = [{"id": "B1", "kind": "bug", "flags": ["named", "identical"]}]
    assert DD._named_cross_kind(plain, rec, cfg).target == ""


def test_named_cross_kind_relates_an_identical_bug_filed_on_the_records_item():
    """B5de55f0f64: `rows` strips the same_item flag, so the item itself must decide."""
    from types import SimpleNamespace

    cfg = SimpleNamespace(dedupe=SimpleNamespace(task_names_bug_related=True))
    rec = SimpleNamespace(kind="task", item="T-parent")
    shown = [{"id": "B1", "kind": "bug", "flags": ["named", "identical"], "item": "T-parent"}]
    assert DD._named_cross_kind(shown, rec, cfg).target == "B1"


def test_warn_mode_never_refuses_an_identical_cross_kind_add(repo, monkeypatch):
    """B5de55f0f64 (review): on_match = warn prints candidates and adds, it never refuses."""
    monkeypatch.setenv("DDFLOW_DEDUPE_ON_MATCH", "warn")
    summary = "Fix sprint velocity export: drop duplicate export rows"
    assert A.bug_found(repo, id="B-feature", summary=summary, no_task=True, agent="seed").exit == 0
    out = A.task_add(repo, "T-feature", title=summary, body=summary, agent="a")
    assert out.exit == 0, out.reason
    assert out.data["id"] == "T-feature"
    assert "B-feature" in [c["id"] for c in out.data["candidates"]], out.data["candidates"]
    assert any(
        e.kind == "task.added" and e.subject == "T-feature"
        for e in EventLog(repo, "seed").read_all()
    )


def test_show_assessment_honours_related_only_before_refusing(repo):
    """B5de55f0f64 (review): a research note beside the task it governs is related, not a copy."""
    text = "Why does the sprint velocity export drop duplicate export rows during generation"
    out = A.research_add(
        repo,
        A.ResearchFinding(question=text, verdict="THEORETICAL", claim=text, id="R-note"),
        agent="seed",
    )
    assert out.exit == 0, out.reason
    task = A.task_add(repo, "T-feature", title=text + " today", body=text + " now", agent="a")
    assert task.exit == 0, task.reason
    assert "R-note" in [c["id"] for c in task.data["candidates"]], task.data["candidates"]
    assert any(
        e.kind == "task.added" and e.subject == "T-feature"
        for e in EventLog(repo, "seed").read_all()
    )


def _explicit_related_answer(repo, monkeypatch, knob: str):
    monkeypatch.setenv("DDFLOW_DEDUPE_TASK_NAMES_BUG_RELATED", knob)
    summary = "the export drops duplicate sprint velocity rows"
    assert A.bug_found(repo, id="B-feature", summary=summary, no_task=True, agent="seed").exit == 0
    assert (
        A.task_add(
            repo,
            "T-export",
            title="Fix sprint velocity export",
            body="drop duplicate sprint velocity rows in the export",
            agent="a",
            answer=DD.Answer("new"),
        ).exit
        == 0
    )
    out = A.task_add(
        repo,
        "T-near",
        title="Fix sprint velocity export",
        body="Fix B-feature: drop duplicate sprint velocity rows in the export",
        agent="b",
        answer=DD.Answer("related", "T-export"),
    )
    assert out.exit == 0, out.reason
    links = [
        e
        for e in EventLog(repo, "seed").read_all()
        if e.kind == "link.recorded"
        and e.subject == "B-feature"
        and e.data.get("target") == "T-near"
    ]
    return out, links


def test_an_explicit_related_answer_links_the_named_bug_when_the_knob_is_on(repo, monkeypatch):
    out, links = _explicit_related_answer(repo, monkeypatch, "true")
    assert links, out.data


def test_an_explicit_related_answer_does_not_link_the_named_bug_when_the_knob_is_off(
    repo, monkeypatch
):
    """task_names_bug_related = false holds for an explicit answer too (B5de55f0f64)."""
    _out, links = _explicit_related_answer(repo, monkeypatch, "false")
    assert not links, links


def test_an_identical_bug_filed_on_the_records_item_does_not_refuse(repo):
    """B5de55f0f64 (review): every asking candidate exempt -> the add proceeds, no fallback refusal."""
    summary = "Fix sprint velocity export: drop duplicate export rows"
    assert A.task_add(repo, "T-parent", title="Sprint velocity export", agent="seed").exit == 0
    assert (
        A.bug_found(
            repo, id="B-feature", summary=summary, item="T-parent", no_task=True, agent="seed"
        ).exit
        == 0
    )
    out = A.task_add(repo, "T-feature", title=summary, parent="T-parent", agent="a")
    assert out.exit == 0, out.reason
    assert "B-feature" in [c["id"] for c in out.data["candidates"]], out.data["candidates"]


def test_a_short_text_is_not_refused_on_the_score_of_another_candidate(repo):
    """B5de55f0f64 (review): min_words holds in the ask path too."""
    assert A.task_add(repo, "T-parent", title="Parent thing", agent="seed").exit == 0
    assert (
        A.task_add(repo, "T-other", title="rows export", agent="seed", answer=DD.Answer("new")).exit
        == 0
    )
    assert (
        A.bug_found(
            repo, id="B-short", summary="export rows", item="T-parent", no_task=True, agent="seed"
        ).exit
        == 0
    )
    out = A.task_add(repo, "T-short", title="export rows", parent="T-parent", agent="a")
    assert out.exit == 0, out.reason


def test_the_dry_run_agrees_with_the_add_for_an_exempt_same_item_bug(repo):
    """B5de55f0f64 (review): `--check` must not say would_ask when the add proceeds."""
    from conftest import run_cli

    summary = "Fix sprint velocity export: drop duplicate export rows"
    assert A.task_add(repo, "T-parent", title="Sprint velocity export", agent="seed").exit == 0
    assert (
        A.bug_found(
            repo, id="B-feature", summary=summary, item="T-parent", no_task=True, agent="seed"
        ).exit
        == 0
    )
    code, out, err = run_cli(
        repo,
        "--json",
        "task",
        "add",
        "T-feature",
        "--title",
        summary,
        "--parent",
        "T-parent",
        "--check",
    )
    assert code in (0, 2), err
    assert __import__("json").loads(out)["would_ask"] is False, out
    assert A.task_add(repo, "T-feature", title=summary, parent="T-parent", agent="a").exit == 0
