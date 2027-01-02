"""A pin approval holds while the change is the one the person saw, and for no other change
(B-pin-approval-voided-by-each-sync).

Trial 13 asked twice for one +9 -3 change because main had moved between; its third request was of
another change, and that one has to be asked."""

from __future__ import annotations

import dataclasses
import re
import time
from pathlib import Path

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import git

from ddflow.api import pin_carry as PCA
from ddflow.api import pin_evidence as PEV
from ddflow.api import pin_files as PF
from ddflow.config import Config
from ddflow.core import outcome as O
from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services import approval as AP
from ddflow.services import pins_cover as PC
from ddflow.services import pins_evidence as PE
from ddflow.services import pins_same as PS
from ddflow.services.approvals import policy as PO
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E

#: Writes each OUT as the lines of its IN, in their order.
GEN = """\
import sys
from pathlib import Path

check, pairs = "--check" in sys.argv, [a.split("=") for a in sys.argv[1:] if "=" in a]
for src, out in pairs:
    want = "".join(f"- {k}\\n" for k in Path(src).read_text().split())
    if check and (not Path(out).exists() or Path(out).read_text() != want):
        sys.exit(1)
    if not check:
        Path(out).write_text(want)
"""
RECIPE = """\
[[pin]]
name = "{name}"
files = {files}
check = ["{{python}}", "gen.py", "--check", {args}]
regen = ["{{python}}", "gen.py", {args}]
"""
DEMO = RECIPE.format(name="demo", files='["pin.txt", "pin2.txt"]', args='"in.txt=pin.txt", "in2.txt=pin2.txt"')  # fmt: skip
OTHER = RECIPE.format(name="other", files='["other.txt"]', args='"in3.txt=other.txt"')
WORDS = [f"k{i:02d}" for i in range(20)]


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)  # a recipe refuses to run under it


def _commit(repo: Path) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "x")


def _add(repo: Path, word: str, after: str, *, name: str = "in.txt", pin: str = "") -> None:
    """``word`` after ``after`` in an input, and in its pin as main brings both."""
    path = repo / name
    path.write_text(path.read_text().replace(f"{after}\n", f"{after}\n{word}\n"))
    if pin:
        p = repo / pin
        p.write_text(p.read_text().replace(f"- {after}\n", f"- {after}\n- {word}\n"))


@pytest.fixture
def proj(repo: Path) -> Path:
    installed_project(repo, ["task", "add", "T1", "--title", "t", "--globs", "t.py"])
    (repo / "gen.py").write_text(GEN)
    (repo / ".ddflow" / "pins.toml").write_text(f"{DEMO}\n{OTHER}")
    for src, out in (("in.txt", "pin.txt"), ("in2.txt", "pin2.txt"), ("in3.txt", "other.txt")):
        (repo / src).write_text("".join(f"{w}\n" for w in WORDS))
        (repo / out).write_text("".join(f"- {w}\n" for w in WORDS))
    _commit(repo)
    assert run_cli(repo, "claim", "T1", "--no-worktree", agent="bot")[0] == 0
    _add(repo, "mine", "k03")  # the lane's own change: the pin is stale by one line
    return repo


def _main_moves(repo: Path) -> None:
    """Main brings a line far from the lane's own, in the input and in the pin."""
    _add(repo, "theirs", "k15", pin="pin.txt")
    _commit(repo)


def _regen(repo: Path, approval: str = "", *, only: str = "demo", **kw) -> O.Outcome:
    return PF.pins_regenerate(repo, only=only, agent="bot", approval=approval, why="w", **kw)


def _rows(repo: Path) -> dict[str, dict]:
    return asks_of(fold(EventLog(repo, "x").read_all(), strict=False))


def _request(repo: Path, **kw) -> str:
    before = set(_rows(repo))
    out = _regen(repo, "request", **kw)
    assert out.exit == O.REFUSED, out.reason
    (new,) = set(_rows(repo)) - before
    return new


