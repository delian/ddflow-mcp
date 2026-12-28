"""PIN-snapshot-policy: the standing rule `pins_snapshot` (off by default) and the pin diff the
reviewers see.

A behavioural pin re-record may be answered by policy when the preview diff is small, inside the
globs of the item the agent holds, and the agent gave its reason. Anything else asks a person."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_policy_support import open_window
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.services import pins_evidence as PE
from ddflow.services import review_exclude as REX
from ddflow.services.approvals import consume as C
from ddflow.services.approvals.canon import Canon

VERB = "pins.regenerate"
RULE = "pins_snapshot"
RECIPES = """\
[[pin]]
name = "golden-snapshots"
files = ["snaps/"]
check = ["{python}", "-c", "pass"]
regen = ["{python}", "-c", "pass"]

[[pin]]
name = "readme-knobs"
files = ["knobs.md"]
check = ["{python}", "-c", "pass"]
regen = ["{python}", "-c", "pass"]
"""
SMALL = {"changed_lines": 4, "files": ["snaps/a.txt"]}


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    (repo / ".ddflow" / "pins.toml").write_text(RECIPES)
    for args in (("add", ".ddflow/pins.toml"), ("commit", "-qm", "recipes")):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "snaps/**")
    code, _o, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="bot")
    assert code == 0, err
    open_window(repo)
    return repo


def _cfg(repo, *, on=True, **over):
    cfg = Config.load(repo)
    if on:
        cfg.approvals.policy = [RULE]
    cfg.approvals.standing_verbs = [*cfg.approvals.standing_verbs, VERB]
    for k, v in over.items():
        setattr(cfg.pins, k, v)
    return cfg


def _canon(recipe="golden-snapshots"):
    return Canon(verb=VERB, agent="bot", item=recipe, args={"only": recipe}, state="s1")


def _gate(
    repo, cfg, facts=SMALL, reason="the new column is intended", recipe="golden-snapshots", **kw
):
    return C.operator_gate(
        EventLog(repo, "bot"), cfg, _canon(recipe), reason=reason, facts=facts, defer=True, **kw
    )


def _state(repo):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def test_a_small_in_glob_diff_with_a_reason_is_answered_by_policy_and_on_the_record(proj):
    got = _gate(proj, _cfg(proj))
    assert got.ok and got.stamp["via"] == "policy" and got.stamp["approved_by"] == f"policy:{RULE}"
    row = asks_of(_state(proj))[got.ask_id]
    assert row["policy"] and row["answered_by"] == f"policy:{RULE}"
    assert "4 changed line(s)" in row["text"] and "snaps/a.txt" in row["text"]


def test_off_by_default(proj):
    assert RULE not in Config.load(proj).approvals.policy
    got = _gate(proj, _cfg(proj, on=False))
    assert not got.ok and got.ask_id


def test_a_large_diff_asks_a_person(proj):
    got = _gate(proj, _cfg(proj), facts={"changed_lines": 21, "files": ["snaps/a.txt"]})
    assert not got.ok and got.ask_id
    assert _gate(proj, _cfg(proj, snapshot_max_lines=50), facts={**SMALL, "changed_lines": 21}).ok


def test_a_diff_outside_the_items_globs_asks_a_person(proj):
    out = {"changed_lines": 2, "files": ["snaps/a.txt", "elsewhere/b.txt"]}
    assert not _gate(proj, _cfg(proj), facts=out).ok
    assert _gate(proj, _cfg(proj, snapshot_extra_globs=["elsewhere/**"]), facts=out).ok
    assert _gate(proj, _cfg(proj, snapshot_in_globs=False), facts=out).ok


def test_no_reason_asks_a_person(proj):
    assert not _gate(proj, _cfg(proj), reason="").ok
    assert _gate(proj, _cfg(proj, snapshot_require_reason=False), reason="").ok


def test_no_facts_means_a_person_is_asked(proj):
    got = _gate(proj, _cfg(proj), facts=None)
    assert not got.ok and got.ask_id


def test_approval_request_is_never_answered_by_the_rule(proj):
    got = _gate(proj, _cfg(proj), approval_id="request")
    assert not got.ok
    assert asks_of(_state(proj))[got.ask_id]["state"] == "pending"


def test_a_derived_recipe_is_not_the_rules_business(proj):
    got = _gate(proj, _cfg(proj), recipe="readme-knobs")
    assert not got.ok  # derived pins need no approval at all; the snapshot rule does not take them


def test_the_pin_diff_reaches_the_review_evidence(proj):
    cfg = _cfg(proj)
    diff = (
        "diff --git a/snaps/a.txt b/snaps/a.txt\n--- a/snaps/a.txt\n+++ b/snaps/a.txt\n"
        "@@ -1,2 +1,2 @@\n keep\n-old row\n+new row\n"
        "diff --git a/src/x.py b/src/x.py\n--- a/src/x.py\n+++ b/src/x.py\n@@ -1 +1 @@\n-a\n+b\n"
    )
    kept, gone = REX.filter_diff(diff, [], ["snaps/"])
    assert "snaps/a.txt" not in kept and "src/x.py" in kept
    block = gone.pin_block(cfg)
    assert "snaps/a.txt" in block and "+new row" in block and "-old row" in block
    assert "src/x.py" not in block
    assert "+new row" in gone.with_pins("context", cfg) and gone.with_pins(
        "context", cfg
    ).startswith("context")


def test_the_review_pin_evidence_is_a_knob(proj):
    cfg = Config.load(proj)
    _kept, gone = REX.filter_diff(
        "diff --git a/snaps/a.txt b/snaps/a.txt\n--- a/snaps/a.txt\n+++ b/snaps/a.txt\n@@ -1 +1 @@\n-a\n+b\n",
        [],
        ["snaps/"],
    )
    assert gone.pin_block(cfg)
    cfg.review.pin_evidence = False
    assert gone.pin_block(cfg) == "" and gone.with_pins("c", cfg) == "c"


def test_diff_lines_is_the_shared_body():
    prev = PE.Preview((PE.FileDiff("f", 1, 1, ("-a", "+b")),))
    out = PE.diff_lines(prev, max_lines=12, chars=200)
    assert any("f" in ln for ln in out) and any("+b" in ln for ln in out)


def test_a_pin_file_excluded_on_purpose_is_never_quoted(proj):
    cfg = Config.load(proj)
    diff = (
        "diff --git a/snaps/s.txt b/snaps/s.txt\n--- a/snaps/s.txt\n+++ b/snaps/s.txt\n"
        "@@ -1 +1 @@\n-a\n+SECRET_TOKEN\n"
    )
    _kept, gone = REX.filter_diff(diff, ["snaps/*.txt"], ["snaps/"])
    assert gone.files and gone.pin_block(cfg) == ""
    _kept, gone = REX.filter_diff(diff, [], ["snaps/"])
    assert "SECRET_TOKEN" in gone.pin_block(cfg)


# -- long lines (B2e4e36d454) ------------------------------------------------------------------


def _quoted(old: str, new: str, chars: int = 60) -> list[str]:
    d = PE.diff_text("pin.json", old.encode(), new.encode())
    return PE.diff_lines(PE.Preview((d,)), max_lines=12, chars=chars)[2:]


def test_a_change_far_into_a_long_line_is_quoted_with_its_size():
    """Both lines were cut to their first characters, so `-` and `+` carried the same text."""
    head, tail = "a" * 900, "z" * 900
    minus, plus = _quoted(f"{head}OLD{tail}\n", f"{head}FRESH{tail}\n")
    assert "OLD" in minus and "FRESH" not in minus and minus.lstrip().startswith("-")
    assert "FRESH" in plus and plus.lstrip().startswith("+")
    assert "from character 901" in minus and "3 of 1803 characters" in minus
    assert "from character 901" in plus and "5 of 1805 characters" in plus
    assert max(len(minus), len(plus)) < 160


def test_text_only_added_to_a_long_line_is_told_on_both_sides():
    head = "a" * 900
    minus, plus = _quoted(head + "\n", head + "more\n")
    assert "0 of 900 characters" in minus and "4 of 904 characters" in plus and "more" in plus


def test_a_change_of_white_space_only_in_a_long_line_is_named():
    head = "a" * 900
    for ln in _quoted(f"{head} b\n", f"{head}   b\n"):
        assert "white space or control characters only" in ln


def test_each_long_line_is_compared_with_its_own_partner():
    old = "".join(f"{n}{'x' * 200}old{n}\n" for n in range(3))
    new = "".join(f"{n}{'x' * 200}new{n}\n" for n in range(3))
    got = _quoted(old, new)
    assert [f"old{n}" in got[n] and f"new{n}" in got[n + 3] for n in range(3)] == [True] * 3


def test_short_and_unpaired_lines_are_quoted_as_before():
    assert _quoted("one\n", "two\n") == ["      -one", "      +two"]
    (only,) = _quoted("", "b" * 200 + "\n")
    assert only == "      +" + "b" * 59 + " ..."


def test_a_person_sees_the_same_window_in_the_approval_request():
    d = PE.diff_text("p", (("a" * 900) + "OLD\n").encode(), (("a" * 900) + "NEW\n").encode())
    out = "\n".join(PE.evidence_lines(PE.Preview((d,)), items=["T1"], max_lines=12, chars=60))
    assert "OLD" in out and "NEW" in out
