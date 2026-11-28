"""B91e1d67c87: project rules reach a fresh session, a subagent and a claim.

With a few advisory rules and hundreds of decisions the brief cut every rule ("7 more cut"),
the launch brief carried none and the claim block spent its budget on warn-level decisions.
A short charter (id and title, one line each) is reserved first and never cut.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import _dedupe as DD
from ddflow.api import decisions as decisions_api
from ddflow.api import lifecycle
from ddflow.api import rules as rules_api
from ddflow.api._base import _load
from ddflow.core.budget import Budget
from ddflow.services.guidance import charter as CH
from ddflow.services.guidance import inject as GI
from ddflow.services.guidance.record import GuidanceRecord
from ddflow.services.rules import Rule

RULES = 7
DECISIONS = 120


#: How many times this module built the 7-rule, 120-decision project, and how many CLI processes the
#: build started. B95b5cf6816: each test used to build it again through 128 `run_cli` subprocesses
#: (~1.5 s of interpreter start each under host load, ~3 minutes per test), so five tests timed out
#: together. Now the records go in through the API in this process (the same add functions the CLI
#: calls), the project is built ONCE per test process, and each test gets a private copy of it.
_BUILDS = {"n": 0, "cli": 0}


def _cli(repo: Path, *argv: str) -> tuple[int, str, str]:
    _BUILDS["cli"] += 1
    return run_cli(repo, *argv)


def _build(repo: Path) -> None:
    _BUILDS["n"] += 1
    assert _cli(repo, "init")[0] == 0
    (repo / "CLAUDE.md").write_text("# rules\n")
    for i in range(RULES):
        rule = Rule(
            id=f"r-charter{i}",
            title=f"Charter title {i}",
            content=f"rule {i} says: " + "keep things tidy. " * 30,
        )
        out = rules_api.rule_add(repo, rule, dedup_answer=rules_api.RuleDedupAnswer.parse("new"))
        assert out.exit == 0, out.reason
    for i in range(DECISIONS):
        draft = decisions_api.Draft(
            id=f"D-w{i:03d}",
            title=f"warn decision {i}",
            decision="the zebra cache is rotated by size. " * 30,
            answer=DD.Answer(relation="new"),
        )
        out = decisions_api.decision_add(repo, draft)
        assert out.exit == 0, out.reason
    assert _cli(repo, "task", "add", "T1", "--title", "zebra", "--globs", "src/z.py")[0] == 0


@pytest.fixture(scope="session")
def built(tmp_path_factory) -> Path:
    """The project, built once per test process (session scope: xdist interleaving modules on one
    worker does not tear it down and build it again) (a real git repository, as the `repo` fixture makes)."""
    root = tmp_path_factory.mktemp("guidance") / "proj"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    for k, v in (
        ("user.email", "t@example.com"),
        ("user.name", "Test"),
        ("commit.gpgsign", "false"),
    ):
        subprocess.run(["git", "-C", str(root), "config", k, v], check=True)
    (root / "README.md").write_text("# proj\n")
    subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
    _build(root)
    return root


def _project(repo: Path, built: Path) -> None:
    """`repo` becomes a private copy of the module's project: a test that changes config changes
    only its own copy."""
    shutil.rmtree(repo)
    shutil.copytree(built, repo, symlinks=True)


def test_the_brief_lists_every_rule_charter_line(repo, built):
    _project(repo, built)
    data = lifecycle.brief(repo, item="T1", agent="a1").data
    for i in range(RULES):
        assert f"r-charter{i}" in data["text"] and f"Charter title {i}" in data["text"], i
    assert "more cut to fit session.brief_max_tokens: r-" not in data["text"]
    assert data["approx_tokens"] <= 1200 * 1.05


def test_a_pinned_rule_survives_the_cut():
    pinned = GuidanceRecord(id="r-pin", kind="rule", title="Pinned law", body="never",
                            enforcement="block")  # fmt: skip
    advice = [GuidanceRecord(id=f"r-a{i}", kind="rule", title=f"A {i}") for i in range(30)]
    got = CH.lines([*advice, pinned], tokens=60, title_chars=100)
    assert "r-pin" in got[0] and "pinned" in got[0]  # leads, so a cut from the bottom spares it
    assert "more rules: r-a" in got[-1]  # the cut names what it dropped


def test_the_launch_brief_carries_the_charter(repo, built):
    _project(repo, built)
    out = run_cli(repo, "brief", "--for-agent", "sub-1", "T1")[1]
    for i in range(RULES):
        assert f"r-charter{i}" in out, i


def test_the_charter_cap_is_a_knob(repo, built):
    _project(repo, built)
    assert run_cli(repo, "config", "session.rules_charter_tokens", "0")[0] == 0
    text = lifecycle.brief(repo, item="T1", agent="a1").data["text"]
    assert "Charter title 0" not in text


def test_the_claim_block_reserves_slots_for_rules(repo, built):
    _project(repo, built)
    _log, cfg, st = _load(repo, "a1")
    got = GI.for_item(cfg, st, "T1", budget=GI.door_budget(cfg))
    held = [r.id for r in got.records("rule")]
    assert len(held) == cfg.session.claim_rules_reserved == 2
    assert all(i.startswith("r-charter") for i in held), held
    none = GI.for_item(cfg, st, "T1", budget=Budget(1, "tokens"), reserve_rules=0)
    assert none.records("rule") == []


def test_the_charter_survives_the_backstop_on_a_tiny_budget(repo, built):
    _project(repo, built)
    assert run_cli(repo, "config", "session.brief_max_tokens", "420")[0] == 0
    data = lifecycle.brief(repo, item="T1", agent="a1").data
    for i in range(RULES):
        assert f"r-charter{i}" in data["text"], (i, data["text"])
    assert data["approx_tokens"] <= 420 * 1.1


def test_a_charter_that_cannot_fit_is_counted_not_dumped():
    rules = [GuidanceRecord(id=f"r-x{i}", kind="rule", title="T" * 90) for i in range(8)]
    got = CH.lines(rules, tokens=3, title_chars=100)
    assert len(got) == 1 and "8 more rules: r-x0, r-x1" in got[0] and "and 2 more" in got[0]


def test_a_pinned_rule_is_listed_even_when_the_charter_has_no_room():
    pinned = GuidanceRecord(id="r-pin", kind="rule", title="Pinned law", enforcement="block")
    plain = [GuidanceRecord(id=f"r-p{i}", kind="rule", title="x") for i in range(4)]
    got = CH.lines([*plain, pinned], tokens=1, title_chars=100)
    assert got[0].startswith("- [r-pin]") and "more rules: r-p0" in got[-1]


def test_the_cut_line_is_reserved_only_for_the_rules_after_the_one_listed():
    rules = [GuidanceRecord(id=f"r-{c}", kind="rule", title="t") for c in "ab"]
    exact = (
        CH.approx_tokens(CH.HEADING)
        + CH.approx_tokens(CH.LEAD)
        + CH.approx_tokens("- [r-a] t")
        + CH.approx_tokens(CH._more(rules[1:]))
    )
    got = CH.lines(rules, tokens=exact, title_chars=100)
    # reserving the cut line for BOTH rules would have dropped the first one
    assert got == ["- [r-a] t", "- [r-b] t"]


def test_a_rule_the_charter_cut_keeps_its_text_in_the_rules_block():
    from types import SimpleNamespace

    from ddflow.api.lifecycle.brief import _rules_block

    listed = GuidanceRecord(id="r-listed", kind="rule", title="L", body="listed body")
    cut = GuidanceRecord(id="r-cut", kind="rule", title="C", body="cut body")
    gov = SimpleNamespace(records=lambda kind: [listed, cut])
    got = _rules_block(gov, charter="- [r-listed] L\n- _1 more rules: r-cut; `ddflow rule list`_")
    assert "r-cut" in got and "r-listed" not in got


def test_listed_reads_the_ids_of_charter_lines_not_of_the_cut_line():
    text = "- [r-a] A\n- [r-b] B (pinned)\n- _2 more rules: r-c, r-d; `ddflow rule list`_"
    assert CH.listed(text) == {"r-a", "r-b"}


def test_zz_the_project_is_built_once_with_two_cli_processes(built):
    """B95b5cf6816: the project is built once per test process (a session fixture, so the order the
    tests run in does not matter) and its 127 records go in through the API, not one CLI process
    each: two processes (init, task add) remain."""
    assert _BUILDS == {"n": 1, "cli": 2}