def _answer(repo: Path, ask_id: str, outcome: str = "approved") -> str:
    cfg, log = Config.load(repo), EventLog(repo, "me")
    row = _rows(repo)[ask_id]
    E.answer(log, cfg, ask_id, outcome, actor=A.resolve_actor(cfg, "me"), digest=row["digest"])
    return ask_id


def _asked(repo: Path, **kw) -> str:
    return _answer(repo, _request(repo, **kw))


def _untouched(repo: Path, ask_id: str) -> bool:
    return _rows(repo)[ask_id]["used"] == 0 and "- mine" not in (repo / "pin.txt").read_text()


# -- the very same change ------------------------------------------------------


def test_an_approval_holds_when_only_main_moved(proj):
    ask = _asked(proj)
    _main_moves(proj)
    out = _regen(proj, ask)
    assert out.exit == O.OK, out.reason
    pin = (proj / "pin.txt").read_text()
    assert "- k03\n- mine\n" in pin and "- k15\n- theirs\n" in pin
    assert _rows(proj)[ask]["used"] == 1 and len(_rows(proj)) == 1, "nobody was asked again"
    again = _regen(proj, ask)
    assert _rows(proj)[ask]["used"] == 1 and again.exit in (O.OK, O.REFUSED), "one use"


def test_it_holds_after_several_moves_and_says_so_on_record(proj):
    ask = _asked(proj)
    _main_moves(proj)
    _add(proj, "more", "k18", pin="pin.txt")
    _commit(proj)
    assert _regen(proj, ask).exit == O.OK
    kept = [e.data for e in EventLog(proj, "x").read_all() if e.kind == PC.EVENT and "carried_to" in e.data]  # fmt: skip
    assert [d["approval"] for d in kept] == [ask]


def test_one_approval_of_the_whole_stale_set_holds_too(proj):
    _add(proj, "mine", "k05", name="in3.txt")
    ask = _asked(proj, only="", all_pins=True)
    _main_moves(proj)
    out = _regen(proj, ask, only="", all_pins=True)
    assert out.exit == O.OK, out.reason
    assert "- mine" in (proj / "pin.txt").read_text() + (proj / "other.txt").read_text()


# -- any other change ----------------------------------------------------------


def _another_line(repo):
    (repo / "in.txt").write_text((repo / "in.txt").read_text().replace("mine\n", "yours\n"))


def _another_place(repo):
    text = (repo / "in.txt").read_text().replace("mine\n", "")
    (repo / "in.txt").write_text(text.replace("k09\n", "k09\nmine\n"))


def _one_line_more(repo):
    _add(repo, "extra", "k09")


def _another_file(repo):
    _add(repo, "mine", "k03", name="in2.txt")


def _the_other_file_instead(repo):
    (repo / "in.txt").write_text((repo / "in.txt").read_text().replace("mine\n", ""))
    _add(repo, "mine", "k03", name="in2.txt")


def _case_of_a_letter(repo):
    (repo / "in.txt").write_text((repo / "in.txt").read_text().replace("mine\n", "Mine\n"))


@pytest.mark.parametrize("moved", [False, True], ids=["main stood still", "main moved"])
@pytest.mark.parametrize(
    "change",
    [
        _another_line,
        _another_place,
        _one_line_more,
        _another_file,
        _the_other_file_instead,
        _case_of_a_letter,
    ],
)
def test_another_change_is_never_covered(proj, change, moved):
    """What the recipe writes is another change; the recorded files moved with main or by hand."""
    ask = _asked(proj)
    change(proj)
    _main_moves(proj) if moved else _touch_recorded(proj)
    before = (proj / "pin.txt").read_text()
    out = _regen(proj, ask)
    assert out.exit == O.REFUSED and "another change" in out.reason, out.reason
    assert re.search(r"approved was \d+ file\(s\), \+\d+ -\d+, now it is \d+ file", out.reason)
    assert (proj / "pin.txt").read_text() == before and _untouched(proj, ask)


def _touch_recorded(repo: Path) -> None:
    """The pin itself was edited, so the approval is of other recorded files."""
    (repo / "pin.txt").write_text((repo / "pin.txt").read_text().replace("- k19\n", ""))


