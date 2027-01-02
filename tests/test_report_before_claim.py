"""The closing report also lists what ddflow refused of the lane before its claim of the item
(RP-refused-before-the-claim), and an item that nobody holds keeps its last holder's report
(B0c1aa4a58c)."""

from __future__ import annotations

from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from test_closing_report import LANE, _data, _text

from ddflow.adapters import refusal_store as AS
from ddflow.api import lifecycle
from ddflow.api.report import item_report
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import refusals as RF
from ddflow.services import refusals_open as RO


def _kept(repo: Path, command: str, reason: str = "no", who: str = LANE, **kw) -> None:
    """Refused right now, as the guards and the command line keep it."""

    RF.keep(repo, Config.load(repo), who, command, reason, **kw)


@pytest.fixture
def two(tmp_path) -> Path:
    """T0 and T1, nobody has claimed them."""
    where = installed_project(
        tmp_path / "p", ["task", "add", "T1", "--title", "Widen the widget", "--globs", "a.py"]
    )
    more = ("task", "add", "T0", "--title", "Another thing", "--globs", "z.py", "--new")
    assert run_cli(where, *more, agent="filer")[0] == 0
    (where / AS.REL).unlink(missing_ok=True)
    return where


def _claim(repo: Path, item: str, who: str = LANE) -> None:
    out = lifecycle.claim(repo, item, agent=who, no_worktree=True)
    assert out.exit == 0, out.reason


EARLY = "before the claim: Refused `"


@pytest.mark.parametrize("command", ["ddflow claim T1 --note x", "ddflow_claim note=T0 id=T1"])
def test_a_claim_of_the_item_that_was_refused_first_is_listed(two, command):
    _kept(two, command, "the lane cap")
    _claim(two, "T1")
    text = _text(two)
    assert f"{EARLY}{command}`: the lane cap" in text
    assert "refused commands: 1" in _text(two, brief=True)
    assert "was not settled by the lane" not in text, "nobody is asked about it at the end"


@pytest.mark.parametrize(
    "command, who",
    [
        ("ddflow claim T0", LANE),
        ("ddflow claim T10", LANE),
        ("ddflow release T0 --note 'T1 comes first'", LANE),
        ("ddflow block T0 --by T1", LANE),
        ("ddflow_session_note text=for T1 then", LANE),
        ("ddflow bug found 'a claim was slow' --evidence 'claim T1 (globs", LANE),  # cut at the cap
        ("ddflow bug found x --evidence \"it's claim T1 (globs", LANE),
        ("ddflow claim T1", "somebody-else"),
        ("ddflow locks", LANE),
    ],
)
def test_what_is_of_another_item_or_agent_stays_out(two, command, who):
    _kept(two, command, "refused-early", who)
    _claim(two, "T1")
    assert "refused-early" not in _text(two)


def test_a_claim_of_the_bug_whose_fix_task_it_is_names_the_item(two):
    EventLog(two, LANE).append("bug.found", "BX", {"summary": "s", "fix_task": "T1"})
    _kept(two, "ddflow claim BX", "the lane cap")
    _claim(two, "T1")
    assert f"{EARLY}ddflow claim BX`" in _text(two)


def test_an_edit_blocked_with_no_item_held_is_of_the_claim_that_follows(two):
    _kept(two, "Write early.py", "no lease")
    _claim(two, "T0")
    _kept(two, "Write during.py", "outside the lease")
    assert lifecycle.release(two, "T0", agent=LANE).exit == 0
    _kept(two, "Write between.py", "no lease")
    _kept(two, "a bug only checked", "", outcome=RF.DRAFTED)
    _claim(two, "T1")
    text = _text(two)
    assert f"{EARLY}Write between.py`: no lease" in text
    assert "early.py" not in text and "during.py" not in text and "only checked" not in text
    first = item_report(two, item="T0").data["text"]
    assert f"{EARLY}Write early.py`: no lease" in first, "the lane had never held anything"


def test_what_is_refused_between_two_runs_on_the_item_is_of_its_run(two):
    _claim(two, "T1")
    assert lifecycle.release(two, "T1", agent=LANE).exit == 0
    _kept(two, "ddflow claim T1", "the lane cap")
    _claim(two, "T1")
    text = _text(two)
    assert "- Refused `ddflow claim T1`: the lane cap" in text and EARLY not in text


def test_an_edit_while_another_item_is_held_is_not_of_this_one(two):
    _claim(two, "T0")
    _kept(two, "Write z2.py", "outside the lease")
    _kept(two, "Write .ddflow/worktrees/T1/a.py", "outside the lease")
    _kept(two, "Write notworktrees/T1/a.py", "outside the lease")
    _claim(two, "T1")
    text = _text(two)
    assert "z2.py" not in text and "notworktrees" not in text
    assert f"{EARLY}Write .ddflow/worktrees/T1/a.py`" in text


def test_a_blocked_edit_in_the_worktree_of_another_item_is_not_of_this_one(two):
    _kept(two, "Write .ddflow/worktrees/T0/a.py", "refused-early")
    _claim(two, "T1")
    assert "refused-early" not in _text(two)


def test_a_record_made_before_the_claim_settles_what_was_refused_there(two):
    _kept(two, "ddflow claim T1", "the lane cap")
    rid = RO.ident("ddflow claim T1", "the lane cap")
    EventLog(two, LANE).append("session.note", "s1", {"text": f"{rid}: the cap was reached"})
    _claim(two, "T1")
    assert f"[{rid}, the lane's reason: {rid}: the cap was reached]" in _text(two)


def test_the_kept_report_gives_only_the_number_of_them(two):
    _kept(two, "ddflow claim T1 --note secret-host", "no")
    _claim(two, "T1")
    text = item_report(two, item="T1", local=False).data["text"]
    assert "1 command(s) that ddflow refused before the claim" in text
    assert "secret-host" not in text


def test_an_agent_that_never_held_the_item_has_no_time_before_its_claim(two):
    _kept(two, "ddflow claim T1", "refused-early", "helper")
    _claim(two, "T1")
    assert "refused-early" not in _text(two, agent="helper")


@pytest.mark.parametrize("ended", [False, True], ids=["held", "released"])
def test_the_report_of_an_item_nobody_holds_is_of_its_last_holder(two, ended):
    """B0c1aa4a58c: between the merge and the completion it listed what every agent was refused."""
    _claim(two, "T1")
    _kept(two, "ddflow merge T1", "mine")
    _kept(two, "ddflow merge T0", "refused-elsewhere", "somebody-else")
    if ended:
        assert lifecycle.release(two, "T1", agent=LANE).exit == 0
    text = _text(two)
    assert "`: mine" in text and "refused-elsewhere" not in text
    assert _data(two)["item"]["agent"] == LANE
