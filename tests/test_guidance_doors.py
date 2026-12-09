"""B86f685aa08: pinned guidance must not starve the claim, gate-status and review doors.

The doors have a budget of a quarter of `[session].brief_max_tokens` (300 tokens). Pinned rules
are quoted whole, and they came off that budget first: with pinned text larger than it, no
decision, no path rule and no lesson was ever delivered.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import review as RVAPI
from ddflow.api._base import _load
from ddflow.core.budget import Budget
from ddflow.infra.log import EventLog
from ddflow.services.guidance import inject as GI
from ddflow.services.guidance import retrieve as RT
from ddflow.services.guidance.record import GuidanceRecord, Scope

#: What must reach every door: a decision and a rule that govern the item's files, a lesson on them.
GOVERNING = ("D-zebra-path", "r-zebra-path", "L-zebra")


def _project(repo: Path) -> None:
    assert run_cli(repo, "init")[0] == 0
    rules = repo / ".ddflow" / "rules"
    rules.mkdir(parents=True, exist_ok=True)
    # one pinned rule, alone far larger than the door budget
    (rules / "r-pinned.toml").write_text(
        'id = "r-pinned"\ntitle = "Pinned law"\nenforcement = "block"\n\n'
        + "never lose a write. " * 200
        + "\n",
        encoding="utf-8",
    )
    # two project-wide advisory rules take the reserved slots, ahead of the path rule
    for rid in ("r-aaa", "r-bbb"):
        (rules / f"{rid}.toml").write_text(
            f'id = "{rid}"\ntitle = "{rid}"\n\n' + f"{rid} keep things tidy. " * 40 + "\n",
            encoding="utf-8",
        )
    (rules / "r-zebra-path.toml").write_text(
        'id = "r-zebra-path"\ntitle = "Zebra files"\nglobs = ["src/zebra/*"]\n\n'
        "close the zebra handle\n",
        encoding="utf-8",
    )
    code, out, err = run_cli(repo, "rule", "sync")
    assert code == 0, out + err
    log = EventLog(repo, "a1")
    log.append(
        "task.added",
        "T1",
        {"title": "rotate the zebra cache", "kind": "task", "globs": ["src/zebra/*"]},
    )
    # project-wide decisions rank ahead of the file-scoped one
    for i in range(3):
        log.append(
            "decision.recorded",
            f"D-wide-{i}",
            {"title": f"wide {i}", "decision": f"project wide matter {i} " * 40},
        )
    log.append(
        "decision.recorded",
        "D-zebra-path",
        {"title": "Zebra", "decision": "flush before rotate " * 40, "globs": ["src/zebra/*"]},
    )
    log.append(
        "lesson.recorded",
        "L-zebra",
        {"title": "zebra lesson", "rule": "sync the disk too " * 20, "globs": ["src/zebra/*"]},
    )


def _missing(text: str) -> list[str]:
    body = text.split("left out:", maxsplit=1)[0]
    return [i for i in GOVERNING if f"[{i}]" not in body]


def test_claim_and_gate_status_deliver_past_large_pinned_guidance_B86f685aa08(repo):
    _project(repo)
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="a1")
    assert code == 0, err
    assert "[r-pinned] (rule, block, pinned)" in out, out
    assert _missing(out) == [], out
    code, out, err = run_cli(repo, "gate", "status", "T1", agent="a1")
    assert code == 0, err
    assert _missing(out) == [], out


def test_a_review_prompt_delivers_the_path_decision_and_rule_B86f685aa08(repo):
    _project(repo)
    _log, cfg, st = _load(repo, "a1")
    ctx = RVAPI._with_guidance("c", cfg, st, "T1", "critic", lambda _m: None)
    for rid in ("D-zebra-path", "r-zebra-path"):
        assert f"[{rid}]" in ctx, ctx


def test_each_kind_of_record_keeps_its_best_hit_under_any_budget_B86f685aa08(repo):
    _project(repo)
    log = EventLog(repo, "a1")
    log.append("memory.recorded", "M-zebra", {"text": "the zebra cache is on the scratch disk"})
    log.append(
        "research.recorded",
        "R-zebra",
        {
            "question": "does rotating the zebra cache lose writes?",
            "claim": "rotating the zebra cache without a flush loses writes",
            "verdict": "CONFIRMED",
        },
    )
    _log, cfg, st = _load(repo, "a1")
    got = RT.retrieve(
        cfg, st, globs=["src/zebra/*"], text="rotate the zebra cache", budget=Budget(1, "tokens")
    )
    assert {"lesson:L-zebra", "memory:M-zebra", "research:R-zebra"} <= set(got.shown), got.text


def test_the_block_goes_past_the_budget_only_by_what_is_never_starved_B86f685aa08(repo):
    _project(repo)
    _log, cfg, st = _load(repo, "a1")
    budget = GI.door_budget(cfg)
    got = RT.retrieve(cfg, st, globs=["src/zebra/*"], text="rotate", budget=budget)
    # what is never starved sits in the guidance block; the index adds at most one budget more
    assert budget.cost(got.text) <= budget.cost(got.guidance.text) + budget.limit, got.text
    # and the guidance block itself is bounded: pinned text and a few clipped quotes
    quoted = [a.record.id for a in got.guidance.shown if a.record.id not in got.guidance.pinned]
    assert len(quoted) <= cfg.session.claim_rules_reserved + 3, quoted


def _rec(rid, *, kind="decision", globs=(), enf="advisory", body="do it"):
    return GuidanceRecord(
        id=rid, kind=kind, title=rid, body=body, scope=Scope(globs=tuple(globs)), enforcement=enf
    )


def test_pinned_and_reserved_text_does_not_spend_the_budget_of_the_rest():
    records = [
        _rec("pin", kind="rule", enf="block", body="always " * 300),
        _rec("r-wide", kind="rule", body="tidy " * 100),
        _rec("d-a", globs=["src/*"], body="first"),
        _rec("d-b", globs=["src/*"], body="second"),
    ]
    got = GI.inject(records, globs=["src/x"], budget=Budget(600, "chars"), reserve_rules=1)
    assert [a.record.id for a in got.shown] == ["pin", "r-wide", "d-a", "d-b"], got.text
    assert not got.trimmed


def test_each_scoped_category_keeps_its_best_item_and_the_rest_is_still_cut():
    records = [
        _rec("d-wide", body="wide matter " * 40),
        _rec("d-path", globs=["src/*"], body="path matter " * 40),
        _rec("d-path-2", globs=["src/*"], body="other matter " * 40),
        _rec("r-path", kind="rule", globs=["src/*"], body="rule matter " * 40),
    ]
    got = GI.inject(records, globs=["src/x"], budget=Budget(1, "chars"))
    shown = [a.record.id for a in got.shown]
    # the budget holds the first in rank order; the scoped floors are added, they displace nothing
    assert shown == ["d-wide", "d-path", "r-path"], got.text
    assert got.trimmed == ("d-path-2",), got.trimmed


def test_a_floor_that_repeats_a_shown_text_is_not_also_counted_as_folded():
    records = [
        _rec("d-wide", body="same words"),
        _rec("d-path", globs=["src/*"], body="same words"),
    ]
    for r in records:
        r.title = "Same"
    got = GI.inject(records, globs=["src/x"], budget=Budget(500, "chars"))
    # the files' own decision is still quoted (never starved), so nothing was folded away
    assert [a.record.id for a in got.shown] == ["d-wide", "d-path"], got.text
    assert got.duplicates == 0 and got.trimmed == ()


def test_a_twin_of_a_quoted_floor_is_counted_as_folded_not_lost():
    records = [
        _rec("d-wide", body="short"),
        _rec("d-path", globs=["src/*"], body="long text " * 40),
        _rec("d-path-twin", globs=["src/*"], body="long text " * 40),
    ]
    records[2].title = records[1].title
    got = GI.inject(records, globs=["src/x"], budget=Budget(60, "chars"))
    assert [a.record.id for a in got.shown] == ["d-wide", "d-path"], got.text
    assert got.duplicates == 1 and got.trimmed == ()