def test_a_part_that_main_took_over_is_another_change(proj):
    _add(proj, "second", "k12")
    ask = _asked(proj)
    text = (proj / "pin.txt").read_text()
    (proj / "pin.txt").write_text(text.replace("- k12\n", "- k12\n- second\n"))
    _commit(proj)
    out = _regen(proj, ask)
    assert out.exit == O.REFUSED and "+2 -0, now it is 1 file(s), +1 -0" in out.reason


def test_another_recipe_is_never_covered(proj):
    _add(proj, "mine", "k03", name="in3.txt")  # the same line at the same place of its file
    ask = _asked(proj)
    _main_moves(proj)
    for call in ({"only": "other"}, {"only": "", "all_pins": True}, {"only": ""}):
        out = _regen(proj, ask, **call)
        assert out.exit == O.REFUSED and "of other state" in out.reason, out.reason
    assert _untouched(proj, ask) and "- mine" not in (proj / "other.txt").read_text()


@pytest.mark.parametrize(
    "now, same",
    [
        ("b:3, a:4", True),
        ("a:1, b:9", True),
        ("a:1", False),
        ("a:1, b:2, c:3", False),
        ("a:1, c:2", False),
    ],
)
def test_a_set_of_recipes_is_the_same_in_any_order_and_no_other_is(now, same):
    def canon(stale: str, state: str) -> Canon:
        return Canon("pins.regenerate", "bot", args={"only": "", "stale": stale}, state=state)

    was = canon("a:1, b:2", "s1")
    row = {"canon": was.json(), "digest": was.digest()}
    assert PCA.asked_as(row, canon(now, "s2")) == (was if same else None)


def test_another_set_of_recipes_is_never_covered(proj):
    ask = _asked(proj, only="", all_pins=True)  # demo alone is stale
    _add(proj, "mine", "k03", name="in3.txt")
    _main_moves(proj)
    assert _regen(proj, ask, only="", all_pins=True).exit == O.REFUSED
    assert _untouched(proj, ask)


def test_the_same_text_in_one_of_two_like_blocks_is_another_change(repo):
    """A JSON file repeats its blocks: the changed lines alone do not say which one."""
    block = b'{\n  "a": {},\n  "applied": {}\n}\n'
    added = block.replace(b'"applied": {}\n', b'"applied": {},\n  "path": {}\n')
    old, theirs = block * 4, b'{\n  "new": {}\n}\n'

    def change(before: bytes, after: bytes) -> dict:
        return PS.keep(repo, {"r.json": (before, after)}, {})

    then = change(old, added + block * 3)
    same = change(theirs + old, theirs + added + block * 3)
    other = change(theirs + old, theirs + block * 2 + added + block)
    assert PS.difference(repo, then, same) == ""
    assert "r.json" in PS.difference(repo, then, other)


@pytest.mark.parametrize(
    "then, now",
    [
        ((None, b"x\n"), (b"y\n", b"y\nx\n")),  # a new file is not a line in an old one
        ((b"x\n", None), (b"x\ny\n", None)),  # the file that goes is another one
        ((b"\xff\x00a", b"\xff\x00b"), (b"\xff\x00ac", b"\xff\x00bc")),  # no text
    ],
)
def test_a_file_that_comes_goes_or_is_no_text_is_only_itself(repo, then, now):
    a, b = (PS.keep(repo, {"f": sides}, {}) for sides in (then, now))
    assert "1 file(s)" in PS.difference(repo, a, b) and PS.difference(repo, a, a) == ""


def test_what_the_tree_held_unapproved_is_part_of_the_change(repo):
    one = {"f": (b"a\n", b"a\nb\n")}
    shown, more = PS.keep(repo, one, {}), PS.keep(repo, one, {"g": (b"a\n", b"c\n")})
    assert PS.difference(repo, shown, more) and PS.difference(repo, more, shown)
    assert PS.fingerprint(shown) != PS.fingerprint(PS.keep(repo, {}, one))


# -- what an approval was before ------------------------------------------------


