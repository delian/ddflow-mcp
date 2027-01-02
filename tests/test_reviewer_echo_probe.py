"""A reviewer whose server loses text is found out and does not review (REV-probe-lost-text).

`_chat` is the stand-in for the model: it copies the marked lines of what it is sent, less what a
case takes out. No network, no project text."""

from __future__ import annotations

import dataclasses
import re
import time
from pathlib import Path

import pytest
from _cli_helpers import run_cli_here
from _templates import installed_project

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.services import review as RV
from ddflow.services.review import echo_probe as EP

CLEAN = "STATUS: NO FINDINGS"
DIFF = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\n"
TAGGED = re.compile(r"^.*  # <<\w+-\w+>>$", re.M)


@pytest.fixture
def model(monkeypatch):
    """Plays the reviewer: ``lose`` changes the text on its way in, ``says`` answers a probe."""

    class Model:
        def __init__(self) -> None:
            self.probes: list[str] = []
            self.reviews = 0
            self.lose = lambda text, _n: text
            self.says = lambda text: "\n".join(TAGGED.findall(text))
            self.error = ""

        def chat(self, _rev, system, user, *_a):
            if "copy lines" not in system:
                self.reviews += 1
                return CLEAN, ""
            self.probes.append(user)
            if self.error:
                return "", self.error
            text = self.lose(user.partition("\n\n")[2], len(self.probes))
            return self.says(text), ""

    got = Model()
    monkeypatch.setattr(RV, "_chat", got.chat)
    return got


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock(wall=time.time())  # the race measures its budget from it
    monkeypatch.setattr(EP, "CLOCK", fake)
    return fake


def _rev(**kw) -> RV.Reviewer:
    given = {"model": "m", **kw}
    return RV.Reviewer(
        name="r", base_url="http://unused/v1", max_chunk_chars=5000, hedge=3, **given
    )


def _review(repo: Path, rev: RV.Reviewer | None = None, **kw) -> RV.ReviewResult:
    rev = rev or _rev()
    return RV.review(rev, DIFF, "the intent", repo=repo, **kw)


def _probed(repo: Path | None, rev: RV.Reviewer | None = None, **kw) -> RV.ReviewResult:
    """What `ddflow reviewers test` does: the reading probe, then the review."""
    return _review(repo, rev, **{"read_probe": lambda _got: None, **kw})


def _drop(what: str, on: int = 1):
    """Takes ``what`` (a pattern, its first match) out of the ``on``-th request."""
    return lambda text, n: re.sub(what, "", text, count=1) if n == on else text


def test_the_text_is_as_long_as_a_piece_and_marked_at_start_middle_and_end():
    body, marks = EP.text("seed", 5000)
    assert 4700 <= len(body) <= 5500
    at = [body.index(line) / len(body) for _tag, line in marks]
    assert at == sorted(at) and at[0] == 0 and at[-1] > 0.95
    assert any(0.4 < x < 0.6 for x in at)
    assert len({tag for tag, _line in marks}) == len(marks) == 6
    assert "\n\n" in body and "\n    " in body
    assert EP.text("seed", 5000) == (body, marks) != EP.text("other", 5000)


def test_a_reviewer_that_reads_it_all_reviews(tmp_path, model):
    said: list[str] = []
    res = _probed(tmp_path, on_progress=said.append)
    assert res.status == RV.REVIEWED and model.reviews
    assert len(model.probes) == 3, "one request at a time, no hedged copies"
    assert any("every marked line came back" in x for x in said)


def test_the_first_requests_begin_alike_the_last_does_not_and_none_is_the_same(tmp_path, model):
    _probed(tmp_path)
    one, two, _last = model.probes
    assert one[:4500] == two[:4500] and one != two
    begins = [p.partition("\n\n")[2][:40] for p in model.probes]
    assert begins[0] == begins[1] != begins[2]


@pytest.mark.parametrize(
    ("what", "place"),
    [
        (r"(?m)^def (?=.*<<start)", "start"),
        (r"== (?=.*<<middle)", "middle"),
        (r"(?m)^.*<<end-\w+>>$", "end"),
        (r"(?s)<<middle-\w+>>\n.*?(?=<<middle)", "middle"),
    ],
    ids=["first word", "a sign", "a whole line", "a piece over lines"],
)
@pytest.mark.parametrize("on", [1, 2, 3])
def test_lost_text_makes_the_reviewer_unavailable(tmp_path, model, what, place, on):
    model.lose = _drop(what, on)
    res = _probed(tmp_path)
    assert res.status == RV.UNAVAILABLE and model.reviews == 0
    assert f"a line at the {place}" in res.reason and "ddflow reviewers test r" in res.reason
    assert not res.degraded, "it is no quota wall"
    assert len(model.probes) == on, "the first loss ends the probe"