@pytest.mark.parametrize("state", ["denied", "pending", "spent", "too old"])
def test_an_approval_that_does_not_stand_is_not_carried(proj, state, monkeypatch):
    ask = _request(proj)
    if state != "pending":
        _answer(proj, ask, "denied" if state == "denied" else "approved")
    if state == "spent":
        data = {"id": ask, "by": "bot", "verb": "pins.regenerate", "digest": "d"}
        EventLog(proj, "bot").append("ask.consumed", ask, data)
    _main_moves(proj)
    if state == "too old":
        real = Config.load(proj).approvals.use_ttl_s
        later = time.time() + real + 60
        monkeypatch.setattr(PO.clock, "now_utc", lambda: __import__("datetime").datetime.fromtimestamp(later, __import__("datetime").UTC))  # fmt: skip
    out = _regen(proj, ask)
    said = {"denied": "denied", "pending": "not answered", "spent": "spent", "too old": "ago"}
    assert out.exit == O.REFUSED and said[state] in out.reason, out.reason
    assert "- mine" not in (proj / "pin.txt").read_text()


class _Blind:
    def preview(self, *_a, **_kw):
        return PE.Preview(unavailable="the recipe timed out")


def test_what_cannot_be_compared_is_not_covered_and_says_why(proj):
    ask = _asked(proj)
    _main_moves(proj)
    out = _regen(proj, ask, previewer=_Blind())
    assert out.exit == O.REFUSED and "could not be checked: the recipe timed out" in out.reason
    assert _untouched(proj, ask)
    assert _regen(proj, ask).exit == O.OK, "the approval was not lost by it"


def test_a_request_that_showed_no_change_covers_only_the_recorded_files(proj):
    ask = _answer(proj, _request(proj, previewer=_Blind()))
    assert "change  :" not in _rows(proj)[ask]["text"]
    _main_moves(proj)
    out = _regen(proj, ask)
    assert out.exit == O.REFUSED and "recorded no change to compare with" in out.reason


def test_a_record_written_later_puts_no_other_change_in_its_place(proj):
    """The person answered a text with the change's fingerprint in it."""
    ask = _asked(proj)
    _another_line(proj)
    _main_moves(proj)
    other = PS.keep(proj, {"pin.txt": (b"- k03\n", b"- k03\n- yours\n")}, {})
    for who in ("bot", "me"):
        EventLog(proj, who).append(
            PC.EVENT, "pins", {"approval": ask, "proved": "shown", "shown": {}, "change": other}
        )
    assert _regen(proj, ask).exit == O.REFUSED and _untouched(proj, ask)


def test_no_word_of_an_agent_is_read_as_the_fingerprint(proj):
    fake = f"x\n  change  : {'a' * 40}  (approved)"
    ask = next(i for i in [_request_with(proj, fake)])
    text = _rows(proj)[ask]["text"]
    assert PS.shown_in(text) and PS.shown_in(text) != "a" * 40
    assert PS.shown_in(text + f"\n  change  : {'a' * 40}  (") == "", "two are none"


def _request_with(repo: Path, why: str) -> str:
    out = PF.pins_regenerate(repo, only="demo", agent="bot", approval="request", why=why)
    assert out.exit == O.REFUSED
    return next(iter(_rows(repo)))


# -- nobody is asked twice ------------------------------------------------------


@pytest.mark.parametrize("approval", ["request", ""])
def test_a_waiting_request_for_the_same_change_is_the_request(proj, approval):
    ask = _request(proj)
    _main_moves(proj)
    out = _regen(proj, approval)
    assert out.exit == O.REFUSED and ask in out.reason and "still waiting" in out.reason
    assert list(_rows(proj)) == [ask]
    _answer(proj, ask)
    assert _regen(proj, ask).exit == O.OK


def test_an_unused_approval_of_the_same_change_is_named(proj):
    ask = _asked(proj)
    _main_moves(proj)
    out = _regen(proj, "request")
    assert out.exit == O.REFUSED and f"--approval {ask}" in out.reason
    assert list(_rows(proj)) == [ask]


def test_another_change_is_asked_for_though_a_request_waits(proj):
    first = _request(proj)
    _another_line(proj)
    _main_moves(proj)
    second = _request(proj)
    assert second != first and "yours" in _rows(proj)[second]["text"]


# -- the standing rule says why it did not answer --------------------------------


def _rule_on(repo: Path, monkeypatch, **over) -> None:
    """The rule is on and its window open, as the operator sets both."""
    real = Config.load

    def load(*a, **kw):
        cfg = real(*a, **kw)
        ap = {"policy": ["pins_regenerate"], "policy_pin_recipes": ["demo"]} | over
        ap["standing_verbs"] = over.get("standing_verbs", ["pins.regenerate"])
        pins = dataclasses.replace(cfg.pins, derived=[])
        lease = dataclasses.replace(cfg.lease, shared_globs=["pin.txt", "pin2.txt", "other.txt"])
        return dataclasses.replace(
            cfg, approvals=dataclasses.replace(cfg.approvals, **ap), pins=pins, lease=lease
        )

    monkeypatch.setattr(Config, "load", load)
    monkeypatch.setattr(PO, "_window_open", lambda canon, _s, cfg, _n: canon.verb in cfg.approvals.standing_verbs)  # fmt: skip


@pytest.mark.parametrize(
    "over, approval, said",
    [
        ({}, "request", "run this command without --approval"),
        ({"policy_pin_recipes": ["other"]}, "", "not in [approvals].policy_pin_recipes"),
        ({"standing_verbs": []}, "", "standing_verbs does not list pins.regenerate"),
        ({"policy": []}, "", None),
    ],
)
def test_a_refusal_says_what_the_standing_rule_would_do(proj, monkeypatch, over, approval, said):
    _rule_on(proj, monkeypatch, **over)
    out = _regen(proj, approval)
    assert out.exit == O.REFUSED, out.reason
    assert said in out.reason if said else "standing pins rule" not in out.reason


def test_an_edited_recipe_is_named_as_why_the_rule_does_not_answer(proj, monkeypatch):
    _rule_on(proj, monkeypatch)
    monkeypatch.setattr(PEV, "recipe_untouched", lambda *_a: False)
    out = _regen(proj)
    assert out.exit == O.REFUSED and "as the primary checkout defines it" in out.reason
    assert "without --approval" not in out.reason


def test_the_rule_still_answers_first(proj, monkeypatch):
    _rule_on(proj, monkeypatch)
    assert _regen(proj).exit == O.OK


# -- what the question costs ------------------------------------------------------


def _reads(repo: Path, monkeypatch) -> int:
    """How often a request reads the whole log."""
    seen, real = [], EventLog.read_all

    def counted(self, *a, **kw):
        seen.append(1)
        return real(self, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(EventLog, "read_all", counted)
        assert _regen(repo, "request").exit == O.REFUSED
    return len(seen)


def _now_another_change(repo: Path, n: int) -> None:
    """The lane's change became another, and main moved: no approval so far fits."""
    _add(repo, f"later{n}", "k09")
    _add(repo, f"theirs{n}", "k15", pin="pin.txt")
    _commit(repo)


def test_a_request_does_not_read_the_log_once_for_every_old_approval(proj, monkeypatch):
    _asked(proj)
    _now_another_change(proj, 0)
    few = _reads(proj, monkeypatch)
    for n in (1, 2, 3):
        _now_another_change(proj, n)
        _asked(proj)
    _now_another_change(proj, 4)
    assert sum(r["outcome"] == "approved" for r in _rows(proj).values()) == 4
    assert _reads(proj, monkeypatch) <= few


def test_only_an_approval_of_this_very_change_is_checked(proj, monkeypatch):
    """A check looks the person's answer up where it was given, which takes seconds each time."""
    other, asked, real = _asked(proj), [], PCA.CN.check
    _now_another_change(proj, 0)
    same = _asked(proj)
    _add(proj, "moved", "k17", pin="pin.txt")
    _commit(proj)
    monkeypatch.setattr(PCA.CN, "check", lambda *a, **kw: asked.append(a[2]) or real(*a, **kw))
    out = _regen(proj, "request")
    assert out.exit == O.REFUSED and f"--approval {same}" in out.reason
    assert same in asked and other not in asked