def test_a_loss_stands_until_a_probe_comes_back_whole(tmp_path, model, clock):
    model.lose = _drop(r"== ")
    assert _probed(tmp_path).status == RV.UNAVAILABLE
    asked = len(model.probes)
    clock.advance(400 * 24 * 3600)
    assert _review(tmp_path).status == RV.UNAVAILABLE and len(model.probes) == asked
    model.error = "HTTP 503"
    assert _probed(tmp_path).status == RV.UNAVAILABLE, "no answer takes nothing back"
    model.error, model.says = "", lambda _text: "I cannot do that."
    assert _probed(tmp_path).status == RV.UNAVAILABLE, "no copy takes nothing back"
    model.says = lambda text: "\n".join(TAGGED.findall(text))
    assert _probed(tmp_path).status == RV.REVIEWED == _review(tmp_path).status


def test_no_review_probes_by_itself(tmp_path, model, clock):
    """The operator allows that only after a suspicious reply, on an own server (Qf275c7726c)."""
    _probed(tmp_path)
    clock.advance(400 * 24 * 3600)
    assert _review(tmp_path).status == RV.REVIEWED and len(model.probes) == 3
    assert not any("hours" in f.name for f in dataclasses.fields(RV.Reviewer))


def test_another_model_under_the_same_name_is_another_reader(tmp_path, model):
    model.lose = _drop(r"== ")
    assert _probed(tmp_path).status == RV.UNAVAILABLE
    assert _probed(tmp_path, _rev(model="m2")).status == RV.REVIEWED
    assert _review(tmp_path).status == RV.UNAVAILABLE, "and takes nothing back of the first"


@pytest.mark.parametrize("reply", ["I cannot do that.", CLEAN])
def test_a_model_that_copies_nothing_is_said_and_not_held_against_it(tmp_path, model, reply):
    model.says = lambda _text: reply
    said: list[str] = []
    assert _probed(tmp_path, on_progress=said.append).status == RV.REVIEWED
    assert any("could not tell" in x for x in said)
    assert not any("came back" in x for x in said)


@pytest.mark.parametrize("later", ["a loss", "a copy"])
def test_one_reply_that_shows_nothing_does_not_end_the_probe(tmp_path, model, later):
    if later == "a loss":
        model.lose = _drop(r"== ", 3)
    copy = model.says
    model.says = lambda text: "What is this?" if len(model.probes) == 1 else copy(text)
    got: list = []
    _probed(tmp_path, read_probe=got.append)
    assert len(model.probes) == 3 == got[0].requests
    assert got[0].lost if later == "a loss" else got[0].unclear, "two good copies of three"


def test_text_around_the_copied_lines_is_no_loss(tmp_path, model):
    model.says = lambda text: "Here:\n" + "\n".join(f"- `{x}`" for x in TAGGED.findall(text))
    assert _probed(tmp_path).status == RV.REVIEWED


def test_a_tag_named_before_the_copy_is_no_loss(tmp_path, model):
    def says(text):
        lines = TAGGED.findall(text)
        return f"The lines end in {lines[0][-20:]} and the like:\n" + "\n".join(lines)

    model.says = says
    assert _probed(tmp_path).status == RV.REVIEWED


def test_lines_run_together_are_a_loss(tmp_path, model):
    """The line ends are gone, and every word is still there."""
    model.lose = lambda text, _n: "\n".join([" ".join(TAGGED.findall(text))])
    model.says = lambda text: text
    res = _probed(tmp_path)
    assert res.status == RV.UNAVAILABLE and "line" in res.reason


def test_a_reply_that_only_quotes_a_tag_copied_nothing(tmp_path, model):
    model.says = lambda text: (
        f"I cannot repeat it; it has a line with {TAGGED.findall(text)[0][-20:]}"
    )
    got: list = []
    assert _probed(tmp_path, read_probe=got.append).status == RV.REVIEWED
    assert got[0].unclear


def test_a_result_that_cannot_be_read_holds_until_a_probe_comes_back_whole(tmp_path, model):
    """It may have been a loss, and a loss never runs out."""
    _probed(tmp_path)
    (kept,) = (tmp_path / ".ddflow/local/reviewer-reading").iterdir()
    kept.write_text("{half a fi")
    res = _review(tmp_path)
    assert res.status == RV.UNAVAILABLE and "reading state unknown" in res.reason
    assert "ddflow reviewers test r" in res.reason
    assert _probed(tmp_path).status == RV.REVIEWED == _review(tmp_path).status


def test_lines_of_which_only_the_end_came_back_are_a_loss(tmp_path, model):
    model.says = lambda text: "\n".join(x[-20:] for x in TAGGED.findall(text))
    got: list = []
    assert _probed(tmp_path, read_probe=got.append).status == RV.UNAVAILABLE
    assert got[0].lost and "came back as" in got[0].detail


def test_it_can_be_asked_without_a_checkout(model):
    got: list = []
    model.lose = _drop(r"== ")
    assert _probed(None, read_probe=got.append).status == RV.UNAVAILABLE and got[0].lost


def test_by_default_a_review_makes_no_probe(tmp_path, model):
    plain = RV.Reviewer(name="r", base_url="http://unused/v1", model="m")
    assert _review(tmp_path, plain).status == RV.REVIEWED and not model.probes


def test_the_entry_says_how_many_requests_and_the_answer_too(tmp_path, model):
    said: list[str] = []
    _probed(tmp_path, _rev(read_probe_tries=2), on_progress=said.append)
    assert len(model.probes) == 2 and any("2 request(s)" in x for x in said)


@pytest.mark.parametrize(
    ("lose", "says", "code", "word"),
    [
        (None, None, 0, "every marked line came back"),
        (r"== ", None, 1, "text was lost"),
        (None, "no", 2, "could not tell"),
    ],
    ids=["read", "lost", "no copy"],
)
def test_the_command_says_it_and_a_loss_holds_for_reviews(repo, model, lose, says, code, word):
    installed_project(repo)
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "reviewers.toml").write_text(
        '[[reviewer]]\nname = "r"\nbase_url = "http://unused/v1"\nmodel = "m"\ngates = ["critic"]\n'
    )
    if lose:
        model.lose = _drop(lose)
    if says:
        model.says = lambda _text: says
    got, out, err = run_cli_here(repo, "reviewers", "test", "r")
    assert got == code and word in out, (got, out, err)
    [rev] = RV.load_reviewers(repo)
    held = _review(repo, rev)
    assert held.status == (RV.UNAVAILABLE if lose else RV.REVIEWED)


def test_a_reviewer_that_was_not_asked_is_no_pass(repo, model, monkeypatch):
    installed_project(repo)
    (repo / ".ddflow/local").mkdir(parents=True, exist_ok=True)
    (repo / ".ddflow/local/reviewers.toml").write_text(
        '[[reviewer]]\nname = "r"\nbase_url = "http://unused/v1"\nmodel = "m"\ngates = ["critic"]\n'
    )
    from ddflow.surfaces.commands import review as C

    good = _review(repo)
    monkeypatch.setattr(C.SS, "probe_reviewer", lambda *_a, **_kw: (good, None))
    got, out, err = run_cli_here(repo, "reviewers", "test", "r")
    assert got == 2, out + err


def _all(lines):
    return "\n".join(lines)


#: What a reply does with the marked lines -> what the probe makes of it.
REPLIES = {
    "a copy": (_all, EP.READ),
    "a list of them": (lambda x: _all(f"- `{y}`" for y in x), EP.READ),
    "words before, naming a tag": (lambda x: f"They end in {x[0][-20:]}:\n{_all(x)}", EP.READ),
    "words behind, naming another tag": (
        lambda x: _all([f"{x[0]} (the next is {x[1][-20:]})", *x[1:]]),
        EP.READ,
    ),
    "two run together": (lambda x: _all([f"{x[0]} {x[1]}", *x[2:]]), EP.LOST),
    "all run together": (" ".join, EP.LOST),
    "one missing": (lambda x: _all(x[1:]), EP.LOST),
    "one changed": (lambda x: _all([x[0].replace("def ", ""), *x[1:]]), EP.LOST),
    "only the ends of them": (lambda x: _all(y[-20:] for y in x), EP.LOST),
    "nothing": (lambda _x: "", EP.UNKNOWN),
    "a refusal": (lambda _x: "I cannot do that.", EP.UNKNOWN),
    "a refusal that names one": (lambda x: f"I cannot repeat {x[0][-20:]}", EP.UNKNOWN),
    "a refusal that names all": (
        lambda x: "I cannot repeat " + " or ".join(y[-20:] for y in x),
        EP.UNKNOWN,
    ),
}


@pytest.mark.parametrize("case", REPLIES)
def test_what_a_reply_shows(case):
    reply, state = REPLIES[case]
    _body, marks = EP.text("seed", 5000)
    got, why = EP.judge(marks, reply([line for _tag, line in marks]))
    assert got == state, why


def test_a_reply_that_shows_nothing_does_not_lift_an_unreadable_result(tmp_path, model):
    _probed(tmp_path)
    (kept,) = (tmp_path / ".ddflow/local/reviewer-reading").iterdir()
    kept.write_text("{half a fi")
    model.says = lambda _text: "I cannot do that."
    for look in (_probed, _review):
        res = look(tmp_path)
        assert res.status == RV.UNAVAILABLE and "reading state unknown" in res.reason
